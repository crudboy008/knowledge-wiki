"""只用合成问题，区分本轮查证和基版历史。"""

import json
from asyncio import Event
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

from backend.tests.test_question_handoff import _DraftModel
from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.domain.materials import SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.runtime import resolution_round
from backend.wiki.runtime.build_files import finish_build
from backend.wiki.runtime.files import FileTools, FinishFailure, Issue, RuntimeContext
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import RuntimeFailure
from backend.wiki.runtime.restore_resolved import ResolvedCandidate
from backend.wiki.runtime.schema import ExtractorResult


def question(key: str) -> Issue:
    return Issue(key, "本轮", "片段", "资料", "批次", "extractor", "开放时间？", ("原文",), "开放通知")


def answered(key: str) -> Issue:
    return replace(question(key), outcome="resolved", reason="九时", target="时间表",
                   resolution_citations=("原文",), resolution_facts=("九时开放",),
                   resolution_trace="已读第一行", resolution_calls=("旧查读",), linked_citations=("原文",))


class ResolutionRoundTests(TestCase):
    def test_no_new_question_still_reopens_all_unsettled_history(self) -> None:
        old = [question("未查"), replace(question("缺件"), outcome="unresolvable", reason="缺附件",
                                       resolution_needed="附件", resolution_trace="旧查读"),
               replace(question("核查"), stage="analyzer"), replace(answered("复核"), review_required=True),
               answered("不明"), answered("有效")]
        indexed = {q.id: q for q in old}
        result = resolution_round.freeze(indexed, inherited=frozenset(indexed),
                                         verified={q.id: q for q in (old[3], old[5])})
        self.assertEqual(tuple(result.pending), ("未查", "缺件", "核查", "复核", "不明"))
        self.assertEqual(result.skipped, {"有效": old[5]})
        for key, entry in result.pending.items():
            self.assertEqual(entry, replace(question(key), stage=indexed[key].stage))
        self.assertTrue(indexed["复核"].review_required)
        self.assertEqual(indexed["缺件"].resolution_trace, "旧查读")

    def test_verification_is_bound_to_specific_answer_and_current_challenges(self) -> None:
        stale, disputed = answered("过期"), answered("争议")
        objection = replace(question("反证"), stage="analyzer", related_issue=disputed.id)
        indexed = {q.id: q for q in (stale, disputed, objection, question("新题"))}
        proof = {"过期": replace(stale, reason="已修改"), "争议": disputed}
        result = resolution_round.freeze(indexed, inherited=frozenset({"过期", "争议"}), verified=proof)
        self.assertEqual(tuple(result.pending), tuple(indexed))
        self.assertEqual(result.pending["反证"].related_issue, "争议")
        self.assertTrue(all(q.outcome == "still_open" for q in result.pending.values()))

    def test_empty_after_valid_skip_and_no_new_discoveries(self) -> None:
        indexed = {"旧": answered("旧")}
        pending = resolution_round.freeze(indexed, inherited=frozenset(indexed), verified=indexed).pending
        self.assertEqual(pending, {})

    def test_unconfirmed_or_unlinked_answer_cannot_be_skipped(self) -> None:
        for item in (answered("旧"), replace(answered("旧"), target=None),
                     replace(answered("旧"), resolution_citations=(), linked_citations=())):
            with self.subTest(item=item):
                proof = None if item == answered("旧") else {"旧": item}
                result = resolution_round.freeze({"旧": item}, inherited=frozenset({"旧"}), verified=proof)
                self.assertEqual(result.pending, {"旧": question("旧")})

    def test_missing_or_mismatched_registration_is_not_an_empty_round(self) -> None:
        with self.assertRaises(ValueError):
            resolution_round.freeze({"错号": question("实际编号")})
        for indexed in ({}, {"旧": question("其他")}):
            with self.assertRaises(ValueError):
                resolution_round.freeze(indexed, inherited=frozenset({"旧"}))

    def test_started_question_still_requires_disposition_after_goal_reached(self) -> None:
        proved = [answered(f"resolved-{index}") for index in range(10)]
        issues = [replace(item, version_id="fixture", doc_id="d0001")
                  for item in (*proved, question("started"), question("open"))]
        files = FileTools(RuntimeContext("resolver", "fixture", True), issues=issues,
                          selected_issues=frozenset(item.id for item in issues))
        files.resolution_target = 10
        files.resolution_started_issues = ("started",)
        totals: dict[str, object] = {"resolved": 10, "unresolvable": 0, "still_open": 2}
        with self.assertRaises(FinishFailure) as result:
            finish_build(files, totals, lambda: None)
        self.assertIn("已开始待查疑问", result.exception.missing)
        self.assertNotIn("本轮剩余名额", result.exception.missing)

    def test_task_count_uses_frozen_scope_and_preserves_current_progress(self) -> None:
        worker = object.__new__(KnowledgeWorker)
        worker._batches = {}
        worker._resolver_finished = False
        worker._resolver_target = None
        worker.saved = None
        worker.review_overlay = None
        worker._resolver_frozen = frozenset({"本轮已答", "本轮未查"})
        worker._issues = {q.id: q for q in (answered("本轮已答"), question("本轮未查"), answered("跳过"))}
        task = json.loads(worker._task_text(StageTask("resolver", "逐项查证", None, 1)))
        self.assertEqual(task["实际冻结疑问数"], 2)
        self.assertEqual(worker._resolution_groups(), {
            "resolved": ["本轮已答"], "unresolvable": [], "still_open": ["本轮未查"],
        })


