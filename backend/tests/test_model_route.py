"""验证项目密钥隔离及无凭据时的只读能力。"""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.wiki.main import create_app
from backend.wiki.model_route import MODEL, OFFICIAL_MODEL, ROUTE_LABEL, project_key, selected_model


class ModelRouteTests(TestCase):
    def test_local_key_only_and_closed_selection(self) -> None:
        self.assertEqual(MODEL, OFFICIAL_MODEL)
        with TemporaryDirectory() as temp, patch.dict(os.environ, {"DEEPSEEK_API_KEY": "global-test"}):
            path = Path(temp) / ".env"
            self.assertIsNone(project_key(path))
            for content in ("DEEPSEEK_API_KEY=", "DEEPSEEK_API_KEY=a\nDEEPSEEK_API_KEY=b", "OTHER_KEY=a"):
                path.write_text(content, encoding="utf-8")
                self.assertIsNone(project_key(path))
            path.write_text('DEEPSEEK_API_KEY="test-key"', encoding="utf-8-sig")
            self.assertEqual(project_key(path), "test-key")
            with patch("backend.wiki.model_route.MODEL", "opencode-go/deepseek-v4-pro"):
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
                ask = client.post(turns, headers=headers, json={"question": "每股多少钱？", "confirmed": True})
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
            for key, ready in ((None, "false"), ("local-test-secret", "true")):
                with patch("backend.wiki.main.INDEX_FILE", index), patch(
                    "backend.wiki.main.project_key", return_value=key,
                ), TestClient(create_app(data_dir=root, sample_root=root / "absent")) as client:
                    page = client.get("/")
                    self.assertEqual(page.headers["cache-control"], "no-store")
                    self.assertIn(f'content="{ROUTE_LABEL}"', page.text)
                    self.assertIn(f'name="wiki-model-ready" content="{ready}"', page.text)
                    self.assertNotIn("local-test-secret", page.text)
