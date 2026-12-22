"""合成核查档案覆盖新旧解疑目标及技术中断。"""

import sqlite3
import unittest
from dataclasses import replace
from pathlib import Path
from types import SimpleNamespace
from typing import Any
from unittest.mock import patch

from backend.wiki.domain.materials import BuildError, SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.candidate_journal import CandidateState
from backend.wiki.infrastructure.review_resume import RestoredReview, review_source
from backend.wiki.runtime.files import Issue
from backend.wiki.runtime.operation_journal import _pack
from backend.wiki.runtime.review_checkpoint import ReviewProof
from backend.wiki.runtime.schema import AnalyzerResult


class ReviewResumeTests(unittest.TestCase):
    def restore(self, *, target: object = None, count: int = 10, joined: bool = True,
                started: tuple[str, ...] = (), repeated: tuple[str, ...] = (),
                missing_proof: bool = False, checked_first_batch: bool = False) -> RestoredReview:
        documents = tuple(prepare_document(f"d{n:04}", SourceInput(f"合成{n}.txt", "合成资料。".encode()))
                          for n in (1, 2))
        run = prepare_batches("后继任务", documents, batch_chars=5)
        batch = run.batches[0]
        doc = run.documents[0]
        citation = doc.citations[0].cid
        issues = {f"q{n:02}": Issue(f"q{n:02}", "原任务", batch.fragments[0].fragment_id, doc.doc_id,
                                    batch.batch_id, "extractor", f"合成疑问 {n}", (citation,), "补充原件")
                  for n in range(1, 13)}
        for key in sorted(issues)[:count]:
            issues[key] = replace(issues[key], outcome="unresolvable", reason="已查读现有资料",
                                  resolution_calls=() if missing_proof else ("同题查读",),
                                  resolution_trace="查读回执", resolution_needed="缺附件")
        scope: dict[str, Any] = {"issue_ids": sorted(issues)}
        if target is not None:
            scope.update(target=target, started_issue_ids=list(started))
        trace = [{"kind": "解疑冻结清单", "data": scope}]
        for key in repeated:
            trace.append({"kind": "工具回执", "data": {"agent": "resolver", "tool": "edit", "result": {
                "ok": True, "data": {"pending_question": key},
            }}})
        if joined:
            trace.append({"kind": "阶段汇合", "data": {"agent": "resolver", "status": "candidate"}})
        analyzer_events = []
        receipts = {}
        if checked_first_batch:
            first = {"agent": "analyzer", "batch": batch.batch_id, "attempt": 1}
            next_batch = {**first, "batch": run.batches[1].batch_id}
            trace.append({"kind": "尝试完成", "data": first})
            analyzer_events = [{**first, "batch_state": "succeeded"}, {**next_batch, "batch_state": "interrupted"}]
            proof = ReviewProof(AnalyzerResult(fragments=[part.fragment_id for part in batch.fragments], issues=[]), ())
            receipts[batch.batch_id, 1] = proof.payload()
        entries = {f"issue:{key}": _pack(item, 1) for key, item in issues.items()}
        module = "backend.wiki.infrastructure.review_resume"
        with sqlite3.connect(":memory:") as db:
            schema = Path(__file__).resolve().parents[1] / "wiki" / "infrastructure" / "knowledge_schema.sql"
            db.executescript(schema.read_text(encoding="utf-8"))
            with (patch(f"{module}.replay", return_value=CandidateState(entries, "提交摘要", None)),
                  patch(f"{module}._same_inputs"), patch(f"{module}.interruption", return_value=None),
                  patch(f"{module}.read_restricted_archive", return_value=SimpleNamespace(status="ready")),
                  patch(f"{module}.load_reviews", return_value=receipts),
                  patch(f"{module}._rows", side_effect=lambda _, name: iter(trace if name.startswith("records/")
                                                                           else analyzer_events))):
                restored = review_source(db, Path("原任务"), run)
        assert restored is not None
        return restored

    def test_ten_of_twelve_can_resume_review_without_dropping_unselected(self) -> None:
        restored = self.restore(target=10, started=("q10",), repeated=("q10", "q10"), checked_first_batch=True)
        self.assertTrue(restored.complete)
        self.assertEqual(restored.resolution_target, 10)
        self.assertEqual(restored.resolution_started_issues, ())
        self.assertEqual(set(restored.checks), {"b0001"})
        self.assertEqual(set(restored.issues), {f"q{n:02}" for n in range(1, 13)})
        self.assertEqual(restored.issues["q11"].outcome, "still_open")

    def test_old_full_check_and_invalid_target_cannot_skip_to_review(self) -> None:
        for target in (None, True, 9, 11, "10"):
            with self.subTest(target=target), self.assertRaises(BuildError):
                self.restore(target=target)
        self.assertTrue(self.restore(count=12).complete)

    def test_technical_pending_and_replays_do_not_finish_resolution(self) -> None:
        pending = self.restore(target=10, joined=False, started=("q11",), repeated=("q12", "q11", "q12"))
        self.assertFalse(pending.complete)
        self.assertEqual(pending.resolution_started_issues, ("q11", "q12"))
        for evidence in ({"started": ("q11",)}, {"repeated": ("q11", "q11")},
                         {"count": 9, "repeated": ("q10", "q10")}, {"missing_proof": True}):
            with self.subTest(evidence=evidence), self.assertRaises(BuildError):
                self.restore(target=10, **evidence)
