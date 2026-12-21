"""逐问提交的本机追溯核验，仅使用合成档案记录。"""

from collections import defaultdict
from pathlib import Path
from unittest import TestCase

from backend.wiki.infrastructure.material_files import SourceManifest
from backend.wiki.infrastructure.trace_archive import ArchiveObject, TraceIndex, _index_entry


class ResolutionTraceTests(TestCase):
    def test_latest_confirmed_disposition_and_pending_change_are_separate(self) -> None:
        index = TraceIndex(Path("."), "synthetic", SourceManifest.model_construct(), {1: [{"doc_id": "d0001"}]}, {})
        seen: dict[str, int] = {}
        targets: dict[tuple[str, str], int] = {}
        pending: dict[tuple[str, str], list[tuple[int, int, ArchiveObject]]] = defaultdict(list)
        citations = {"d0001-c0001": "d0001"}
        data = {"agent": "resolver", "attempt": 1, "batch": None}
        question = {"issue_id": "synthetic-issue", "doc_id": "d0001", "batch_id": "b0001", "question": "登记了吗？"}
        filename = "wiki/entities/registration.md"

        def read(kind: str, seq: int, **entry: object) -> None:
            _index_entry(index, kind, {**data, **entry}, seq, seq, citations, targets, seen, pending)

        first = {"issue_id": question["issue_id"], "sequence": 1, "call_id": "known-lookup-1",
                 "result": {**question, "outcome": "unresolvable", "reason": "缺登记通知"}}
        read("解疑逐问提交", 1, **first)
        read("文件变更", 2, path=filename, operation="解疑处置生效", call_id="known-edit-2",
             before=None, after="# 登记\n- 已登记 [d0001-c0001]\n")
        self.assertNotIn(filename, index.changes)
        read("解疑逐问提交", 3, issue_id=question["issue_id"], sequence=3, call_id="known-edit-2",
             previous_submission=1, before={**question, "outcome": "unresolvable"},
             result={**question, "outcome": "resolved", "target": "registration", "resolution_citations": ["d0001-c0001"]})
        read("解疑逐问提交", 4, **first)
        read("文件变更", 5, path=filename, operation="解疑处置生效", call_id="missing-commit",
             before="- 已登记 [d0001-c0001]\n", after="- 半成品 [d0001-c0001]\n")
        latest, = index.issues
        self.assertEqual(latest.kind, "已解决")
        self.assertEqual([item.kind for item in index.issue_history["synthetic-issue"]], ["材料不足", "已解决"])
        self.assertEqual([change.seq for change in index.changes[filename]], [2])
