"""在一次性子进程内用合成模型实测硬退出，父进程通过正常网页入口恢复。"""
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from contextlib import closing
from unittest.mock import patch

from fastapi.testclient import TestClient
from backend.tests.test_resolver_resume import Offline
from backend.wiki.application.build_ports import Progress
from backend.wiki.application.build_records import RecordSink
from backend.wiki.domain.materials import PreparedRun
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.main import create_app
from backend.wiki.private_web import PrivateWebRoot
from scripts import bank_channel

API = "/api/v1/runs"
HEADERS = {"X-Library-Id": "default"}


def crash(root: Path, boundary: str) -> None:
    model = Offline()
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

    with patch.object(bank_channel, "PrivateWebChannel", return_value=model), patch.object(
        BuildRepository, "progress", exit_on_event
    ), patch.object(BuildRepository, "records", exit_on_record), TestClient(
        create_app(private_web=PrivateWebRoot(root)), base_url="http://127.0.0.1"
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
        model = Offline()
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
        self.enterContext(patch.object(bank_channel, "PrivateWebChannel", return_value=model))
        with patch.object(BuildRepository, "progress", paused), TestClient(
            create_app(private_web=PrivateWebRoot(root)), base_url="http://127.0.0.1"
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
        with TestClient(create_app(private_web=PrivateWebRoot(root)), base_url="http://127.0.0.1") as client:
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
        model = Offline()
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
        with patch.object(bank_channel, "PrivateWebChannel", return_value=model), TestClient(
            create_app(private_web=PrivateWebRoot(root)), base_url="http://127.0.0.1"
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
    "extractor", "organizer", "analyzer", "analyzer-proof", "analyzer-display", "successor-analyzer-display",
):
    crash(Path(sys.argv[1]), sys.argv[2])
