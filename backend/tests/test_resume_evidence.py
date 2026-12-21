"""仅在临时合成网页核实恢复受理拒绝、最新段核查及本地登记的先决条件。"""

import sqlite3
from contextlib import closing
from unittest.mock import patch
from concurrent.futures import ThreadPoolExecutor

from backend.tests.test_resolver_resume import _ResumeCase
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.limits import BuildLimitReached


def assert_bound(case: _ResumeCase, stage: str) -> str:
    info = case.preview()
    case.assertTrue(info["eligible"], info)
    token = str(info["preview_digest"])
    case.assertEqual(info["resume_stage"], stage)
    with closing(sqlite3.connect(case.root.data / "knowledge.sqlite")) as db, db:
        db.execute("INSERT INTO libraries(library_id,name,name_key,description) VALUES('other','合成','合成','')")
    for key, library, confirmed, digest, status in (
        ("no", "default", "false", token, 403),
        ("foreign", "other", "true", token, 404),
        ("stale", "default", "true", "0" * 64, 409),
    ):
        result = case.client.post(case.api, headers={"X-Library-Id": library, "Idempotency-Key": key},
                                  files={"resume_run_id": (None, case.source)},
                                  data={"confirmed": confirmed, "resume_stage": stage, "preview_digest": digest})
        case.assertEqual(result.status_code, status, result.text)
    case.assertFalse(case.script.roles)
    case.assertEqual(case.preview()["preview_digest"], token)
    case.assertEqual(list(case.path.parent.iterdir()), [case.path])
    return token


class PreparationAdmissionTests(_ResumeCase):
    expected_role = "builder"
    mode = "ordinary"

    def setUp(self) -> None:
        with patch.object(BuildGraph, "_run_plan", side_effect=BuildLimitReached("时间")):
            super().setUp()

    def test_plan_reuse_checks_current_permission_then_binds_once(self) -> None:
        token = assert_bound(self, "extractor")
        with ThreadPoolExecutor(2) as pool:
            one, two = pool.map(lambda key: self.submit(token, key, stage="extractor"), ("first", "second"))
        self.assertEqual(one, two)
        self.detail(one, "ready")
        self.assertNotIn("builder", self.script.roles)


class LocalRegistrationTests(_ResumeCase):
    interrupt_at_limit = True
    limit_stage = "organizer"
    terminal = "incomplete"

    def test_no_local_release_with_uncertain_request_or_missing_proof(self) -> None:
        self.boundary.stop()
        token = assert_bound(self, "resolver")
        self.assertTrue(self.preview()["local_publish"])
        with closing(sqlite3.connect(self.root.data / "knowledge.sqlite")) as db:
            for key, mutation in (
                ("delivery", "UPDATE build_dispatches SET state='conflict' WHERE run_id=? AND agent='organizer'"),
                ("review", "DELETE FROM review_proofs WHERE run_id=?"),
                ("seal", "DELETE FROM candidate_groups WHERE run_id=? AND json_extract(payload,'$.operation')='整理交付'"),
            ):
                with self.subTest(key=key):
                    snapshot = sqlite3.connect(":memory:")
                    with closing(snapshot):
                        db.backup(snapshot)
                        try:
                            with db:
                                changed = db.execute(mutation, (self.source,))
                                self.assertGreater(changed.rowcount, 0)
                            info = self.preview()
                            self.assertFalse(info["eligible"], info)
                            self.submit(token, key, 409)
                            self.assertFalse(self.script.roles)
                        finally:
                            snapshot.backup(db)
                    self.assertEqual(self.preview()["preview_digest"], token)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])
        task = self.submit(token, "final")
        self.detail(task, "ready")
        self.assertFalse(self.script.roles)
        self.assertEqual(self.submit(token, "duplicate"), task)
