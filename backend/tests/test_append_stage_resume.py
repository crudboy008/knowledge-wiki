"""用临时合成库核对增量构建在三个后段的预览及续接。"""

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.tests.test_append_acceptance import AppendModel
from backend.tests.test_append_build import AppendHTTPFixture
from backend.wiki.application.build_ports import StageTask
from backend.wiki.main import create_app
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.archive import current_request, record_transport
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, RuntimeFailure, ToolCall, Usage


_FIRST = "batches/b0002/"
_SECOND = "batches/b0003/"
_HEADERS = {"X-Library-Id": "default"}
_API = "/api/v1/runs"


class InterruptedAppendModel(AppendModel):
    def __init__(self, boundary: str, batch: str) -> None:
        super().__init__()
        self.boundary = boundary
        self.failed_batch = batch
        self.interrupt = True
        self.failures = 0
        self.dispatches: list[tuple[str, str]] = []

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        task = json.loads(str(request.messages[1]["content"]))
        batch = task.get("原文目录", "")
        outputs = [json.loads(str(item["content"])) for item in request.messages if item["role"] == "tool"]
        if not outputs:
            self.dispatches.append((request.role, batch))
        append = "维护范围" in task
        if append and self.interrupt and (request.role, batch) == (self.boundary, self.failed_batch):
            physical = current_request.get()
            assert physical is not None
            self.failures += 1
            record_transport("渠道确认回执", state="上游终态已核实", channel_request=physical.request_key,
                             receipt={"route_id": 701 + self.failures, "status": 503, "in": 0, "out": 0})
            raise RuntimeFailure("CHANNEL_STOPPED")
        question = "wiki/open_questions/questions-d0002.md"
        commands = []
        if append and request.role == "resolver":
            commands = [
                ("read", {"file_path": question}),
                ("read", {"file_path": "wiki/entities/star.md"}),
            ]
            if len(outputs) >= 2:
                lookup = outputs[1]["data"]["lookup_id"]
                raw = outputs[0]["data"]["lines"][0]
                resolved = raw.replace("状态：待解决", "状态：已解决", 1) + (
                    f" | 说明：已核实登记 | 回链：[[star]] | 依据行：7 | 处置依据：[d0001-c0001] | 查读：{lookup}"
                )
                commands.extend([
                    ("edit", {"file_path": question, "old_string": raw, "new_string": resolved}),
                    ("finish", {"result": {"resolved": 1, "unresolvable": 0, "still_open": 0}}),
                ])
        elif (append and request.role == "extractor" and batch == _FIRST
              and self.boundary == "resolver" and len(outputs) >= 4):
            commands = [
                ("write", {"file_path": question, "content": "- 是否登记？ | 核对登记记录 | [d0002-c0001]"}),
                ("read", {"file_path": question}),
                ("finish", {"result": {"documents_filed": ["d0002.txt"], "memories_written": [question]}}),
            ]
        elif append and request.role == "organizer" and self.boundary == "resolver":
            index_path = "wiki/_index.md"
            anchor = "- [[_schema]] — 规范"
            commands = [
                ("read", {"file_path": index_path}),
                ("edit", {"file_path": index_path, "old_string": anchor,
                          "new_string": anchor + "\n- [[questions-d0002]] — 登记查证"}),
                ("read", {"file_path": index_path}),
                ("finish", {"result": {"index_entries": 4}}),
            ]
        if commands:
            assert not outputs or outputs[-1]["ok"], outputs[-1]
            index = len(outputs) - 4 if request.role == "extractor" else len(outputs)
            tool, args = commands[index]
            self.calls += 1
            yield ModelReply(calls=(ToolCall(f"append-{self.calls}", tool, json.dumps(args)),),
                             usage=Usage(120, 28, None))
            return
        async for reply in super().receive(request):
            yield reply


