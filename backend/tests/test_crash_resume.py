"""在一次性子进程内用合成模型实测硬退出，父进程通过正常网页入口恢复。"""
import json
import os
import sqlite3
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import closing, contextmanager
from unittest.mock import patch

from fastapi.testclient import TestClient
from backend.tests.test_resolver_resume import Offline
from backend.wiki.application.build_ports import Progress
from backend.wiki.application.build_records import RecordSink
from backend.wiki.domain.materials import PreparedRun
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki import main as wiki_main
from backend.wiki.model_route import Connection
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.protocol import (
    ModelReply, ModelRequest, RejectedModelReply, RetryableTransport, RuntimeFailure, Usage,
)

API = "/api/v1/runs"
HEADERS = {"X-Library-Id": "default"}


_TEST_CONNECTION = Connection("http://127.0.0.1:1/v1/chat/completions", "synthetic-offline", None, require_key=False)


class CrashModel(Offline):
    destination_digest = _TEST_CONNECTION.destination_digest

    def __init__(self, *, exit_after_planning_send: bool = False) -> None:
        super().__init__()
        self.exit_after_planning_send = exit_after_planning_send

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        if request.role == "builder" and self.exit_after_planning_send:
            os._exit(73)
        try:
            async for reply in super().receive(request):
                yield reply
        except RuntimeFailure as error:
            if error.code != "CHANNEL_STOPPED":
                raise
            raise RetryableTransport(retry_after=0) from None


@contextmanager
def offline_model(model: CrashModel) -> Iterator[None]:
    with patch.object(wiki_main, "application_connection", return_value=_TEST_CONNECTION), patch.object(
        wiki_main, "ApplicationModel", return_value=model,
    ):
        yield


def crash(root: Path, boundary: str) -> None:
    model = CrashModel(exit_after_planning_send=boundary == "planner-send")
    successor = boundary == "successor-analyzer-display"
    model.stop = successor
    persist = BuildRepository.progress
    records = BuildRepository.records

    def exit_on_event(repo: BuildRepository, run: PreparedRun, event: Progress) -> str | None:
        if boundary.endswith("analyzer-display") and event.agent == "analyzer" and event.batch_state == "succeeded":
            os._exit(73)
        receipt = persist(repo, run, event)
        if event.agent == boundary and (boundary != "extractor" or event.batch_state == "succeeded"):
            os._exit(73)
        return receipt

    def exit_on_record(repo: BuildRepository, run_id: str) -> RecordSink:
        sink = records(repo, run_id)

        def record(kind: str, data: dict[str, object]) -> None:
            sink(kind, data)
            if boundary == "analyzer-proof" and kind == "核查提交依据":
                os._exit(73)

        return record

    with offline_model(model), patch.object(
        BuildRepository, "progress", exit_on_event
    ), patch.object(BuildRepository, "records", exit_on_record), TestClient(
        wiki_main.create_app(private_web=PrivateWebRoot(root)), base_url="http://127.0.0.1"
    ) as client:
        reply = client.post(API, headers={"Idempotency-Key": "first"}, data={"confirmed": "true"},
                            files={"files": ("合成声明.md", "星桥已实施登记。".encode(), "text/markdown")})
        source = reply.json()["run_id"]
        client.get(API + "/" + source + "/events")
        if successor:
            model.stop = False
            preview = client.get(f"{API}/{source}/resume-preview", headers=HEADERS).json()
            resumed = client.post(API, headers={**HEADERS, "Idempotency-Key": "first-resume"},
                                  files={"resume_run_id": (None, source)}, data={
                                      "confirmed": "true", "resume_stage": "resolver",
                                      "preview_digest": preview["preview_digest"],
                                      "extra_rounds": preview["extra_rounds"],
                                  })
            client.get(f"{API}/{resumed.json()['run_id']}/events")


