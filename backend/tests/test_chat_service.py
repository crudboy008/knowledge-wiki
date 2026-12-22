"""在临时发布库与同进程 HTTP 装配验证问答，使用受控执行端口。"""

import asyncio
import json
import unittest
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

import yaml
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient, Response
from jsonschema import Draft202012Validator

from backend.tests.release_fixture import prepare_release
from backend.wiki.api.chat_routes import chat_router
from backend.wiki.api.reading_routes import reading_router
from backend.wiki.application.chat_service import AnswerEvent, ChatService
from backend.wiki.application.inquiry_port import InquiryRequest, InquiryResult, Judgment
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.application.reader import Evidence, ReadingService
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, SourceInput, digest
from backend.wiki.infrastructure.chat_repository import Answer, Chat, Problem, Turn
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.runtime.protocol import RuntimeFailure


@dataclass
class _Plan:
    result: InquiryResult | Exception  # 模拟引擎交回的校验前结果或脱敏错误。
    chunks: tuple[str, ...]  # 此次模拟传输的真实增量边界。
    ready: asyncio.Event = field(default_factory=asyncio.Event)  # 第一段完成后通知测试。
    proceed: asyncio.Event = field(default_factory=asyncio.Event)  # 测试控制剩余输出的时间。


class _Engine:
    def __init__(self) -> None:
        self.requests: list[InquiryRequest] = []  # 实际收到的侧别、问题和历史。
        self.plans: asyncio.Queue[_Plan] = asyncio.Queue()  # 测试按受理顺序预置执行结果。
        self.stops: list[asyncio.Event] = []  # 服务提交终态后发给引擎的停止信号。

    async def answer(
        self, request: InquiryRequest, emit: Callable[[str], Awaitable[None]], stop: asyncio.Event,
    ) -> InquiryResult:
        self.requests.append(request)
        self.stops.append(stop)
        plan = await self.plans.get()
        for chunk in plan.chunks[:1]:
            await emit(chunk)
        plan.ready.set()
        await plan.proceed.wait()
        for chunk in plan.chunks[1:]:
            await emit(chunk)  # 停止后故意继续送出迟到片段。
        if isinstance(plan.result, Exception):
            raise plan.result
        return plan.result


class ChatServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = KnowledgeStore(Path(temporary.name))
        self.addCleanup(self.store.close)
        sample = BuiltinSample("合成公告", (
            SourceInput("交易公告.md", "交割价格八十元。\n".encode(), simulated=True),
            SourceInput("资料二.md", "截止日期为2028年3月14日。\n".encode(), simulated=True),
            SourceInput("资料三.md", "交割价格八十元。\n".encode(), simulated=True),
            SourceInput("资料四.md", "交割价格九十元。\n".encode(), simulated=True),
        ))
        intake = MaterialIntake(self.store, {"sample": sample})
        reader = VersionReader(self.store)
        self.versions: list[tuple[str, tuple[Evidence, ...]]] = []  # 两个独立已发布版本的本地标识和登记引用。
        for action in ("publish-a", "publish-b"):
            accepted = intake.accept(BuildSelection(True, sample_id="sample"), action)
            prepared = intake.start(accepted.run.run_id)
            proof = prepare_release(self.store.path(prepared.run_id), prepared)
            self.store.publish(prepared.run_id, proof)
            self.versions.append((prepared.run_id, tuple(reader.read_citation(prepared.run_id, doc.citations[0].cid)
                                                         for doc in prepared.documents)))
        self.run_id, self.evidence = self.versions[0]
        self.engine = _Engine()
        self.service = ChatService(self.store, self.engine)
        self.addAsyncCleanup(self.service.close)
        app = FastAPI()
        app.state.wiki_instance = "test-instance"
        app.include_router(chat_router(lambda: self.service))
        app.include_router(reading_router(lambda: ReadingService(reader)))
        self.client = AsyncClient(transport=ASGITransport(app), base_url="http://local.invalid",
                                  headers={"X-Wiki-Instance": app.state.wiki_instance})
        self.addAsyncCleanup(self.client.aclose)
        spec = Path(__file__).resolve().parents[2] / "contracts" / "接口定义.yaml"
        self.components = yaml.safe_load(spec.read_text(encoding="utf-8"))["components"]

    def _validate(self, schema: str, value: object) -> None:
        Draft202012Validator({"$ref": f"#/components/schemas/{schema}", "components": self.components}).validate(value)

    def _payload(self, response: Response, status: int, schema: str) -> object:
        self.assertEqual(response.status_code, status, response.text)
        body: object = response.json()
        self._validate(schema, body)
        return body

    async def _new(self, key: str, run_id: str = "") -> Chat:
        response = await self.client.post("/api/v1/chats", json={"run_id": run_id or self.run_id},
                                          headers={"Idempotency-Key": key})
        return cast(Chat, self._payload(response, 201, "Chat"))

    @staticmethod
    def _url(chat_id: str) -> str:
        return f"/api/v1/chats/{chat_id}"

    async def _ask(self, chat_id: str, question: str, key: str = "ask") -> Turn:
        response = await self.client.post(self._url(chat_id) + "/turns", json={"question": question},
                                          headers={"Idempotency-Key": key})
        return cast(Turn, self._payload(response, 202, "Turn"))

    async def _sse(self, turn: Turn, stream_id: str, **headers: str) -> list[AnswerEvent]:
        response = await self.client.get(self._url(turn["chat_id"]) + f"/turns/{turn['turn_no']}/events",
                                         params={"stream_id": stream_id, "after": 0}, headers=headers)
        self.assertEqual(response.status_code, 200, response.text)
        self.assertEqual(response.headers["x-accel-buffering"], "no")
        self.assertIn("text/event-stream", response.headers["content-type"])
        events: list[AnswerEvent] = []
        for part in response.text.split("\n\n"):
            if not part or part.startswith(":"):
                continue
            status, data = part.splitlines()
            event = cast(AnswerEvent, json.loads(data.removeprefix("data: ")))
            self.assertEqual(status, f"id: {event['seq']}")
            self._validate("AnswerEvent", event)
            events.append(event)
        return events

    async def _terminal(self, turn: Turn, stream_id: str) -> AnswerEvent:
        return (await asyncio.wait_for(self._sse(turn, stream_id), 2))[-1]

    @staticmethod
    def _answer(event: AnswerEvent) -> Answer:
        result = event["result"]
        assert result is not None
        return result

    @classmethod
    def _error(cls, event: AnswerEvent) -> Problem:
        problem = cls._answer(event)["error"]
        assert problem is not None
        return problem

    def _plan(self, result: InquiryResult | Exception, *chunks: str, pause: bool = False) -> _Plan:
        plan = _Plan(result, chunks)
        if not pause:
            plan.proceed.set()
        self.engine.plans.put_nowait(plan)
        return plan

    async def test_http_validation_identity_and_deletion(self) -> None:
        chat = await self._new("create")
        self.assertEqual(await self._new("create"), chat)
        other = await self._new("create-b", self.versions[1][0])
        conflict = await self.client.post("/api/v1/chats", json={"run_id": other["run_id"]},
                                          headers={"Idempotency-Key": "create"})
        self.assertEqual(self._payload(conflict, 409, "Problem"), conflict.json())
        self.assertEqual(conflict.json()["code"], "KEY_CONFLICT")
        index = await self.client.get("/api/v1/chats", params={"run_id": self.run_id})
        self.assertEqual(self._payload(index, 200, "Chats"), [chat])
        url = self._url(chat["chat_id"])
        renamed = await self.client.patch(url, json={"name": "测试会话"})
        self.assertEqual(renamed.json()["title"], "测试会话")
        for body in (
            {},
            {"question": " \t\n"},
            {"question": 1},
            {"question": "资料？", "confirmed": True},
            {"question": "资料？", "extra": True},
        ):
            with self.subTest(body=body):
                invalid = await self.client.post(url + "/turns", json=body, headers={"Idempotency-Key": "ask"})
                self._payload(invalid, 422, "Problem")
                self.assertEqual(invalid.json()["code"], "INVALID_INPUT")
        missing_key = await self.client.post(url + "/turns", json={"question": "资料？"})
        self._payload(missing_key, 422, "Problem")
        self.assertEqual(missing_key.json()["items"], ["Idempotency-Key"])
        self.assertEqual((await self.client.get(url + "/turns")).json(), [])
        self.assertFalse(self.engine.requests)
        self.assertEqual((await self.client.delete(url)).status_code, 204)
        self.assertEqual((await self.client.get(url)).json()["code"], "CHAT_NOT_FOUND")
        replay = await self.client.post("/api/v1/chats", json={"run_id": self.run_id},
                                        headers={"Idempotency-Key": "create"})
        self.assertEqual(replay.status_code, 404)

    async def test_stream_reconnect_history_and_version_boundaries(self) -> None:
        text = "八十元。 [1]\n"
        plan = self._plan(InquiryResult("交易价格？", text, "supported", (self.evidence[0],), tokens=0),
                          "八十元。 ", "[1]\n", pause=True)
        chat = await self._new("chat")
        turn = await self._ask(chat["chat_id"], " 价格？\t")
        self.assertEqual(turn, await self._ask(chat["chat_id"], "价格？"))
        await asyncio.wait_for(plan.ready.wait(), 2)
        stream_id = turn["wiki"]["stream_id"]
        flow = self.service.events(chat["chat_id"], 1, stream_id, 0)
        first = await anext(flow)
        assert first is not None
        self.assertEqual(first["delta"], "八十元。 ")
        await flow.aclose()
        self.assertFalse(self.engine.stops[0].is_set())
        replay = self.service.events(chat["chat_id"], 1, stream_id, 1)
        plan.proceed.set()
        resumed = [event async for event in replay]
        self.assertEqual([(event["seq"], event["kind"]) for event in resumed if event], [(2, "delta"), (3, "done")])
        late = await self._sse(turn, stream_id, **{"Last-Event-ID": "2"})
        self.assertEqual([event["seq"] for event in late], [3])
        self.assertEqual(await self._sse(turn, stream_id, **{"Last-Event-ID": "3"}), [])
        self.assertEqual(self._answer(late[0])["tokens"], 0)
        fresh = await self._new("new-chat", self.versions[1][0])
        foreign = await self.client.get(self._url(fresh["chat_id"]) + "/turns/1/events", params={"stream_id": stream_id})
        self.assertEqual(foreign.status_code, 404)
        self._plan(InquiryResult("交易最初价格？", "需补充原公告。", "missing", gap="最初价格需补充原公告。"),
                   "需补充原公告。")
        follow = await self._ask(chat["chat_id"], "那最初呢？", "follow")
        await self._terminal(follow, follow["wiki"]["stream_id"])
        self.assertEqual(self.engine.requests[1].history[0].question, "价格？")
        self._plan(InquiryResult(None, "请明确主体。", "clarify"), "请明确主体。")
        isolated = await self._ask(fresh["chat_id"], "那最初呢？")
        await self._terminal(isolated, isolated["wiki"]["stream_id"])
        self.assertEqual(self.engine.requests[2], InquiryRequest(self.versions[1][0], "wiki", "那最初呢？"))

    async def test_compare_stop_retry_and_late_reply(self) -> None:
        chat_id = (await self._new("chat"))["chat_id"]
        wiki = self._plan(InquiryResult("交易价和收入及折旧？", "八十元 [1]，缺年报及附注。", "partial", (self.evidence[0],),
                                        "收入需补年报。\n折旧需补附注。"), "八十元 [1]，缺年报及附注。", pause=True)
        turn = await self._ask(chat_id, "价格和收入？")
        turn_path = self._url(chat_id) + "/turns/1"
        aborted = await self.client.post(turn_path + "/compare", headers={"Idempotency-Key": "too-early"})
        self.assertEqual(aborted.status_code, 409)
        self.assertEqual((await self.client.delete(self._url(chat_id))).status_code, 409)
        wiki.proceed.set()
        original = (await self._terminal(turn, turn["wiki"]["stream_id"]))["result"]
        raw_result = InquiryResult("交易价和收入及折旧？", "资料有载 [1]。", "supported", (self.evidence[1],),
                                   retrieved_doc_ids=(self.evidence[1]["doc_id"],))
        raw = self._plan(raw_result, "资料", "有载 [1]。", pause=True)
        started = await self.client.post(turn_path + "/compare", headers={"Idempotency-Key": "original"})
        start = cast(Turn, self._payload(started, 202, "Turn"))
        assert start["raw"] is not None
        stream = start["raw"]["stream_id"]
        await asyncio.wait_for(raw.ready.wait(), 2)
        stopped = await self.client.post(turn_path + "/stop", params={"stream_id": stream},
                                         headers={"Idempotency-Key": "stop"})
        self.assertEqual(stopped.status_code, 202)
        self.assertEqual(stopped.json()["raw"]["status"], "stopped")
        self.assertEqual(stopped.json()["raw"]["citations"], [])
        self.assertEqual(stopped.json()["wiki"], original)
        self.assertTrue(self.engine.stops[1].is_set())
        terminal = await self._terminal(start, stream)
        self.assertEqual(terminal["kind"], "stopped")
        self._plan(raw_result, "资料有载 [1]。")
        restarted = await self.client.post(turn_path + "/compare", headers={"Idempotency-Key": "retry", "X-Wiki-Retry-Stream": stream})
        retry = cast(Turn, self._payload(restarted, 202, "Turn"))
        assert retry["raw"] is not None
        other_stream = retry["raw"]["stream_id"]
        self.assertNotEqual(stream, other_stream)
        stale = await self.client.post(turn_path + "/stop", params={"stream_id": stream},
                                       headers={"Idempotency-Key": "stale"})
        self.assertEqual(stale.status_code, 409)
        raw.proceed.set()
        self.assertEqual((await self._terminal(retry, other_stream))["kind"], "done")
        after = (await self.client.get(turn_path)).json()
        self._validate("Turn", after)
        self.assertEqual(after["wiki"], original)
        self.assertIsNone(after["gap"])
        self.assertEqual(self.engine.requests[1:], [InquiryRequest(self.run_id, "raw", "交易价和收入及折旧？")] * 2)
        gaps = (await self.client.get(f"/api/v1/runs/{self.run_id}/gaps")).json()
        self._validate("Gaps", gaps)
        self.assertEqual(gaps, [])
        same = await self.client.post(turn_path + "/compare", headers={"Idempotency-Key": "original"})
        self.assertEqual(same.json(), start)
        new_key = await self.client.post(turn_path + "/compare", headers={"Idempotency-Key": "new"})
        self.assertEqual(new_key.status_code, 409)

    async def test_compare_uses_original_question_after_wiki_failure_stop_or_no_resolution(self) -> None:
        chat_id = (await self._new("chat"))["chat_id"]
        self._plan(InquiryResult("前一轮完整问题？", "前一轮知识答案。", "supported"), "前一轮知识答案。")
        previous = await self._ask(chat_id, "前一轮问题？", "previous")
        await self._terminal(previous, previous["wiki"]["stream_id"])

        for key, result, status in (
            ("failed", RuntimeFailure("UPSTREAM_ERROR"), "failed"),
            ("stopped", InquiryResult("不应采用的迟到补全问题？", "知识答案。", "supported"), "stopped"),
            ("clarify", InquiryResult(None, "请明确主体。", "clarify"), "done"),
            ("unresolved", InquiryResult(None, "当前知识不足。", "unverified"), "done"),
        ):
            with self.subTest(key=key):
                answer = result.answer if isinstance(result, InquiryResult) else "未提交的知识内容。"
                wiki = self._plan(result, answer, pause=status == "stopped")
                question = f"本轮{key}的原问题？"
                turn = await self._ask(chat_id, question, key)
                url = self._url(chat_id) + f"/turns/{turn['turn_no']}"
                stream_id = turn["wiki"]["stream_id"]
                if status == "stopped":
                    await asyncio.wait_for(wiki.ready.wait(), 2)
                    stopped = await self.client.post(url + "/stop", params={"stream_id": stream_id},
                                                     headers={"Idempotency-Key": "stop-wiki"})
                    self.assertEqual(stopped.status_code, 202)
                original = await self._terminal(turn, stream_id)
                self.assertEqual(original["kind"], status)
                self._plan(RuntimeFailure("UPSTREAM_ERROR"), "对照失败。")
                started = cast(Turn, self._payload(
                    await self.client.post(url + "/compare", headers={"Idempotency-Key": "raw-first"}), 202, "Turn",
                ))
                assert started["raw"] is not None
                if status == "stopped":
                    wiki.proceed.set()
                self.assertEqual((await self._terminal(started, started["raw"]["stream_id"]))["kind"], "failed")

                raw_plan = self._plan(InquiryResult(question, "原文回答。", "unverified"), "原文回答。", pause=True)
                retried = cast(Turn, self._payload(
                    await self.client.post(url + "/compare", headers={
                        "Idempotency-Key": "raw-retry", "X-Wiki-Retry-Stream": started["raw"]["stream_id"],
                    }), 202, "Turn",
                ))
                assert retried["raw"] is not None
                self.assertNotEqual(retried["raw"]["stream_id"], started["raw"]["stream_id"])
                busy = await self.client.post(self._url(chat_id) + "/turns",
                                              json={"question": "另一个问题？"},
                                              headers={"Idempotency-Key": "concurrent-question"})
                self._payload(busy, 409, "Problem")
                self.assertEqual(busy.json()["code"], "BUSY")
                raw_plan.proceed.set()
                self.assertEqual((await self._terminal(retried, retried["raw"]["stream_id"]))["kind"], "done")
                current = (await self.client.get(url)).json()
                self.assertEqual(current["wiki"], original["result"])
                self.assertIsNone(current["resolved_question"])
                self.assertEqual(self.engine.requests[-2:], [InquiryRequest(self.run_id, "raw", question)] * 2)

    async def test_raw_uses_first_read_resolution_even_when_wiki_fails_or_is_stopped(self) -> None:
        chat_id = (await self._new("resolve"))["chat_id"]
        for status in ("failed", "stopped"):
            question, full = "那最初呢？", f"当前主体最初的状态（{status}）？"
            wiki = self._plan(RuntimeFailure("NO_PROGRESS"), pause=True)
            turn = await self._ask(chat_id, question, status)
            await asyncio.wait_for(wiki.ready.wait(), 2)
            progress = self.engine.requests[-1].progress
            progress.resolved_question = full
            stream = turn["wiki"]["stream_id"]
            no = turn["turn_no"]
            if status == "stopped":
                self.service.stop(chat_id, no, stream, "stop")
            wiki.proceed.set()
            terminal = await self._terminal(turn, stream)
            self.assertEqual(terminal["kind"], status)
            if status == "failed":
                self.assertEqual(self._error(terminal)["request_id"], progress.request_id)
            progress.resolved_question = "迟到的文本不得替换已提交的问题"
            self._plan(InquiryResult(full, "已查原件。", "unverified"), "已查原件。")
            compared = self.service.compare(chat_id, no, "compare-" + status)
            self.assertEqual(compared["resolved_question"], full)
            assert compared["raw"] is not None
            self.assertEqual((await self._terminal(compared, compared["raw"]["stream_id"]))["kind"], "done")
            self.assertEqual(self.engine.requests[-1], InquiryRequest(self.run_id, "raw", full))
            self.assertNotEqual(self.engine.requests[-1].progress.request_id, progress.request_id)

    async def test_gap_sources_rollback_and_files_preserved(self) -> None:
        root = self.store.path(self.run_id)
        before = {path: digest(path.read_bytes()) for path in (root / "wiki").rglob("*.md")}
        chat_id = (await self._new("chat"))["chat_id"]
        evidence = self.evidence[0]
        partial = InquiryResult("交易价和收入？", "八十元 [1]。收入需补资料。", "partial", (evidence,),
                                "收入需补充年报。", retrieval_complete=False,
                                retrieved_doc_ids=(self.evidence[1]["doc_id"],))
        self._plan(partial, partial.answer)
        turn = await self._ask(chat_id, "价格和收入？")
        await self._terminal(turn, turn["wiki"]["stream_id"])
        source_path = self._url(chat_id) + "/sources"
        sources = (await self.client.get(source_path)).json()
        self._validate("Sources", sources)
        self.assertFalse(sources["complete"])
        self.assertEqual({row["document"]["doc_id"]: row["category"] for row in sources["items"]},
                         {evidence["doc_id"]: "cited", self.evidence[1]["doc_id"]: "retrieved"})
        gap_path = f"/api/v1/runs/{self.run_id}/gaps"
        gaps = (await self.client.get(gap_path)).json()
        self._validate("Gaps", gaps)
        self.assertEqual(gaps, [])
        foreign = replace(partial, retrieved_doc_ids=("other-version-document",), gap="失败后不应登记缺口")
        self._plan(foreign, foreign.answer)
        failed = await self._ask(chat_id, "错误测试？", "bad-source")
        final = await self._terminal(failed, failed["wiki"]["stream_id"])
        self.assertEqual(final["kind"], "failed")
        self.assertEqual(self._answer(final)["citations"], [])
        self.assertEqual((await self.client.get(source_path)).json(), sources)
        self.assertEqual((await self.client.get(gap_path)).json(), gaps)
        self.assertEqual({path: digest(path.read_bytes()) for path in (root / "wiki").rglob("*.md")}, before)
        self.assertEqual((await self.client.delete(self._url(chat_id))).status_code, 204)
        self.assertEqual((await self.client.get(gap_path)).json(), [])

    async def test_conflict_accepts_registered_evidence_and_rejects_invalid_citations(self) -> None:
        chat_id = (await self._new("chat"))["chat_id"]
        citation = self.evidence[0]
        forged: Evidence = {**citation, "zh": {**citation["zh"], "excerpt": "伪造的摘录。"}}
        unknown: Evidence = {**citation, "cid": "d9999-c9999"}
        for key, answer, claims in (
            ("wrong-reference-number", "公告八十元 [2]。", (citation,)),
            ("unknown-citation", "公告八十元 [1]。", (unknown,)),
            ("forged-excerpt", "公告八十元 [1]。", (forged,)),
            ("reused-id-with-different-data", "公告八十元 [1]。", (citation, forged)),
        ):
            with self.subTest(key=key):
                self._plan(InquiryResult("价格？", answer, "conflict", claims), answer)
                with self.assertLogs("backend.wiki.application.chat_service", level="WARNING") as logs:
                    turn = await self._ask(chat_id, "价格？", key)
                    event = await self._terminal(turn, turn["wiki"]["stream_id"])
                self.assertEqual(self._error(event)["code"], "INVALID_RESULT")
                detail = getattr(logs.records[-1], "inquiry_failure")
                self.assertEqual(detail["追踪号"], self._error(event)["request_id"])
                self.assertEqual((detail["侧"], detail["轮次"]), ("wiki", turn["turn_no"]))
                self.assertTrue(any("chat_service.py _validate_result " in loc for loc in detail["校验位置"]))
                self.assertNotIn("价格？", logs.output[-1])
                self.assertNotIn("伪造的摘录", logs.output[-1])
                self.assertIsNone(self._answer(event)["answer"])
                self.assertEqual(self._answer(event)["citations"], [])

        unrelated = "交割价八十元 [1]，截止日期为2028年3月14日 [2]，两份公告冲突。"
        for key, answer, claims in (
            ("same-statement", "八十元 [1] 与八十元 [2]。", (citation, self.evidence[2])),
            ("unrelated-statements", unrelated, (citation, self.evidence[1])),
            ("one-citation", "一条记录所列不同价格需核对 [1]。", (citation,)),
            ("real-conflict", "八十元 [1] 与九十元 [2]，需核实。", (citation, self.evidence[3])),
        ):
            with self.subTest(key=key):
                self._plan(InquiryResult("价格？", answer, "conflict", claims), answer)
                turn = await self._ask(chat_id, "价格？", key)
                event = await self._terminal(turn, turn["wiki"]["stream_id"])
                self.assertEqual(event["kind"], "done")
                self.assertEqual(self._answer(event)["evidence"], "cited")
                self.assertEqual(self._answer(event)["answer"], answer)
                self.assertEqual(self._answer(event)["citations"], list(claims))

    async def test_free_form_answers_keep_only_verified_citations(self) -> None:
        chat_id = (await self._new("chat"))["chat_id"]
        cases: tuple[tuple[str, str, Judgment, tuple[Evidence, ...]], ...] = (
            ("no-proof", "两份公告冲突。", "supported", ()),
            ("mixed", "八十元 [1]，另据［d9999-c9999］。", "unverified", (self.evidence[0],)),
        )
        for key, answer, evidence, citations in cases:
            with self.subTest(key=key):
                self._plan(InquiryResult(None, answer, evidence, citations, gap="旧格式缺口。"), answer)
                turn = await self._ask(chat_id, "价格？", key)
                event = await self._terminal(turn, turn["wiki"]["stream_id"])
                self.assertEqual(event["kind"], "done")
                self.assertEqual(self._answer(event)["answer"], answer)
                self.assertEqual(self._answer(event)["evidence"], "unverified")
                self.assertEqual(self._answer(event)["citations"], list(citations))
                self.assertIsNone(self.service.turn(chat_id, turn["turn_no"])["gap"])

    async def test_upstream_failure_discards_the_preview(self) -> None:
        chat_id = (await self._new("chat"))["chat_id"]
        self._plan(RuntimeFailure("UPSTREAM_ERROR"), "不可保留的预览")
        turn = await self._ask(chat_id, "价格？", "offline")
        event = await self._terminal(turn, turn["wiki"]["stream_id"])
        self.assertEqual(self._error(event)["code"], "MODEL_UNAVAILABLE")
        self.assertIsNone(self._answer(event)["answer"])