class AppendStageResumeTests(AppendHTTPFixture):
    def test_resume_at_review_reuses_successful_batch(self) -> None:
        self.exercise("analyzer", _SECOND, 1, [("analyzer", _SECOND), ("organizer", "batches/")])

    def test_resume_at_organization_reuses_all_checks(self) -> None:
        self.exercise("organizer", "batches/", 0, [("organizer", "batches/")])

    def test_resume_at_resolution_reuses_extraction(self) -> None:
        self.exercise("resolver", "batches/", 2,
                      [("resolver", "batches/"), ("analyzer", _FIRST), ("analyzer", _SECOND), ("organizer", "batches/")])

    def exercise(self, boundary: str, batch: str, pending_checks: int,
                 resumed_dispatches: list[tuple[str, str]]) -> None:
        model = InterruptedAppendModel(boundary, batch)
        first_checked = asyncio.Event()
        original = KnowledgeWorker.execute

        async def ordered_checks(worker: KnowledgeWorker, stage: StageTask, stop: asyncio.Event) -> None:
            if boundary == "analyzer" and model.interrupt and stage.agent == "analyzer" and stage.batch == "b0003":
                await asyncio.wait_for(first_checked.wait(), timeout=20)
            await original(worker, stage, stop)
            if stage.agent == "analyzer" and stage.batch == "b0002":
                first_checked.set()

        root = PrivateWebRoot(Path(self.enterContext(TemporaryDirectory())).resolve() / "合成", batch_chars=14)
        self.enterContext(patch("backend.wiki.main.application_connection", return_value=None))
        self.enterContext(patch("backend.wiki.main.ApplicationModel", return_value=model))
        self.enterContext(patch("os.fsync", return_value=None))
        with patch.object(KnowledgeWorker, "execute", ordered_checks), TestClient(
            create_app(private_web=root), base_url="http://127.0.0.1",
        ) as client:
            base, _ = self.done(client, self.post(client, "base", "在用资料.md"))
            failed, before = self.done(client, self.post(client, "append", "新增甲.md", "新增乙.md", base=base), "failed")
            self.assertGreater(model.failures, 0, (model.dispatches, before["report"]["failures"]))
            row = client.get("/api/v1/libraries").json()[0]
            self.assertEqual((row["current_run_id"], row["candidate_run_ids"]), (base, []))

        model.interrupt = False
        model.dispatches.clear()
        with TestClient(create_app(private_web=root), base_url="http://127.0.0.1") as client:
            url = f"{_API}/{failed}"
            response = client.get(url + "/resume-preview", headers=_HEADERS)
            self.assertEqual(response.status_code, 200, response.text)
            preview = response.json()
            self.assertTrue(preview["eligible"], preview)
            self.assertEqual(preview["resume_stage"], "resolver")
            self.assertEqual(preview["reused_batches"], 2)
            self.assertEqual(preview["pending_checks"], pending_checks)
            if boundary == "resolver":
                self.assertEqual(preview["frozen_issues"], 1)
            else:
                self.assertEqual(preview["restart_stages"], [role for role, _ in resumed_dispatches])
            self.assertEqual(model.dispatches, [])

            ack = client.post(_API, headers={**_HEADERS, "Idempotency-Key": "resume"},
                              files={"resume_run_id": (None, failed)}, data={
                                  "confirmed": "true", "resume_stage": preview["resume_stage"],
                                  "preview_digest": preview["preview_digest"],
                              })
            resumed, detail = self.done(client, ack)
            self.assertNotEqual(resumed, failed)
            self.assertCountEqual(model.dispatches, resumed_dispatches)
            self.assertEqual(detail["run"]["base_run_id"], base)
            self.assertEqual(detail["report"]["append"]["new_doc_ids"], ["d0002", "d0003"])
            self.assertEqual([(doc["doc_id"], doc["name"]) for doc in detail["documents"]],
                             [("d0001", "在用资料.md"), ("d0002", "新增甲.md"), ("d0003", "新增乙.md")])
            self.assertEqual(client.get(url).json()["run"], before["run"])
            row = client.get("/api/v1/libraries").json()[0]
            self.assertEqual((row["current_run_id"], row["candidate_run_ids"]), (base, [resumed]))
