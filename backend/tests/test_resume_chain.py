"""续接登记只在临时库里修改，所有模型请求均由离线替身接收。"""

import sqlite3
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from backend.tests.test_resolver_resume import _ResumeCase
from backend.wiki.domain.build_usage import BUILD_ROLES, BuildUsage, RoleUsage
from backend.wiki.domain.materials import BuildError, BuildSelection, PreparedRun, SourceInput
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.resolver_resume import ResolverResume


class ResumeChainTests(_ResumeCase):
    def fail_before_send(self, key: str) -> str:
        preview = self.preview()
        self.assertTrue(preview["eligible"], preview)
        with patch("backend.wiki.runtime.knowledge.KnowledgeWorker.restore_extraction", side_effect=ValueError):
            task = self.submit(preview["preview_digest"], key)
            self.detail(task, "failed")
        self.assertFalse(self.script.roles)
        return task

    def test_chain_uses_predecessors_and_binds_intermediate_evidence(self) -> None:
        first = self.fail_before_send("first")
        last = self.fail_before_send("last")
        preview = self.preview()
        token = preview["preview_digest"]
        self.assertTrue(token)
        with closing(sqlite3.connect(self.root.data / "knowledge.sqlite", isolation_level=None)) as db:
            db.execute("UPDATE resolver_resumes SET rowid=99 WHERE run_id=?", (first,))
            reordered = self.preview()
            self.assertEqual(reordered["successor_run_id"], last)
            self.assertEqual(reordered["preview_digest"], token)
            db.execute("UPDATE runs SET finished_at='2099-01-01T00:00:00Z' WHERE run_id=?", (first,))
            self.assertNotEqual(self.preview()["preview_digest"], token)
            self.submit(token, "expired", 409)
            self.assertEqual(db.execute("SELECT count(*) FROM resolver_resumes").fetchone()[0], 2)
        self.assertFalse(self.script.roles)

    def test_missing_or_foreign_segment_blocks_preview_and_confirmation(self) -> None:
        first = self.fail_before_send("first")
        last = self.fail_before_send("last")
        token = self.preview()["preview_digest"]
        with closing(sqlite3.connect(self.root.data / "knowledge.sqlite", isolation_level=None)) as db:
            for column, wrong in (("predecessor", "missing"), ("predecessor", last),
                                  ("source_id", "foreign"), ("library_id", "foreign"),
                                  ("baseline", "other"), ("send_state", "pending")):
                with self.subTest(column=column, wrong=wrong):
                    original = db.execute(f"SELECT {column} FROM resolver_resumes WHERE run_id=?", (first,)).fetchone()[0]
                    db.execute(f"UPDATE resolver_resumes SET {column}=? WHERE run_id=?", (wrong, first))
                    try:
                        bad = self.preview()
                        self.assertFalse(bad["eligible"])
                        self.assertIsNone(bad["preview_digest"])
                        self.assertTrue(bad["reasons"])
                        self.submit(token, "stale", 409)
                    finally:
                        db.execute(f"UPDATE resolver_resumes SET {column}=? WHERE run_id=?", (original, first))
            self.assertEqual(self.preview()["preview_digest"], token)
            self.assertEqual(db.execute("SELECT count(*) FROM resolver_resumes").fetchone()[0], 2)
        self.assertFalse(self.script.roles)

    def test_old_uncertainty_survives_later_receipt_and_action_must_match(self) -> None:
        token = self.preview()["preview_digest"]
        first = self.fail_before_send("first")
        last = self.fail_before_send("last")
        self.assertEqual(self.submit(token, "first"), first)
        with closing(sqlite3.connect(self.root.data / "knowledge.sqlite", isolation_level=None)) as db:
            db.execute("UPDATE resolver_resumes SET send_state='entered'")
            with patch("backend.wiki.infrastructure.resolver_resume._dispatch_proof",
                       side_effect=[(["resolver", "analyzer"], ok, key) for ok, key in ((False, first), (True, last))]):
                info = self.preview()
                self.assertEqual(info["delivery_status"], "uncertain")
                self.assertIsNone(info["preview_digest"])
                self.assertFalse(info["eligible"])
            db.execute("UPDATE resolver_actions SET run_id=? WHERE run_id=?", (last, first))
            self.submit(token, "first", 409)
        self.session.close()
        self.open()
        self.submit(token, "first", 409)
        self.assertFalse(self.script.roles)


class PreflightConflictTests(TestCase):
    def test_old_preview_with_new_key_cannot_register_over_metered_attempt(self) -> None:
        store = self.enterContext(closing(KnowledgeStore(Path(self.enterContext(TemporaryDirectory())))))
        service = ResolverResume(store)
        source, first, last = ("r-" + char * 32 for char in "abc")
        usage = BuildUsage(request_limit=None, token_limit=None, time_limit_ms=1000, elapsed_ms=1, roles=[
            RoleUsage(agent=role, requests=int(role == "resolver"), reported_requests=0, input_tokens=None,
                      output_tokens=None, reasoning_tokens=None, estimated_tokens=0, elapsed_ms=0)
            for role in BUILD_ROLES])
        with store.transaction() as db:
            for task in (source, first, last):
                db.execute("INSERT INTO runs(run_id,status,created_at,finished_at) VALUES(?,'failed','1','2')", (task,))
            for task, previous in ((first, source), (last, first)):
                db.execute("INSERT INTO resolver_resumes VALUES(?,'default',?,?,?,'base','{}','preflight_failed')",
                           (task, source, previous, task[2:] * 2))
            db.execute("INSERT INTO build_usage VALUES(?,?)", (first, usage.model_dump_json()))

        def unexpected(_: str, __: tuple[SourceInput, ...]) -> PreparedRun:
            self.fail("不应重新选材")

        selection = BuildSelection(True, resume_run_id=source, resume_stage="resolver", preview_digest="c" * 64)
        self.assertFalse(service.preview("default", source, unexpected)["eligible"])
        with self.assertRaises(BuildError) as caught:
            service.accept(selection, "new", "input", unexpected)
        self.assertEqual(caught.exception.status, 409)
        with store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM resolver_actions").fetchone()[0], 0)
            self.assertEqual(db.execute("SELECT count(*) FROM resolver_resumes").fetchone()[0], 2)
