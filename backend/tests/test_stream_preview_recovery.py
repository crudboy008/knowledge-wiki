"""以合成传输和真实问答服务核验通用恢复下的草稿生命周期。"""

import asyncio
import unittest
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.tests.release_fixture import prepare_release
from backend.wiki.application.chat_service import AnswerEvent, ChatService
from backend.wiki.application.inquiry_port import InquiryRequest
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, SourceInput
from backend.wiki.infrastructure.chat_repository import Answer, Turn
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.runtime.inquiry import InquiryEngine
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, RetryableTransport, TextDelta, ToolCall, tool_content


class _RecoverableModel:
    destination_digest = "9" * 64

    def __init__(self, *rounds: AsyncIterator[ModelReply | TextDelta]) -> None:
        self._rounds = iter(rounds)
        self.requests: list[ModelRequest] = []

    def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply | TextDelta]:
        self.requests.append(request)
        return next(self._rounds)


class StreamPreviewRecoveryTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = KnowledgeStore(root)
        self.addCleanup(self.store.close)
        sample = BuiltinSample(
            "合成公告", (SourceInput("交易.txt", "报价八十元。\n".encode(), simulated=True),),
        )
        intake = MaterialIntake(self.store, {"sample": sample})
        prepared = intake.start(intake.accept(BuildSelection(True, sample_id="sample"), "合成版本").run.run_id)
        self.run_id = prepared.run_id
        self.citation_id = prepared.documents[0].citations[0].cid
        self.store.publish(self.run_id, prepare_release(self.store.path(self.run_id), prepared))

    def _start(self, model: _RecoverableModel) -> tuple[ChatService, Turn]:
        loop = ToolLoop(model, generic_recovery=True)
        self.assertTrue(loop.generic_recovery)
        service = ChatService(self.store, InquiryEngine(loop, VersionReader(self.store)))
        self.addAsyncCleanup(service.close)
        chat = service.create(self.run_id, "create")
        return service, service.ask(chat["chat_id"], "资料报价多少？", "ask")

    def _subscribe(
        self, service: ChatService, turn: Turn, *, mode: str = "wiki", after: int = 0,
    ) -> AsyncGenerator[AnswerEvent | None, None]:
        answer = turn["wiki"] if mode == "wiki" else turn["raw"]
        assert answer is not None
        stream = service.events(turn["chat_id"], turn["turn_no"], answer["stream_id"], after)
        self.addAsyncCleanup(stream.aclose)
        return stream

    async def _event(
        self, stream: AsyncIterator[AnswerEvent | None], kind: str, delta: str | None = None,
    ) -> AnswerEvent:
        event = await asyncio.wait_for(anext(stream), timeout=5)
        assert event is not None
        self.assertEqual((event["kind"], event["delta"]), (kind, delta))
        return event

    async def _terminal(self, stream: AsyncIterator[AnswerEvent | None], kind: str) -> Answer:
        event = await self._event(stream, kind)
        result = event["result"]
        assert result is not None
        self.assertEqual(result["status"], kind)
        with self.assertRaises(StopAsyncIteration):
            await asyncio.wait_for(anext(stream), timeout=5)
        return result

    async def test_tool_round_clears_before_verified_incremental_answer(self) -> None:
        finish_tool, continue_answer, finish_answer = asyncio.Event(), asyncio.Event(), asyncio.Event()
        evidence = f"八十元。[{self.citation_id}]"
        read = ToolCall("read-wiki", "read_lines", tool_content({
            "scope": "wiki", "target": "example", "start": 1, "end": 2,
        }))

        async def read_round() -> AsyncIterator[ModelReply | TextDelta]:
            yield TextDelta("正在查证。")
            await finish_tool.wait()
            yield ModelReply("正在查证。", calls=(read,))

        async def answer_round() -> AsyncIterator[ModelReply | TextDelta]:
            yield TextDelta("报价")
            await continue_answer.wait()
            yield TextDelta(evidence)
            await finish_answer.wait()
            yield ModelReply("报价" + evidence)

        model = _RecoverableModel(read_round(), answer_round())
        service, turn = self._start(model)
        stream = self._subscribe(service, turn)
        first = await self._event(stream, "preview", "正在查证。")
        self.assertEqual(len(model.requests), 1)
        snapshot = service.turn(turn["chat_id"], turn["turn_no"])["wiki"]
        self.assertEqual((snapshot["status"], snapshot["answer"], snapshot["citations"]), ("running", None, []))

        await stream.aclose()
        resumed = self._subscribe(service, turn, after=first["seq"])
        finish_tool.set()
        clear = await self._event(resumed, "preview")
        answer_first = await self._event(resumed, "preview", "报价")
        self.assertEqual(clear["seq"], first["seq"] + 1)
        self.assertEqual(answer_first["seq"], clear["seq"] + 1)
        self.assertEqual([message["tool_call_id"] for message in model.requests[1].messages
                          if message["role"] == "tool"], [read.id])
        continue_answer.set()
        await self._event(resumed, "preview", evidence)
        finish_answer.set()
        await self._event(resumed, "delta", "报价八十元。[1]")
        result = await self._terminal(resumed, "done")
        self.assertEqual(result["answer"], "报价八十元。[1]")
        self.assertEqual([source["cid"] for source in result["citations"]], [self.citation_id])
        self.assertEqual(service.turn(turn["chat_id"], turn["turn_no"])["wiki"], result)

    async def test_retry_clears_failed_attempt_before_replacement_frames(self) -> None:
        fail_attempt, finish_retry = asyncio.Event(), asyncio.Event()
        wait_started, release_wait = asyncio.Event(), asyncio.Event()

        async def wait_for_retry(_control: object, ready_after: float) -> None:
            if ready_after > 0:
                wait_started.set()
                await release_wait.wait()

        async def interrupted() -> AsyncIterator[TextDelta]:
            yield TextDelta("应撤回的草稿。")
            await fail_attempt.wait()
            raise RetryableTransport(retry_after=0)

        async def replacement() -> AsyncIterator[ModelReply | TextDelta]:
            yield TextDelta("当前尝试。")
            await finish_retry.wait()
            yield ModelReply("当前尝试。")

        model = _RecoverableModel(interrupted(), replacement())
        with patch.object(ToolLoop, "_retry_wait", staticmethod(wait_for_retry)):
            service, turn = self._start(model)
            stream = self._subscribe(service, turn)
            await self._event(stream, "preview", "应撤回的草稿。")
            self.assertEqual(len(model.requests), 1)
            fail_attempt.set()
            await asyncio.wait_for(wait_started.wait(), timeout=5)
            await self._event(stream, "preview")
            self.assertEqual(len(model.requests), 1)
            release_wait.set()
            await self._event(stream, "preview", "当前尝试。")
            self.assertEqual(len(model.requests), 2)
            self.assertEqual(model.requests[0], model.requests[1])
            finish_retry.set()
            await self._event(stream, "delta", "当前尝试。")
            self.assertEqual((await self._terminal(stream, "done"))["answer"], "当前尝试。")

    async def test_mismatched_reply_cannot_be_committed_after_preview(self) -> None:
        finish = asyncio.Event()

        async def frames() -> AsyncIterator[ModelReply | TextDelta]:
            yield TextDelta("完整回执前的草稿。")
            await finish.wait()
            yield ModelReply(f"与草稿不同。[{self.citation_id}]")

        model = _RecoverableModel(frames())
        service, turn = self._start(model)
        stream = self._subscribe(service, turn)
        await self._event(stream, "preview", "完整回执前的草稿。")
        with self.assertLogs("backend.wiki", level="WARNING"):
            finish.set()
            result = await self._terminal(stream, "failed")
        self.assertIsNone(result["answer"])
        self.assertEqual(result["citations"], [])
        assert result["error"] is not None
        self.assertEqual(result["error"]["code"], "INVALID_RESULT")
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(await self._terminal(self._subscribe(service, turn), "failed"), result)

    async def test_stop_rejects_frames_from_cancelled_transport(self) -> None:
        closed = asyncio.Event()

        async def frames() -> AsyncIterator[ModelReply | TextDelta]:
            try:
                yield TextDelta("正在核验。")
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    yield TextDelta("迟到内容。")
                    yield ModelReply("正在核验。迟到内容。")
            finally:
                closed.set()

        model = _RecoverableModel(frames())
        service, turn = self._start(model)
        stream = self._subscribe(service, turn)
        await self._event(stream, "preview", "正在核验。")
        stopped = service.stop(turn["chat_id"], turn["turn_no"], turn["wiki"]["stream_id"], "stop")["wiki"]
        result = await self._terminal(stream, "stopped")
        await asyncio.wait_for(closed.wait(), timeout=5)
        self.assertEqual(result, stopped)
        self.assertIsNone(result["answer"])
        self.assertEqual(result["citations"], [])
        self.assertEqual(len(model.requests), 1)

    async def test_raw_resume_reuses_tool_reply_and_starts_a_fresh_preview(self) -> None:
        fail_first, fail_second, finish_resume = asyncio.Event(), asyncio.Event(), asyncio.Event()
        evidence = f"原文报价八十元。[{self.citation_id}]"
        read = ToolCall("read-raw", "read_lines", tool_content({
            "scope": "raw", "target": "d0001", "start": 1, "end": 1,
        }))

        async def initial_answer() -> AsyncIterator[ModelReply]:
            yield ModelReply("请对照原文。")

        async def read_round() -> AsyncIterator[ModelReply]:
            yield ModelReply(calls=(read,))

        async def interrupted(text: str, fail: asyncio.Event) -> AsyncIterator[TextDelta]:
            yield TextDelta(text)
            await fail.wait()
            raise RetryableTransport(retry_after=0)

        async def replacement() -> AsyncIterator[ModelReply | TextDelta]:
            yield TextDelta(evidence)
            await finish_resume.wait()
            yield ModelReply(evidence)

        model = _RecoverableModel(initial_answer(), read_round(), interrupted("第一次草稿。", fail_first),
                                  interrupted("第二次草稿。", fail_second), replacement())
        service, turn = self._start(model)
        wiki = self._subscribe(service, turn)
        await self._event(wiki, "preview", "请对照原文。")
        await self._event(wiki, "delta", "请对照原文。")
        await self._terminal(wiki, "done")

        chat_id, turn_no = turn["chat_id"], turn["turn_no"]

        original = self._subscribe(service, service.compare(chat_id, turn_no, "compare"), mode="raw")
        await self._event(original, "preview", "第一次草稿。")
        fail_first.set()
        await self._event(original, "preview")
        await self._event(original, "preview", "第二次草稿。")
        with self.assertLogs("backend.wiki", level="WARNING"):
            fail_second.set()
            failed = await self._terminal(original, "failed")
        self.assertIsNone(failed["answer"])
        self.assertEqual(failed["citations"], [])
        self.assertEqual(len(model.requests), 4)

        retry = service.compare(chat_id, turn_no, "resume", retry_stream=failed["stream_id"])
        resumed = self._subscribe(service, retry, mode="raw")
        event = await self._event(resumed, "preview", evidence)
        self.assertEqual(event["seq"], 1)
        self.assertNotEqual(event["stream_id"], failed["stream_id"])
        self.assertEqual(len(model.requests), 5)
        self.assertEqual(model.requests[2], model.requests[3])
        self.assertEqual(model.requests[2], model.requests[4])
        finish_resume.set()
        await self._event(resumed, "delta", "原文报价八十元。[1]")
        result = await self._terminal(resumed, "done")
        self.assertEqual([source["cid"] for source in result["citations"]], [self.citation_id])

    async def test_inquiry_without_preview_keeps_complete_reply_as_delivery(self) -> None:
        async def frames() -> AsyncIterator[ModelReply | TextDelta]:
            yield TextDelta("无订阅时不交付草稿。")
            yield ModelReply("最终回执。")

        published: list[str] = []

        async def emit(text: str) -> None:
            published.append(text)

        model = _RecoverableModel(frames())
        engine = InquiryEngine(ToolLoop(model, generic_recovery=True), VersionReader(self.store))
        result = await engine.answer(InquiryRequest(self.run_id, "wiki", "资料报价多少？"), emit, asyncio.Event())
        self.assertEqual(result.answer, "最终回执。")
        self.assertEqual(published, ["最终回执。"])
