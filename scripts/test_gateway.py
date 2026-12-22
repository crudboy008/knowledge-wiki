"""使用本地模拟响应验证复测脚本。"""

import json
import unittest
from unittest.mock import patch

import httpx

from backend.wiki.model_route import (
    DASHSCOPE_BASE_URL, DASHSCOPE_MODEL, MAGPIE_BASE_URL, MAGPIE_FLASH_MODEL, OFFICIAL_MODEL,
)
from backend.wiki.runtime import protocol
from scripts import check_gateway as probe


@patch("builtins.print", new=lambda *args, **kwargs: None)
class GatewayChecks(unittest.TestCase):
    def test_official_route_rejects_missing_key_before_network(self) -> None:
        config = probe.Settings(model=OFFICIAL_MODEL)
        with (patch("sys.argv", ["probe", "--live", "all"]),
              patch.object(probe, "BANK_EVAL", False),
              patch.object(probe, "COMPAT_MODE", False),
              patch.object(protocol, "MODEL", OFFICIAL_MODEL),
              patch.object(probe, "settings", return_value=config),
              patch.object(probe, "project_key", return_value=None),
              patch("scripts.check_gateway.subprocess.run") as magpie,
              patch.object(httpx, "Client") as client):
            with self.assertRaisesRegex(SystemExit, "推理前停止"):
                probe.main()
            client.assert_not_called()
            magpie.assert_not_called()

    def test_offline_default_does_not_access_credentials_or_transport(self) -> None:
        with (patch("sys.argv", ["probe"]), patch.object(probe, "project_key") as read_key,
              patch("scripts.check_gateway.subprocess.run") as magpie, patch.object(httpx, "Client") as client):
            probe.main()
            read_key.assert_not_called()
            magpie.assert_not_called()
            client.assert_not_called()

    def test_magpie_and_compatible_tool_round_trip_use_the_current_protocol(self) -> None:
        cases = (
            (MAGPIE_FLASH_MODEL, MAGPIE_BASE_URL, False, False),
            (MAGPIE_FLASH_MODEL, MAGPIE_BASE_URL, True, False),
            (DASHSCOPE_MODEL, DASHSCOPE_BASE_URL, False, True),
        )
        for model, url, bank_eval, compatible in cases:
            with self.subTest(model=model, bank_eval=bank_eval):
                self._check_tool_round_trip(model, url, bank_eval=bank_eval, compatible=compatible)

    def _check_tool_round_trip(self, model: str, url: str, *, bank_eval: bool, compatible: bool) -> None:
        calls = 0
        config = probe.Settings(model=model)

        def reply(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            data = json.loads(request.content)
            self.assertEqual(str(request.url), url.rstrip("/") + "/chat/completions")
            self.assertEqual(data["model"], model)
            self.assertNotIn("thinking", data)
            if bank_eval:
                self.assertEqual(data["reasoning_effort"], "high")
            else:
                self.assertNotIn("reasoning_effort", data)
            if calls == 1:
                result = {"role": "assistant", "reasoning_content": "合成推理", "tool_calls": [{
                    "type": "function", "id": "test-1",
                    "function": {"name": "read_sample", "arguments": '{"id":"A"}'},
                }]}
            else:
                previous = data["messages"][-2]
                if compatible:
                    self.assertNotIn("reasoning_content", previous)
                else:
                    self.assertEqual(previous["reasoning_content"], "合成推理")
                tool = data["messages"][-1]
                self.assertEqual(tool["tool_call_id"], "test-1")
                result = {"role": "assistant", "content": tool["content"]}
            body = {"model": "qwen-plus-synthetic" if compatible else model, "choices": [{"message": result}]}
            if not bank_eval:
                body["reasoning_effort"] = "low"
            return httpx.Response(200, json=body)

        with (patch.object(probe, "MODEL", model), patch.object(protocol, "MODEL", model),
              patch.object(probe, "BASE_URL", url), patch.object(probe, "BANK_EVAL", bank_eval),
              patch.object(probe, "COMPAT_MODE", compatible),
              httpx.Client(base_url=probe.gateway_url(), transport=httpx.MockTransport(reply)) as client):
            probe.tool_probe(client, config)
        self.assertEqual(calls, 2)

    def test_compatible_probe_uses_configured_credential_without_magpie_or_model_listing(self) -> None:
        with (patch("sys.argv", ["probe", "--live", "tool"]), patch.object(probe, "BANK_EVAL", False),
              patch.object(probe, "COMPAT_MODE", True), patch.object(probe, "MODEL", DASHSCOPE_MODEL),
              patch.object(protocol, "MODEL", DASHSCOPE_MODEL), patch.object(probe, "BASE_URL", DASHSCOPE_BASE_URL),
              patch.object(probe, "project_key", return_value="offline-test-key"),
              patch("scripts.check_gateway.subprocess.run") as magpie, patch.object(httpx, "Client") as client,
              patch.object(probe, "tool_probe") as tools):
            probe.main()
            magpie.assert_not_called()
            client.assert_called_once_with(
                base_url=DASHSCOPE_BASE_URL, headers={"Authorization": "Bearer offline-test-key"},
                trust_env=False, follow_redirects=False, timeout=120,
            )
            session = client.return_value.__enter__.return_value
            session.get.assert_not_called()
            tools.assert_called_once_with(session, probe.Settings(model=DASHSCOPE_MODEL))
