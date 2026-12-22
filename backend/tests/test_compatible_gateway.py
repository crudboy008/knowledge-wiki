"""用合成 HTTP 报文核对兼容传输，不使用真实服务或凭据。"""

import json
from collections.abc import AsyncIterator
from typing import Any
from unittest import IsolatedAsyncioTestCase
from unittest.mock import AsyncMock, patch

import httpx

from backend.wiki.model_route import OFFICIAL_MODEL
from backend.wiki.runtime import gateway, loop, protocol
from backend.wiki.runtime.files import FileTools, RuntimeContext
from backend.wiki.runtime.gateway import ApplicationModel
from backend.wiki.runtime.limits import BuildLimits, BuildMeter, build_scope
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import DeliveryStopped, Usage


_BASE_URL = "https://model.example.test/compatible-mode/v1"
_MODEL = "qwen-plus"
_SNAPSHOT = "qwen-plus-synthetic-snapshot"
_KEY = "synthetic-compat-key"


def _event(
    delta: dict[str, object], finish: str | None = None, *, model: str | None = None, effort: str | None = None,
) -> str:
    payload: dict[str, object] = {"choices": [{"index": 0, "delta": delta, "finish_reason": finish}]}
    if model is not None:
        payload["model"] = model
    if effort is not None:
        payload["reasoning_effort"] = effort
    return f"data: {json.dumps(payload, ensure_ascii=False)}\r\n\r\n"


class CompatibleGatewayTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        for module in (gateway, protocol, loop):
            self.enterContext(patch.object(module, "COMPAT_MODE", True))
        for module in (gateway, protocol):
            self.enterContext(patch.object(module, "MODEL", _MODEL))
        self.enterContext(patch.object(gateway, "BASE_URL", _BASE_URL))

    async def test_streaming_tools_with_snapshot_and_usage_only_tail(self) -> None:
        bodies: list[dict[str, Any]] = []
        preflight = AsyncMock(side_effect=AssertionError("不能探测档位"))

        async def handle(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), f"{_BASE_URL}/chat/completions")
            self.assertEqual(request.headers["Authorization"], f"Bearer {_KEY}")
            self.assertNotIn("x-opencode-session", request.headers)
            body = json.loads(request.content)
            self.assertNotIn("reasoning_effort", body)
            self.assertNotIn("thinking", body)
            self.assertEqual(body["model"], _MODEL)
            self.assertIs(body["stream"], True)
            self.assertEqual(body["stream_options"], {"include_usage": True})
            bodies.append(body)
            if len(bodies) == 1:
                call = {"index": 0, "id": "read-1", "function": {"name": "list_docs", "arguments": "{"}}
                tail = {"index": 0, "id": "read-1", "type": None, "function": {"arguments": "}"}}
                text = (
                    _event({"reasoning_content": "不会回填的供应商推理"}, model=_SNAPSHOT, effort="low")
                    + _event({"tool_calls": [call]})
                    + _event({"tool_calls": [tail]})
                    + _event({}, "tool_calls", effort="synthetic-unknown-effort")
                    + 'data: {"usage":{"prompt_tokens":21,"completion_tokens":8}}\r\n\r\n'
                )
            else:
                command = {"index": 0, "id": "done", "type": "function", "function": {
                    "name": "finish",
                    "arguments": '{"result":{"evidence":"missing","citations":[],"gap":"缺材料"}}',
                }}
                text = (
                    _event({"role": "assistant", "tool_calls": [command]}, model=_SNAPSHOT)
                    + _event({}, "tool_calls")
                    + 'data: {"choices":[],"usage":{"completion_tokens":0}}\r\n\r\n'
                )
            return httpx.Response(200, text=text + "data: [DONE]\r\n\r\n")

        model = ApplicationModel(api_key=_KEY, transport=httpx.MockTransport(handle), efforts=preflight)
        with self.assertLogs(loop.__name__) as logs:
            output = await ToolLoop(model).run_tools(
                FileTools(RuntimeContext("baseline", "v1", True)), system="读取", task="合成任务",
            )
        self.assertEqual(output.result["gap"], "缺材料")
        self.assertEqual(len(bodies), 2)
        assistant, tool = bodies[1]["messages"][-2:]
        self.assertEqual(assistant["tool_calls"][0]["id"], "read-1")
        self.assertNotIn("reasoning_content", assistant)
        self.assertEqual(tool["tool_call_id"], "read-1")
        self.assertTrue(json.loads(tool["content"])["ok"])
        self.assertEqual([record.usage for record in output.requests], [Usage(21, 8), Usage(None, 0)])
        self.assertEqual([record.reported_effort for record in output.requests], ["low", None])
        self.assertIn("响应档位=低", "\n".join(logs.output))
        self.assertNotIn("synthetic-unknown-effort", "\n".join(logs.output))
        preflight.assert_not_called()

    async def test_nonstreaming_missing_usage_stays_estimated(self) -> None:
        async def handle(request: httpx.Request) -> httpx.Response:
            self.assertNotIn("Authorization", request.headers)
            self.assertEqual(json.loads(request.content)["stream"], False)
            return httpx.Response(200, json={
                "reasoning_effort": "medium",
                "choices": [{"message": {"role": "assistant", "content": "合成答复"}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 0},
            })

        model = ApplicationModel(stream=False, transport=httpx.MockTransport(handle))
        meter = BuildMeter(BuildLimits())
        with build_scope(meter):
            output = await ToolLoop(model).generate(
                RuntimeContext("builder", "v1", True), system="规划", task="合成批次",
            )
        self.assertEqual(output.text, "合成答复")
        self.assertEqual(output.request.usage, Usage(0, None))
        self.assertEqual(output.request.reported_effort, "medium")
        self.assertEqual(meter.requests, 1)
        self.assertGreater(meter.estimated, 0)
        self.assertEqual(sum(role.reported_requests for role in meter.snapshot().roles), 0)

    async def test_compatible_route_with_native_model_name_omits_private_parameters(self) -> None:
        for module in (gateway, protocol):
            self.enterContext(patch.object(module, "MODEL", OFFICIAL_MODEL))

        async def handle(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), f"{_BASE_URL}/chat/completions")
            body = json.loads(request.content)
            self.assertEqual(body["model"], OFFICIAL_MODEL)
            self.assertNotIn("thinking", body)
            self.assertNotIn("reasoning_effort", body)
            self.assertNotIn("x-opencode-session", request.headers)
            return httpx.Response(200, json={
                "model": OFFICIAL_MODEL,
                "choices": [{"message": {"role": "assistant", "content": "合成答复"}, "finish_reason": "stop"}],
            })

        model = ApplicationModel(api_key=_KEY, stream=False, transport=httpx.MockTransport(handle))
        output = await ToolLoop(model).generate(
            RuntimeContext("builder", "v1", True), system="规划", task="合成批次",
        )
        self.assertEqual(output.text, "合成答复")

    async def test_redirect_business_error_and_truncation_never_resend(self) -> None:
        for failure in ("重定向", "非流业务错误", "流式业务错误", "结束后错误事件", "缺少完成标记"):
            with self.subTest(failure=failure):
                sent: list[str] = []
                stream = failure not in ("重定向", "非流业务错误")

                async def handle(request: httpx.Request) -> httpx.Response:
                    sent.append(str(request.url))
                    if failure == "重定向":
                        return httpx.Response(307, headers={"location": "https://redirect.example.test/"})
                    if failure == "非流业务错误":
                        return httpx.Response(200, json={"code": "Denied", "message": _KEY, "choices": []})
                    text = _event({"content": "不完整正文"}, "stop", model=_SNAPSHOT)
                    if failure == "流式业务错误":
                        text += f'data: {json.dumps({"error": {"message": _KEY}})}\r\n\r\n'
                    elif failure == "结束后错误事件":
                        text += "data: [DONE]\r\n\r\nevent: error\r\n\r\n"
                    return httpx.Response(200, text=text)

                model = ApplicationModel(stream=stream, api_key=_KEY, transport=httpx.MockTransport(handle))
                meter = BuildMeter(BuildLimits())
                with build_scope(meter), self.assertLogs(gateway.__name__) as logs:
                    with self.assertRaises(DeliveryStopped) as failure_info:
                        await ToolLoop(model, private_build=True).generate(
                            RuntimeContext("builder", "v1", True), system="规划", task="合成批次",
                        )
                self.assertNotIn(_KEY, str(failure_info.exception) + "\n".join(logs.output))
                self.assertEqual(sent, [f"{_BASE_URL}/chat/completions"])
                self.assertEqual(meter.requests, 1)
                self.assertGreater(meter.estimated, 0)
                self.assertEqual(sum(role.reported_requests for role in meter.snapshot().roles), 0)


