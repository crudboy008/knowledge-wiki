"""验证项目密钥隔离及无凭据时的只读能力。"""

import os
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.tests.test_one_entry import create_fixture_app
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
            app = create_fixture_app(data_dir=root, sample_root=root / "absent")
            with TestClient(app) as client:
                path = "/api/v1/runs"
                headers = {"Idempotency-Key": "offline", "X-Wiki-Instance": app.state.wiki_instance}
                initial = client.get(path)
                self.assertEqual(initial.status_code, 200)
                build = client.post(path, headers=headers, data={"confirmed": "true"},
                                    files={"files": ("公告.txt", "交易每股八元。".encode())})
                turns = "/api/v1/chats/demo/turns"
                ask = client.post(turns, headers=headers, json={"question": "每股多少钱？"})
                compare = client.post(turns + "/1/compare", headers=headers)
                for response in (build, ask):
                    self.assertEqual(response.status_code, 403, response.text)
                    self.assertIn("官方密钥", response.text)
                self.assertEqual(compare.status_code, 404, compare.text)
                self.assertEqual(compare.json()["code"], "CHAT_NOT_FOUND")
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
                ), patch("backend.wiki.main.ROUTE_LABEL", label):
                    app = create_fixture_app(data_dir=root, sample_root=root / "absent")
                    with TestClient(app) as client:
                        page = client.get("/")
                    self.assertEqual(page.headers["cache-control"], "no-store")
                    self.assertIn(f'content="{label}"', page.text)
                    self.assertIn(f'name="wiki-model-ready" content="{ready}"', page.text)
                    self.assertNotIn("local-test-secret", page.text)
                    instance = app.state.wiki_instance
                    self.assertIn(f'name="wiki-instance" content="{instance}"', page.text)

    def test_reentering_app_lifespan_rejects_stale_chat_posts(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.enterContext(patch("backend.wiki.main.project_key", return_value=None))
        app = create_fixture_app(data_dir=root, sample_root=root / "absent")
        with TestClient(app):
            old_instance = app.state.wiki_instance
        with TestClient(app) as client:
            self.assertNotEqual(old_instance, app.state.wiki_instance)
            stale = {"Idempotency-Key": "same-action", "X-Wiki-Instance": old_instance}
            chat = "/api/v1/chats"
            turn = f"{chat}/old-chat/turns"
            payload = {"run_id": "r-" + "0" * 32}
            responses = (
                client.post(chat, headers=stale, json=payload),
                client.post(turn, headers=stale, json={"question": "合成问题"}),
                client.post(turn + "/1/compare", headers=stale),
                client.post(turn + "/1/stop", headers=stale, params={"stream_id": "old-stream"}),
            )
            for response in responses:
                self.assertEqual(response.status_code, 409, response.text)
                self.assertEqual(response.json()["code"], "STATE_CHANGED")
            current = {**stale, "X-Wiki-Instance": app.state.wiki_instance}
            self.assertEqual(client.post(chat, headers=current, json=payload).status_code, 404)

    def test_destination_binds_endpoint_and_model_but_allows_credential_rotation(self) -> None:
        from dataclasses import replace

        from backend.wiki.model_route import Connection

        one = Connection("https://model.example.test/v1/chat/completions", OFFICIAL_MODEL, "key-one")
        self.assertEqual(one.destination_digest, replace(one, api_key="key-two").destination_digest)
        self.assertNotIn("key-one", repr(one))
        for change in (
            replace(one, endpoint="https://model.example.test:8443/v1/chat/completions"),
            replace(one, endpoint="https://model.example.test/second/v1/chat/completions"),
            replace(one, model="other-model"),
        ):
            self.assertNotEqual(one.destination_digest, change.destination_digest)
