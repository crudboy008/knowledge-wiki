"""维护回执和撤回补查的离线轨迹核对。"""

import json
from dataclasses import replace
from hashlib import sha256
from unittest import TestCase

from backend.wiki.application.build_ports import Progress
from backend.wiki.application.build_trail import BuildTrail
from backend.wiki.application.withdrawal_plan import WithdrawalPlan
from backend.wiki.domain.materials import Batch, Fragment, PreparedRun
from backend.wiki.domain.plan import Plan, PlanStep
from backend.wiki.runtime.files import Span
from backend.wiki.runtime.operation_journal import ToolAction, _pack, unpack
from backend.wiki.runtime.protocol import RuntimeFailure


_OLD_PAGE = (
    '[2,{"evidence":[{"id":"c1","span":{"end":1,"start":1}}],'
    '"info":{"aliases":["旧称"],"category":"entities","description":null,"entity_type":null,'
    '"id":"p1","source_segment":null,"title":"样例"},"lines":["正文"],"source_doc_id":"d1"}]'
)
_OLD_ISSUE = (
    '[3,{"batch_id":"b1","citations":["c1"],"doc_id":"d1","fragment_id":"f1","id":"i1",'
    '"linked_citations":[],"needed":"补证","outcome":"still_open","question":"疑问",'
    '"question_part":null,"reason":null,"related_issue":null,"resolution_calls":[],'
    '"resolution_citations":[],"resolution_facts":[],"resolution_needed":null,"resolution_trace":null,'
    '"review_required":false,"stage":"extractor","target":null,"version_id":"r1"}]'
)


