"""用受控模型分帧和临时发布版本验证问答事件流。"""

import asyncio
import unittest
from collections.abc import AsyncGenerator, AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.tests.release_fixture import prepare_release
from backend.wiki.application.chat_service import AnswerEvent, ChatService
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, SourceInput
from backend.wiki.infrastructure.chat_repository import Answer, Turn
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.runtime.inquiry import InquiryEngine
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, TextDelta, ToolCall, Usage, tool_content


class _Model:
    def __init__(self, *rounds: AsyncIterator[ModelReply | TextDelta]) -> None:
        self._rounds = iter(rounds)  # 每次请求独立控制分帧与完整回执的到达时间。
        self.requests: list[ModelRequest] = []  # 合成模型实际收到的请求。

    def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply | TextDelta]:
        self.requests.append(request)
        return next(self._rounds)


class InquiryPreviewTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        data = TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.store = KnowledgeStore(Path(data.name))
        self.addCleanup(self.store.close)
        sample = BuiltinSample("合成公告", (SourceInput("交易.txt", "报价八十元。\n".encode(), simulated=True),))
        intake = MaterialIntake(self.store, {"sample": sample})
        accepted = intake.accept(BuildSelection(True, sample_id="sample"), "合成版本")
        prepared = intake.start(accepted.run.run_id)
        self.run_id = prepared.run_id
        self.citation_id = prepared.documents[0].citations[0].cid
        self.store.publish(self.run_id, prepare_release(self.store.path(self.run_id), prepared))

    def _start(self, model: _Model) -> tuple[ChatService, Turn]:
        service = ChatService(self.store, InquiryEngine(ToolLoop(model), VersionReader(self.store)))
        self.addAsyncCleanup(service.close)
        chat = service.create(self.run_id, "create")
        return service, service.ask(chat["chat_id"], "资料报价多少？", "ask")

    def _subscribe(self, service: ChatService, turn: Turn, after: int = 0) -> AsyncGenerator[AnswerEvent | None, None]:
        stream = service.events(turn["chat_id"], turn["turn_no"], turn["wiki"]["stream_id"], after)
        self.addAsyncCleanup(stream.aclose)
        return stream

    async def _next(self, stream: AsyncIterator[AnswerEvent | None]) -> AnswerEvent:
        event = await asyncio.wait_for(anext(stream), 5)
        assert event is not None
        return event

    @staticmethod
    def _check_event(event: AnswerEvent, turn: Turn, sequence: int) -> None:
        assert event["chat_id"] == turn["chat_id"] and event["turn_no"] == turn["turn_no"]
        assert event["stream_id"] == turn["wiki"]["stream_id"] and event["mode"] == "wiki"
        assert event["seq"] == sequence

    def _check_text(self, event: AnswerEvent, turn: Turn, sequence: int, kind: str, delta: str | None) -> None:
        self._check_event(event, turn, sequence)
        self.assertEqual(event["kind"], kind)
        self.assertEqual(event["delta"], delta)
        self.assertIsNone(event["result"])

    def _check_terminal(self, event: AnswerEvent, turn: Turn, sequence: int, status: str) -> Answer:
        self._check_event(event, turn, sequence)
        self.assertEqual(event["kind"], status)
        self.assertIsNone(event["delta"])
        result = event["result"]
        assert result is not None
        self.assertEqual(result["status"], status)
        return result

    async def test_live_preview_is_replayed_cleared_for_tools_and_replaced_by_verified_answer(self) -> None:
        release_tool, release_answer = asyncio.Event(), asyncio.Event()
        evidence_frame = f"八十元。[{self.citation_id}]"
        read = ToolCall("read-1", "read_lines", tool_content({
            "scope": "wiki", "target": "example", "start": 1, "end": 2,
        }))

        async def tool_round() -> AsyncIterator[ModelReply | TextDelta]:
            yield TextDelta("我会查证。")
            await release_tool.wait()
            yield TextDelta("\n")
            yield ModelReply("我会查证。\n", calls=(read,), reasoning_content="未公开推理", usage=Usage(5, 2))

        async def answer_round() -> AsyncIterator[ModelReply | TextDelta]:
            yield TextDelta("报价 ")
            await release_answer.wait()
            yield TextDelta(evidence_frame)
            yield ModelReply("报价 " + evidence_frame, reasoning_content="未公开推理", usage=Usage(9, 4))

        model = _Model(tool_round(), answer_round())
        service, turn = self._start(model)
        stream = self._subscribe(service, turn)
        self._check_text(await self._next(stream), turn, 1, "preview", "我会查证。")
        self.assertEqual(len(model.requests), 1)
        snapshot = service.turn(turn["chat_id"], turn["turn_no"])["wiki"]
        self.assertEqual(snapshot["status"], "running")
        self.assertIsNone(snapshot["answer"])
        self.assertEqual(snapshot["citations"], [])
        await stream.aclose()

        resumed = self._subscribe(service, turn, after=1)
        release_tool.set()
        self._check_text(await self._next(resumed), turn, 2, "preview", "\n")
        self._check_text(await self._next(resumed), turn, 3, "preview", None)
        self._check_text(await self._next(resumed), turn, 4, "preview", "报价 ")
        self.assertEqual([message["tool_call_id"] for message in model.requests[1].messages
                          if message["role"] == "tool"], [read.id])
        release_answer.set()
        self._check_text(await self._next(resumed), turn, 5, "preview", evidence_frame)
        self._check_text(await self._next(resumed), turn, 6, "delta", "报价 八十元。[1]")
        terminal = await self._next(resumed)
        result = self._check_terminal(terminal, turn, 7, "done")
        self.assertEqual(result["answer"], "报价 八十元。[1]")
        self.assertEqual([entry["cid"] for entry in result["citations"]], [self.citation_id])
        self.assertEqual(result["tokens"], 20)
        with self.assertRaises(StopAsyncIteration):
            await anext(resumed)
        after_completion = self._subscribe(service, turn, after=1)
        self.assertEqual(await self._next(after_completion), terminal)

    async def test_inconsistent_complete_reply_fails_without_committing_preview(self) -> None:
        finish = asyncio.Event()

        async def frames() -> AsyncIterator[ModelReply | TextDelta]:
            yield TextDelta("暂时还不能确认。")
            yield TextDelta("等待核验。")
            await finish.wait()
            yield ModelReply("与已发送分片不同。", usage=Usage(4, 2))

        service, turn = self._start(_Model(frames()))
        stream = self._subscribe(service, turn)
        self._check_text(await self._next(stream), turn, 1, "preview", "暂时还不能确认。")
        witness = self._subscribe(service, turn, after=1)
        self._check_text(await self._next(witness), turn, 2, "preview", "等待核验。")
        with self.assertLogs("backend.wiki", level="WARNING"):
            finish.set()
            terminal = await self._next(witness)
        self.assertEqual(await self._next(stream), terminal)
        result = self._check_terminal(terminal, turn, 3, "failed")
        self.assertIsNone(result["answer"])
        self.assertEqual(result["citations"], [])
        assert result["error"] is not None
        self.assertEqual(result["error"]["code"], "INVALID_RESULT")
        self.assertEqual(service.turn(turn["chat_id"], turn["turn_no"])["wiki"], result)

    async def test_stop_discards_preview_and_rejects_late_frames(self) -> None:
        release, closed = asyncio.Event(), asyncio.Event()

        async def frames() -> AsyncIterator[ModelReply | TextDelta]:
            try:
                yield TextDelta("先看报价。")
                yield TextDelta("正在核验。")
                await release.wait()
                yield TextDelta("迟到的正文。")
                yield ModelReply("先看报价。正在核验。迟到的正文。", usage=Usage(4, 2))
            finally:
                closed.set()

        service, turn = self._start(_Model(frames()))
        stream = self._subscribe(service, turn)
        self._check_text(await self._next(stream), turn, 1, "preview", "先看报价。")
        witness = self._subscribe(service, turn, after=1)
        self._check_text(await self._next(witness), turn, 2, "preview", "正在核验。")
        snapshot = service.stop(turn["chat_id"], turn["turn_no"], turn["wiki"]["stream_id"], "stop")
        release.set()
        terminal = await self._next(stream)
        self.assertEqual(await self._next(witness), terminal)
        result = self._check_terminal(terminal, turn, 3, "stopped")
        await asyncio.wait_for(closed.wait(), 5)
        with self.assertRaises(StopAsyncIteration):
            await anext(stream)
        self.assertIsNone(result["answer"])
        self.assertEqual(result["citations"], [])
        self.assertEqual(result, snapshot["wiki"])
