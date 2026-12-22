"""用离线表单和临时库核对建库额外发送授权。"""

import asyncio
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response

from backend.wiki.api.material_routes import material_router
from backend.wiki.application.build_service import BuildReport
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildSelection, SourceInput, digest
from backend.wiki.infrastructure import retry_ledger
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.library_repository import LibraryRepository
from backend.wiki.infrastructure.resolver_resume import ResolverResume
from backend.wiki.runtime.archive import RoundStart

_DESTINATION = "9" * 64
_INPUT = '{"messages":[]}'
_CLAIM: dict[str, object] = {"agent": "builder", "batch": None, "attempt": 1}


class ExtraRoundsTest(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.store = KnowledgeStore(directory, recovery_destination=_DESTINATION)
        self.addCleanup(self.store.close)
        self.intake = MaterialIntake(self.store, {}, allow_resume=True, resolver_resume=ResolverResume(self.store))
        self.repository = BuildRepository(self.store)
        self.dispatched: list[str] = []
        app = FastAPI()
        app.include_router(material_router(self.intake, self.dispatched.append))
        self.client = AsyncClient(transport=ASGITransport(app=app), base_url="http://testserver")
        self.addAsyncCleanup(self.client.aclose)

        source = SourceInput("合成.md", "合成续接资料".encode())
        self.source = self.intake.accept(BuildSelection(True, files=(source,)), "fixture").run.run_id
        self.repository.records(self.source)("构建请求", {"confirmed": True})
        self.intake.start(self.source)
        for logical_round in (1, 2):
            for ordinal in (1, 2):
                self.enter_failed_send(self.source, logical_round, ordinal)
        self.repository.finish(self.source, "failed", BuildReport())
        preview = self.intake.preview("default", self.source)
        self.assertTrue(preview["eligible"], preview)
        self.assertEqual(preview["resume_stage"], "extractor")
        token = preview["preview_digest"]
        rounds = preview["extra_rounds"]
        assert isinstance(token, str) and isinstance(rounds, list)
        self.token = token
        self.rounds = tuple(rounds)
        self.assertEqual(len(self.rounds), 2)

    def enter_failed_send(self, task: str, logical_round: int, ordinal: int) -> str:
        request = RoundStart(logical_round, "正文生成", digest(_INPUT.encode()), _DESTINATION, _INPUT)
        with self.store.transaction() as db:
            retry_ledger.prepare(db, task, _CLAIM, request)
            self.assertEqual(request.ordinal, ordinal)
            retry_ledger.enter(db, task, request.request_key, f"charge-{logical_round}-{ordinal}", 1, 1)
            self.assertTrue(retry_ledger.revoke(db, task, request.request_key, reason="TRANSPORT",
                                                retryable=True, ready_after=0))
        return request.request_key

    async def accept(
        self, action: str, rounds: tuple[str, ...], *, include_digest: bool = True, library: str = "default",
        preview_digest: str | None = None,
    ) -> Response:
        fields: list[tuple[str, tuple[None, str]]] = [
            ("confirmed", (None, "true")),
            ("resume_run_id", (None, self.source)),
            ("resume_stage", (None, "extractor")),
        ]
        if include_digest:
            fields.append(("preview_digest", (None, preview_digest or self.token)))
        fields.extend(("extra_rounds", (None, item)) for item in rounds)
        return await self.client.post("/api/v1/runs", files=fields,
                                      headers={"Idempotency-Key": action, "X-Library-Id": library})

    async def test_duplicate_confirmation_authorizes_one_extra_send_per_round(self) -> None:
        # 双击产生不同动作键，浏览器补交可能使用原键且多值字段换序。
        responses = await asyncio.gather(self.accept("first", self.rounds), self.accept("second", self.rounds))
        replay = await self.accept("first", self.rounds[::-1])
        for response in (*responses, replay):
            self.assertEqual(response.status_code, 202, response.text)
        successor = replay.json()["run_id"]
        self.assertEqual({response.json()["run_id"] for response in responses}, {successor})
        self.assertEqual(self.dispatched, [successor])
        changed = await self.accept("first", self.rounds[:1])
        self.assertEqual((changed.status_code, changed.json()["code"]), (409, "KEY_CONFLICT"))

        self.intake.start(successor)
        third = self.enter_failed_send(successor, 1, 3)
        again = RoundStart(1, "正文生成", digest(_INPUT.encode()), _DESTINATION, _INPUT)
        with self.store.transaction() as db:
            retry_ledger.prepare(db, successor, _CLAIM, again)
            self.assertTrue(again.blocked)
            grants = db.execute(
                "SELECT round_id,consumed_by FROM model_extra_authorizations WHERE task_id=?", (successor,),
            ).fetchall()
            self.assertEqual({row["round_id"] for row in grants}, set(self.rounds))
            self.assertCountEqual([row["consumed_by"] for row in grants], [third, None])

    async def test_missing_tampered_or_cross_library_authorization_never_schedules(self) -> None:
        other = LibraryRepository(self.store).create("另一个合成库", "").library_id
        for action, rounds, want in (
            ("plain-continue", (), 422),
            ("empty", ("",), 422),
            ("duplicate", (self.rounds[0], self.rounds[0]), 422),
            ("tampered", (self.rounds[0], "0" * 64), 422),
            ("partial", self.rounds[:1], 422),
        ):
            with self.subTest(action=action):
                result = await self.accept(action, rounds)
                self.assertEqual(result.status_code, want, result.text)
        missing = await self.accept("missing-preview", self.rounds, include_digest=False)
        self.assertEqual(missing.status_code, 422, missing.text)
        stale = await self.accept("stale-preview", self.rounds, preview_digest="0" * 64)
        self.assertEqual((stale.status_code, stale.json()["code"]), (409, "STATE_CHANGED"))
        cross = await self.accept("other-library", self.rounds, library=other)
        self.assertEqual((cross.status_code, cross.json()["code"]), (404, "NOT_FOUND"))
        self.assertEqual(self.dispatched, [])
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM model_extra_authorizations").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM extraction_resumes").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT COUNT(*) FROM model_attempts WHERE ordinal > 2").fetchone()[0], 0)
