"""离线验证普通应用继续使用固定代理路由，档位交由渠道决定。"""

import asyncio
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, patch

import httpx

from backend.wiki.model_route import MAGPIE_FLASH_MODEL
from backend.wiki.runtime import gateway, protocol
from backend.wiki.runtime.files import RuntimeContext
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import ROLES, Role


class MagpieGeneralTests(unittest.IsolatedAsyncioTestCase):
    async def test_ordinary_build_and_answer_leave_effort_to_magpie(self) -> None:
        config = Path(self.enterContext(tempfile.TemporaryDirectory())) / "合成模型.yaml"
        config.write_text(json.dumps({
            "model": MAGPIE_FLASH_MODEL,
            "roles": {role: {"reasoning_effort": "旧配置值"} for role in ROLES},
        }), encoding="utf-8")
        self.enterContext(patch.object(gateway, "MODEL", MAGPIE_FLASH_MODEL))
        self.enterContext(patch.object(protocol, "MODEL", MAGPIE_FLASH_MODEL))
        no_cli = self.enterContext(patch.object(asyncio, "create_subprocess_exec",
                                               side_effect=AssertionError("普通应用不调档位命令")))
        probe = AsyncMock(side_effect=AssertionError("普通应用不查询档位"))
        calls: list[httpx.Request] = []

        def reply(request: httpx.Request) -> httpx.Response:
            calls.append(request)
            self.assertEqual(str(request.url), "http://127.0.0.1:9427/v1/chat/completions")
            self.assertNotIn("Authorization", request.headers)
            body = json.loads(request.content)
            self.assertEqual(body["model"], MAGPIE_FLASH_MODEL)
            self.assertNotIn("reasoning_effort", body)
            self.assertIn("x-opencode-session", request.headers)
            data: dict[str, object] = {"model": MAGPIE_FLASH_MODEL}
            stop = {"finish_reason": "stop"}
            message = {"role": "assistant", "content": "合成正文"}
            if body["stream"]:
                data["reasoning_effort"] = "low"
                data["choices"] = [{**stop, "delta": message}]
                return httpx.Response(200, text=f"data: {json.dumps(data)}\n\ndata: [DONE]\n\n")
            data["choices"] = [{**stop, "message": message}]
            return httpx.Response(200, json=data)

        cases: tuple[tuple[Role, bool, str | None], ...] = (("builder", True, "low"), ("analyst", False, None))
        for role, stream, effort in cases:
            with self.subTest(role=role, stream=stream):
                model = gateway.ApplicationModel(stream=stream, config_path=config, transport=httpx.MockTransport(reply),
                                                 efforts=probe)
                result = await ToolLoop(model).generate(RuntimeContext(role, "v1", True),
                                                        system="合成角色", task="合成任务")
                self.assertEqual(result.text, "合成正文")
                self.assertEqual(result.request.reported_effort, effort)
        self.assertEqual(len(calls), len(cases))
        no_cli.assert_not_called()
        probe.assert_not_awaited()
