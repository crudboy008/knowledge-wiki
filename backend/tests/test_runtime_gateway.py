"""完全离线校验获准模型路由及原生分帧解码。"""

import asyncio
import gzip
import json
import tempfile
import unittest
from collections.abc import AsyncIterator
from itertools import product
from pathlib import Path
from unittest.mock import patch

import httpcore
import httpx

from backend.tests.test_build_graph import _Events, _Worker, _prepared
from backend.wiki.model_route import LEGACY_MODEL, OFFICIAL_MODEL as MODEL
from backend.wiki.runtime import gateway, protocol
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.files import FileTools, RuntimeContext
from backend.wiki.runtime.gateway import ApplicationModel
from backend.wiki.runtime.limits import BuildLimitReached, BuildLimits, BuildMeter, build_scope
from backend.wiki.runtime.loop import Budget, ToolLoop
from backend.wiki.runtime.protocol import (
    ROLES, BatchQuota, JsonObject, ModelReply, ModelRequest, RejectedModelReply, Role, RuntimeFailure, ToolCall, Usage,
    request_bytes, tool_content,
)


_TEST_KEY = "synthetic-test-only-api-key"


async def _high() -> frozenset[str]:
    return frozenset(("high", "max"))


async def _low_only() -> frozenset[str]:
    return frozenset(("low",))


def _frame(**delta: object) -> bytes:
    payload = {"model": MODEL, "choices": [{"delta": delta, "finish_reason": None}]}
    return f"data: {json.dumps(payload, ensure_ascii=False)}\n\n".encode("utf-8")


def _end(reason: str) -> bytes:
    payload = {"model": MODEL, "choices": [{"delta": {}, "finish_reason": reason}]}
    return f"data: {json.dumps(payload)}\n\ndata: [DONE]\n\n".encode("ascii")


def _usage_frame(model: str = MODEL, /, **usage: object) -> bytes:
    return f'data: {json.dumps({"model": model, "choices": [], "usage": usage})}\n\n'.encode("ascii")


def _heartbeat_chunks(size: int) -> tuple[bytes, ...]:
    unit = 1024 * 1024
    repeat, tail = divmod(size, unit)
    chunk = b":" + b" " * (unit - 2) + b"\n"
    return (chunk,) * repeat + ((chunk[:tail - 1] + b"\n",) if tail else ())


class _Frames(httpx.AsyncByteStream):
    def __init__(self, first: tuple[bytes, ...], last: tuple[bytes, ...] = (), gate: asyncio.Event | None = None) -> None:
        self.first = first  # 可直接送入 HTTP 解码器的真实 SSE 字节
        self.last = last  # 后续实际网络分帧
        self.gate = gate  # 测试用闸门，用于确认首段发生在响应结束前
        self.closed = asyncio.Event()  # HTTP 读取完成或中断后已关闭连接

    async def __aiter__(self) -> AsyncIterator[bytes]:
        for chunk in self.first:
            yield chunk
        if self.gate is not None:
            await self.gate.wait()
        for chunk in self.last:
            yield chunk

    async def aclose(self) -> None:
        self.closed.set()


