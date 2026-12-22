"""续接预览使用恢复后的原轮处置，不把未入选问题算作待查。"""

import sqlite3
from dataclasses import replace
from io import BytesIO
from pathlib import Path
from types import SimpleNamespace
from typing import Any
import unittest
from unittest.mock import Mock, patch

from backend.wiki.domain.materials import SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.candidate_journal import CandidateState
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.resolver_resume import _inspect
from backend.wiki.runtime.extraction_reuse import SavedExtraction
from backend.wiki.runtime.files import Issue


class SelectedResumeTests(unittest.TestCase):
    def preview_with_ledger(self, target: int | None, pending: bool = False) -> dict[str, Any]:
        source = SourceInput("合成资料.md", "合成事项已归档。".encode())
        doc = prepare_document("d0001", source)
        run = prepare_batches("resume-next", (doc,))
        batch = run.batches[0]
        ledger = {f"q{n:02}": Issue(f"q{n:02}", run.run_id, batch.fragments[0].fragment_id, doc.doc_id,
                                     batch.batch_id, "extractor", f"合成疑问 {n}", (doc.citations[0].cid,), "待确认")
                  for n in range(1, 13)}
        for key in sorted(ledger)[:10]:
            ledger[key] = replace(ledger[key], outcome="unresolvable", reason="已查读合成资料",
                                  resolution_calls=("同题查读",), resolution_trace="查读回执", resolution_needed="缺附件")
        saved = Mock(spec=SavedExtraction, baseline="已核对的汇合", completed={}, isolated=0, views=0,
                     resolution_target=target, resolution_started=True,
                     resolution_started_issues=("q12",) if pending else ())
        store = Mock(spec=KnowledgeStore, recovery_destination=None)
        store.find_run.return_value = SimpleNamespace(status="failed", finished_at="21:00")
        store.path.return_value = Path("resume-root")
        store._sources.return_value = (SimpleNamespace(documents=(doc,)), (source,))
        module = "backend.wiki.infrastructure.resolver_resume"
        events = b'{"run_id":"resume-root","agent":"resolver","status":"failed","message":"stopped"}\n'
        trace = b'{"data":{"archive_version":2}}\n'
        with sqlite3.connect(":memory:") as db:
            schemas = Path(__file__).resolve().parents[1] / "wiki/infrastructure"
            for name in ("knowledge_schema.sql", "conversation_schema.sql", "maintenance.sql"):
                db.executescript((schemas / name).read_text(encoding="utf-8"))
            with (patch(f"{module}.require_active_library"), patch(f"{module}.run_library", return_value="test"),
                  patch(f"{module}.resume_chain", return_value=[]), patch(f"{module}.active_source", return_value="test"),
                  patch(f"{module}.verify_dispatches", return_value=""), patch(f"{module}.interruption", return_value=None),
                  patch(f"{module}._ancestors", return_value=()),
                  patch(f"{module}.open_verified", side_effect=lambda path: BytesIO(events if path.name == "events.jsonl" else trace)),
                  patch(f"{module}.submitted", return_value=CandidateState({}, "逐题提交摘要", None)),
                  patch(f"{module}.load_extraction", return_value=(saved, {}, ledger)),
                  patch(f"{module}.read_restricted_archive", return_value=SimpleNamespace(status="ready"))):
                info, prepared = _inspect(store, db, "test", "resume-root", lambda *_: run, run.run_id, None)
        assert prepared is not None, info
        self.assertEqual(prepared.resume_complete, target == 10 and not pending)
        return info

    def test_preview_can_finish_new_ten_but_old_twelve_requires_resolver(self) -> None:
        new = self.preview_with_ledger(10)
        self.assertTrue(new["eligible"], new)
        self.assertEqual(new["frozen_issues"], 12)
        self.assertEqual(new["restart_stages"], ["analyzer", "organizer"])
        self.assertIn("本轮尚待查证 0 项", str(new["reasons"]))
        old = self.preview_with_ledger(None)
        self.assertTrue(old["eligible"], old)
        self.assertIn("本轮尚待查证 2 项", str(old["reasons"]))
        self.assertNotIn("解疑仅补本地收尾", str(old["reasons"]))

    def test_preview_retains_started_issue_when_quota_already_reached(self) -> None:
        preview = self.preview_with_ledger(10, pending=True)
        self.assertTrue(preview["eligible"], preview)
        self.assertIn("本轮尚待查证 1 项", str(preview["reasons"]))
        self.assertNotIn("解疑仅补本地收尾", str(preview["reasons"]))
