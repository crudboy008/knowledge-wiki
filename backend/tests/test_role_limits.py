"""逐角色验证请求与时限，核对未知用量、断流和局部用量回执。"""

import json
import tempfile
import unittest
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

from backend.tests.test_runtime import FilesFixture, ScriptedModel, _call
from backend.wiki.runtime.files import FileTools, Fragment, Page, PageInfo, RuntimeContext, Span
from backend.wiki.runtime.limits import (
    ROLE_LIMITS, BuildLimitReached, BuildLimits, BuildMeter, build_scope,
)
from backend.wiki.runtime.loop import Budget, ToolLoop
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, Role, RuntimeFailure, Usage, request_body


_EXPECTED: dict[Role, int] = {
    "analyst": 3600, "baseline": 3600,
}


class _LateReply:
    def __init__(self, delay: int) -> None:
        self.delay = delay  # 合成的响应延迟秒数
        self.now = 0  # 单调时钟的模拟读数，避免真实等待
        self.requests = 0  # 实际进入适配器的次数

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        self.requests += 1
        self.now += self.delay
        yield ModelReply(content="迟到的正文")


class RoleLimitTests(unittest.IsolatedAsyncioTestCase):
    async def test_failed_edit_blocks_compact_finish_in_same_reply(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = FilesFixture(tmp)
            (fixture.wiki / "schema.md").write_text("保留证据编号\n", encoding="utf-8")
            spec = Page(PageInfo("_schema", "schema", "规范"), "v1", "candidate", Path("schema.md"))
            files = FileTools(RuntimeContext("extractor", "v1", True, "b1"), raw_root=fixture.raw,
                              wiki_root=fixture.wiki, documents=(fixture.document,), pages=(spec,))
            empty = {"no_facts": [{"fragment_id": "f1", "reason": "仅为合成测试说明"}]}
            model = ScriptedModel(
                ModelReply(calls=(_call("bad", "edit_page"), _call("end", "finish", result=empty))),
                ModelReply(calls=(_call("review", "finish", result=empty),)),
            )
            result = await ToolLoop(model).run_tools(files, system="提取", task="{}", automate_build=True)
            self.assertEqual(len(model.requests), 2)
            errors = [json.loads(str(message["content"]))["code"] for message in model.requests[1].messages[-2:]]
            self.assertEqual(errors, ["INVALID_ARGUMENT", "INVALID_RESULT"])
            self.assertEqual(result.changes.pages, ())

    async def test_question_tool_roles_can_continue_past_five_requests_when_reading_new_lines(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = FilesFixture(tmp)
            body = "".join(f"第{i}行\n" for i in range(1, 14))
            (fixture.wiki / "page.md").write_text(body, encoding="utf-8")
            (fixture.raw / "doc.txt").write_text(body, encoding="utf-8")
            fixture.document = replace(fixture.document, fragments=(Fragment("f1", "b1", Span(1, 13)),))
            self.assertEqual(set(ROLE_LIMITS), set(_EXPECTED))
            for role in _EXPECTED:
                with self.subTest(role=role):
                    scope, target = ("raw", "d1") if role == "baseline" else ("wiki", "p1")
                    reads = tuple(ModelReply(calls=(
                        _call(str(i), "read_lines", scope=scope, target=target, start=i, end=i),
                    )) for i in range(1, 8))
                    citation = "c1" if role == "baseline" else "k1"
                    finish = ModelReply(calls=(
                        _call("end", "finish", result={"evidence": "supported", "citations": [citation], "gap": None}),
                    ))
                    model = ScriptedModel(*reads, finish)
                    result = await ToolLoop(model).run_tools(fixture.tools(role), system="角色", task="读一行")
                    self.assertEqual(result.result["citations"], [citation])
                    self.assertEqual(len(model.requests), len(reads) + 1)
                    for request in model.requests:
                        self.assertIsNone(request.max_tokens)
                        self.assertNotIn("max_tokens", request_body(request, stream=True))

                    capped = ScriptedModel(*reads, finish)
                    with self.assertRaises(RuntimeFailure) as raised:
                        await ToolLoop(capped, budget=Budget(requests=2)).run_tools(
                            fixture.tools(role), system="角色", task="读一行")
                    self.assertEqual(raised.exception.code, "BUDGET_EXHAUSTED")
                    self.assertEqual(len(capped.requests), 2)

    async def test_question_roles_reject_late_reply_even_with_relaxed_test_budget(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fixture = FilesFixture(tmp)
            for role, seconds in _EXPECTED.items():
                model = _LateReply(seconds)
                loop = ToolLoop(model, budget=Budget(attempt_timeout=seconds * 2))
                with self.subTest(role=role), patch("backend.wiki.runtime.loop.monotonic", lambda: model.now):
                    self.assertEqual(ROLE_LIMITS[role].seconds, seconds)
                    with self.assertRaises(RuntimeFailure) as raised:
                        await loop.run_tools(fixture.tools(role), system="角色", task="测试")
                    self.assertEqual(raised.exception.code, "BUDGET_EXHAUSTED")
                    self.assertEqual(model.requests, 1)

    async def test_question_generation_uses_default_output(self) -> None:
        for role in _EXPECTED:
            model = ScriptedModel(ModelReply(content="合成正文"))
            with self.subTest(role=role):
                result = await ToolLoop(model).generate(RuntimeContext(role, "v1", True), system="角色", task="测试")
                self.assertEqual(result.text, "合成正文")
                request, = model.requests
                self.assertIsNone(request.max_tokens)
                self.assertNotIn("max_tokens", request_body(request, stream=True))

    async def test_build_generation_accepts_reply_after_former_role_deadline(self) -> None:
        model = _LateReply(46)
        with patch("backend.wiki.runtime.loop.monotonic", lambda: model.now):
            result = await ToolLoop(model).generate(RuntimeContext("builder", "v1", True), system="规划", task="测试")
        self.assertEqual(result.request.elapsed_ms, 46_000)
        self.assertEqual(model.requests, 1)

    async def test_transport_failure_still_costs_one_request_and_its_reservation(self) -> None:
        meter = BuildMeter(BuildLimits())
        model = ScriptedModel(ConnectionError("模拟传输失败"))
        with build_scope(meter), self.assertRaises(RuntimeFailure):
            await ToolLoop(model).generate(RuntimeContext("builder", "v1", True), system="规划", task="测试")
        self.assertEqual(meter.requests, 1)
        self.assertIsNone(model.requests[0].max_tokens)
        self.assertNotIn("max_tokens", request_body(model.requests[0], stream=True))
        probe = BuildMeter(BuildLimits()).reserve(model.requests[0])
        self.assertEqual(meter.estimated, probe.input_tokens + probe.output_tokens)
        self.assertEqual(meter.reported, 0)

    def test_partial_usage_replaces_only_known_fields_and_includes_no_extra_reasoning(self) -> None:
        request = ModelRequest("extractor", ({"role": "user", "content": "合成资料"},), ({"type": "function"},))
        meter = BuildMeter(BuildLimits())
        first = meter.reserve(request)
        meter.record_send(first)
        body = request_body(first.request, stream=True)
        self.assertEqual(body["stream_options"], {"include_usage": True})
        self.assertNotIn("max_tokens", body)
        meter.settle(first, Usage(input_tokens=42))
        self.assertEqual((meter.reported, meter.estimated), (42, first.output_tokens))
        second = meter.reserve(request)
        meter.record_send(second)
        meter.settle(second, Usage(input_tokens=0, output_tokens=27, reasoning_tokens=11))
        self.assertEqual((meter.reported, meter.estimated), (69, first.output_tokens))
        third = meter.reserve(request)
        meter.record_send(third)
        meter.settle(third, Usage(output_tokens=0))
        self.assertEqual(meter.estimated, first.output_tokens + third.input_tokens)

    def test_optional_token_cap_requires_full_reservation_without_clamping_request(self) -> None:
        request = ModelRequest("builder", ({"role": "user", "content": "构建计划"},))
        probe = BuildMeter(BuildLimits()).reserve(request)
        total = probe.input_tokens + probe.output_tokens
        meter = BuildMeter(BuildLimits(tokens=total))
        reserved = meter.reserve(request)
        meter.record_send(reserved)
        self.assertEqual(meter.tokens, total)
        self.assertNotIn("max_tokens", request_body(reserved.request, stream=False))
        meter.settle(reserved, Usage())
        with self.assertRaises(BuildLimitReached):
            meter.reserve(request)
        self.assertEqual(meter.requests, 1)
        tiny = BuildMeter(BuildLimits(tokens=total - 1))
        with self.assertRaises(BuildLimitReached):
            tiny.reserve(request)
        self.assertEqual((tiny.requests, tiny.tokens), (0, 0))
