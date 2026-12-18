"""验证项目密钥隔离及无凭据时的只读能力。"""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.wiki.main import create_app
from backend.wiki.model_route import LEGACY_MODEL, MAGPIE_FLASH_MODEL, MODEL_CONFIG_PATH, OFFICIAL_MODEL, project_key, selected_model
from backend.wiki.runtime import gateway


class ModelRouteTests(TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        config = Path(directory) / "官方测试配置.yaml"
        config.write_text(MODEL_CONFIG_PATH.read_text(encoding="utf-8").replace(
            f"model: {selected_model(MODEL_CONFIG_PATH)}", f"model: {OFFICIAL_MODEL}", 1,
        ), encoding="utf-8")
        self.enterContext(patch("backend.wiki.model_route.MODEL", OFFICIAL_MODEL))
        self.enterContext(patch.object(gateway, "MODEL", OFFICIAL_MODEL))
        self.enterContext(patch.object(gateway, "_CONFIG_PATH", config))

    def test_local_key_only_and_closed_selection(self) -> None:
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"DEEPSEEK_API_KEY": "global-test"}):
            path = Path(temp) / ".env"
            self.assertIsNone(project_key(path))
            for content in ("DEEPSEEK_API_KEY=", "DEEPSEEK_API_KEY=a\nDEEPSEEK_API_KEY=b", "OTHER_KEY=a"):
                path.write_text(content, encoding="utf-8")
                self.assertIsNone(project_key(path))
            path.write_text('DEEPSEEK_API_KEY="test-key"', encoding="utf-8-sig")
            self.assertEqual(project_key(path), "test-key")
            for model in (LEGACY_MODEL, MAGPIE_FLASH_MODEL):
                with patch("backend.wiki.model_route.MODEL", model):
                    self.assertIsNone(project_key(path))
            path.write_text("model: unknown", encoding="utf-8")
            with self.assertRaises(ValueError):
                selected_model(path)

    def test_missing_key_denies_before_reserving_work(self) -> None:
        with TemporaryDirectory() as temp, patch("backend.wiki.main.project_key", return_value=None):
            root = Path(temp)
            with TestClient(create_app(data_dir=root, sample_root=root / "absent")) as client:
                path = "/api/v1/runs"
                headers = {"Idempotency-Key": "offline"}
                initial = client.get(path)
                self.assertEqual(initial.status_code, 200)
                build = client.post(path, headers=headers, data={"confirmed": "true"},
                                    files={"files": ("公告.txt", "交易每股八元。".encode())})
                turns = "/api/v1/chats/demo/turns"
                ask = client.post(turns, headers=headers, json={"question": "每股多少钱？"})
                compare = client.post(turns + "/1/compare", headers=headers)
                for response in (build, ask, compare):
                    self.assertEqual(response.status_code, 403, response.text)
                    self.assertIn("官方密钥", response.text)
                self.assertEqual(initial.json(), client.get(path).json())
                self.assertFalse(list((root / "runs").glob("r-*")))

    def test_html_only_exposes_channel_and_presence(self) -> None:
        with TemporaryDirectory() as temp:
            root = Path(temp)
            index = root / "index.html"
            index.write_text("<html><head></head></html>", encoding="utf-8")
            label = "DeepSeek 官方 API · DeepSeek V4.1 Flash"
            for key, ready in ((None, "false"), ("local-test-secret", "true")):
                with patch("backend.wiki.main.INDEX_FILE", index), patch(
                    "backend.wiki.main.project_key", return_value=key,
                ), patch("backend.wiki.main.ROUTE_LABEL", label), TestClient(
                    create_app(data_dir=root, sample_root=root / "absent"),
                ) as client:
                    page = client.get("/")
                    self.assertEqual(page.headers["cache-control"], "no-store")
                    self.assertIn(f'content="{label}"', page.text)
                    self.assertIn(f'name="wiki-model-ready" content="{ready}"', page.text)
                    self.assertNotIn("local-test-secret", page.text)
