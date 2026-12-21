"""用合成请求跨连接核对发送、计量和迟到回执。"""

import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase

from backend.wiki.application.build_records import attempt_scope, recording
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildError, BuildSelection, SourceInput
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.runtime.archive import ArchiveFailure
from backend.wiki.runtime.files import RuntimeContext
from backend.wiki.runtime.limits import BuildLimits, BuildMeter, build_scope
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import DeliveryStopped, ModelReply, ModelRequest, Usage


class DispatchTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = KnowledgeStore(self.root)
        self.addCleanup(lambda: self.store.close())
        intake = MaterialIntake(self.store, {})
        selection = BuildSelection(True, files=(SourceInput("合成.md", "合成通知。".encode()),))
        self.task = intake.start(intake.accept(selection, "fixture").run.run_id).run_id
        self.calls = 0
        self.interrupt = False

    def restart(self) -> None:
        self.store.close()
        self.store = KnowledgeStore(self.root)

    def rows(self) -> list[sqlite3.Row]:
        with closing(sqlite3.connect(self.root / "knowledge.sqlite")) as conn:
            conn.row_factory = sqlite3.Row
            return conn.execute("SELECT * FROM build_dispatches WHERE run_id=?", (self.task,)).fetchall()

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        self.calls += 1
        # 此时换一条连接也必须看到已经提交的发送标记，不能只有内存记录。
        row, = self.rows()
        self.assertEqual(row["state"], "sent")
        self.assertEqual(row["agent"], "builder")
        self.assertTrue(row["session_digest"])
        self.assertGreater(row["input_hold"], 0)
        if self.interrupt:
            raise DeliveryStopped()
        yield ModelReply(content="模拟回复", usage=Usage(12, 7))

    async def invoke(self) -> None:
        sink = BuildRepository(self.store).records(self.task)
        with recording(sink), attempt_scope(None), build_scope(BuildMeter(BuildLimits())):
            await ToolLoop(self).generate(RuntimeContext("builder", self.task, True), system="合成", task="不入账的正文")

    async def test_durable_before_send_and_charged_once(self) -> None:
        await self.invoke()
        self.assertEqual(self.calls, 1)
        row, = self.rows()
        self.assertEqual((row["state"], row["input_tokens"], row["output_tokens"]), ("settled", 12, 7))
        self.assertNotIn("不入账的正文", str(dict(row)))
        self.restart()
        self.assertEqual(self.rows()[0]["state"], "settled")

    async def test_registration_failure_does_not_send(self) -> None:
        with self.store.transaction() as db:
            db.execute("CREATE TRIGGER reject_insert BEFORE INSERT ON build_dispatches "
                       "BEGIN SELECT RAISE(ABORT,'合成登记失败'); END")
        with self.assertRaises(ArchiveFailure):
            await self.invoke()
        self.assertEqual((self.calls, self.rows()), (0, []))

    async def test_only_prepared_request_released_on_restart(self) -> None:
        with self.store.transaction() as db:
            db.execute("CREATE TRIGGER reject_send BEFORE UPDATE ON build_dispatches WHEN NEW.state='sent' "
                       "BEGIN SELECT RAISE(ABORT,'合成中断'); END")
        with self.assertRaises(ArchiveFailure):
            await self.invoke()
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.rows()[0]["state"], "prepared")
        self.restart()
        self.assertEqual(self.rows()[0]["state"], "unsent")

    async def test_uncertain_transfer_survives_restart_and_conflicting_receipts_stop(self) -> None:
        self.interrupt = True
        with self.assertRaises(DeliveryStopped):
            await self.invoke()
        self.restart()
        row, = self.rows()
        self.assertEqual(row["state"], "sent")
        self.assertGreater(row["output_hold"], 0)
        journal = BuildRepository(self.store)
        old = self.store.path(self.task)

        def snapshot() -> dict[Path, bytes]:
            return {p: p.read_bytes() for p in old.rglob("*") if p.is_file()}

        files = snapshot()
        with self.assertRaises(BuildError):
            journal.reconcile(self.task, row["request_key"], "wrong", 12, 7)
        self.assertEqual(self.rows()[0]["state"], "sent")
        for _ in range(2):
            journal.reconcile(self.task, row["request_key"], row["charge_id"], 12, 7)
        self.assertEqual(self.rows()[0]["state"], "settled")
        with self.assertRaises(BuildError):
            journal.reconcile(self.task, row["request_key"], row["charge_id"], 12, 8)
        self.restart()
        final, = self.rows()
        self.assertEqual((final["state"], final["output_tokens"]), ("conflict", 7))
        self.assertEqual(snapshot(), files)
        self.assertEqual(self.calls, 1)

    async def test_cancel_between_reservation_and_send_releases_only_unsent_on_restart(self) -> None:
        with self.store.transaction() as db:
            db.execute("CREATE TRIGGER cancel_after_reservation AFTER INSERT ON build_dispatches "
                       "WHEN NEW.state='prepared' BEGIN UPDATE runs SET cancel_requested=1 "
                       "WHERE run_id=NEW.run_id; END")
        with self.assertRaises(ArchiveFailure):
            await self.invoke()
        self.assertEqual(self.calls, 0)
        self.assertEqual(self.rows()[0]["state"], "prepared")
        self.restart()
        row, = self.rows()
        self.assertEqual(row["state"], "unsent")
        self.assertEqual(self.calls, 0)

    async def test_cancelled_or_revoked_before_dispatch_never_calls_model(self) -> None:
        with self.store.transaction() as db:
            db.execute("UPDATE runs SET cancel_requested=1 WHERE run_id=?", (self.task,))
        try:
            with self.assertRaises(ArchiveFailure):
                await self.invoke()
        finally:
            self.assertEqual(self.calls, 0)

    async def test_replay_preview_does_not_release_hold_and_conflict_after_settlement_blocks(self) -> None:
        import json
        from backend.wiki.infrastructure.request_journal import verify_dispatches

        self.interrupt = True
        with self.assertRaises(DeliveryStopped):
            await self.invoke()
        self.restart()
        row, = self.rows()
        audit = self.root / "audit"
        audit.mkdir()
        root = self.store.path(self.task)

        def receipt(route: int) -> None:
            terminal = {"编号": row["request_key"], "已核实终态": True, "route_id": route,
                        "status": 502, "in": 3, "out": 4}
            (audit / "代理终态.jsonl").write_bytes(json.dumps(terminal).encode() + b"\n")

        receipt(101)
        with self.store.transaction() as db:
            self.assertTrue(verify_dispatches(db, self.task, root, audit))
        self.assertEqual(self.rows()[0]["state"], "sent")
        with self.store.transaction() as db:
            self.assertTrue(verify_dispatches(db, self.task, root, audit, apply=True))
        self.assertEqual(self.rows()[0]["state"], "settled")
        receipt(102)
        with self.store.transaction() as db:
            self.assertIsNone(verify_dispatches(db, self.task, root, audit))

    async def test_sealed_archive_rejects_late_tools(self) -> None:
        await self.invoke()
        self.restart()
        sink = BuildRepository(self.store).records(self.task)
        with self.assertRaises(ArchiveFailure):
            sink("工具回执", {"tool": "finish"})
