"""用进程隔离和模拟传输核对银行评测路由。"""

import json
import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import AsyncMock, patch

import httpx

from backend.wiki.model_route import BANK_MODEL, LEGACY_MODEL, MAGPIE_FLASH_MODEL, OFFICIAL_MODEL, ROOT
from backend.wiki.runtime import gateway, protocol
from backend.wiki.runtime.protocol import JsonObject, ModelReply, ModelRequest, Role, RuntimeFailure, Usage

CONFIG = ROOT / "config" / "银行评测模型配置.yaml"


class BankSelectionTest(TestCase):
    def test_startup_selects_configured_magpie_model_without_official_key(self) -> None:
        for flag, model, bank_eval in (("", MAGPIE_FLASH_MODEL, False), ("0", MAGPIE_FLASH_MODEL, False), ("1", BANK_MODEL, True)):
            with self.subTest(flag=flag):
                result = subprocess.run(
                    [sys.executable, "-c",
                     "from backend.wiki.model_route import BANK_EVAL, MODEL, MODEL_CONFIG_PATH, project_key; "
                     "from backend.wiki.runtime.gateway import ApplicationModel; "
                     "print(BANK_EVAL, MODEL, ApplicationModel().ready, MODEL_CONFIG_PATH.name); "
                     "assert project_key() is None"],
                    cwd=ROOT, env={**os.environ, "WIKI_BANK_EVAL": flag, "PYTHONIOENCODING": "utf-8"},
                    capture_output=True, encoding="utf-8", check=True,
                )
                config_name = CONFIG.name if bank_eval else "应用模型配置.yaml"
                self.assertEqual(result.stdout.strip(), f"{bank_eval} {model} True {config_name}")

    def test_invalid_nonempty_flag_refuses_startup(self) -> None:
        result = subprocess.run(
            [sys.executable, "-c", "from backend.wiki.model_route import MODEL; print(MODEL)"],
            cwd=ROOT, env={**os.environ, "WIKI_BANK_EVAL": "true", "PYTHONIOENCODING": "utf-8"},
            capture_output=True, encoding="utf-8", check=False,
        )
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("WIKI_BANK_EVAL", result.stderr)
        self.assertEqual(result.stdout, "")


