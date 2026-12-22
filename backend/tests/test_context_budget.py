"""只用合成窗口验证整组切点，不能作为渠道容量的实测。"""

from dataclasses import replace
from unittest import IsolatedAsyncioTestCase, TestCase
from collections.abc import AsyncIterator
import json

from backend.wiki.runtime.context_budget import Window, compact, estimate
from backend.wiki.runtime.protocol import JsonObject, ModelReply, ModelRequest, RuntimeFailure, ToolCall, request_bytes


class ContextTests(TestCase):
    def setUp(self) -> None:
        self.head: tuple[JsonObject, ...] = ({"role": "system", "content": "原始指令"}, {"role": "user", "content": "本轮任务"})
        self.first = ModelReply(calls=(ToolCall("a", "read", "{}"), ToolCall("b", "read", "{}")),
                                reasoning_content="私有过程").tool_message()
        self.last = ModelReply(calls=(ToolCall("c", "read", "{}"),)).tool_message()
        recent: JsonObject = {"role": "tool", "tool_call_id": "c", "content": "最近已读"}
        self.request = ModelRequest("resolver", (*self.head, self.first,
            {"role": "tool", "tool_call_id": "a", "content": "长材料" * 800},
            {"role": "tool", "tool_call_id": "b", "content": "不可拆开"},
            self.last, recent),
            ({"type": "function", "function": {"name": "read"}},))
        self.window = Window(1800, 256, 100, 200)

    def test_compact_only_whole_groups(self) -> None:
        result = compact(self.request, self.window, {"待查": ["一", "二"]})
        self.assertEqual(result.request.messages[:2], self.head)
        self.assertEqual(result.request.tools, self.request.tools)
        self.assertEqual(result.request.messages[3:], self.request.messages[-2:])
        self.assertEqual(result.cut, 5)
        self.assertNotIn("私有过程", str(result.request.messages))
        self.assertIn("长材料", str(self.request.messages))
        self.assertLessEqual(estimate(result.request), self.window.available)

    def test_overflow_or_partial_response_never_creates_new_input(self) -> None:
        for messages in (self.request.messages[:-1], self.request.messages[:4], self.request.messages[:2] +
                         self.request.messages[3:], self.request.messages[:4] + self.request.messages[3:]):
            with self.assertRaises(RuntimeFailure):
                compact(replace(self.request, messages=messages), self.window, {})
        with self.assertRaises(RuntimeFailure):
            compact(self.request, self.window, {"超大单项": "长" * 2000})

    def test_usage_is_an_anchor_only_for_same_prefix(self) -> None:
        previous = replace(self.request, messages=self.request.messages[:5])
        delta = request_bytes(self.request) - request_bytes(previous)
        self.assertEqual(estimate(self.request, previous, 1000), 1000 + delta)
        self.assertEqual(estimate(self.request, previous, None), request_bytes(self.request))
        self.assertEqual(estimate(self.request, replace(previous, tools=()), 1000), request_bytes(self.request))
        self.assertEqual(estimate(previous, self.request, 1000), request_bytes(previous))
        self.assertEqual(self.window.available, 1244)


