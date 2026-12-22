"""合成材料在多轮追加后保持原名、批次边界和可追溯引证。"""

import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.tests.test_append_build import AppendHTTPFixture
from backend.tests.test_public_build import _Model
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, ToolCall, Usage
from backend.tests.test_one_entry import create_fixture_app


class AppendModel(_Model):
    def __init__(self) -> None:
        super().__init__()
        self.plans: list[list[str]] = []
        self.append_requests: list[tuple[str, str]] = []

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        task = json.loads(str(request.messages[1]["content"]))
        if request.role == "builder":
            self.plans.append([item["batch_id"] for item in task["batches"]])
        if "维护范围" not in task:
            async for reply in super().receive(request):
                yield reply
            return
        outputs = [json.loads(str(item["content"])) for item in request.messages if item["role"] == "tool"]
        if outputs:
            assert outputs[-1]["ok"], outputs[-1]
        batch = task.get("原文目录", "")
        if not outputs:
            self.append_requests.append((request.role, batch))
        if request.role in ("extractor", "analyzer"):
            commands = [
                ("read", {"file_path": "wiki/_schema.md"}),
                ("glob", {"path": batch, "pattern": "*.txt"}),
                ("read", {"file_path": "batches/b0001/d0001.txt"}),
            ]
            if len(outputs) >= 2:
                paths = outputs[1]["data"]["file_paths"]
                docs = [path.rsplit("/", 1)[-1] for path in paths]
                commands.extend(("read", {"file_path": path}) for path in paths)
                commands.append(("finish", {"result": {"documents_filed": docs} if request.role == "extractor" else {}}))
        elif request.role == "organizer":
            commands = [
                ("read", {"file_path": "wiki/_index.md"}),
                ("finish", {"result": {"index_entries": 3, "changes": "核对原有索引。"}}),
            ]
        else:
            raise AssertionError(request.role)
        name, arguments = commands[len(outputs)]
        self.calls += 1
        yield ModelReply(calls=(ToolCall(f"append-{self.calls}", name, json.dumps(arguments)),),
                         usage=Usage(120, 28, None))


class AppendAcceptanceTests(AppendHTTPFixture):
    def test_multiple_same_names_and_later_round_keep_source_identity(self) -> None:
        model = AppendModel()
        with (
            TemporaryDirectory() as directory,
            patch("backend.wiki.main.application_connection", return_value=None),
            patch("os.fsync", return_value=None),
            patch("backend.wiki.main.ApplicationModel", return_value=model),
            TestClient(create_fixture_app(data_dir=Path(directory), sample_root=Path(directory) / "unused")) as client,
        ):
            base, _ = self.done(client, self.post(client, "base", "合成通知.md"))
            conflict = self.post(client, "append", "合成通知.md", "合成通知.md", base=base)
            self.assertEqual(conflict.status_code, 409, conflict.text)
            self.assertEqual(conflict.json()["code"], "SAME_NAME_CONFLICT")
            self.assertEqual(len(conflict.json()["items"]), 3)
            result = self.post(client, "append", "合成通知.md", "合成通知.md", base=base, same=True)
            candidate, detail = self.done(client, result)
            self.assertEqual(result.json()["new_count"], 2)
            self.assertEqual(model.plans, [["b0001"], ["b0002"]])
            self.assertEqual([(doc["doc_id"], doc["name"]) for doc in detail["documents"]],
                             [(doc, "合成通知.md") for doc in ("d0001", "d0002", "d0003")])
            prefix = f"/api/v1/runs/{candidate}"
            self.assertEqual(client.get(prefix + "/changes").json()["added_doc_ids"], ["d0002", "d0003"])
            self.assertEqual(client.get("/api/v1/libraries").json()[0]["current_run_id"], base)
            enabled = client.patch("/api/v1/libraries/default",
                                   json={"current_run_id": candidate, "expected_current_run_id": base})
            self.assertEqual(enabled.status_code, 200, enabled.text)
            self.assertEqual(self.post(client, "append", "合成通知.md", "合成通知.md", base=base,
                                      same=True).json()["run_id"], candidate)
            final, third = self.done(client, self.post(client, "round-two", "另份说明.md", base=candidate))
            self.assertEqual(model.plans[-1], ["b0003"])
            self.assertEqual(third["report"]["append"]["inherited_doc_ids"], ["d0001", "d0002", "d0003"])
            materials = client.get(f"/api/v1/runs/{final}/documents").json()["documents"]
            self.assertEqual([(item["doc_id"], item["name"]) for item in materials],
                             [("d0001", "合成通知.md"), ("d0002", "合成通知.md"), ("d0003", "合成通知.md"),
                              ("d0004", "另份说明.md")])
            for material in materials:
                doc = material["doc_id"]
                self.assertEqual(client.get(f"/api/v1/runs/{final}/citations/{doc}-c0001").status_code, 200)