class CancelAtBoundaryTests(unittest.TestCase):
    def test_cancel_before_organizer_and_reopen(self) -> None:
        self.exercise("organizer", {"organizer"})

    def test_cancel_before_resolver_and_reopen(self) -> None:
        self.exercise("resolver", {"resolver", "analyzer", "organizer"})

    def test_cancel_after_last_resolution_preserves_all_commits(self) -> None:
        self.exercise("resolved", {"analyzer", "organizer"})

    def exercise(self, boundary: str, expected: set[str]) -> None:
        import asyncio
        from backend.wiki.application.build_ports import StageTask
        from backend.wiki.runtime.knowledge import KnowledgeWorker
        import threading

        root = Path(self.enterContext(TemporaryDirectory())).resolve() / "合成取消"
        model = CrashModel()
        model.stop = False
        persist = BuildRepository.progress
        waiting, release = threading.Event(), threading.Event()

        def paused(repo: BuildRepository, run: PreparedRun, event: Progress) -> str | None:
            receipt = persist(repo, run, event)
            if event.agent == boundary and not waiting.is_set():
                waiting.set()
                if not release.wait(40):
                    raise AssertionError("取消未在测试期限内返回")
            return receipt

        if boundary == "resolved":
            execute = KnowledgeWorker.execute

            async def pause_after_resolution(worker: KnowledgeWorker, stage: StageTask, stop: asyncio.Event) -> None:
                await execute(worker, stage, stop)
                if stage.agent == "resolver" and not waiting.is_set():
                    waiting.set()
                    if not await asyncio.to_thread(release.wait, 40):
                        raise AssertionError("取消未在测试期限内返回")

            self.enterContext(patch.object(KnowledgeWorker, "execute", pause_after_resolution))
        self.enterContext(offline_model(model))
        with patch.object(BuildRepository, "progress", paused), TestClient(
            wiki_main.create_app(private_web=PrivateWebRoot(root)), base_url="http://127.0.0.1"
        ) as client:
            reply = client.post(API, headers={"Idempotency-Key": "original"}, data={"confirmed": "true"},
                                files={"files": ("合成.md", "星桥已实施登记。".encode(), "text/markdown")})
            source = reply.json()["run_id"]
            url = API + "/" + source
            try:
                self.assertTrue(waiting.wait(360))
                ack = client.post(url + "/cancel", headers={**HEADERS, "Idempotency-Key": "cancel"})
                self.assertEqual(ack.status_code, 202)
            finally:
                release.set()
            client.get(url + "/events")
            self.assertEqual(client.get(url).json()["run"]["status"], "cancelled")
            if boundary == "resolved":
                self.assertIn("resolver", model.roles)
                self.assertNotIn("analyzer", model.roles)
            else:
                self.assertNotIn(boundary, model.roles)
        model.roles.clear()
        with TestClient(wiki_main.create_app(private_web=PrivateWebRoot(root)), base_url="http://127.0.0.1") as client:
            info = client.get(url + "/resume-preview", headers=HEADERS).json()
            self.assertTrue(info["eligible"], info)
            if boundary in ("resolver", "resolved"):
                self.assertEqual((info["mode"], info["resume_stage"], info["frozen_issues"]), ("resolver", "resolver", 1))
            else:
                self.assertEqual(set(info["restart_stages"]), expected)
            self.assertEqual(model.roles, [])
            data = {"confirmed": "true", "resume_stage": info["resume_stage"], "preview_digest": info["preview_digest"]}
            reply = client.post(API, headers={**HEADERS, "Idempotency-Key": "resume"}, data=data,
                                files={"resume_run_id": (None, source)})
            self.assertEqual(reply.status_code, 202, reply.text)
            new_url = API + "/" + reply.json()["run_id"]
            client.get(new_url + "/events")
            result = client.get(new_url).json()
            self.assertEqual(result["run"]["status"], "ready", result["report"])
            self.assertEqual(set(model.roles), expected)


