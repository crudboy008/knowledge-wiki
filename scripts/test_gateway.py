"""使用本地模拟响应验证复测脚本，不占用任何模型额度。"""

import json
import unittest
from unittest.mock import patch

import httpx

from scripts import check_gateway as probe


@patch("builtins.print", new=lambda *args, **kwargs: None)
class GatewayChecks(unittest.TestCase):
    def test_official_route_rejects_missing_key_before_network(self) -> None:
        config = probe.settings().model_copy(update={"model": probe.OFFICIAL_MODEL})
        with (patch("sys.argv", ["probe", "--live", "all"]),
              patch.object(probe, "MODEL", probe.OFFICIAL_MODEL),
              patch.object(probe, "settings", return_value=config),
              patch.object(probe, "project_key", return_value=None),
              patch("scripts.check_gateway.subprocess.run") as magpie,
              patch.object(httpx, "Client") as client):
            with self.assertRaisesRegex(SystemExit, "推理前停止"):
                probe.main()
            client.assert_not_called()
            magpie.assert_not_called()

    def test_offline_default_does_not_access_credentials(self) -> None:
        with (patch("sys.argv", ["probe"]), patch.object(probe, "project_key") as read_key,
              patch.object(httpx, "Client") as client):
            probe.main()
            read_key.assert_not_called()
            client.assert_not_called()

    def test_high_effort_and_tool_identity_on_both_requests(self) -> None:
        calls = 0
        config = probe.settings()

        def reply(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            data = json.loads(request.content)
            self.assertEqual(data["model"], config.model)
            if config.model == probe.OFFICIAL_MODEL:
                self.assertEqual(data["thinking"], {"type": "enabled"})
                self.assertEqual(str(request.url), "https://api.deepseek.com/chat/completions")
            else:
                self.assertNotIn("thinking", data)
                self.assertEqual(str(request.url), "http://127.0.0.1:3425/v1/chat/completions")
            self.assertEqual(data["reasoning_effort"], "high")
            if calls == 1:
                result = {"role": "assistant", "reasoning_content": "合成推理", "tool_calls": [{
                    "type": "function", "id": "test-1",
                    "function": {"name": "read_sample", "arguments": '{"id":"A"}'},
                }]}
            else:
                self.assertEqual(data["messages"][-2]["reasoning_content"], "合成推理")
                tool = data["messages"][-1]
                self.assertEqual(tool["tool_call_id"], "test-1")
                result = {"role": "assistant", "content": tool["content"]}
            return httpx.Response(200, json={"model": probe.MODEL, "choices": [{"message": result}]})

        with httpx.Client(base_url=probe.GATEWAY, transport=httpx.MockTransport(reply)) as client:
            probe.tool_probe(client, config)
        self.assertEqual(calls, 2)