class ContextLoopTests(IsolatedAsyncioTestCase):
    async def test_rebuild_between_complete_tool_rounds_keeps_task_and_definitions(self) -> None:
        await self.check_role("extractor")

    async def test_review_restores_batch_and_existing_operations(self) -> None:
        await self.check_role("analyzer")

    async def test_organizer_restores_pending_migration_and_catalog_counts(self) -> None:
        await self.check_role("organizer")

    async def check_role(self, role: str) -> None:
        from typing import cast
        from backend.wiki.runtime.protocol import Role
        from backend.tests.test_knowledge_shared import SharedKnowledgeTest
        from backend.wiki.runtime.loop import Budget, ToolLoop

        fixture = SharedKnowledgeTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        from unittest.mock import patch
        from backend.wiki.runtime.files import FileTools
        with patch.object(FileTools, "begin"):
            _, files = fixture.open(cast(Role, role), None if role == "organizer" else "b0001", public_build=True)
        inputs: list[ModelRequest] = []

        class Offline:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                inputs.append(request)
                if len(inputs) > 1:
                    raise RuntimeFailure("CHANNEL_STOPPED")
                yield ModelReply(content="合成历史" * 3000, calls=(
                    ToolCall("first", "read", json.dumps({"file_path": "wiki/_schema.md"})),))

        window = Window(28000, 512, 1024, 1024)
        with self.assertRaises(RuntimeFailure) as error:
            await ToolLoop(Offline(), budget=Budget(window=window)).run_tools(files, system="规则", task="本批任务")
        self.assertEqual(error.exception.code, "CHANNEL_STOPPED")
        self.assertEqual(len(inputs), 2)
        self.assertEqual(inputs[0].tools, inputs[1].tools)
        self.assertEqual(inputs[0].messages, inputs[1].messages[:2])
        self.assertNotIn("合成历史", str(inputs[1].messages))
        self.assertIn("程序核实进度", str(inputs[1].messages))
        self.assertLessEqual(request_bytes(inputs[1]), window.available)
        progress = json.loads(str(inputs[1].messages[2]["content"]))["程序核实进度"]
        self.assertEqual(progress["角色"], role)
        self.assertEqual(progress["已写文件总数"], 0)
        if role == "organizer":
            self.assertIn("已记录迁移", progress)
            self.assertIn("已列目录文件数", progress)
        else:
            self.assertEqual(progress["批次"], "b0001")
            self.assertIn("本批片段数", progress)


    def test_large_queue_program_positions_survive_repeated_compaction(self) -> None:
        from backend.tests.test_knowledge_shared import SharedKnowledgeTest
        from backend.wiki.runtime.build_files import checkpoint_progress
        from backend.wiki.runtime.files import Issue

        fixture = SharedKnowledgeTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        for number in range(1558):
            key = f"q{number:04d}"
            fixture.worker._issues[key] = Issue(key, "fixture", "f1", "d1", "b0001", "extractor",
                                                "合成疑问，不进入进度提示", (), "待核实")
        _, files = fixture.open("resolver", public_build=True)
        observed: list[str] = []
        request = ModelRequest("resolver", ({"role": "system", "content": "规则"}, {"role": "user", "content": "任务"}))
        while True:
            progress = checkpoint_progress(files)
            positions = progress["待查入口"]
            assert isinstance(positions, list)
            self.assertEqual(progress["待查数"], 1558 - len(observed))
            if not positions:
                break
            self.assertLessEqual(len(positions), 20)
            group = ModelReply(calls=(ToolCall("lookup", "read", "{}"),)).tool_message()
            large: JsonObject = {"role": "tool", "tool_call_id": "lookup", "content": "旧内容" * 3000}
            request = compact(replace(request, messages=(*request.messages, group, large)),
                              Window(9000, 500, 500, 500), progress).request
            self.assertNotIn("合成疑问", str(request.messages))
            for position in positions:
                assert isinstance(position, dict)
                key = str(position["编号"])
                observed.append(key)
                self.assertEqual(position["行"], len(observed))
                # 只模拟已生效的程序状态，不伪造查证调用或成功交付。
                item = fixture.worker._issues[key]
                fixture.worker._issues[key] = replace(item, outcome="unresolvable")
        self.assertEqual(len(set(observed)), 1558)
        self.assertEqual(len(observed), 1558)

    async def test_single_question_uses_one_independent_metered_summary_without_tools(self) -> None:
        from unittest.mock import patch
        from backend.tests.test_knowledge_shared import SharedKnowledgeTest
        from backend.wiki.runtime.archive import current_request
        from backend.wiki.runtime.files import FileTools, Issue
        from backend.wiki.runtime.limits import BuildLimits, BuildMeter, build_scope
        from backend.wiki.runtime.loop import Budget, ToolLoop
        from backend.wiki.runtime.protocol import Usage

        fixture = SharedKnowledgeTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.worker._issues["pending"] = Issue("pending", "fixture", "f1", "d1", "b0001", "extractor",
                                                  "合成问题", (), "补证")
        with patch.object(FileTools, "begin"):
            _, files = fixture.open("resolver", public_build=True)
        inputs: list[ModelRequest] = []
        ids: list[tuple[str | None, str | None]] = []

        class Offline:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                physical = current_request.get()
                assert physical
                ids.append((physical.conversation, physical.charge_id))
                inputs.append(request)
                if len(inputs) == 1:
                    yield ModelReply(reasoning_content="不能外传" * 4000, calls=(
                        ToolCall("q1", "grep", json.dumps({"pattern": "甲", "path": "wiki"})),
                        ToolCall("q2", "grep", json.dumps({"pattern": "乙", "path": "wiki"}))))
                elif not request.tools and len(inputs) == 2:
                    yield ModelReply(content="只读摘要", usage=Usage(120, 18))
                else:
                    raise RuntimeFailure("CHANNEL_STOPPED")

        budget = Budget(window=Window(28000, 512, 1024, 1024))
        with build_scope(BuildMeter(BuildLimits())), self.assertRaises(RuntimeFailure) as caught:
            await ToolLoop(Offline(), budget=budget).run_tools(files, system="规则", task="本轮解疑")
        self.assertEqual(caught.exception.code, "CHANNEL_STOPPED")
        self.assertEqual(len(inputs), 3)
        self.assertEqual(len(set(charge for _, charge in ids)), 3)
        self.assertNotEqual(ids[0][0], ids[1][0])
        self.assertEqual(ids[0][0], ids[2][0])
        self.assertFalse(inputs[1].tools)
        self.assertNotIn("不能外传", str(inputs[1].messages))
        self.assertIn("只读摘要", str(inputs[2].messages))
        self.assertEqual(fixture.worker._issues["pending"].outcome, "still_open")