class GenericGatewayTests(IsolatedAsyncioTestCase):
    def _transport(self, handler: Any) -> ApplicationModel:
        from backend.wiki.model_route import Connection

        connection = Connection(f"{_BASE_URL}/chat/completions", protocol.MODEL, _KEY)
        return ApplicationModel(connection=connection, stream=True, transport=httpx.MockTransport(handler))

    async def test_classifies_service_errors_without_internal_retries_or_redirects(self) -> None:
        from backend.wiki.runtime.protocol import NonRetryableTransport, RetryableTransport

        cases = (
            (429, "rate_limit_exceeded", RetryableTransport, 2.0, "UPSTREAM_ERROR", False),
            (429, "insufficient_quota", NonRetryableTransport, None, "SUBSCRIPTION_EXHAUSTED", True),
            (429, "unknown_limit", NonRetryableTransport, None, "UPSTREAM_ERROR", False),
            (401, "invalid_api_key", NonRetryableTransport, None, "FORBIDDEN", True),
            (404, "model_not_found", NonRetryableTransport, None, "FORBIDDEN", True),
            (302, "", NonRetryableTransport, None, "FORBIDDEN", True),
            (400, "invalid_request_error", NonRetryableTransport, None, "UPSTREAM_ERROR", False),
            (503, "service_unavailable", RetryableTransport, 2.0, "UPSTREAM_ERROR", False),
        )
        for status, kind, expected, delay, code, stopped in cases:
            with self.subTest(status=status, kind=kind):
                sent: list[str] = []

                async def handle(request: httpx.Request) -> httpx.Response:
                    sent.append(str(request.url))
                    self.assertEqual(request.headers.get("Authorization"), f"Bearer {_KEY}")
                    self.assertNotIn("x-opencode-session", request.headers)
                    return httpx.Response(status, json={"error": {"code": kind}},
                                          headers={"Retry-After": "2", "Location": "https://other.example.test/"})

                model = self._transport(handle)
                request = protocol.ModelRequest("builder", ({"role": "user", "content": "合成"},))
                with self.assertRaises(expected) as fault:
                    await anext(model.receive(request))
                self.assertEqual(fault.exception.code, code)
                self.assertEqual(getattr(fault.exception, "retry_after", None), delay)
                self.assertEqual(model.ready, not stopped)
                if stopped:
                    with self.assertRaises(NonRetryableTransport):
                        await anext(model.receive(request))
                self.assertEqual(sent, [f"{_BASE_URL}/chat/completions"])

    async def test_incomplete_stream_and_empty_complete_reply_are_retryable(self) -> None:
        from backend.wiki.runtime.protocol import RetryableTransport

        for data in (_event({"content": "旧草稿"}), _event({}, "stop") + "data: [DONE]\n\n"):
            with self.subTest(data=data):
                sends = 0

                async def handle(_: httpx.Request) -> httpx.Response:
                    nonlocal sends
                    sends += 1
                    return httpx.Response(200, text=data)

                model = self._transport(handle)
                request = protocol.ModelRequest("analyst", ({"role": "user", "content": "合成"},), stream_text=True)
                fragments = []
                with self.assertRaises(RetryableTransport):
                    async for event in model.receive(request):
                        fragments.append(event)
                self.assertFalse(any(isinstance(event, protocol.ModelReply) for event in fragments))
                self.assertEqual(sends, 1)


    async def test_generic_close_errors_preserve_complete_replies(self) -> None:
        from backend.wiki.model_route import Connection

        for stream in (False, True):
            for close_error in (OSError, httpx.CloseError, httpx.ReadTimeout, TimeoutError):
                for complete in (False, True):
                    with self.subTest(stream=stream, close_error=close_error, complete=complete):
                        sends = 0
                        if stream:
                            body = _event({"content": "合成结果"}, "stop")
                            if complete:
                                body += "data: [DONE]\n\n"
                        else:
                            body = json.dumps({"choices": [{"message": {"role": "assistant", "content": "合成结果"},
                                                             "finish_reason": "stop"}]})
                            if not complete:
                                body = body[:-1]

                        class FailedClose(httpx.AsyncByteStream):
                            async def __aiter__(self) -> AsyncIterator[bytes]:
                                yield body.encode("utf-8")

                            async def aclose(self) -> None:
                                raise close_error("合成关闭错误")

                        async def handle(_: httpx.Request) -> httpx.Response:
                            nonlocal sends
                            sends += 1
                            return httpx.Response(200, stream=FailedClose())

                        class FailedClientClose(httpx.MockTransport):
                            async def aclose(self) -> None:
                                raise close_error("合成客户端关闭错误")

                        model = ApplicationModel(
                            connection=Connection(f"{_BASE_URL}/chat/completions", protocol.MODEL, _KEY),
                            stream=stream, transport=FailedClientClose(handle),
                        )
                        request = protocol.ModelRequest("analyst", ({"role": "user", "content": "合成"},))
                        if complete:
                            frames = [frame async for frame in model.receive(request)]
                            self.assertEqual(frames[-1], protocol.ModelReply(content="合成结果"))
                        else:
                            with self.assertRaises(protocol.RetryableTransport):
                                async for _ in model.receive(request):
                                    pass
                        self.assertEqual(sends, 1)
