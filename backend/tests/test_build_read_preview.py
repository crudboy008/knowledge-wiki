"""构建进度首屏和列表续接关系，仅使用合成库及离线模型替身。"""

import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.tests.release_fixture import prepare_release
from backend.tests.test_build_service import _Graph
from backend.wiki.api.build_routes import build_router
from backend.wiki.api.material_routes import catalog_router
from backend.wiki.application.build_ports import CandidateWorker, EventSink, Progress
from backend.wiki.application.build_service import BuildReport, BuildService
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.build_usage import BUILD_ROLES, BuildUsage, RoleUsage
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, PreparedRun, SourceInput
from backend.wiki.infrastructure import resume_history
from backend.wiki.infrastructure.build_records import LocalRecords, read_restricted_archive
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore


class BuildReadPreviewFixture(TestCase):
    api = "/api/v1/runs"

    def setUp(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        self.store = KnowledgeStore(directory)
        self.addCleanup(self.store.close)
        self.intake = MaterialIntake(self.store, {
            "sample": BuiltinSample("合成", (SourceInput("合成.md", "# 标题\n\n合成正文\n".encode()),)),
        })
        self.repository = BuildRepository(self.store)
        service = BuildService(self.intake, self.repository, _Graph(), self._worker)
        app = FastAPI()
        app.include_router(catalog_router(self.intake.list_samples, self.store.list_runs))
        app.include_router(build_router(lambda: service))
        self.client = self.enterContext(TestClient(app))
        self.source = self._run("原任务")

    @staticmethod
    def _worker(_: PreparedRun, __: EventSink) -> CandidateWorker:
        raise AssertionError("读取测试不应创建构建执行者。")

    def _run(
        self, key: str, *, status: str = "failed", source: str | None = None, prior: str | None = None,
        legacy_parent: str | None = None, library_id: str = "default",
    ) -> str:
        task = self.intake.accept(BuildSelection(True, sample_id="sample", library_id=library_id), key).run.run_id
        prepared = self.intake.start(task)
        root = self.store.path(task)
        trail = LocalRecords(root)
        trail("构建请求", {"archive_version": 2, "confirmed": True, "resume_run_id": source or legacy_parent,
                       "resume_stage": "resolver" if source else None})
        self.repository.progress(prepared, Progress("提取", "合成批次开始。", "extractor", "b0001",
                                                     attempt=1, batch_state="started"))
        usage = BuildUsage(request_limit=None, token_limit=None, time_limit_ms=1000, elapsed_ms=2, roles=[
            RoleUsage(agent=agent, requests=0, reported_requests=0, input_tokens=None, output_tokens=None,
                      reasoning_tokens=None, estimated_tokens=0, elapsed_ms=0)
            for agent in BUILD_ROLES
        ])
        if status == "failed":
            self.repository.finish(task, "failed", BuildReport(), usage)
        elif status == "ready":
            self.store.publish(task, prepare_release(root, prepared))
            with self.store.transaction() as db:
                db.execute("INSERT INTO build_usage VALUES (?,?)", (task, usage.model_dump_json()))
        if status != "running":
            trail("构建终态", {"status": status})
        if source is not None:
            with self.store.transaction() as db:
                db.execute("INSERT INTO resolver_resumes VALUES (?,?,?,?,?,'base',?,'preflight_failed')",
                           (task, library_id, source, prior or source, task[2:] * 2, '{"reused_batches": 1}'))
        return task


class BuildReadPreviewTests(BuildReadPreviewFixture):
    def test_preview_retains_snapshot_and_defers_full_history_verification(self) -> None:
        task = self._run("已发布后继", status="ready", source=self.source)
        with (
            patch.object(resume_history, "_timing", wraps=resume_history._timing) as timing,
            patch.object(resume_history, "read_restricted_archive", wraps=read_restricted_archive) as archive,
        ):
            full = self.client.get(f"{self.api}/{task}")
            self.assertEqual(full.status_code, 200, full.text)
            self.assertGreater(timing.call_count, 0)
            self.assertGreater(archive.call_count, 0)
            timing.reset_mock()
            archive.reset_mock()
            response = self.client.get(f"{self.api}/{task}?view=progress")
            self.assertEqual(response.status_code, 200, response.text)
            timing.assert_not_called()
            archive.assert_not_called()

        actual, expected = response.json(), full.json()
        self.assertTrue(actual.pop("history_pending"))
        history = actual.pop("history")
        verified = expected.pop("history")
        self.assertEqual(expected, actual)
        self.assertIsNotNone(verified["model_ms"])
        self.assertIsNone(history["model_ms"])
        for field in ("segments", "elapsed_ms", "active_ms", "gap_ms"):
            self.assertEqual(history[field], verified[field])
        self.assertEqual([event["seq"] for event in actual["events"]], list(range(1, actual["last_seq"] + 1)))
        self.assertEqual(actual["events"][-1]["usage"], actual["usage"])
        self.assertNotIn("latest_run_id", actual["run"])

    def test_preview_preserves_access_and_uncontinued_detail_shape(self) -> None:
        path = f"{self.api}/{self.source}"
        baseline = self.client.get(path).json()
        self.assertEqual(self.client.get(path + "?view=progress").json(), baseline)
        for query in ("", "?view=progress"):
            missing = self.client.get(f"{self.api}/r-missing{query}")
            self.assertEqual((missing.status_code, missing.json()["code"]), (404, "NOT_FOUND"))
        with self.store.transaction() as db:
            db.execute("UPDATE libraries SET archived=1 WHERE library_id='default'")
        for query in ("", "?view=progress"):
            archived = self.client.get(path + query)
            self.assertEqual((archived.status_code, archived.json()["code"]), (409, "STATE_CHANGED"))

    def test_list_and_old_detail_follow_mixed_registered_lineage_without_trace_scans(self) -> None:
        first = self._run("先前解疑", source=self.source)
        last = self._run("当前解疑", status="running", source=self.source, prior=first)
        extraction_origin = "r-" + "e" * 32
        with self.store.transaction() as db:
            db.execute("INSERT INTO runs (run_id,status,created_at,finished_at,cancel_requested) VALUES (?,?,?,?,1)", (
                extraction_origin, "cancelled", "2099-01-01T00:00:00+00:00", "2099-01-01T00:01:00+00:00",
            ))
            db.execute(
                "INSERT INTO extraction_resumes (source_id,library_id,preview_digest,run_id) "
                "VALUES (?,'default','',?)", (extraction_origin, self.source),
            )
        # 为了辨认旧协议，只探测没有已登记前驱的首行。
        with patch.object(resume_history, "_head", wraps=resume_history._head) as head:
            response = self.client.get(self.api)
        head.assert_called_once_with(self.store.path(extraction_origin), limit=resume_history._REQUEST_LINE_LIMIT)
        self.assertEqual(response.status_code, 200, response.text)
        runs = {run["run_id"]: run for run in response.json()}
        self.assertEqual({runs[key]["latest_run_id"] for key in (extraction_origin, self.source, first)}, {last})
        self.assertNotIn("latest_run_id", runs[last])

        with patch.object(resume_history, "_timing", side_effect=AssertionError("进度详情不应扫描追溯档案")):
            response = self.client.get(f"{self.api}/{first}?view=progress")
        self.assertEqual(response.status_code, 200, response.text)
        old = response.json()
        self.assertEqual(old["successor_run_id"], last)
        self.assertEqual(old["run"]["status"], "failed")
        self.assertTrue(old["history_pending"])
        self.assertIsNone(old["history"]["model_ms"])
        self.assertIsNone(old["history"]["elapsed_ms"])
        self.assertEqual(old["history"]["segments"][-1]["status"], "running")
        self.assertEqual([segment["run_id"] for segment in old["history"]["segments"]],
                         [extraction_origin, self.source, first, last])

    def test_list_omits_ambiguous_cross_library_and_cyclic_lineage(self) -> None:
        first = "r-first"
        other = "r-other"
        foreign = "r-foreign"
        with self.store.transaction() as db:
            db.execute("INSERT INTO libraries(library_id,name,name_key,description) VALUES ('other','隔离','隔离','')")
            db.executemany("INSERT INTO runs (run_id,status,created_at,finished_at) VALUES (?,'failed','1','2')",
                           ((first,), (other,), (foreign,)))
            db.execute("INSERT INTO library_run_membership VALUES (?,'other')", (foreign,))
            db.execute(
                "INSERT INTO extraction_resumes (source_id,library_id,preview_digest,run_id) "
                "VALUES (?,'default','',?)", (self.source, first),
            )
        for parent, child in ((self.source, other), (first, foreign), (first, self.source)):
            with self.subTest(parent=parent, child=child):
                with self.store.transaction() as db:
                    db.execute("INSERT INTO resolver_resumes VALUES (?,'default',?,?,?,'base','{}','preflight_failed')",
                               (child, parent, parent, "x" * 64))
                response = self.client.get(self.api)
                self.assertEqual(response.status_code, 200)
                self.assertFalse(any("latest_run_id" in run for run in response.json()))
                with self.store.transaction() as db:
                    db.execute("DELETE FROM resolver_resumes")

    def test_preview_marks_unreadable_ancestor_and_withholds_chain_totals(self) -> None:
        task = self._run("登记的后继", source=self.source)
        trace = self.store.path(self.source) / "records/trace.jsonl"
        for first_line in (b"x" * resume_history._REQUEST_LINE_LIMIT + b"\n", b"{broken}\n", None):
            with self.subTest(case="缺档" if first_line is None else len(first_line)):
                if first_line is None:
                    trace.unlink()
                else:
                    trace.write_bytes(first_line)
                response = self.client.get(f"{self.api}/{task}?view=progress")
                self.assertEqual(response.status_code, 200, response.text)
                detail = response.json()
                self.assertTrue(detail["history_pending"])
                history = detail["history"]
                self.assertEqual([segment["run_id"] for segment in history["segments"]], [self.source, task])
                self.assertTrue(any("构建请求首行不可核实" in gap for gap in history["gaps"]))
                for key in ("elapsed_ms", "active_ms", "gap_ms", "model_ms"):
                    self.assertIsNone(history[key])
        isolated = self._run("只有本段记录")
        (self.store.path(isolated) / "records/trace.jsonl").unlink()
        response = self.client.get(f"{self.api}/{isolated}?view=progress")
        self.assertEqual(response.status_code, 200, response.text)
        single = response.json()
        self.assertTrue(single["history_pending"])
        self.assertIsNone(single["history"]["elapsed_ms"])

    def test_preview_joins_legacy_extraction_to_registered_tail_only(self) -> None:
        tail = self._run("登记链末段", source=self.source)
        task = self._run("旧提取续接", legacy_parent=tail)
        with patch.object(resume_history, "_timing", side_effect=AssertionError("进度详情不应扫描追溯档案")):
            response = self.client.get(f"{self.api}/{task}?view=progress")
        self.assertEqual(response.status_code, 200, response.text)
        detail = response.json()
        self.assertEqual((detail["resume_stage"], detail["resume_run_id"]), ("extractor", tail))
        self.assertTrue(detail["history_pending"])
        self.assertEqual([segment["run_id"] for segment in detail["history"]["segments"]],
                         [self.source, tail, task])
        self.assertIsNotNone(detail["history"]["elapsed_ms"])
        self.assertIsNone(detail["history"]["model_ms"])

        self._run("已登记另一后继", source=self.source, prior=tail)
        response = self.client.get(f"{self.api}/{task}?view=progress")
        self.assertEqual(response.status_code, 200, response.text)
        detail = response.json()
        self.assertNotIn("resume_run_id", detail)
        self.assertEqual([segment["run_id"] for segment in detail["history"]["segments"]], [task])
        self.assertIsNone(detail["history"]["elapsed_ms"])


class RegisteredPathsProofTests(TestCase):
    def test_registered_mixed_chain_requires_unique_same_library_successor(self) -> None:
        db = self.enterContext(closing(sqlite3.connect(":memory:")))
        db.row_factory = sqlite3.Row
        schema = Path(resume_history.__file__).with_name("knowledge_schema.sql")
        db.executescript(schema.read_text(encoding="utf-8"))
        db.executemany("INSERT INTO runs (run_id,status,created_at,finished_at) VALUES (?,'failed','1','2')",
                       (("original",), ("extraction",), ("first",), ("latest",)))
        db.execute(
            "INSERT INTO extraction_resumes (source_id,library_id,preview_digest,run_id) "
            "VALUES ('original','default','','extraction')",
        )
        db.executemany("INSERT INTO resolver_resumes VALUES (?,'default','extraction',?,?,'base','{}','entered')", (
            ("first", "extraction", "digest-a"), ("latest", "first", "digest-b"),
        ))
        chain = ("original", "extraction", "first", "latest")
        self.assertEqual(resume_history.resume_paths(resume_history.resume_catalog(db)),
                         (dict.fromkeys(chain, chain), set(), {}, set()))
        db.execute("UPDATE resolver_resumes SET library_id='foreign' WHERE run_id='latest'")
        self.assertEqual(resume_history.resume_paths(resume_history.resume_catalog(db)), ({}, set(chain), {}, set()))