class SummaryTests(TestCase):
    def test_summary_uses_only_visible_tool_results_for_unfinished_single_question(self) -> None:
        from backend.wiki.runtime.context_budget import summary_input
        head: tuple[JsonObject, ...] = ({"role": "system", "content": "系统"}, {"role": "user", "content": "任务"})
        call = ModelReply(calls=(ToolCall("x", "read", "{}"), ToolCall("y", "read", "{}")),
                          reasoning_content="不可传给摘要").tool_message()
        messages: tuple[JsonObject, ...] = (*head, call,
            {"role": "tool", "tool_call_id": "x", "content": json.dumps({"ok": True, "data": {"lines": ["甲"]}})},
            {"role": "tool", "tool_call_id": "y", "content": json.dumps({"ok": True, "data": {"lines": ["乙"]}})})
        window = Window(6000, 300, 200, 200)
        self.assertIsNone(summary_input(messages, {"待查数": 2}, window))
        summary = summary_input(messages, {"待查数": 1}, window)
        assert summary is not None
        self.assertEqual(summary.tools, ())
        self.assertEqual(summary.role, "resolver")
        self.assertIn("甲", str(summary.messages))
        self.assertNotIn("不可传给摘要", str(summary.messages))
        self.assertIsNone(summary_input(messages, {"待查数": 1}, Window(300, 100, 100, 100)))

    def test_summary_excludes_nested_tool_metadata_from_successful_receipts(self) -> None:
        from backend.wiki.runtime.context_budget import summary_input

        head: tuple[JsonObject, ...] = ({"role": "system", "content": "系统"}, {"role": "user", "content": "任务"})
        call = ModelReply(calls=(ToolCall("x", "read", "{}"), ToolCall("y", "grep", "{}"))).tool_message()
        read = {"lines": ["甲"], "arguments": {"query": "不送出"}, "reasoning_content": "不送出"}
        hit = {"file_path": "wiki/a.md", "line": 1, "text": "乙", "arguments": "不送出",
               "metadata": {"arguments": "不送出"}}
        messages: tuple[JsonObject, ...] = (*head, call,
            {"role": "tool", "tool_call_id": "x", "content": json.dumps({"ok": True, "data": read})},
            {"role": "tool", "tool_call_id": "y", "content": json.dumps({"ok": True, "data": {"hits": [hit]}})})
        summary = summary_input(messages, {"待查数": 1}, Window(6000, 300, 200, 200))
        assert summary is not None
        content = str(summary.messages[-1]["content"])
        self.assertIn("甲", content)
        self.assertIn("乙", content)
        self.assertNotIn("不送出", content)
