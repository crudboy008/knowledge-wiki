"""已排队、运行中或已结束的后继都不能掩盖早段发前登记中的冲突。"""

import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from backend.wiki.domain.materials import BuildError, BuildSelection, PreparedRun, SourceInput
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.resolver_resume import ResolverResume


class RebindTests(TestCase):
    def test_conflicting_predecessor_blocks_new_binding_for_any_tail(self) -> None:
        for status in ("queued", "running", "ready", "incomplete", "cancelled", "failed"):
            with self.subTest(status=status), TemporaryDirectory() as tmp, closing(KnowledgeStore(Path(tmp))) as store:
                self.check_tail(store, status)

    def check_tail(self, store: KnowledgeStore, status: str) -> None:
        source, first, last = ("r-" + letter * 32 for letter in "abc")
        token = "c" * 64
        with store.transaction() as db:
            for task in (source, first):
                db.execute("INSERT INTO runs(run_id,status,created_at,finished_at) VALUES(?,'failed','1','2')", (task,))
            finish = None if status in ("queued", "running") else "4"
            db.execute("INSERT INTO runs(run_id,status,created_at,finished_at,cancel_requested) VALUES(?,?,'3',?,?)",
                       (last, status, finish, status == "cancelled"))
            db.execute("INSERT INTO resolver_resumes VALUES(?,'default',?,?,?,'base','{}','preflight_failed')",
                       (first, source, source, "b" * 64))
            state = {"queued": "pending", "failed": "preflight_failed"}.get(status, "entered")
            db.execute("INSERT INTO resolver_resumes VALUES(?,'default',?,?,?,'base','{}',?)",
                       (last, source, first, token, state))
        service = ResolverResume(store)
        selection = BuildSelection(True, resume_run_id=source, resume_stage="resolver", preview_digest=token)
        trace = store.path(first) / "records/trace.jsonl"
        trace.parent.mkdir(parents=True)

        def unexpected(_: str, __: tuple[SourceInput, ...]) -> PreparedRun:
            self.fail("只允许查回已受理的后继")

        for event in ("送达终态未明", "受限记录缺口"):
            trace.write_text(json.dumps({"run_id": first, "seq": 1, "kind": event, "data": {}}) + "\n", encoding="utf8")
            with self.assertRaises(BuildError) as rejected:
                service.accept(selection, "new", "same", unexpected)
            self.assertEqual(rejected.exception.status, 409)
            with store.transaction() as db:
                self.assertEqual(db.execute("SELECT count(*) FROM resolver_actions").fetchone()[0], 0)
        trace.unlink()
        accepted, run = service.accept(selection, "new", "same", unexpected)
        self.assertEqual(accepted.run.run_id, last)
        self.assertFalse(accepted.is_new)
        self.assertIsNone(run)
