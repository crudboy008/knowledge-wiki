"""通过应用内传输检验专用网页上的同名追加及版本切换。"""

from collections.abc import AsyncIterator
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase
from unittest.mock import patch

from fastapi.testclient import TestClient
from httpx2 import Response

from backend.tests import test_withdrawal as fixture
from backend.wiki.main import create_app
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.protocol import ModelReply, ModelRequest

_RUNS = "/api/v1/runs"
_LIBRARY = "/api/v1/libraries/default"
_NAME = "星桥办理说明.md"
_OLD = "星桥在北厅办理登记。"
_NEW = "星桥另开南厅办理窗口。"


class _OfflineChannel(fixture._AppendFixture):
    """复用正常的合成模型脚本，另外记录维护角色收到的原文回填。"""

    def __init__(self) -> None:
        super().__init__()
        self.maintenance_prompts: dict[str, str] = {}
        self.raw_reads: list[tuple[str, str, dict[str, Any]]] = []

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        task = json.loads(str(request.messages[1]["content"]))
        if request.role in ("extractor", "analyzer") and "维护范围" in task:
            outcomes = [json.loads(str(message["content"])) for message in request.messages
                        if message["role"] == "tool"]
            if not outcomes:
                self.maintenance_prompts[request.role] = str(request.messages[0]["content"])
            elif len(outcomes) == 2:
                self.raw_reads.append((request.role, task["原文目录"], outcomes[-1]))
        async for reply in super().receive(request):
            yield reply


class PrivateMaintenanceTests(TestCase):
    def _submit(self, client: TestClient, key: str, body: str, **selection: str) -> Response:
        return client.post(
            _RUNS, data={"confirmed": "true", **selection},
            files=[("files", (_NAME, body.encode(), "text/markdown"))],
            headers={"Idempotency-Key": key, "X-Library-Id": "default"},
        )

    def _switch(self, client: TestClient, key: str, before: str, after: str) -> None:
        switched = client.patch(
            _LIBRARY, json={"current_run_id": after, "expected_current_run_id": before},
            headers={"Idempotency-Key": key},
        )
        self.assertEqual(switched.status_code, 200, switched.text)
        self.assertEqual(switched.json()["current_run_id"], after)
        self.assertEqual(client.get("/api/v1/libraries").json()[0]["current_run_id"], after)

    def test_same_name_append_reads_new_material_and_supports_version_rollback(self) -> None:
        model = _OfflineChannel()
        wait_for_run = fixture.AppendHTTPFixture().done
        with TemporaryDirectory() as directory:
            root = PrivateWebRoot(Path(directory).resolve())
            with (
                patch("backend.wiki.main.application_connection", return_value=None),
                patch("backend.wiki.main.ApplicationModel", return_value=model) as channel,
                TestClient(create_app(private_web=root), base_url="http://127.0.0.1") as client,
            ):
                channel.assert_called_once()
                self.assertEqual(channel.call_args.kwargs["concurrency"], root.concurrency)
                base, original = wait_for_run(client, self._submit(client, "base", _OLD))
                self.assertEqual(original["run"]["status"], "ready", original["report"])

                calls = model.calls
                denied = client.post(
                    f"{_LIBRARY}/source-withdrawals",
                    json={"base_run_id": base, "doc_id": "d0001", "confirmed": True},
                    headers={"Idempotency-Key": "withdraw-last"},
                )
                self.assertEqual(denied.status_code, 409, denied.text)
                self.assertIn("最后一份原件不能撤回", denied.json()["message"])
                selection = {"operation": "append", "base_run_id": base}
                conflict = self._submit(client, "append", _NEW, **selection)
                self.assertEqual(conflict.status_code, 409, conflict.text)
                self.assertEqual(conflict.json()["code"], "SAME_NAME_CONFLICT")
                self.assertEqual(conflict.json()["items"], [f"{_NAME}（已有 d0001）", f"{_NAME}（新增第 1 项）"])
                self.assertEqual(model.calls, calls)
                self.assertEqual(len(client.get(_RUNS).json()), 1)

                accepted = self._submit(client, "append", _NEW, **selection, allow_same_name="true")
                candidate, detail = wait_for_run(client, accepted)
                self.assertEqual(detail["run"]["status"], "ready", detail["report"])
                batch = "b0002"
                self.assertEqual(model.plans, [("b0001",), (batch,)])
                self.assertEqual(
                    [(role, folder) for role, folder, _ in model.raw_reads],
                    [("extractor", f"batches/{batch}/"), ("analyzer", f"batches/{batch}/")],
                )
                for role, _, outcome in model.raw_reads:
                    with self.subTest(role=role):
                        self.assertTrue(outcome["ok"], outcome)
                        raw = outcome["data"]
                        self.assertEqual(raw["file_path"], f"batches/{batch}/d0002.txt")
                        self.assertIn(_NEW, "\n".join(raw["lines"]))
                        self.assertNotIn(_OLD, "\n".join(raw["lines"]))
                self.assertIn("你负责根据本批源文档构建供查阅的中文知识库", model.maintenance_prompts["extractor"])
                self.assertIn("资料使用者应当关注的每一项风险信号", model.maintenance_prompts["analyzer"])

                view = client.get(f"{_RUNS}/{candidate}/changes")
                self.assertEqual(view.status_code, 200, view.text)
                self.assertEqual(view.json()["status"], "candidate")
                self.assertEqual(view.json()["added_doc_ids"], ["d0002"])
                self.assertEqual([(doc["doc_id"], doc["name"]) for doc in detail["documents"]],
                                 [("d0001", _NAME), ("d0002", _NAME)])
                self.assertEqual(client.get("/api/v1/libraries").json()[0]["current_run_id"], base)

                self._switch(client, "enable", base, candidate)
                for version, doc, line in ((candidate, "d0001", _OLD), (candidate, "d0002", _NEW)):
                    citation = client.get(f"{_RUNS}/{version}/citations/{doc}-c0001")
                    self.assertEqual(citation.status_code, 200, citation.text)
                    self.assertEqual(citation.json()["doc_id"], doc)
                    self.assertEqual(citation.json()["zh"]["excerpt"], line)
                self._switch(client, "rollback", candidate, base)
                self.assertEqual(client.get(f"{_RUNS}/{base}/citations/d0002-c0001").status_code, 404)
                self.assertEqual(client.get(f"{_RUNS}/{candidate}/changes").json()["status"], "historical")