class RoundSequenceTests(IsolatedAsyncioTestCase):
    def make_worker(self) -> KnowledgeWorker:
        root = Path(self.enterContext(TemporaryDirectory()))
        raw = root / "text"
        raw.mkdir()
        doc = prepare_document("d0001", SourceInput("合成登记.txt", "星桥已实施登记。".encode(), simulated=True))
        (raw / "d0001.txt").write_bytes(doc.text.encode())

        async def emit(_: Progress) -> None:
            pass

        return KnowledgeWorker(ToolLoop(_DraftModel("shared")), prepare_batches("fixture", (doc,)),
                               raw, root / "wiki", emit)

    async def test_failed_freeze_does_not_claim_started_or_admit_analysis(self) -> None:
        worker = self.make_worker()
        await worker.execute(StageTask("extractor", "提取", "b0001", 1), Event())
        worker._issues["错号"] = worker._issues.pop(next(iter(worker._issues)))
        with self.assertRaises(RuntimeFailure) as failure:
            await worker.execute(StageTask("resolver", "查证", None, 1), Event())
        self.assertEqual(failure.exception.code, "INVALID_RESULT")
        self.assertFalse(worker._resolver_started)
        self.assertFalse(worker._resolver_frozen)
        with self.assertRaises(RuntimeFailure) as denied:
            await worker.execute(StageTask("analyzer", "核查", "b0001", 1), Event())
        self.assertEqual(denied.exception.code, "INVALID_RESULT")

    async def test_loaded_completed_resolution_allows_analysis_without_refreezing(self) -> None:
        first = self.make_worker()
        await first.execute(StageTask("extractor", "提取", "b0001", 1), Event())
        await first.execute(StageTask("resolver", "查证", None, 1), Event())
        result = ExtractorResult(fragments=list(first._extracted), pages=list(first._pages),
                                 issues=list(first._issues))
        groups = first._resolution_groups()
        checkpoint = ResolvedCandidate(
            sequence=1, carried=(), pages=first._pages.copy(), issues=first._issues.copy(),
            page_revisions=first._revisions.copy(), issue_revisions=first._issue_revisions.copy(),
            extraction={"b0001": result}, analysis={}, selected=first._selected,
            counts=(len(groups["resolved"]), len(groups["unresolvable"]), len(groups["still_open"])), organizer=None,
        )
        restored = self.make_worker()
        # 合成已验存档的加载结果，仅验证装入后的阶段准入，不接触真实档案。
        with patch("backend.wiki.runtime.knowledge.load_resolved", return_value=checkpoint):
            restored.restore_resolved(first._files.root.parent)
        self.assertEqual(restored._issues, first._issues)
        self.assertEqual(restored._selected, first._selected)
        with self.assertRaises(RuntimeFailure):
            await restored.execute(StageTask("resolver", "重复解疑", None, 1), Event())
        await restored.execute(StageTask("analyzer", "核查", "b0001", 1), Event())
        self.assertEqual(restored._checked, first._extracted)
        for key, issue in first._issues.items():
            self.assertEqual(restored._issues[key], issue)

    async def test_freeze_before_first_task_and_reject_second_initialization(self) -> None:
        worker = self.make_worker()
        await worker.execute(StageTask("extractor", "处理 {批次目录}", "b0001", 1), Event())
        expected = frozenset(worker._issues)
        self.assertEqual(len(expected), 2)
        task = StageTask("resolver", "逐项查证", None, 1)
        render = worker._task_text

        def observe(stage: StageTask, handoff: object = None) -> str:
            self.assertIsNone(handoff)
            self.assertEqual(worker._resolver_frozen, expected)
            text = render(stage)
            self.assertEqual(json.loads(text)["实际冻结疑问数"], len(expected))
            return text

        with patch.object(worker, "_task_text", side_effect=observe) as observed:
            await worker.execute(task, Event())
            observed.assert_called_once()
        progress = worker._issues.copy()
        self.assertTrue(any(q.outcome == "resolved" for q in progress.values()))
        self.assertEqual(worker._resolver_target, len(expected))
        self.assertEqual(worker._resolution_groups()["still_open"], [])
        with self.assertRaises(RuntimeFailure):
            await worker.execute(task, Event())
        self.assertEqual(worker._resolver_frozen, expected)
        self.assertEqual(worker._issues, progress)