class MaintenanceReceiptTests(TestCase):
    def test_old_receipts_keep_original_bytes_and_read_digest(self) -> None:
        pages, issues, revisions, issue_revisions = unpack({"page:p1": _OLD_PAGE, "issue:i1": _OLD_ISSUE})
        self.assertEqual(_pack(pages["p1"], revisions["p1"]), _OLD_PAGE)
        self.assertEqual(_pack(issues["i1"], issue_revisions["i1"]), _OLD_ISSUE)
        self.assertIsNone(pages["p1"].info.file_name)
        self.assertFalse(issues["i1"].has_original_resolution)
        action = ToolAction({"tool": "read"})
        action.note_read(pages["p1"], revisions["p1"], None, Span(1, 1))
        self.assertIsNotNone(action.read_proof)
        assert action.read_proof is not None
        self.assertEqual(action.read_proof["snapshot"], sha256(_OLD_PAGE.encode()).hexdigest())

    def test_maintenance_receipts_round_trip_with_exact_inherited_bytes(self) -> None:
        pages, issues, _, _ = unpack({"page:p1": _OLD_PAGE, "issue:i1": _OLD_ISSUE})
        original = pages["p1"]
        issue = replace(issues["i1"], has_original_resolution=True)
        for content in ("\ufeff中文\r\n末行 ".encode(), b""):
            with self.subTest(content=content):
                page = replace(original, info=replace(original.info, file_name="改名后的文件"),
                               inherited_bytes=content, renamed_from="旧编号")
                new_pages, new_issues, revisions, issue_revisions = unpack({
                    "page:p1": _pack(page, 4), "issue:i1": _pack(issue, 5),
                })
                self.assertEqual(new_pages, {"p1": page})
                self.assertEqual(new_issues, {"i1": issue})
                self.assertEqual(revisions, {"p1": 4})
                self.assertEqual(issue_revisions, {"i1": 5})

    def test_invalid_fields_or_changed_receipt_identity_are_rejected(self) -> None:
        revision, page = json.loads(_OLD_PAGE)
        page["inherited_bytes"] = [2, 3]
        issue_revision, issue = json.loads(_OLD_ISSUE)
        issue["has_original_resolution"] = 1
        for key, value in (
            ("page:p1", json.dumps([revision, page], ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
            ("issue:i1", json.dumps([issue_revision, issue], ensure_ascii=False, sort_keys=True, separators=(",", ":"))),
            ("page:p2", _OLD_PAGE),
            ("page:p1", _OLD_PAGE + " "),
        ):
            with self.subTest(key=key, value=value), self.assertRaises(RuntimeFailure):
                unpack({key: value})


def _plan(batches: tuple[str, ...]) -> dict[str, object]:
    return Plan((
        PlanStep("extractor", batches, (), "提取"),
        PlanStep("resolver", (), ("extractor",), "解疑"),
        PlanStep("analyzer", batches, ("resolver",), "核查"),
        PlanStep("organizer", (), ("analyzer",), "整理"),
    )).as_payload()


class WithdrawalTrailTests(TestCase):
    def setUp(self) -> None:
        self.plan = WithdrawalPlan("d0", ("d1",), ("d2", "d3"), (), (), ())
        self.prepared = PreparedRun("r1", (), tuple(
            Batch(f"b{index}", (Fragment(f"f{index}", f"d{index}", 1, 1, ()),)) for index in range(1, 4)
        ), withdrawal=self.plan)
        initial = _plan(("b1",))
        self.rows: list[tuple[str, dict[str, object]]] = [("规划通过", {"plan": initial})]
        self.events = [Progress("规划", "规划通过", "builder", plan=initial)]
        batches: tuple[str, ...] = ()
        for name, doc in (("b1", "d1"), ("b2", "d2"), ("b3", "d3")):
            batches += (name,)
            if name != "b1":
                plan = _plan(batches)
                self.rows.append(("撤回补查", {"sources": (doc,), "batches": (name,), "plan": plan}))
                self.events.append(Progress("提取", "撤回补查", "extractor", plan=plan, late_doc_ids=(doc,)))
            self.record_stage("extractor", "提取", (name,), batches)
        self.record_stage("resolver", "解疑", (), ())
        self.record_stage("analyzer", "核查", batches, batches)
        self.record_stage("organizer", "整理", (), ())
        self.analyzed = batches

    def record_stage(self, agent: str, phase: str, dispatched: tuple[str, ...], cumulative: tuple[str, ...]) -> None:
        targets: tuple[str | None, ...] = dispatched or (None,)
        for batch in targets:
            data: dict[str, object] = {"agent": agent, "phase": phase, "task": phase, "batch": batch, "attempt": 1}
            self.rows.extend((("实际派发", data), ("尝试完成", data)))
            if batch is None:
                self.events.append(Progress(phase, phase, agent))
            else:
                self.events.extend((Progress(phase, phase, agent, batch, attempt=1, batch_state="started"),
                                    Progress(phase, phase, agent, batch, attempt=1, batch_state="succeeded")))
        self.rows.append(("阶段汇合", {"agent": agent, "phase": phase, "expected": cumulative,
                                      "completed": list(cumulative), "status": "candidate"}))

    def trail(self) -> BuildTrail:
        trail = BuildTrail(lambda kind, data: None)
        for kind, row in self.rows:
            trail(kind, row)
        return trail

    def test_two_late_waves_match_cumulative_joins_and_final_plan(self) -> None:
        self.assertTrue(self.trail().matches(self.prepared, self.events, self.analyzed))

    def test_late_dispatch_before_its_persisted_plan_is_rejected(self) -> None:
        marker = next(index for index, event in enumerate(self.events) if event.late_doc_ids)
        events = list(self.events)
        events[marker], events[marker + 1] = events[marker + 1], events[marker]
        self.assertFalse(self.trail().matches(self.prepared, events, self.analyzed))

    def test_late_sources_must_match_withdrawal_and_archived_scope(self) -> None:
        self.assertFalse(self.trail().matches(replace(self.prepared, withdrawal=None), self.events, self.analyzed))
        marker = next(index for index, (kind, _) in enumerate(self.rows) if kind == "撤回补查")
        kind, row = self.rows[marker]
        self.rows[marker] = (kind, {**row, "batches": ("b1",)})
        self.assertFalse(self.trail().matches(self.prepared, self.events, self.analyzed))
