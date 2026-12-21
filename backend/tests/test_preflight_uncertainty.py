"""发前登记与实际轨迹矛盾时，预览和换键重放均不能放行。"""

import json
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from backend.wiki.domain.materials import BuildError, BuildSelection, PreparedRun, SourceInput
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.resolver_resume import ResolverResume


class UncertainPreflightTests(TestCase):
    def test_uncertain_trace_cannot_be_replayed_as_unsent(self) -> None:
        store = self.enterContext(closing(KnowledgeStore(Path(self.enterContext(TemporaryDirectory())))))
        source, last = "r-" + "a" * 32, "r-" + "b" * 32
        token = "a" * 64
        with store.transaction() as db:
            for task in (source, last):
                db.execute("INSERT INTO runs(run_id,status,created_at,finished_at) VALUES(?,'failed','1','2')", (task,))
            db.execute("INSERT INTO resolver_resumes VALUES(?,'default',?,?,?,'base','{}','preflight_failed')",
                       (last, source, source, token))
        service = ResolverResume(store)
        selection = BuildSelection(True, resume_run_id=source, resume_stage="resolver", preview_digest=token)
        trace = store.path(last) / "records/trace.jsonl"
        trace.parent.mkdir(parents=True)

        def unexpected(_: str, __: tuple[SourceInput, ...]) -> PreparedRun:
            self.fail("不能再次准备资料")

        for kind in ("送达终态未明", "受限记录缺口"):
            trace.write_text(json.dumps({"run_id": last, "seq": 1, "kind": kind, "data": {}}) + "\n", encoding="utf8")
            with self.assertRaises(BuildError) as rejected:
                service.accept(selection, kind, "same", unexpected)
            self.assertEqual(rejected.exception.status, 409)
            info = service.preview("default", source, unexpected)
            self.assertIn("发前", str(info["reasons"]))
            self.assertIsNone(info["preview_digest"])
        with store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM resolver_actions").fetchone()[0], 0)
        # 仅移除冲突证据，同一旧摘要应能查回同一个后继，并且不新派发。
        trace.unlink()
        accepted, run = service.accept(selection, "valid", "same", unexpected)
        self.assertEqual(accepted.run.run_id, last)
        self.assertFalse(accepted.is_new)
        self.assertIsNone(run)