class CrashTests(unittest.TestCase):
    def test_resume_replays_historical_read_after_committed_index_edit(self) -> None:
        class InterruptedIndexEdit(CrashModel):
            interrupted = True
            resumed_histories: list[list[dict[str, object]]]

            def __init__(self) -> None:
                super().__init__()
                self.stop = False
                self.resumed_histories = []

            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                if request.role == "organizer":
                    results = [json.loads(str(message["content"])) for message in request.messages
                               if message["role"] == "tool"]
                    if self.interrupted and len(results) == 2:
                        raise RetryableTransport(retry_after=0)
                    if not self.interrupted:
                        self.resumed_histories.append(results)
                async for reply in super().receive(request):
                    yield reply

        root = Path(self.enterContext(TemporaryDirectory())).resolve() / "read-edit-replay"
        model = InterruptedIndexEdit()
        with offline_model(model), TestClient(
            wiki_main.create_app(private_web=PrivateWebRoot(root)), base_url="http://127.0.0.1",
        ) as client:
            submitted = client.post(API, headers={"Idempotency-Key": "first"}, data={"confirmed": "true"},
                                    files={"files": ("合成.md", "星桥已实施登记。".encode(), "text/markdown")})
            self.assertEqual(submitted.status_code, 202, submitted.text)
            source = submitted.json()["run_id"]
            url = f"{API}/{source}"
            client.get(url + "/events")
            self.assertIn(client.get(url).json()["run"]["status"], ("failed", "incomplete"))
            info = client.get(f"{url}/resume-preview", headers=HEADERS).json()
            self.assertTrue(info["eligible"], info)
            self.assertEqual(len(info["extra_rounds"]), 1, info)
            model.interrupted = False
            accepted = client.post(API, headers={**HEADERS, "Idempotency-Key": "resume"}, data={
                "confirmed": "true", "resume_stage": info["resume_stage"], "preview_digest": info["preview_digest"],
                "extra_rounds": info["extra_rounds"],
            }, files={"resume_run_id": (None, source)})
            self.assertEqual(accepted.status_code, 202, accepted.text)
            successor = accepted.json()["run_id"]
            client.get(f"{API}/{successor}/events")
            result = client.get(f"{API}/{successor}").json()
            self.assertEqual(result["run"]["status"], "ready", result["report"])
        first = model.resumed_histories[0]
        self.assertEqual(len(first), 2)
        self.assertNotIn("办理事项", json.dumps(first[0], ensure_ascii=False))
        self.assertTrue(first[1]["ok"])
        with closing(sqlite3.connect(root / "data" / "knowledge.sqlite")) as database:
            edits, = database.execute(
                "SELECT COUNT(*) FROM build_tool_receipts t JOIN model_rounds r USING(round_id) "
                "WHERE json_extract(r.step,'$[0]')='organizer' AND t.name='edit'",
            ).fetchone()
        self.assertEqual(edits, 1)

    def test_verified_legacy_boundary_accepts_only_next_unsent_stage(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory())).resolve() / "legacy-cutover"
        model = CrashModel()
        model.stop = False
        from backend.wiki.runtime.loop import ToolLoop, _Control
        from typing import Any
        ask = ToolLoop._ask

        async def end_before_resolution(
            loop: ToolLoop, request: ModelRequest, control: _Control, *args: Any, **kwargs: Any,
        ) -> Any:
            if request.role == "resolver":
                raise RuntimeFailure("CHANNEL_STOPPED")
            return await ask(loop, request, control, *args, **kwargs)

        with patch.object(wiki_main, "application_connection", return_value=None), patch.object(
            wiki_main, "ApplicationModel", return_value=model,
        ), patch.object(ToolLoop, "_ask", end_before_resolution), TestClient(
            wiki_main.create_app(private_web=PrivateWebRoot(root)), base_url="http://127.0.0.1",
        ) as client:
            submitted = client.post(API, headers={"Idempotency-Key": "legacy"}, data={"confirmed": "true"},
                                    files={"files": ("合成.md", "星桥已实施登记。".encode(), "text/markdown")})
            self.assertEqual(submitted.status_code, 202, submitted.text)
            source = submitted.json()["run_id"]
            url = f"{API}/{source}"
            client.get(url + "/events")
            self.assertEqual(client.get(url).json()["run"]["status"], "failed")
            self.assertIn("extractor", model.roles)
            self.assertNotIn("resolver", model.roles)

        model.roles.clear()
        with offline_model(model), TestClient(
            wiki_main.create_app(private_web=PrivateWebRoot(root)), base_url="http://127.0.0.1",
        ) as client, closing(sqlite3.connect(root / "data" / "knowledge.sqlite")) as database:
            preview_url = f"{url}/resume-preview"
            with database:
                key, = database.execute("SELECT request_key FROM build_dispatches WHERE run_id=? LIMIT 1", (source,)).fetchone()
                database.execute("UPDATE build_dispatches SET state='conflict' WHERE request_key=?", (key,))
            denied = client.get(preview_url, headers=HEADERS).json()
            self.assertFalse(denied["eligible"], denied)
            self.assertEqual(model.roles, [])
            with database:
                database.execute("UPDATE build_dispatches SET state='settled' WHERE request_key=?", (key,))
            info = client.get(preview_url, headers=HEADERS).json()
            self.assertTrue(info["eligible"], info)
            self.assertEqual(model.roles, [])
            accepted = client.post(API, headers={**HEADERS, "Idempotency-Key": "cutover"}, data={
                "confirmed": "true", "resume_stage": info["resume_stage"], "preview_digest": info["preview_digest"],
            }, files={"resume_run_id": (None, source)})
            self.assertEqual(accepted.status_code, 202, accepted.text)
            successor = accepted.json()["run_id"]
            client.get(f"{API}/{successor}/events")
            result = client.get(f"{API}/{successor}").json()
            self.assertEqual(result["run"]["status"], "ready", result["report"])
            self.assertEqual(set(model.roles), {"resolver", "analyzer", "organizer"})
            self.assertEqual(database.execute(
                "SELECT task_id,chain_id FROM build_recovery_protocols",
            ).fetchall(), [(successor, successor)])
            requests, tokens = database.execute(
                "SELECT requests,tokens FROM model_legacy_baselines WHERE chain_id=?", (successor,),
            ).fetchone()
            self.assertGreater(requests, 0)
            self.assertGreater(tokens, 0)

    def test_rejected_retry_does_not_redispatch_extraction(self) -> None:
        class RejectExtractor(CrashModel):
            extractor_calls = 0

            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                if request.role == "extractor":
                    self.extractor_calls += 1
                    if self.extractor_calls == 1:
                        raise RetryableTransport(retry_after=0)
                    raise RejectedModelReply(Usage(19, 7), "close_error")
                async for reply in super().receive(request):
                    yield reply

        root = Path(self.enterContext(TemporaryDirectory())).resolve() / "close-error"
        model = RejectExtractor()
        with offline_model(model), TestClient(
            wiki_main.create_app(private_web=PrivateWebRoot(root)), base_url="http://127.0.0.1",
        ) as client:
            submitted = client.post(API, headers={"Idempotency-Key": "first"}, data={"confirmed": "true"},
                                    files={"files": ("合成.md", "星桥已实施登记。".encode(), "text/markdown")})
            self.assertEqual(submitted.status_code, 202, submitted.text)
            url = f"{API}/{submitted.json()['run_id']}"
            client.get(url + "/events")
            self.assertEqual(client.get(url).json()["run"]["status"], "failed")
        self.assertEqual(model.extractor_calls, 2)
        with closing(sqlite3.connect(root / "data" / "knowledge.sqlite")) as database:
            rows = database.execute(
                "SELECT a.state,a.ordinal,a.input_tokens,a.output_tokens FROM model_attempts a "
                "JOIN model_rounds r USING(round_id) WHERE json_extract(r.step,'$[0]')='extractor' ORDER BY a.ordinal"
            ).fetchall()
        self.assertEqual(rows, [("revoked", 1, None, None), ("revoked", 2, 19, 7)])

    def test_restart_after_planner_send_reuses_only_remaining_attempt(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory())).resolve() / "规划发送中断"
        child = subprocess.run([sys.executable, "-B", "-m", "backend.tests.test_crash_resume", str(root), "planner-send"],
                               timeout=120, check=False)
        self.assertEqual(child.returncode, 73)
        model = CrashModel()
        model.stop = False
        with closing(sqlite3.connect(root / "data" / "knowledge.sqlite")) as database:
            original, = database.execute("SELECT task_id,state,ordinal FROM model_attempts")
            source, state, ordinal = original
            self.assertEqual((state, ordinal), ("sent", 1))
        with offline_model(model), TestClient(
            wiki_main.create_app(private_web=PrivateWebRoot(root)), base_url="http://127.0.0.1"
        ) as client:
            info = client.get(f"{API}/{source}/resume-preview", headers=HEADERS).json()
            self.assertTrue(info["eligible"], info)
            self.assertEqual(info["resume_stage"], "extractor")
            self.assertEqual(info["extra_rounds"], [])
            self.assertEqual(model.roles, [])
            accepted = client.post(API, headers={**HEADERS, "Idempotency-Key": "continue-planning"},
                                   data={"confirmed": "true", "resume_stage": "extractor",
                                         "preview_digest": info["preview_digest"]},
                                   files={"resume_run_id": (None, source)})
            self.assertEqual(accepted.status_code, 202, accepted.text)
            url = API + "/" + accepted.json()["run_id"]
            client.get(url + "/events")
            self.assertEqual(model.roles.count("builder"), 1)
            with closing(sqlite3.connect(root / "data" / "knowledge.sqlite")) as database:
                rows = database.execute(
                    "SELECT a.state,a.ordinal FROM model_attempts a JOIN model_rounds r USING(round_id) "
                    "WHERE json_extract(r.step,'$[0]')='builder' ORDER BY a.ordinal"
                ).fetchall()
            self.assertEqual(rows, [("revoked", 1), ("selected", 2)])

    def test_restart_before_organizer(self) -> None:
        self.reopen("organizer", {"organizer"})

    def test_restart_after_last_extractor_receipt(self) -> None:
        self.reopen("extractor", {"resolver", "analyzer", "organizer"})

    def test_restart_before_first_review(self) -> None:
        self.reopen("analyzer", {"analyzer", "organizer"})

    def test_restart_after_durable_review_before_graph_receipt(self) -> None:
        self.reopen("analyzer-proof", {"organizer"})

    def test_restart_after_graph_receipt_before_success_display(self) -> None:
        self.reopen("analyzer-display", {"organizer"})

    def test_restart_after_successor_graph_receipt_before_success_display(self) -> None:
        self.reopen("successor-analyzer-display", {"organizer"})

    def reopen(self, boundary: str, roles: set[str]) -> None:
        root = Path(self.enterContext(TemporaryDirectory())).resolve() / "隔离中断"
        result = subprocess.run([sys.executable, "-B", "-m", "backend.tests.test_crash_resume", str(root), boundary],
                                timeout=480, check=False)
        self.assertEqual(result.returncode, 73)
        model = CrashModel()
        model.stop = False
        if boundary.startswith("successor-"):
            with closing(sqlite3.connect(root / "data" / "knowledge.sqlite")) as database:
                (origin, segment), = database.execute("SELECT source_id,run_id FROM resolver_resumes")
            source = root / "data" / "runs" / origin
            segment_root = root / "data" / "runs" / segment
        else:
            source, = (root / "data" / "runs").iterdir()
            segment_root = source
        trace = segment_root / "records" / "trace.jsonl"
        original = trace.read_bytes()
        self.assertNotIn("构建终态".encode(), original)
        if "analyzer-" in boundary:
            records = [row["kind"] for raw in original.splitlines()
                       if (row := json.loads(raw))["data"].get("agent") == "analyzer"]
            self.assertEqual("尝试完成" in records, boundary.endswith("analyzer-display"))
            events = [json.loads(line) for line in (segment_root / "events.jsonl").read_bytes().splitlines()]
            self.assertFalse(any(event["agent"] == "analyzer" and event.get("batch_state") == "succeeded" for event in events))
        from backend.wiki.infrastructure.build_records import RESTRICTED_INDEX, read_restricted_archive
        self.assertEqual(read_restricted_archive(segment_root, expected_version=2).status, "incomplete")
        self.assertEqual(read_restricted_archive(segment_root, expected_version=2, interrupted=True).status, "ready")
        index = segment_root / RESTRICTED_INDEX
        content = index.read_bytes()
        try:
            index.write_bytes(content + b"{}\n")
            self.assertEqual(read_restricted_archive(segment_root, expected_version=2, interrupted=True).status, "incomplete")
        finally:
            index.write_bytes(content)
        with offline_model(model), TestClient(
            wiki_main.create_app(private_web=PrivateWebRoot(root)), base_url="http://127.0.0.1"
        ) as client:
            info = client.get(f"{API}/{source.name}/resume-preview", headers=HEADERS).json()
            self.assertTrue(info["eligible"], info)
            self.assertEqual(info["reused_batches"], 1)
            if "analyzer-" in boundary:
                self.assertEqual(info["pending_checks"], 0)
                self.assertEqual(info["restart_stages"], ["organizer"])
            if boundary in ("analyzer-display", "analyzer-proof"):
                with closing(sqlite3.connect(root / "data" / "knowledge.sqlite")) as database:
                    with database:
                        receipt, = database.execute("SELECT * FROM review_proofs WHERE run_id=?", (source.name,))
                        database.execute("DELETE FROM review_proofs WHERE run_id=?", (source.name,))
                    denied = client.get(f"{API}/{source.name}/resume-preview", headers=HEADERS).json()
                    self.assertFalse(denied["eligible"], denied)
                    self.assertFalse(model.roles)
                    with database:
                        database.execute("INSERT INTO review_proofs VALUES (?,?,?,?,?,?)", receipt)
            with self.subTest("启动核对后轨迹发生变化"):
                try:
                    trace.write_bytes(original + b"{}\n")
                    denied = client.get(f"{API}/{source.name}/resume-preview", headers=HEADERS).json()
                    self.assertFalse(denied["eligible"])
                finally:
                    trace.write_bytes(original)
            self.assertFalse(model.roles)
            data = {"confirmed": "true", "resume_stage": info["resume_stage"], "preview_digest": info["preview_digest"]}
            reply = client.post(API, headers={**HEADERS, "Idempotency-Key": "after-restart"}, data=data,
                                files={"resume_run_id": (None, source.name)})
            self.assertEqual(reply.status_code, 202, reply.text)
            url = API + "/" + reply.json()["run_id"]
            client.get(url + "/events")
            final = client.get(url).json()
            self.assertEqual(final["run"]["status"], "ready", final["report"])
            self.assertEqual(set(model.roles), roles)
            self.assertEqual(trace.read_bytes(), original)


if __name__ == "__main__" and len(sys.argv) == 3 and sys.argv[2] in (
    "extractor", "organizer", "analyzer", "analyzer-proof", "analyzer-display", "successor-analyzer-display", "planner-send",
):
    crash(Path(sys.argv[1]), sys.argv[2])