class GatewayTests(unittest.IsolatedAsyncioTestCase):
    async def test_official_handshake_retry_never_repeats_http_or_reserves_twice(self) -> None:
        """以合成网络流验证真实传输路径，禁用外部连接，分别统计握手、报文和预算登记。"""
        raw = json.dumps({"model": MODEL, "choices": [{"message": {"role": "assistant", "content": "合成结果"},
                          "finish_reason": "stop"}], "usage": {"prompt_tokens": 3, "completion_tokens": 2}}).encode()
        packet = f"HTTP/1.1 200 OK\r\nContent-Length: {len(raw)}\r\n\r\n".encode() + raw
        for mode, attempts, writes in (("握手恢复", 2, 1), ("握手失败", 2, 0), ("响应中断", 1, 1)):
            with self.subTest(mode=mode):
                sent: list[bytes] = []
                reservations: list[bool] = []

                class Wire(httpcore.AsyncMockStream):
                    async def write(self, buffer: bytes, timeout: float | None = None) -> None:
                        if buffer.startswith(b"POST "):
                            sent.append(buffer[:5])

                first = Wire([])
                second = Wire([packet])
                model = ApplicationModel(api_key=_TEST_KEY, stream=False)
                with patch.object(first, "start_tls", side_effect=httpcore.ConnectError("模拟握手中断")) as fail, \
                        patch("httpcore._backends.auto.AutoBackend.connect_tcp") as connect:
                    if mode == "响应中断":
                        connect.side_effect = [Wire([])]
                    else:
                        connect.side_effect = [first, second if mode == "握手恢复" else first]
                    stream = model.receive_with_send(ModelRequest("builder", ()), lambda: reservations.append(True))
                    if mode == "握手恢复":
                        results = [reply async for reply in stream]
                        self.assertTrue(any(isinstance(reply, ModelReply) and reply.content == "合成结果"
                                            for reply in results))
                    else:
                        with self.assertRaises(RuntimeFailure):
                            await anext(stream)
                    self.assertEqual(connect.await_count, attempts)
                    self.assertEqual(fail.await_count, 0 if mode == "响应中断" else 2 if mode == "握手失败" else 1)
                self.assertEqual(len(sent), writes)
                self.assertEqual(len(reservations), 1)

    def setUp(self) -> None:
        directory = self.enterContext(tempfile.TemporaryDirectory())
        self.config = Path(directory) / "model.yaml"  # 仅测试临时路由，独立于部署配置。
        self._configure_route(MODEL)
        self.enterContext(patch.object(gateway, "_CONFIG_PATH", self.config))

    def _configure_route(self, model: str) -> None:
        self.config.write_text(json.dumps({
            "model": model, "roles": {role: {"reasoning_effort": "high"} for role in ROLES},
        }), encoding="utf-8")
        self.enterContext(patch.object(gateway, "MODEL", model))
        self.enterContext(patch.object(protocol, "MODEL", model))

    async def test_provider_context_limit_is_distinct_from_cost_and_unrelated_bad_requests(self) -> None:
        for status, code, expected in (
            (400, "context_length_exceeded", "CONTEXT_EXCEEDED"),
            (422, "context_window_exceeded", "CONTEXT_EXCEEDED"),
            (200, "context_length_exceeded", "CONTEXT_EXCEEDED"),
            (400, "invalid_request", "UPSTREAM_ERROR"),
        ):
            with self.subTest(status=status, code=code):
                async def handle(request: httpx.Request) -> httpx.Response:
                    error = {"error": {"code": code, "message": "合成诊断内容，不向用户回显"}}
                    if status == 200:
                        payload = f"data: {json.dumps(error)}\n\ndata: [DONE]\n\n".encode()
                        return httpx.Response(status, stream=_Frames((payload,)))
                    return httpx.Response(status, json=error)

                meter = BuildMeter(BuildLimits())
                model = ApplicationModel(stream=True, api_key=_TEST_KEY, transport=httpx.MockTransport(handle), efforts=_high)
                with build_scope(meter), self.assertRaises(RuntimeFailure) as rejected:
                    await ToolLoop(model).generate(RuntimeContext("builder", "v1", True), system="规划", task="合成清单")
                self.assertEqual(rejected.exception.code, expected)
                self.assertNotIn("合成诊断", str(rejected.exception))
                self.assertEqual(meter.requests, 1)
                self.assertGreater(meter.snapshot().cost_reserved_micro_cny or 0, 0)

    async def test_rejected_or_timed_out_preflight_does_not_consume_request_budget(self) -> None:
        sent: list[httpx.Request] = []

        async def handle(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            return httpx.Response(503)

        async def failed_efforts() -> frozenset[str]:
            raise OSError("合成预检故障")

        async def stalled_efforts() -> frozenset[str]:
            await asyncio.Event().wait()
            raise AssertionError("预检应被超时中断")

        for efforts, code in ((_low_only, "UPSTREAM_ERROR"), (failed_efforts, "UPSTREAM_ERROR"),
                              (stalled_efforts, "UPSTREAM_TIMEOUT")):
            with self.subTest(efforts=efforts.__name__):
                meter = BuildMeter(BuildLimits())
                quota = BatchQuota(requests_left=1)
                model = ApplicationModel(api_key=_TEST_KEY, transport=httpx.MockTransport(handle), efforts=efforts)
                loop = ToolLoop(model, budget=Budget(request_timeout=0.05))
                with build_scope(meter), self.assertRaises(RuntimeFailure) as rejected:
                    await loop.run_tools(FileTools(RuntimeContext("extractor", "v1", True, "b1")),
                                         system="提取", task="合成资料", batch_quota=quota)
                self.assertEqual(rejected.exception.code, code)
                self.assertEqual(quota.requests_left, 1)
                self.assertEqual(meter.requests, 0)
                self.assertEqual(meter.tokens, 0)
                self.assertEqual(meter.snapshot().roles[1].elapsed_ms, 0)
        self.assertEqual(sent, [])

    async def test_rejected_reply_settles_only_with_approved_route_and_complete_transport(self) -> None:
        tool = {"id": "t1", "type": "function", "function": {"name": "list_docs", "arguments": "{}"}}
        for reason, streamed in product(("length", "content_filter"), (False, True)):
            for case, cap in (("超额", 1_100_000), ("有余额", 1_200_000), ("错误模型", 1_100_000),
                              ("缺用量", 1_100_000), ("未收齐", 1_100_000)):
                if not streamed and case == "未收齐":
                    continue
                with self.subTest(reason=reason, streamed=streamed, case=case):
                    reported = {"prompt_tokens": 750_000, "completion_tokens": 409_600} if case != "缺用量" else {}
                    response_model = "unexpected" if case == "错误模型" else MODEL
                    stream = _Frames((
                        _frame(role="assistant", tool_calls=[{**tool, "index": 0}]),
                        _end(reason).split(b"data: [DONE]", 1)[0],
                        _usage_frame(response_model, **reported),
                        b"" if case == "未收齐" else b"data: [DONE]\n\n",
                    ))

                    async def handle(request: httpx.Request) -> httpx.Response:
                        self.assertNotIn("max_tokens", json.loads(request.content))
                        if streamed:
                            return httpx.Response(200, stream=stream)
                        return httpx.Response(200, json={"model": response_model, "choices": [{
                            "message": {"role": "assistant", "tool_calls": [tool]}, "finish_reason": reason,
                        }], "usage": reported})

                    meter = BuildMeter(BuildLimits(tokens=cap))
                    loop = ToolLoop(ApplicationModel(api_key=_TEST_KEY, stream=streamed, transport=httpx.MockTransport(handle), efforts=_high))
                    with build_scope(meter), patch.object(FileTools, "execute") as execute, self.assertRaises(RuntimeFailure) as error:
                        await loop.run_tools(FileTools(RuntimeContext("extractor", "v1", True, "b1")),
                                             system="提取", task="合成资料")
                    execute.assert_not_called()
                    self.assertEqual(meter.requests, 1)
                    if case == "超额":
                        self.assertIsInstance(error.exception, BuildLimitReached)
                    else:
                        self.assertEqual(error.exception.code, "UPSTREAM_ERROR")
                    if case in ("有余额", "缺用量"):
                        assert isinstance(error.exception, RejectedModelReply)
                        self.assertEqual(error.exception.reason, reason)
                        self.assertIn("模型第 1 轮", str(error.exception))
                        self.assertIn("输出被截断" if reason == "length" else "内容过滤", str(error.exception))
                    if case in ("超额", "有余额"):
                        self.assertEqual((meter.reported, meter.estimated), (1_159_600, 0))
                    else:
                        self.assertEqual(meter.reported, 0)
                        self.assertGreater(meter.estimated, 65_536)
                    if streamed:
                        self.assertTrue(stream.closed.is_set())

    async def test_build_keeps_rejected_reason_and_usage_when_http_close_fails(self) -> None:
        class FailingClose(_Frames):
            async def aclose(self) -> None:
                await super().aclose()
                raise OSError("合成收尾异常，原始正文及内部路径")

        async def handle(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=FailingClose((
                _frame(role="assistant"), _usage_frame(prompt_tokens=8, completion_tokens=3), _end("length"),
            )))

        model = ApplicationModel(api_key=_TEST_KEY, stream=True, transport=httpx.MockTransport(handle), efforts=_high)
        meter = BuildMeter(BuildLimits())
        with build_scope(meter), self.assertRaises(RejectedModelReply) as error:
            await ToolLoop(model).generate(RuntimeContext("builder", "v1", True), system="规划", task="合成测试")
        self.assertIn("输出被截断", str(error.exception))
        self.assertNotIn("原始正文及内部路径", str(error.exception))
        self.assertEqual((meter.reported, meter.estimated), (11, 0))

    async def test_build_settles_successful_payload_but_skips_tools_if_http_close_fails(self) -> None:
        class FailingClose(_Frames):
            async def aclose(self) -> None:
                await super().aclose()
                raise OSError("合成收尾异常，原始正文及内部路径")

        call = {"index": 0, "id": "t1", "type": "function", "function": {"name": "list_docs", "arguments": "{}"}}

        async def handle(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=FailingClose((
                _frame(role="assistant", tool_calls=[call]),
                _usage_frame(prompt_tokens=8, completion_tokens=3), _end("tool_calls"),
            )))

        model = ApplicationModel(api_key=_TEST_KEY, stream=True, transport=httpx.MockTransport(handle), efforts=_high)
        meter = BuildMeter(BuildLimits())
        files = FileTools(RuntimeContext("extractor", "v1", True, "b1"))
        with build_scope(meter), patch.object(FileTools, "execute") as execute, self.assertRaises(RejectedModelReply) as error:
            await ToolLoop(model).run_tools(files, system="提取", task="合成测试")
        execute.assert_not_called()
        self.assertEqual(error.exception.reason, "close_error")
        self.assertIn("关闭响应失败", str(error.exception))
        self.assertNotIn("原始正文及内部路径", str(error.exception))
        self.assertEqual((meter.requests, meter.reported, meter.estimated), (1, 11, 0))

    async def test_question_errors_report_fixed_reason_without_model_content(self) -> None:
        roles: tuple[Role, ...] = ("analyst", "baseline")
        for role, reason in product(roles, ("length", "content_filter")):
            with self.subTest(role=role, reason=reason):
                async def handle(_: httpx.Request) -> httpx.Response:
                    return httpx.Response(200, stream=_Frames((_frame(role="assistant", content="合成敏感内容"), _end(reason))))

                model = ApplicationModel(api_key=_TEST_KEY, stream=True, transport=httpx.MockTransport(handle), efforts=_high)
                with self.assertRaises(RejectedModelReply) as error:
                    await ToolLoop(model).generate(RuntimeContext(role, "v1", True), system="问答", task="合成测试")
                self.assertEqual(error.exception.code, "UPSTREAM_ERROR")
                self.assertIn("输出被截断" if reason == "length" else "内容过滤", str(error.exception))
                self.assertNotIn("合成敏感内容", str(error.exception))

    async def test_gateway_settles_normal_reply_when_close_sets_cancel_signal(self) -> None:
        for streamed in (False, True):
            with self.subTest(streamed=streamed):
                stop = asyncio.Event()
                usage = {"prompt_tokens": 101, "completion_tokens": 19, "completion_tokens_details": {"reasoning_tokens": 7}}
                frames: tuple[bytes, ...]
                if streamed:
                    frames = (_frame(role="assistant", content="合成计划"), _usage_frame(**usage), _end("stop"))
                else:
                    frames = (json.dumps({"model": MODEL, "usage": usage, "choices": [{
                        "message": {"role": "assistant", "content": "合成计划"}, "finish_reason": "stop",
                    }]}).encode(),)

                class StopOnClose(_Frames):
                    async def aclose(self) -> None:
                        self.closed.set()
                        stop.set()

                stream = StopOnClose(frames)

                async def handle(_: httpx.Request) -> httpx.Response:
                    return httpx.Response(200, stream=stream)

                model = ApplicationModel(api_key=_TEST_KEY, stream=streamed, transport=httpx.MockTransport(handle), efforts=_high)
                meter = BuildMeter(BuildLimits())
                with build_scope(meter), self.assertRaises(RuntimeFailure) as error:
                    await ToolLoop(model).generate(RuntimeContext("builder", "v1", True), system="规划", task="合成批次", stop=stop)
                self.assertTrue(stream.closed.is_set())
                self.assertEqual(error.exception.code, "CANCELLED")
                row = meter.snapshot().roles[0]
                self.assertEqual((row.requests, row.reported_requests, row.estimated_tokens), (1, 1, 0))
                self.assertEqual(Usage(row.input_tokens, row.output_tokens, row.reasoning_tokens), Usage(101, 19, 7))

    async def test_stream_usage_keeps_last_known_counters_from_separate_frames(self) -> None:
        async def handle(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=_Frames((
                _frame(role="assistant", content="合成规划"),
                _usage_frame(prompt_tokens=200, completion_tokens_details={"reasoning_tokens": 7}),
                _end("stop").split(b"data: [DONE]", 1)[0],
                _usage_frame(completion_tokens=19),
                _usage_frame(completion_tokens_details={"reasoning_tokens": 0}),
                _usage_frame(completion_tokens=19),
                b"data: [DONE]\n\n",
            )))

        model = ApplicationModel(api_key=_TEST_KEY, stream=True, transport=httpx.MockTransport(handle), efforts=_high)
        meter = BuildMeter(BuildLimits())
        with build_scope(meter):
            reply = await ToolLoop(model).generate(RuntimeContext("builder", "v1", True), system="规划", task="合成批次")
        self.assertEqual(reply.request.usage, Usage(200, 19, 0))
        self.assertEqual((meter.reported, meter.estimated), (219, 0))

    async def test_completed_reply_settles_before_cancel_and_does_not_execute_tools(self) -> None:
        for usage in (Usage(101, 19, 7), Usage(750_000, 409_600, 7)):
            with self.subTest(usage=usage):
                stop = asyncio.Event()

                class Model:
                    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                        asyncio.get_running_loop().call_soon(stop.set)
                        yield ModelReply(calls=(ToolCall("t1", "list_docs", "{}"),), usage=usage)

                meter = BuildMeter(BuildLimits(tokens=1_100_000))
                with build_scope(meter), patch.object(FileTools, "execute") as execute, self.assertRaises(RuntimeFailure) as error:
                    await ToolLoop(Model()).run_tools(FileTools(RuntimeContext("extractor", "v1", True, "b1")),
                                                       system="提取", task="合成资料", stop=stop)
                execute.assert_not_called()
                self.assertEqual(error.exception.code, "CANCELLED")
                self.assertEqual(meter.requests, 1)
                self.assertEqual(meter.estimated, 0)
                row = meter.snapshot().roles[1]
                self.assertEqual(Usage(row.input_tokens, row.output_tokens, row.reasoning_tokens), usage)

    async def test_oversized_response_closes_before_parsing_or_reissuing(self) -> None:
        roles: tuple[Role, ...] = ("builder", "baseline")
        for role, streaming in product(roles, (False, True)):
            stream = _Frames((b"data: " + b"a" * 32, b"b" * 32))
            sends = 0

            async def handle(_: httpx.Request) -> httpx.Response:
                nonlocal sends
                sends += 1
                return httpx.Response(200, stream=stream)

            model = ApplicationModel(api_key=_TEST_KEY, stream=streaming, transport=httpx.MockTransport(handle), efforts=_high)
            with self.subTest(role=role, streaming=streaming), patch("backend.wiki.runtime.gateway._MAX_RESPONSE_BYTES", 48):
                with self.assertRaises(RuntimeFailure) as raised:
                    context = RuntimeContext(role, "v1", True)
                    if role == "builder":
                        await ToolLoop(model).generate(context, system="规划", task="超长响应")
                    else:
                        await ToolLoop(model).run_tools(FileTools(context), system="对照", task="超长响应")
                self.assertEqual(raised.exception.code, "BUDGET_EXHAUSTED")
                self.assertEqual(str(raised.exception), str(RuntimeFailure("BUDGET_EXHAUSTED")))
                self.assertTrue(stream.closed.is_set())
                self.assertEqual(sends, 1)

    async def test_official_default_output_accepts_decompressed_stream_over_old_limit(self) -> None:
        opener = _frame(role="assistant", reasoning_content="合成私有推理")
        done = _frame(content="合成结果") + _end("stop")
        decoded = b"".join((opener, *_heartbeat_chunks(5 * 1024 * 1024), done))
        cases: tuple[tuple[str, Role, int | None, bool], ...] = (
            (MODEL, "builder", None, True), (MODEL, "builder", 100, False),
            (MODEL, "analyst", None, True), (MODEL, "baseline", None, True),
            (MODEL, "analyst", 100, False), (LEGACY_MODEL, "builder", None, False),
        )
        for route, role, max_tokens, accepted in cases:
            with self.subTest(route=route, role=role, max_tokens=max_tokens):
                self._configure_route(route)
                wire = gzip.compress(decoded.replace(MODEL.encode(), route.encode()))
                self.assertLess(len(wire), 4 * 1024 * 1024)
                split = len(wire) // 2
                stream = _Frames((wire[:split], wire[split:]))

                async def handle(_: httpx.Request) -> httpx.Response:
                    return httpx.Response(200, headers={"Content-Encoding": "gzip"}, stream=stream)

                model = ApplicationModel(api_key=_TEST_KEY, stream=True, transport=httpx.MockTransport(handle), efforts=_high)
                request = ModelRequest(role, ({"role": "user", "content": "完全合成任务"},), max_tokens=max_tokens)
                if accepted:
                    responses = [item async for item in model.receive(request) if isinstance(item, ModelReply)]
                    self.assertEqual([item.content for item in responses], ["合成结果"])
                else:
                    with self.assertRaises(RuntimeFailure) as raised:
                        async for _ in model.receive(request):
                            pass
                    self.assertEqual(str(raised.exception), str(RuntimeFailure("BUDGET_EXHAUSTED")))
                self.assertTrue(stream.closed.is_set())

    async def test_inquiry_stream_boundary_is_not_a_cost_error(self) -> None:
        frames = (_frame(role="assistant", content="合成问答内容"), _end("stop"))
        size = sum(map(len, frames))
        roles: tuple[Role, ...] = ("analyst", "baseline")
        for role, overflow in product(roles, (False, True)):
            stream = _Frames(frames)

            async def handle(_: httpx.Request) -> httpx.Response:
                return httpx.Response(200, stream=stream)

            model = ApplicationModel(api_key=_TEST_KEY, stream=True, transport=httpx.MockTransport(handle))
            with self.subTest(role=role, overflow=overflow), patch.object(
                gateway, "_OFFICIAL_STREAM_BYTES", size - int(overflow)
            ):
                reply = ToolLoop(model).generate(RuntimeContext(role, "v1", True), system="本侧问答", task="合成任务")
                if overflow:
                    with self.assertRaises(RuntimeFailure) as error:
                        await reply
                    self.assertEqual(error.exception.code, "BUDGET_EXHAUSTED")
                    self.assertIn("问答模型响应过长", str(error.exception))
                    self.assertNotIn("合成问答内容", str(error.exception))
                    self.assertNotIn("构建", str(error.exception))
                else:
                    self.assertEqual((await reply).text, "合成问答内容")
                self.assertTrue(stream.closed.is_set())

    async def test_official_build_stream_64_mib_boundary_and_graph_failure(self) -> None:
        opener = _frame(role="assistant", reasoning_content="不能写入日志的合成内容")
        done = _frame(content="合成结果") + _end("stop")
        padding = _heartbeat_chunks(64 * 1024 * 1024 - len(opener) - len(done))
        for overflow in (False, True):
            with self.subTest(overflow=overflow):
                stream = _Frames((opener, *padding, done if not overflow else b"\n" + done))
                sends = 0

                async def handle(_: httpx.Request) -> httpx.Response:
                    nonlocal sends
                    sends += 1
                    return httpx.Response(200, stream=stream)

                model = ApplicationModel(api_key=_TEST_KEY, stream=True, transport=httpx.MockTransport(handle))
                loop = ToolLoop(model)
                if overflow:
                    events = _Events()
                    worker = _Worker()
                    with self.assertLogs("backend.wiki.runtime.gateway", level="INFO") as logs:
                        result = await BuildGraph(loop).run(_prepared(), worker, events.emit, asyncio.Event())
                    self.assertEqual(result.status, "failed")
                    self.assertEqual(worker.calls, [])
                    self.assertIn("构建模型响应过长", result.failures[0])
                    self.assertIn("与构建费用无关", result.failures[0])
                    self.assertTrue(any("构建模型响应过长" in event.message for event in events))
                    self.assertIn("上限=67108864", "\n".join(logs.output))
                    self.assertNotIn("不能写入日志的合成内容", "\n".join(logs.output) + repr(events))
                else:
                    result_text = await loop.generate(RuntimeContext("builder", "v1", True),
                                                      system="合成角色", task="合成任务")
                    self.assertEqual(result_text.text, "合成结果")
                self.assertTrue(stream.closed.is_set())
                self.assertEqual(sends, 1)

    async def test_production_budget_equals_httpx_bytes_with_embedded_chinese_and_escapes(self) -> None:
        sent: list[bytes] = []

        async def handle(request: httpx.Request) -> httpx.Response:
            sent.append(request.content)
            return httpx.Response(503)

        model = ApplicationModel(api_key=_TEST_KEY, stream=True, transport=httpx.MockTransport(handle), efforts=_high)
        content = tool_content({"lines": ['每股“八元”\n原文 "八"、反斜线\\与📄']})
        for request in (
            ModelRequest("builder", ({"role": "user", "content": "规划清单"},), max_tokens=4096),
            ModelRequest("extractor", ({"role": "tool", "tool_call_id": "a", "content": content},),
                         ({"type": "function", "function": {"name": "read_lines"}},)),
        ):
            with self.assertRaises(RuntimeFailure):
                await anext(model.receive(request))
            self.assertEqual(request_bytes(request), len(sent[-1]))
        self.assertEqual(len(sent), 2)
        self.assertTrue(json.loads(sent[0])["stream"])
        self.assertIn("每股".encode(), sent[1])
        self.assertEqual(json.loads(sent[1])["messages"][0]["content"], content)

    async def test_continuous_frames_cannot_extend_attempt_deadline(self) -> None:
        class EndlessFrames(_Frames):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield _frame(role="assistant")
                while True:
                    await asyncio.sleep(0.01)
                    yield _frame(reasoning_content="持续推理")

        stream = EndlessFrames(())

        async def handle(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=stream)

        model = ApplicationModel(api_key=_TEST_KEY, transport=httpx.MockTransport(handle), efforts=_high)
        loop = ToolLoop(model, budget=Budget(attempt_timeout=0.2, request_timeout=1))
        with self.assertLogs("backend.wiki.runtime.gateway", level="INFO") as captured:
            with self.assertRaises(RuntimeFailure) as raised:
                await asyncio.wait_for(loop.run_tools(
                    FileTools(RuntimeContext("baseline", "v1", True)), system="对照", task="不结束的响应",
                ), timeout=2)
            await asyncio.wait_for(stream.closed.wait(), timeout=1)
        self.assertEqual(raised.exception.code, "BUDGET_EXHAUSTED")
        self.assertIn("阶段=等待完整响应", "\n".join(captured.output))

    async def test_request_requires_high_and_uses_fixed_route_without_redirect(self) -> None:
        requests: list[httpx.Request] = []

        async def handle(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(302, headers={"location": "https://example.test/"})

        context = RuntimeContext("builder", "v1", True)
        transport = httpx.MockTransport(handle)
        with self.assertRaises(RuntimeFailure) as missing:
            await ToolLoop(ApplicationModel(api_key=_TEST_KEY, transport=transport, efforts=_low_only)).generate(context, system="规划", task="合成批次")
        self.assertEqual(missing.exception.code, "UPSTREAM_ERROR")
        self.assertEqual(requests, [])
        with self.assertRaises(RuntimeFailure):
            await ToolLoop(ApplicationModel(api_key=_TEST_KEY, transport=transport, efforts=_high)).generate(context, system="规划", task="合成批次")
        self.assertEqual(len(requests), 1)
        self.assertEqual(str(requests[0].url), "https://api.deepseek.com/chat/completions")
        body = json.loads(requests[0].content)
        self.assertEqual(body["reasoning_effort"], "high")
        self.assertEqual(body["model"], MODEL)
        self.assertIs(body["stream"], False)
        self.assertNotIn("tools", body)

    async def test_official_stream_uses_bearer_without_preflight_or_proxy(self) -> None:
        requests: list[httpx.Request] = []
        usage = {"prompt_tokens": 17, "completion_tokens": 9, "completion_tokens_details": {"reasoning_tokens": 4}}

        async def handle(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            return httpx.Response(200, stream=_Frames((
                _frame(role="assistant", reasoning_content="内部推理"),
                _frame(content="合成正文"),
                _end("stop").split(b"data: [DONE]", 1)[0],
                _usage_frame(**usage),
                b"data: [DONE]\n\n",
            )))

        model = ApplicationModel(api_key=_TEST_KEY, stream=True, transport=httpx.MockTransport(handle))
        with patch.object(asyncio, "create_subprocess_exec") as subprocess, patch.object(
            httpx, "AsyncClient", wraps=httpx.AsyncClient,
        ) as client, patch.dict(
            "os.environ", {"HTTPS_PROXY": "http://proxy.invalid:1234", "ALL_PROXY": "http://proxy.invalid:1234"},
        ):
            output = await ToolLoop(model).generate(
                RuntimeContext("builder", "v1", True), system="规划", task="合成批次",
            )
        subprocess.assert_not_called()
        self.assertIs(client.call_args.kwargs["trust_env"], False)
        self.assertIs(client.call_args.kwargs["follow_redirects"], False)
        self.assertTrue(model.ready)
        self.assertEqual(len(requests), 1)
        request = requests[0]
        self.assertEqual(str(request.url), "https://api.deepseek.com/chat/completions")
        self.assertEqual(request.headers["Authorization"], f"Bearer {_TEST_KEY}")
        body = json.loads(request.content)
        self.assertEqual(body["thinking"], {"type": "enabled"})
        self.assertEqual(body["stream_options"], {"include_usage": True})
        self.assertEqual(output.text, "合成正文")
        self.assertEqual(output.request.usage, Usage(17, 9, 4))
        self.assertIsNone(output.request.reported_effort)

    async def test_official_missing_key_does_not_send_or_check_effort(self) -> None:
        for api_key in (None, "", "  ", "非法凭据", "key\nheader"):
            with self.subTest(available=bool(api_key)), patch("asyncio.create_subprocess_exec") as subprocess:
                def fail_if_called(_: httpx.Request) -> httpx.Response:
                    self.fail("无可用密钥时不能发出请求")

                model = ApplicationModel(api_key=api_key, transport=httpx.MockTransport(fail_if_called))
                with self.assertRaises(RuntimeFailure) as failure:
                    await anext(model.receive(ModelRequest("builder", ())))
                self.assertEqual(failure.exception.code, "FORBIDDEN")
                self.assertFalse(model.ready)
                subprocess.assert_not_called()

    async def test_official_failure_does_not_retry_redirect_or_leak_credentials(self) -> None:
        for status in (307, 429):
            with self.subTest(status=status):
                requests: list[httpx.Request] = []

                async def handle(request: httpx.Request) -> httpx.Response:
                    requests.append(request)
                    return httpx.Response(
                        status, headers={"Location": "https://unexpected.invalid/", "Retry-After": "0"},
                        json={"error": {"message": _TEST_KEY}},
                    )

                model = ApplicationModel(api_key=_TEST_KEY, transport=httpx.MockTransport(handle))
                with self.assertLogs("backend.wiki.runtime.gateway", level="INFO") as logs:
                    with self.assertRaises(RuntimeFailure) as failure:
                        await anext(model.receive(ModelRequest("builder", ())))
                self.assertEqual(failure.exception.code, "UPSTREAM_ERROR")
                self.assertNotIn(_TEST_KEY, str(failure.exception))
                self.assertNotIn(_TEST_KEY, "\n".join(logs.output))
                self.assertIn(f"HTTP状态={status}", "\n".join(logs.output))
                self.assertEqual([str(request.url) for request in requests], ["https://api.deepseek.com/chat/completions"])

    async def test_official_rejects_missing_or_different_model_before_sending_text(self) -> None:
        for response_model in ({}, {"model": "different-model"}):
            payload = {**response_model, "choices": [{"delta": {"role": "assistant", "content": "未验证正文"}}]}
            frame = f"data: {json.dumps(payload)}\n\n".encode("ascii")

            async def handle(_: httpx.Request) -> httpx.Response:
                return httpx.Response(200, stream=_Frames((frame, _end("stop"))))

            model = ApplicationModel(api_key=_TEST_KEY, transport=httpx.MockTransport(handle))
            with self.assertRaises(RuntimeFailure) as failure:
                await anext(model.receive(ModelRequest("analyst", (), stream_text=True)))
            self.assertEqual(failure.exception.code, "UPSTREAM_ERROR")

    async def test_explicit_legacy_route_ignores_official_credentials(self) -> None:
        self._configure_route(LEGACY_MODEL)

        async def handle(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), "http://127.0.0.1:9427/v1/chat/completions")
            self.assertNotIn("Authorization", request.headers)
            body = json.loads(request.content)
            self.assertEqual(body["model"], LEGACY_MODEL)
            self.assertNotIn("thinking", body)
            return httpx.Response(200, json={
                "model": LEGACY_MODEL,
                "choices": [{"message": {"role": "assistant", "content": "旧渠道合成结果"}, "finish_reason": "stop"}],
            })

        model = ApplicationModel(api_key=_TEST_KEY, efforts=_high, transport=httpx.MockTransport(handle))
        self.assertTrue(model.ready)
        output = await ToolLoop(model).generate(
            RuntimeContext("builder", "v1", True), system="规划", task="合成批次",
        )
        self.assertEqual(output.text, "旧渠道合成结果")

    def test_configuration_mismatch_refuses_to_construct_an_adapter(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "config.yaml"
            path.write_text("model: another-model\nroles: {}\n", encoding="utf-8")
            with self.assertRaises(RuntimeFailure) as raised:
                ApplicationModel(api_key=_TEST_KEY, config_path=path)
        self.assertEqual(raised.exception.code, "FORBIDDEN")

    async def test_complete_response_reports_zero_and_unavailable_usage_separately(self) -> None:
        async def handle(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, json={
                "model": MODEL, "usage": {"prompt_tokens": 0, "completion_tokens": 2},
                "choices": [{"message": {"role": "assistant", "content": "合成计划"}, "finish_reason": "stop"}],
            })

        with self.assertLogs("backend.wiki.runtime.gateway", level="INFO") as captured:
            output = await ToolLoop(ApplicationModel(api_key=_TEST_KEY, transport=httpx.MockTransport(handle), efforts=_high)).generate(
                RuntimeContext("builder", "v1", True), system="规划角色", task="合成批次",
            )
        self.assertEqual(output.text, "合成计划")
        self.assertEqual(output.request.usage.input_tokens, 0)
        self.assertIsNone(output.request.usage.reasoning_tokens)
        self.assertIsNone(output.request.reported_effort)
        self.assertRegex("\n".join(captured.output), r"响应头耗时毫秒=\d+ HTTP状态=200 首个有效帧耗时毫秒=未知 "
                         r"完整响应耗时毫秒=\d+ 中断耗时毫秒=未知 阶段=已完整接收")

    async def test_tool_arguments_are_joined_then_private_reasoning_is_replayed(self) -> None:
        bodies: list[JsonObject] = []

        async def handle(request: httpx.Request) -> httpx.Response:
            bodies.append(json.loads(request.content))
            self.assertIs(bodies[-1]["stream"], True)
            frames: tuple[bytes, ...]
            if len(bodies) == 1:
                frames = (
                    _frame(role="assistant", reasoning_content="私有推理"),
                    _frame(tool_calls=[{"index": 0, "id": "list", "type": "function",
                                        "function": {"name": "list_docs", "arguments": "{"}}]),
                    _frame(tool_calls=[{"index": 0, "function": {"arguments": "}"}}]),
                )
            else:
                frames = (
                    _frame(role="assistant"),
                    _frame(tool_calls=[{"index": 0, "id": "done", "type": "function", "function": {
                        "name": "finish", "arguments": '{"result":{"evidence":"missing","citations":[],"gap":"缺材料"}}',
                    }}]),
                )
            return httpx.Response(200, stream=_Frames(frames, (_end("tool_calls"),)))

        model = ApplicationModel(api_key=_TEST_KEY, transport=httpx.MockTransport(handle), efforts=_high)
        output = await ToolLoop(model).run_tools(FileTools(RuntimeContext("baseline", "v1", True)), system="角色", task="任务")
        self.assertEqual(output.result["evidence"], "missing")
        self.assertEqual(len(bodies), 2)
        messages = bodies[1]["messages"]
        assert isinstance(messages, list)
        assistant, tool = messages[-2:]
        assert isinstance(assistant, dict) and isinstance(tool, dict)
        self.assertEqual(assistant["reasoning_content"], "私有推理")
        self.assertEqual(tool["tool_call_id"], "list")
        self.assertEqual(json.loads(str(tool["content"]))["ok"], True)
        self.assertNotIn("私有推理", repr(output))

    async def test_empty_reasoning_field_survives_streaming_tool_replay(self) -> None:
        async def handle(request: httpx.Request) -> httpx.Response:
            call = {"index": 0, "id": "list", "type": "function",
                    "function": {"name": "list_docs", "arguments": "{}"}}
            frames = (_frame(role="assistant", reasoning_content=""), _frame(tool_calls=[call]), _end("tool_calls"))
            return httpx.Response(200, stream=_Frames(frames))

        model = ApplicationModel(api_key=_TEST_KEY, stream=True, transport=httpx.MockTransport(handle))
        request = ModelRequest("baseline", ({"role": "user", "content": "列资料"},),
                               ({"type": "function", "function": {"name": "list_docs"}},))
        replies = [item async for item in model.receive(request) if isinstance(item, ModelReply)]
        self.assertEqual(replies[0].tool_message()["reasoning_content"], "")

    async def test_explicit_nonstream_override_preserves_complete_tool_reply(self) -> None:
        async def handle(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.assertIs(body["stream"], False)
            self.assertIn("tools", body)
            return httpx.Response(200, json={
                "model": MODEL, "choices": [{
                    "message": {
                        "role": "assistant", "tool_calls": [{
                            "id": "done", "type": "function", "function": {
                                "name": "finish", "arguments": '{"result":{"evidence":"missing","citations":[],"gap":"缺资料"}}',
                            },
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
            })

        model = ApplicationModel(api_key=_TEST_KEY, stream=False, transport=httpx.MockTransport(handle), efforts=_high)
        output = await ToolLoop(model).run_tools(
            FileTools(RuntimeContext("baseline", "v1", True)), system="对照角色", task="检查资料",
        )
        self.assertEqual(output.result["gap"], "缺资料")

    async def test_preview_uses_actual_sse_increments_and_only_forwards_public_text(self) -> None:
        gate, first_frame = asyncio.Event(), asyncio.Event()
        increments: list[str] = []

        async def handle(request: httpx.Request) -> httpx.Response:
            body = json.loads(request.content)
            self.assertIs(body["stream"], True)
            self.assertNotIn("tools", body)
            frame = _frame(role="assistant", reasoning_content="私有过程", content="每股").replace(b"\n", b"\r\n")
            split = frame.index("每".encode()) + 1
            return httpx.Response(200, stream=_Frames(
                (b"\xef\xbb\xbf" + frame[:split], frame[split:-1], frame[-1:]),
                (_frame(content="八美元"), _end("stop")), gate,
            ))

        async def emit(text: str) -> None:
            increments.append(text)
            first_frame.set()

        model = ApplicationModel(api_key=_TEST_KEY, stream=False, transport=httpx.MockTransport(handle), efforts=_high)
        task = asyncio.create_task(ToolLoop(model).generate(
            RuntimeContext("baseline", "v1", True), system="角色", task="任务", on_delta=emit,
        ))
        try:
            await asyncio.wait_for(first_frame.wait(), timeout=1)
            self.assertEqual(increments, ["每股"])
            self.assertFalse(task.done())
        finally:
            gate.set()
        output = await asyncio.wait_for(task, timeout=1)
        self.assertEqual(output.text, "每股八美元")
        self.assertEqual(increments, ["每股", "八美元"])

    async def test_eof_with_partial_tool_is_an_upstream_error(self) -> None:
        stream = _Frames((
            _frame(role="assistant", tool_calls=[{"index": 0, "id": "half", "type": "function",
                                                  "function": {"name": "list_docs", "arguments": "{"}}]),
        ))

        async def handle(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=stream)

        model = ApplicationModel(api_key=_TEST_KEY, transport=httpx.MockTransport(handle), efforts=_high)
        with self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(model).run_tools(FileTools(RuntimeContext("baseline", "v1", True)), system="角色", task="任务")
        self.assertEqual(raised.exception.code, "UPSTREAM_ERROR")
        self.assertTrue(stream.closed.is_set())

    async def test_malformed_frames_reject_the_whole_turn_without_executing_or_resending(self) -> None:
        valid_tool = {"index": 0, "id": "t1", "type": "function", "function": {"name": "list_docs", "arguments": "{}"}}
        end = _end("tool_calls")
        for scenario, tail in (
            ("非法编码", (b'data: {"choices":\xff}\n\n', end)),
            ("非法报文", (b'data: {"choices":[]}\n\ndata: {\n\n', end)),
            ("参数不足以组成对象", (_frame(tool_calls=[{"index": 1, "id": "bad", "type": "function",
                  "function": {"name": "list_docs", "arguments": "{"}}]), end)),
            ("工具调用序号缺失", (_frame(tool_calls=[{"index": 2, "id": "gap", "type": "function",
                  "function": {"name": "list_docs", "arguments": "{}"}}]), end)),
            ("同帧重复的序号", (_frame(tool_calls=[{"index": 1}, {"index": 1}]), end)),
            ("结束标记缺失", (end.split(b"data: [DONE]", 1)[0],)),
            ("结束标记没有分帧结束", (end.rstrip(b"\n") + b"\n",)),
        ):
            with self.subTest(scenario=scenario):
                requests = 0
                executed: list[str] = []
                stream = _Frames((_frame(role="assistant", tool_calls=[valid_tool]), *tail))

                async def handle(_: httpx.Request) -> httpx.Response:
                    nonlocal requests
                    requests += 1
                    return httpx.Response(200, stream=stream)

                async def on_tool(name: str, _: str, __: int) -> None:
                    executed.append(name)

                model = ApplicationModel(api_key=_TEST_KEY, transport=httpx.MockTransport(handle), efforts=_high)
                with self.assertRaises(RuntimeFailure) as raised:
                    await ToolLoop(model).run_tools(
                        FileTools(RuntimeContext("baseline", "v1", True)), system="角色", task="任务", on_tool=on_tool,
                    )
                self.assertEqual(raised.exception.code, "UPSTREAM_ERROR")
                self.assertEqual(executed, [])
                self.assertEqual(requests, 1)
                self.assertTrue(stream.closed.is_set())

    async def test_slow_valid_stream_executes_only_after_done_and_logs_safe_timings(self) -> None:
        waiting_for_done, allow_done = asyncio.Event(), asyncio.Event()
        executed: list[str] = []
        request_sizes: list[int] = []

        class SlowFrames(_Frames):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield _frame(role="assistant", reasoning_content="私有推理测试")
                await asyncio.sleep(0.10)
                yield _frame(tool_calls=[{"index": 0, "id": "done", "type": "function", "function": {
                    "name": "finish", "arguments": '{"result":{"evidence":"missing","citations":[],"gap":"',
                }}])
                await asyncio.sleep(0.10)
                yield _frame(tool_calls=[{"index": 0, "function": {"arguments": '响应正文测试"}}'}}])
                await asyncio.sleep(0.10)
                yield _end("tool_calls").split(b"data: [DONE]", 1)[0]
                waiting_for_done.set()
                await allow_done.wait()
                yield b"data: [DONE]\n\n"
                await asyncio.Event().wait()

        stream = SlowFrames(())

        async def handle(request: httpx.Request) -> httpx.Response:
            request_sizes.append(len(request.content))
            return httpx.Response(200, headers={"X-Model-Secret": "凭据测试".encode().hex()}, stream=stream)

        async def on_tool(name: str, _: str, __: int) -> None:
            executed.append(name)

        model = ApplicationModel(api_key=_TEST_KEY, transport=httpx.MockTransport(handle), efforts=_high)
        with self.assertLogs("backend.wiki.runtime.gateway", level="INFO") as captured:
            task = asyncio.create_task(ToolLoop(model, budget=Budget(request_timeout=0.27)).run_tools(
                FileTools(RuntimeContext("baseline", "v1", True)), system="对照角色", task="请求正文测试", on_tool=on_tool,
            ))
            try:
                await asyncio.wait_for(waiting_for_done.wait(), timeout=2)
                self.assertEqual(executed, [])
                self.assertFalse(task.done())
            finally:
                allow_done.set()
            output = await asyncio.wait_for(task, timeout=1)
        self.assertEqual(output.result["gap"], "响应正文测试")
        self.assertEqual(executed, ["finish"])
        self.assertTrue(stream.closed.is_set())
        self.assertEqual(len(request_sizes), 1)
        log = "\n".join(captured.output)
        self.assertIn(f"未压缩请求字节={request_sizes[0]} ", log)
        self.assertRegex(log, r"档位检查耗时毫秒=\d+ 响应头耗时毫秒=\d+ HTTP状态=200")
        self.assertRegex(log, r"首个有效帧耗时毫秒=\d+ 完整响应耗时毫秒=\d+ 中断耗时毫秒=未知 阶段=已完整接收")
        for value in ("127.0.0.1", "请求正文测试", "响应正文测试", "私有推理测试", "凭据测试".encode().hex()):
            self.assertNotIn(value, log)

    async def test_heartbeats_and_empty_frames_do_not_extend_waiting_for_valid_data(self) -> None:
        class HeartbeatFrames(_Frames):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                while True:
                    await asyncio.sleep(0.01)
                    yield b": still alive\n\ndata:\n\n" + _frame(content="", reasoning_content="", tool_calls=[])

        stream = HeartbeatFrames(())

        async def handle(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=stream)

        model = ApplicationModel(api_key=_TEST_KEY, transport=httpx.MockTransport(handle), efforts=_high)
        with self.assertLogs("backend.wiki.runtime.gateway", level="INFO") as captured:
            with self.assertRaises(RuntimeFailure) as raised:
                await asyncio.wait_for(ToolLoop(model, budget=Budget(request_timeout=0.08)).run_tools(
                    FileTools(RuntimeContext("baseline", "v1", True)), system="对照角色", task="检查资料",
                ), timeout=1)
        self.assertEqual(raised.exception.code, "UPSTREAM_TIMEOUT")
        self.assertTrue(stream.closed.is_set())
        self.assertRegex("\n".join(captured.output),
                         r"首个有效帧耗时毫秒=未知 完整响应耗时毫秒=未知 中断耗时毫秒=\d+ 阶段=等待首个有效帧")

    async def test_stop_after_first_valid_frame_closes_the_response_and_logs_incomplete(self) -> None:
        at_wait, stop = asyncio.Event(), asyncio.Event()

        class SuspendedFrames(_Frames):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield _frame(role="assistant", reasoning_content="等待中的私有推理")
                at_wait.set()
                await asyncio.Event().wait()

        stream = SuspendedFrames(())

        async def handle(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=stream)

        model = ApplicationModel(api_key=_TEST_KEY, transport=httpx.MockTransport(handle), efforts=_high)
        with self.assertLogs("backend.wiki.runtime.gateway", level="INFO") as captured:
            task = asyncio.create_task(ToolLoop(model).run_tools(
                FileTools(RuntimeContext("baseline", "v1", True)), system="对照角色", task="检查资料", stop=stop,
            ))
            try:
                await asyncio.wait_for(at_wait.wait(), timeout=1)
            finally:
                stop.set()
            with self.assertRaises(RuntimeFailure) as raised:
                await asyncio.wait_for(task, timeout=1)
            await asyncio.wait_for(stream.closed.wait(), timeout=1)
        self.assertEqual(raised.exception.code, "CANCELLED")
        self.assertRegex("\n".join(captured.output),
                         r"首个有效帧耗时毫秒=\d+ 完整响应耗时毫秒=未知 中断耗时毫秒=\d+ 阶段=等待完整响应")
        self.assertNotIn("等待中的私有推理", "\n".join(captured.output))

    async def test_timeout_before_headers_keeps_all_response_timings_unknown(self) -> None:
        requests = 0

        async def handle(_: httpx.Request) -> httpx.Response:
            nonlocal requests
            requests += 1
            await asyncio.Event().wait()
            raise AssertionError("应在模拟传输释放前超时")

        model = ApplicationModel(api_key=_TEST_KEY, transport=httpx.MockTransport(handle), efforts=_high)
        with self.assertLogs("backend.wiki.runtime.gateway", level="INFO") as captured:
            with self.assertRaises(RuntimeFailure) as raised:
                await ToolLoop(model, budget=Budget(request_timeout=0.08)).generate(
                    RuntimeContext("builder", "v1", True), system="规划角色", task="规划一份合成资料",
                )
        self.assertEqual(raised.exception.code, "UPSTREAM_TIMEOUT")
        self.assertEqual(requests, 1)
        self.assertRegex("\n".join(captured.output), r"响应头耗时毫秒=未知 HTTP状态=未知 首个有效帧耗时毫秒=未知 "
                         r"完整响应耗时毫秒=未知 中断耗时毫秒=\d+ 阶段=等待响应头")
