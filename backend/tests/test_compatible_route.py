"""用合成配置核对兼容渠道、公开标签和专用网页装配。"""

import os
import subprocess
import sys
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.tests.test_one_entry import create_fixture_app
from backend.wiki import main, model_route
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.loop import ToolLoop


class CompatibleRouteTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory())).resolve()
        self.env = self.root / ".env"

    def test_key_only_uses_beijing_defaults(self) -> None:
        expected = ("qwen-plus", "https://dashscope.aliyuncs.com/compatible-mode/v1", "synthetic-qwen-key")
        self.assertIsNone(model_route._compatible_route(self.env, {"DEEPSEEK_API_KEY": "historical-key"}))
        for name in ("LLM_API_KEY", "DASHSCOPE_API_KEY"):
            with self.subTest(name=name):
                self.assertEqual(model_route._compatible_route(self.env, {name: "synthetic-qwen-key"}), expected)
        self.env.write_text('LLM_MODEL=\nLLM_BASE_URL=\nDASHSCOPE_API_KEY="synthetic-qwen-key"\n', encoding="utf-8-sig")
        self.assertEqual(model_route._compatible_route(self.env, {}), expected)

    def test_custom_address_requires_its_own_key_or_loopback(self) -> None:
        endpoint = "https://models.example.invalid/openai/v1/"
        self.env.write_text("LLM_API_KEY=synthetic-file-key\nDEEPSEEK_API_KEY=historical-key\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            model_route._compatible_route(self.env, {"LLM_BASE_URL": endpoint, "DASHSCOPE_API_KEY": "qwen-key"})
        self.assertEqual(model_route._compatible_route(self.env, {
            "LLM_MODEL": "provider/model-v2", "LLM_BASE_URL": endpoint, "LLM_API_KEY": "synthetic-route-key",
        }), ("provider/model-v2", endpoint.rstrip("/"), "synthetic-route-key"))
        self.assertEqual(model_route._compatible_route(self.env, {
            "LLM_MODEL": "local-model", "LLM_BASE_URL": "http://[::1]:9090/", "DASHSCOPE_API_KEY": "qwen-key",
        }), ("local-model", "http://[::1]:9090/v1", None))
        self.env.write_text(f"LLM_BASE_URL={endpoint}\nLLM_API_KEY=synthetic-file-key\n", encoding="utf-8")
        self.assertEqual(model_route._compatible_route(self.env, {}),
                         ("qwen-plus", endpoint.rstrip("/"), "synthetic-file-key"))

    def test_endpoint_override_never_reuses_another_destination_key(self) -> None:
        file_config = "LLM_BASE_URL=https://models.example.invalid/v1\nLLM_API_KEY=synthetic-custom-key\n"
        for url in (model_route.DASHSCOPE_BASE_URL, "", "https://DASHSCOPE.aliyuncs.com:443/compatible-mode/"):
            with self.subTest(url=url):
                self.env.write_text(file_config, encoding="utf-8")
                with self.assertRaises(ValueError):
                    model_route._compatible_route(self.env, {"LLM_BASE_URL": url})
                self.assertEqual(model_route._compatible_route(self.env, {
                    "LLM_BASE_URL": url, "DASHSCOPE_API_KEY": "synthetic-process-dashscope-key",
                }), ("qwen-plus", model_route.DASHSCOPE_BASE_URL, "synthetic-process-dashscope-key"))
                self.env.write_text(file_config + "DASHSCOPE_API_KEY=synthetic-file-dashscope-key\n", encoding="utf-8")
                self.assertEqual(model_route._compatible_route(self.env, {"LLM_BASE_URL": url}),
                                 ("qwen-plus", model_route.DASHSCOPE_BASE_URL, "synthetic-file-dashscope-key"))
                self.assertEqual(model_route._compatible_route(self.env, {
                    "LLM_BASE_URL": url, "LLM_API_KEY": "synthetic-process-generic-key",
                }), ("qwen-plus", model_route.DASHSCOPE_BASE_URL, "synthetic-process-generic-key"))
        self.env.write_text("LLM_BASE_URL=https://DASHSCOPE.aliyuncs.com:443/compatible-mode/\n"
                            "LLM_API_KEY=synthetic-same-target-key\n", encoding="utf-8")
        self.assertEqual(model_route._compatible_route(self.env, {"LLM_BASE_URL": model_route.DASHSCOPE_BASE_URL}),
                         ("qwen-plus", model_route.DASHSCOPE_BASE_URL, "synthetic-same-target-key"))

        self.env.write_text("LLM_BASE_URL=https://models.example.invalid/v1\n", encoding="utf-8")
        with self.assertRaises(ValueError):
            model_route._compatible_route(self.env, {"LLM_BASE_URL": ""})

    def test_invalid_route_never_falls_back_or_exposes_input(self) -> None:
        for override in (
            {"LLM_MODEL": "unconfigured-model"},
            {"LLM_BASE_URL": "https://example.invalid/"},
            {"LLM_BASE_URL": "http://example.invalid/", "LLM_API_KEY": "synthetic-key"},
            {"LLM_BASE_URL": "https://synthetic-key@example.invalid/"},
            {"LLM_BASE_URL": "https://example.invalid/?token=synthetic-key"},
            {"LLM_BASE_URL": "http://[::1]example.invalid/v1"},
            {"LLM_BASE_URL": "https://example.invalid/gateway/../v1", "LLM_API_KEY": "synthetic-key"},
        ):
            with self.subTest(override=override), self.assertRaises(ValueError) as raised:
                model_route._compatible_route(self.env, override)
            self.assertNotIn("synthetic-key", str(raised.exception))
            self.assertNotIn("example.invalid", str(raised.exception))

    def test_bank_switch_ignores_incompatible_app_configuration(self) -> None:
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c",
             "from backend.wiki import model_route as m; "
             "assert m.BANK_EVAL and m.MAGPIE_MODE and not m.COMPAT_MODE; "
             "assert m.MODEL == m.BANK_MODEL and m.project_key() is None"],
            cwd=model_route.ROOT,
            env={**os.environ, "WIKI_BANK_EVAL": "1", "LLM_BASE_URL": "wrong-synthetic-target",
                 "LLM_API_KEY": "synthetic-key"},
            check=False, capture_output=True, encoding="utf-8", timeout=10,
        )
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_both_apps_use_application_model_and_safe_metadata(self) -> None:
        index = self.root / "index.html"
        index.write_text("<html><head></head></html>", encoding="utf-8")
        private = PrivateWebRoot(self.root / "专用")
        with (
            patch.object(main, "MAGPIE_MODE", False), patch.object(main, "COMPAT_MODE", True),
            patch.object(model_route, "COMPAT_MODE", True),
            patch.object(model_route, "MODEL", "qwen-plus"),
            patch.object(model_route, "BASE_URL", "https://models.example.invalid/compatible/v1"),
            patch.object(main, "INDEX_FILE", index), patch.object(main, "ROUTE_LABEL", '假定地址"<b>'),
            patch.object(main, "ApplicationModel", autospec=True) as model,
            patch.object(main, "ToolLoop", wraps=ToolLoop) as loop,
            patch.object(main, "project_key", return_value="synthetic-key"),
            patch("backend.tests.test_one_entry._open_fixture_funds", side_effect=AssertionError("不应套用旧价格")),
            patch("scripts.bank_channel.PrivateWebChannel", side_effect=AssertionError("不应访问 Magpie")),
        ):
            model.return_value.ready = True
            apps = (
                create_fixture_app(data_dir=self.root / "普通", sample_root=self.root / "空样例"),
                main.create_app(private_web=private),
            )
            for app in apps:
                with TestClient(app, base_url="http://127.0.0.1") as client:
                    response = client.get("/")
                    self.assertEqual(response.status_code, 200)
                    self.assertIn('content="假定地址&quot;&lt;b&gt;"', response.text)
                    self.assertNotIn("synthetic-key", response.text)
                    self.assertIn('name="wiki-model-ready" content="true"', response.text)
            self.assertEqual(model.call_count, 2)
            connections = [call.kwargs["connection"] for call in model.call_args_list]
            self.assertEqual(connections, [model_route.Connection(
                "https://models.example.invalid/compatible/v1/chat/completions", "qwen-plus", "synthetic-key",
            )] * 2)
            self.assertTrue(all("api_key" not in call.kwargs for call in model.call_args_list))
            self.assertEqual([call.kwargs["private_build"] for call in loop.call_args_list], [False, False, True, True])
