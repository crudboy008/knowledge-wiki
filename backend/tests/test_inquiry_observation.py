"""用临时发布版本和内存模型测试问答查读的真实回路。"""

import asyncio
import unittest
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.tests.release_fixture import prepare_release
from backend.wiki.application.inquiry_port import HistoryTurn, InquiryProgress, InquiryRequest
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, SourceInput
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.runtime.inquiry import InquiryEngine
from backend.wiki.runtime.loop import Budget, ToolLoop
from backend.wiki.runtime.protocol import Json, ModelReply, ModelRequest, RuntimeFailure, TextDelta, ToolCall, parse_object, tool_content


def _call(number: int, name: str, **args: Json) -> ToolCall:
    return ToolCall(f"t{number}", name, tool_content(args))


def _tools(*calls: ToolCall) -> tuple[ModelReply | TextDelta, ...]:
    return (ModelReply("工具轮的模型正文", calls=calls, reasoning_content="模型私有推理"),)


class _Transport:
    def __init__(self, *rounds: tuple[ModelReply | TextDelta, ...], fail_before_send: bool = False) -> None:
        self.rounds = rounds  # 各轮按顺序返回的合成分帧。空分帧模拟发送后上游断开。
        self.fail_before_send = fail_before_send  # 模拟适配器受理前失败。
        self.requests: list[ModelRequest] = []  # 模拟传输实际受理的模型请求。

    def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply | TextDelta]:
        raise AssertionError("模型必须使用实际发送回调")

    async def receive_with_send(
        self, request: ModelRequest, on_send: Callable[[], None],
    ) -> AsyncIterator[ModelReply | TextDelta]:
        if self.fail_before_send:
            raise RuntimeFailure("UPSTREAM_ERROR")
        index = len(self.requests)
        on_send()
        self.requests.append(request)
        for frame in self.rounds[index]:
            yield frame


class InquiryObservationTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        store = KnowledgeStore(Path(directory.name))
        self.addCleanup(store.close)
        materials = (SourceInput("合成公告.txt", "合成主体授权正文\nAuthorization: Bearer private-value\n".encode()),)
        intake = MaterialIntake(store, {"sample": BuiltinSample("合成演示", materials)})
        accepted = intake.accept(BuildSelection(True, sample_id="sample"), "合成演示版")
        run = intake.start(accepted.run.run_id)
        self.run_id = run.run_id
        self.citation = run.documents[0].citations[0].cid
        store.publish(run.run_id, prepare_release(store.path(run.run_id), run))
        self.reader = VersionReader(store)
        self.events: list[tuple[str, dict[str, object]]] = []
        self.emitted: list[str] = []

    def observe(self, event: str, data: dict[str, object]) -> None:
        self.events.append((event, data))

    async def emit(self, body: str) -> None:
        self.emitted.append(body)

    async def test_tools_follow_model_boundaries_and_deliver_same_receipt_to_next_request(self) -> None:
        hit = _call(1, "search", scope="wiki", query="合成主体", cursor=None)
        empty = _call(2, "search", scope="wiki", query="查无此词", cursor=None)
        read = _call(3, "read_lines", scope="wiki", target="example", start=2, end=2)
        answer = f"合成终答 [{self.citation}]。"
        model = _Transport(_tools(hit, empty, read), _tools(read), (TextDelta(answer), ModelReply(answer)))
        result = await InquiryEngine(ToolLoop(model), self.reader).answer(
            InquiryRequest(self.run_id, "wiki", "本轮用户原问题", progress=InquiryProgress(observer=self.observe)),
            self.emit, asyncio.Event(),
        )

        self.assertEqual(self.emitted, [result.answer])
        self.assertEqual(result.answer, "合成终答 [1]。")
        self.assertEqual([item[0] for item in self.events], [
            "准备发送", "模型回执", "工具", "工具", "工具", "准备发送", "模型回执", "工具", "准备发送", "模型回执",
        ])
        events = self.events
        self.assertEqual([item[1] for item in (events[0], events[1], events[5], events[6], events[8], events[9])],
                         [{"模型轮次": number} for number in (1, 1, 2, 2, 3, 3)])
        first_tools = [event[1] for event in events[2:5]]
        self.assertEqual([tool["工具"] for tool in first_tools], ["search", "search", "read_lines"])
        self.assertEqual([tool["序号"] for tool in first_tools], [1, 2, 3])
        self.assertEqual([tool["调用编号"] for tool in first_tools], ["调用-1-1", "调用-1-2", "调用-1-3"])
        self.assertEqual([tool["有进展"] for tool in first_tools], [True, False, True])
        self.assertEqual(first_tools[1]["回执"], {"ok": True, "data": {"hits": [], "cursor": None}})
        self.assertEqual(first_tools[2]["参数"], {"scope": "wiki", "target": "example", "start": 2, "end": 2})
        for event, message in zip(first_tools, model.requests[1].messages[-3:], strict=True):
            self.assertEqual(set(event), {"模型轮次", "序号", "工具", "调用编号", "参数", "回执", "重放", "有进展", "耗时毫秒"})
            elapsed = event["耗时毫秒"]
            self.assertIs(type(elapsed), int)
            assert isinstance(elapsed, int)
            self.assertGreaterEqual(elapsed, 0)
            content = message["content"]
            assert isinstance(content, str)
            self.assertEqual(event["回执"], parse_object(content))
        replay = events[7][1]
        self.assertEqual(replay["调用编号"], first_tools[2]["调用编号"])
        self.assertEqual((replay["序号"], replay["重放"], replay["有进展"], replay["回执"]),
                         (1, True, False, first_tools[2]["回执"]))
        for hidden in ("本轮用户原问题", "工具轮的模型正文", "模型私有推理", answer):
            self.assertNotIn(hidden, repr(events))

    async def test_review_arguments_omit_rephrasing_and_callback_exceptions_do_not_change_answer(self) -> None:
        read = _call(1, "read_lines", scope="wiki", target="example", start=2, end=2, resolved_question="补全后的问题")
        answer = f"合成终答 [{self.citation}]。"
        model = _Transport(_tools(read), (ModelReply(answer),))

        def observe(event: str, data: dict[str, object]) -> None:
            self.observe(event, data)
            if event == "工具":
                receipt = data["回执"]
                assert isinstance(receipt, dict)
                receipt.clear()
                raise RuntimeError("模拟记录失败")
            raise asyncio.CancelledError

        result = await InquiryEngine(ToolLoop(model), self.reader).answer(
            InquiryRequest(self.run_id, "wiki", "那主体呢？", (HistoryTurn("历史用户提问"),),
                           InquiryProgress(observer=observe)), self.emit, asyncio.Event(),
        )
        self.assertEqual(result.resolved_question, "补全后的问题")
        self.assertEqual(result.answer, "合成终答 [1]。")
        self.assertEqual(self.events[2][1]["参数"], {"scope": "wiki", "target": "example", "start": 2, "end": 2})
        self.assertNotIn("补全后的问题", repr(self.events))
        self.assertIn("合成主体", str(model.requests[1].messages[-1]["content"]))
        self.assertEqual([item[0] for item in self.events], ["准备发送", "模型回执", "工具", "准备发送", "模型回执"])

    async def test_successful_raw_receipt_is_safe_without_changing_transport_payload(self) -> None:
        read = _call(1, "read_lines", scope="raw", target="d0001", start=1, end=2)
        model = _Transport(_tools(read), (ModelReply("原文终答"),))
        await InquiryEngine(ToolLoop(model), self.reader).answer(
            InquiryRequest(self.run_id, "raw", "原文用户问题", progress=InquiryProgress(observer=self.observe)),
            self.emit, asyncio.Event(),
        )
        self.assertIn("合成主体授权正文", repr(self.events))
        self.assertNotIn("private-value", repr(self.events))
        self.assertIn("private-value", str(model.requests[1].messages[-1]["content"]))

    async def test_invalid_parameters_and_fatal_rejection_are_safe_and_keep_real_order(self) -> None:
        invalid = _call(1, "search", scope="wiki", query="夹带的检索词", unknown="任意失败入参")
        out_of_range = _call(2, "read_lines", scope="wiki", target="example", start=31, end=32)
        forbidden = _call(4, "read_lines", scope="raw", target="未授权资料路径", start=1, end=2)
        forbidden = ToolCall("上游未授权编号", forbidden.name, forbidden.arguments)
        model = _Transport(_tools(invalid, out_of_range), _tools(forbidden))
        with self.assertRaises(RuntimeFailure) as failed:
            await InquiryEngine(ToolLoop(model), self.reader).answer(
                InquiryRequest(self.run_id, "wiki", "本轮用户问题", progress=InquiryProgress(observer=self.observe)),
                self.emit, asyncio.Event(),
            )
        self.assertEqual(failed.exception.code, "FORBIDDEN")
        self.assertEqual([item[0] for item in self.events],
                         ["准备发送", "模型回执", "工具", "工具", "准备发送", "模型回执", "工具"])
        invalid_event, range_event, forbidden_event = [data for event, data in self.events if event == "工具"]
        self.assertEqual(invalid_event["参数"], {})
        self.assertEqual(invalid_event["回执"], {"ok": False, "code": "INVALID_ARGUMENT", "message": "工具参数包含定义之外的字段。"})
        self.assertEqual(range_event["参数"], {"scope": "wiki", "target": "example", "start": 31, "end": 32})
        self.assertEqual(forbidden_event["参数"], {})
        self.assertEqual(forbidden_event["回执"], {"ok": False, "code": "FORBIDDEN", "message": "当前问答角色无权访问请求的范围。"})
        for hidden in ("夹带的检索词", "任意失败入参", "未授权资料路径", "上游未授权编号"):
            self.assertNotIn(hidden, repr(self.events))

    async def test_unknown_tool_rejection_does_not_fabricate_unexecuted_receipts(self) -> None:
        search = _call(1, "search", scope="wiki", query="根本没有执行", cursor=None)
        unknown = _call(2, "模型虚构工具", other="模型原始失败参数")
        model = _Transport(_tools(search, unknown))
        with self.assertRaises(RuntimeFailure) as failed:
            await InquiryEngine(ToolLoop(model), self.reader).answer(
                InquiryRequest(self.run_id, "wiki", "本轮用户问题", progress=InquiryProgress(observer=self.observe)),
                self.emit, asyncio.Event(),
            )
        self.assertEqual(failed.exception.code, "FORBIDDEN")
        self.assertEqual([item[0] for item in self.events], ["准备发送", "模型回执", "工具"])
        failure = self.events[-1][1]
        self.assertEqual((failure["序号"], failure["工具"], failure["参数"]), (2, "未授权工具", {}))
        for hidden in ("根本没有执行", "模型虚构工具", "模型原始失败参数"):
            self.assertNotIn(hidden, repr(self.events))

    async def test_last_empty_result_stops_without_marking_another_model_send(self) -> None:
        model = _Transport(_tools(_call(1, "search", scope="wiki", query="没有此条目")))
        with self.assertRaises(RuntimeFailure) as failed:
            await InquiryEngine(ToolLoop(model, budget=Budget(no_progress_rounds=1)), self.reader).answer(
                InquiryRequest(self.run_id, "wiki", "本轮用户问题", progress=InquiryProgress(observer=self.observe)),
                self.emit, asyncio.Event(),
            )
        self.assertEqual(failed.exception.code, "NO_PROGRESS")
        self.assertEqual([item[0] for item in self.events], ["准备发送", "模型回执", "工具"])
        self.assertFalse(self.events[-1][1]["有进展"])
        self.assertEqual(len(model.requests), 1)

    async def test_receive_failure_before_or_after_send_has_no_model_receipt(self) -> None:
        for before_send in (True, False):
            with self.subTest(before_send=before_send):
                self.events.clear()
                model = _Transport((), fail_before_send=before_send)
                with self.assertRaises(RuntimeFailure) as failed:
                    await InquiryEngine(ToolLoop(model), self.reader).answer(
                        InquiryRequest(self.run_id, "wiki", "本轮用户问题", progress=InquiryProgress(observer=self.observe)),
                        self.emit, asyncio.Event(),
                    )
                self.assertEqual(failed.exception.code, "UPSTREAM_ERROR")
                self.assertEqual(self.events, [] if before_send else [("准备发送", {"模型轮次": 1})])

    async def test_missing_observer_skips_diagnostic_payload_processing(self) -> None:
        model = _Transport(_tools(_call(1, "read_lines", scope="wiki", target="example", start=2, end=2)),
                           (ModelReply("合成终答"),))
        with patch("backend.wiki.runtime.loop.public_value", side_effect=AssertionError("普通聊天不应生成诊断")) as sanitizer:
            result = await InquiryEngine(ToolLoop(model), self.reader).answer(
                InquiryRequest(self.run_id, "wiki", "普通用户问题"), self.emit, asyncio.Event(),
            )
        sanitizer.assert_not_called()
        self.assertEqual(result.answer, "合成终答")