class BankGatewayTest(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.enterContext(patch.object(gateway, "BANK_EVAL", True))
        self.enterContext(patch.object(gateway, "COMPAT_MODE", False))
        self.enterContext(patch.object(gateway, "MAGPIE_MODE", True))
        self.enterContext(patch.object(protocol, "BANK_EVAL", True))
        self.enterContext(patch.object(protocol, "COMPAT_MODE", False))
        self.enterContext(patch.object(gateway, "MODEL", BANK_MODEL))
        self.enterContext(patch.object(protocol, "MODEL", BANK_MODEL))
        self.efforts = AsyncMock(return_value=frozenset({"high"}))

    def test_all_stream_roles_request_high_and_usage(self) -> None:
        roles: tuple[Role, ...] = ("builder", "extractor", "resolver", "analyzer", "organizer", "analyst", "baseline")
        self.assertEqual(set(roles), protocol.ROLES)
        for role in roles:
            with self.subTest(role=role):
                body = protocol.request_body(ModelRequest(role, ()), stream=True)
                self.assertEqual(body["model"], BANK_MODEL)
                self.assertEqual(body["reasoning_effort"], "high")
                self.assertEqual(body["stream_options"], {"include_usage": True})

    def test_bank_mode_refuses_other_application_models(self) -> None:
        with TemporaryDirectory() as directory:
            config = Path(directory) / "其他模型配置.yaml"
            content = CONFIG.read_text(encoding="utf-8")
            for model in (OFFICIAL_MODEL, LEGACY_MODEL):
                config.write_text(content.replace(f"model: {BANK_MODEL}", f"model: {model}", 1), encoding="utf-8")
                with self.assertRaises(RuntimeFailure) as raised:
                    gateway.ApplicationModel(config_path=config)
                self.assertEqual(raised.exception.code, "FORBIDDEN")

    async def test_stream_tail_and_same_session_tool_feedback(self) -> None:
        requests: list[httpx.Request] = []
        first: JsonObject = {"role": "user", "content": "合成用例问题"}
        tool: JsonObject = {"type": "function", "function": {"name": "read"}}
        tool_call: JsonObject = {
            "index": 0, "id": "call-1", "type": "function", "function": {"name": "read", "arguments": "{}"},
        }

        async def respond(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            self.assertEqual(str(request.url), "http://127.0.0.1:9427/v1/chat/completions")
            self.assertEqual(request.headers["User-Agent"], "KnowledgeWiki/1.0")
            self.assertNotIn("Authorization", request.headers)
            self.assertRegex(request.headers["x-opencode-session"], r"^[0-9a-f]{32}$")
            body = json.loads(request.content)
            self.assertEqual(body["model"], BANK_MODEL)
            self.assertEqual(body["reasoning_effort"], "high")
            self.assertEqual(body["stream_options"], {"include_usage": True})
            if len(requests) == 1:
                delta: JsonObject = {
                    "role": "assistant", "reasoning_content": "合成私有值", "tool_calls": [tool_call],
                }
                finish = "tool_calls"
            else:
                if len(requests) == 2:
                    self.assertEqual(body["messages"][1]["reasoning_content"], "合成私有值")
                    self.assertEqual(body["messages"][2]["tool_call_id"], "call-1")
                delta = {"role": "assistant", "content": "合成结果"}
                finish = "stop"
            frames = (
                {"model": BANK_MODEL, "choices": [{"delta": delta, "finish_reason": finish}]},
                {"choices": [], "usage": {"prompt_tokens": 12, "completion_tokens": 8,
                                          "completion_tokens_details": {"reasoning_tokens": 3}}},
            )
            events = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
            return httpx.Response(200, text=events + "data: [DONE]\n\n")

        model = gateway.ApplicationModel(
            stream=True, config_path=CONFIG, transport=httpx.MockTransport(respond),
            efforts=self.efforts, api_key="synthetic-key",
        )
        with self.assertLogs(gateway.__name__) as logs:
            replies = [item async for item in model.receive(ModelRequest("analyst", (first,), (tool,)))]
            reply = replies[-1]
            assert isinstance(reply, ModelReply)
            self.assertEqual(reply.usage, Usage(12, 8, 3))
            self.assertIsNone(reply.reported_effort)
            result: JsonObject = {"role": "tool", "tool_call_id": "call-1", "content": "合成材料"}
            other: JsonObject = {"role": "user", "content": "另一题"}
            for initial in ((first, reply.tool_message(), result), (other,)):
                answers = [item async for item in model.receive(ModelRequest("analyst", initial, (tool,)))]
                final = answers[-1]
                assert isinstance(final, ModelReply)
                self.assertEqual(final.usage, Usage(12, 8, 3))
        sessions = [request.headers["x-opencode-session"] for request in requests]
        self.assertEqual(sessions[0], sessions[1])
        self.assertNotEqual(sessions[1], sessions[2])
        for private in ("合成私有值", "合成用例问题", "synthetic-key", *sessions):
            self.assertNotIn(private, "\n".join(logs.output))
        self.assertEqual(self.efforts.await_count, 3)

    async def test_default_flash_stream_uses_existing_larger_transport_limit(self) -> None:
        frame = {"model": BANK_MODEL, "choices": [
            {"delta": {"role": "assistant", "content": "合成结果"}, "finish_reason": "stop"},
        ]}
        payload = b":" + b" " * (5 * 1024 * 1024) + f"\n\ndata: {json.dumps(frame)}\n\ndata: [DONE]\n\n".encode()

        def respond(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, content=payload)

        model = gateway.ApplicationModel(
            stream=True, config_path=CONFIG, transport=httpx.MockTransport(respond), efforts=self.efforts,
        )
        replies = [item async for item in model.receive(ModelRequest("builder", ())) if isinstance(item, ModelReply)]
        self.assertEqual([reply.content for reply in replies], ["合成结果"])

    async def test_unknown_model_and_effort_fail_and_safe_http_status_survives(self) -> None:
        for reported_model, effort in ((OFFICIAL_MODEL, "high"), (LEGACY_MODEL, "high"), (BANK_MODEL, "low")):
            with self.subTest(reported_model=reported_model, effort=effort):
                response = httpx.Response(200, json={
                    "model": reported_model, "reasoning_effort": effort,
                    "choices": [{"message": {"role": "assistant", "content": "合成结果"}, "finish_reason": "stop"}],
                })
                with self.assertRaises(RuntimeFailure):
                    await self.read_reply(response)
        for code, expected in (("insufficient_quota", "insufficient_quota"), ("秘密字段值", "未识别")):
            with self.subTest(code=code), self.assertLogs(gateway.__name__) as logs, self.assertRaises(RuntimeFailure):
                response = httpx.Response(429, json={"error": {"code": code, "message": "保密正文"}})
                await self.read_reply(response)
            log = "\n".join(logs.output)
            self.assertIn("HTTP状态=429", log)
            self.assertIn(f"上游错误类型={expected}", log)
            self.assertNotIn("保密正文", log)
            self.assertNotIn("秘密字段值", log)

    async def test_unsupported_high_prevents_send(self) -> None:
        self.efforts.return_value = frozenset({"low"})
        with self.assertRaises(RuntimeFailure):
            await self.read_reply(None)

    async def read_reply(self, response: httpx.Response | None) -> ModelReply:
        def respond(_: httpx.Request) -> httpx.Response:
            assert response is not None, "未经高档预检不得发送请求"
            return response

        model = gateway.ApplicationModel(
            stream=False, config_path=CONFIG, transport=httpx.MockTransport(respond), efforts=self.efforts,
        )
        response_item = await anext(model.receive(ModelRequest("builder", ())))
        assert isinstance(response_item, ModelReply)
        return response_item
