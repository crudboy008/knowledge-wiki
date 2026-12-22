"""合成撤回候选，验证实际材料、疑问、目录及证据边界。"""

import tempfile
import unittest
from dataclasses import replace
from pathlib import Path

from backend.wiki.application.withdrawal import maintained_pages, prepare_withdrawal
from backend.wiki.application.withdrawal_plan import WithdrawalPlan, plan_withdrawal
from backend.wiki.domain.materials import BuildError, SourceInput, UncheckedRange, digest
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.append_base import DerivedBase, read_batches
from backend.wiki.infrastructure.material_files import SourceManifest, preparation_bytes
from backend.wiki.infrastructure.page_manifest import PageManifest, validate_pages
from backend.wiki.runtime.files import Issue, PageInfo, PageSnapshot
from backend.wiki.runtime.knowledge_editor import header, references
from backend.wiki.runtime.knowledge_pages import initial_pages, manifest, render_pages, snapshot_bytes


def _snapshot(info: PageInfo, *body: str) -> PageSnapshot:
    lines = (*header(info), *body)
    return PageSnapshot(info, lines, references(lines))


def _fixture(*, shared: bool = False, fixed: bool = False) -> tuple[DerivedBase, PageManifest]:
    ids = ("d0001", "d0002", "d0003", "d0004")
    documents = tuple(prepare_document(key, SourceInput("合成说明.txt", f"合成事项 {key} 有说明。\n".encode()))
                      for key in ids)
    prepared = prepare_batches("base", documents, batch_chars=600)
    (batch,) = prepared.batches
    issues = {
        "removed": Issue("removed", "base", batch.fragments[0].fragment_id, "d0001", batch.batch_id,
                         "extractor", "退件疑问", ("d0001-c0001",), "缺少日期"),
        "expired": Issue("expired", "base", batch.fragments[1].fragment_id, "d0002", batch.batch_id,
                         "extractor", "另件发现但使用退件的疑问", ("d0002-c0001",), "缺少日期",
                         outcome="resolved", target="sole", resolution_citations=("d0001-c0001",)),
        "kept": Issue("kept", "base", batch.fragments[1].fragment_id, "d0002", batch.batch_id,
                      "extractor", "存续件的疑问", ("d0002-c0001",), "缺少日期"),
        "mounted": Issue("mounted", "base", batch.fragments[3].fragment_id, "d0004", batch.batch_id,
                         "analyzer", "未派发原件的疑问", ("d0004-c0001",), "缺少日期", related_issue="expired"),
    }
    pages = initial_pages()
    pages["sole"] = _snapshot(PageInfo("sole", "entities", "独占页", file_name="renamed-sole"),
                              "- 退件事实 [d0001-c0001]")
    pages["kept"] = _snapshot(PageInfo("kept", "entities", "存续页"),
                              "- 存续事实 [d0004-c0001]；参见 [[renamed-sole]]。")
    if shared:
        pages["shared"] = _snapshot(PageInfo("shared", "entities", "共享页", file_name="old-shared"),
                                    "- 重写前事实 [d0001-c0001] [d0002-c0001]")
        pages["related"] = _snapshot(PageInfo("related", "entities", "间接受影响页"),
                                     "- 独立有据事实 [d0002-c0001] [d0003-c0001]；参见 [[old-shared]]。")
    pages = render_pages(pages, issues, frozenset(), {doc.doc_id: doc.source.display_name for doc in documents})
    index = ["## 从哪里开始"]
    if fixed:
        index.append("- 退出件记载的规则 [d0001-c0001]")
    index.extend(("", "## 逐文件目录"))
    index.extend(f"- [[{key}]] — 可查内容" for key in pages if key not in {"_index", "skill", "sole"})
    index.append("- [[renamed-sole]] — 可查原件")
    pages["_index"] = _snapshot(pages["_index"].info, *index)
    source_manifest, _ = preparation_bytes(prepared)
    sources = SourceManifest.model_validate_json(source_manifest)
    known = {cite.cid: doc.doc_id for doc in documents for cite in doc.citations}
    page_manifest = PageManifest.model_validate_json(manifest(pages, prepared.run_id, known, model_catalog=True,
                                                              stable_link_ids=True))
    old_unchecked = tuple(UncheckedRange(part.doc_id, "合成说明.txt", batch.batch_id, part.fragment_id,
                                         part.start, part.end) for part in batch.fragments)
    base = DerivedBase(
        prepared.run_id, sources, documents, prepared.batches, tuple(pages.values()), tuple(issues.values()),
        old_unchecked, next_doc_number=9,
        page_links=tuple((entry.page_id, entry.links) for entry in page_manifest.pages if entry.links),
    )
    return base, page_manifest


class WithdrawalPreparationTests(unittest.TestCase):
    def _validate_local(self, base: DerivedBase, plan: WithdrawalPlan, page_manifest: PageManifest) -> dict[str, str]:
        prepared = prepare_withdrawal("candidate", base, plan)
        snapshots = {page.info.id: page for page in base.pages}
        before = {entry.page_id: (entry, snapshot_bytes(snapshots[entry.page_id]).decode())
                  for entry in page_manifest.pages}
        pages = maintained_pages(base, plan, before)
        candidate = page_manifest.model_copy(update={"run_id": prepared.run_id,
                                                     "pages": tuple(entry for entry, _ in pages.values())})
        data, _ = preparation_bytes(prepared)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            hashes = {}
            for entry, body in pages.values():
                file = root / entry.path
                file.parent.mkdir(parents=True, exist_ok=True)
                content = body.encode()
                file.write_bytes(content)
                hashes[entry.path] = digest(content)
            validate_pages(root, SourceManifest.model_validate_json(data),
                           candidate.model_dump_json(exclude_unset=True).encode(), hashes, publishing=True)
        return {key: body for key, (_, body) in pages.items()}

    def test_only_affected_and_late_docs_dispatch_in_mixed_batch(self) -> None:
        base, _ = _fixture(shared=True)
        plan = WithdrawalPlan("d0001", ("d0002",), ("d0003",), ("sole",), ("shared",), ())
        run = prepare_withdrawal("candidate", base, plan)
        assert run.derived_base is not None
        self.assertIs(run.withdrawal, plan)
        self.assertEqual(run.operation, "withdraw_source")
        self.assertEqual(run.documents, base.documents[1:])
        data, batches = preparation_bytes(run)
        self.assertEqual(SourceManifest.model_validate_json(data).documents, base.manifest.documents[1:])
        current, inherited = read_batches(batches, run.run_id)
        self.assertEqual(current[0].fragments, base.batches[0].fragments[1:3])
        self.assertEqual(inherited[0].fragments, base.batches[0].fragments[3:])
        self.assertEqual(inherited[0].batch_id, base.batches[0].batch_id)
        self.assertNotEqual(current[0].batch_id, inherited[0].batch_id)
        self.assertEqual(run.derived_base.unchecked, base.unchecked[3:])
        self.assertEqual(run.derived_base.next_doc_number, 9)
        issues = {issue.id: issue for issue in run.derived_base.issues}
        self.assertEqual(set(issues), {"expired", "kept", "mounted"})
        reopened = issues["expired"]
        self.assertEqual(reopened.outcome, "still_open")
        self.assertIsNone(reopened.target)
        self.assertEqual(reopened.citations, ("d0002-c0001",))
        self.assertEqual(reopened.resolution_citations, ())
        self.assertEqual(base.issues[1].outcome, "resolved")
        self.assertEqual(issues["kept"].batch_id, current[0].batch_id)
        self.assertIsNone(issues["mounted"].related_issue)
        seed = {page.info.id: snapshot_bytes(page).decode() for page in run.derived_base.pages}
        self.assertNotIn("sole", seed)
        self.assertNotIn("shared", seed)
        self.assertIn("独立有据事实", seed["related"])
        self.assertIn("[[shared]]", seed["related"])
        self.assertNotIn("[[renamed-sole]]", seed["kept"])
        self.assertNotIn("[d0001-c0001]", seed["questions-d0002"])
        self.assertIn("另件发现但使用退件的疑问", seed["questions-d0002"])
        self.assertIn(current[0].batch_id, seed["questions-d0002"])
        self.assertEqual(set(issue.id for issue in base.issues), {"removed", "expired", "kept", "mounted"})
        self.assertTrue(any("重写前事实" in line for page in base.pages for line in page.lines))

    def test_withdrawal_without_model_repairs_catalog_and_preserves_release_evidence(self) -> None:
        base, page_manifest = _fixture()
        plan = WithdrawalPlan("d0001", (), (), ("sole",), (), ())
        run = prepare_withdrawal("candidate", base, plan)
        self.assertFalse(run.batches)
        self.assertEqual(run.inherited_batches[0].batch_id, base.batches[0].batch_id)
        self.assertEqual(run.inherited_batches[0].fragments, base.batches[0].fragments[1:])
        pages = self._validate_local(base, plan, page_manifest)
        self.assertNotIn("sole", pages)
        self.assertNotIn("questions-d0001", pages)
        self.assertNotIn("[[renamed-sole]]", pages["_index"])
        self.assertNotIn("[[renamed-sole]]", pages["kept"])
        self.assertIn("[d0004-c0001]", pages["kept"])
        self.assertIn("另件发现但使用退件的疑问", pages["questions-d0002"])
        self.assertNotIn("已解决", pages["questions-d0002"])
        self.assertNotIn("[d0001-c0001]", pages["questions-d0002"])

    def test_owner_contract_exits_but_other_source_is_dispatched(self) -> None:
        base, _ = _fixture()
        key = "contract-d0001"
        contract = replace(_snapshot(PageInfo(key, "entities", "原合同"),
                                     "原条文 [d0001-c0001] 另件摘要 [d0002-c0001]"), source_doc_id="d0001")
        base = replace(base, pages=(*base.pages, contract))
        plan = plan_withdrawal(base, "d0001")
        self.assertIn(key, plan.retired_page_ids)
        self.assertNotIn(key, plan.rebuild_page_ids)
        self.assertEqual(plan.affected_doc_ids, ("d0002",))
        run = prepare_withdrawal("candidate", base, plan)
        assert run.derived_base
        self.assertNotIn(key, {page.info.id for page in run.derived_base.pages})
        self.assertEqual(base.pages[-1], contract)
        self.assertEqual([part.doc_id for batch in run.batches for part in batch.fragments], ["d0002"])

    def test_mixed_support_is_not_proof_and_verified_replacement_is_retained(self) -> None:
        base, _ = _fixture()
        mixed = replace(base.issues[1], resolution_citations=("d0001-c0001", "d0004-c0001"),
                        reason="失效答案", resolution_trace="旧记录", resolution_calls=("old",))
        independent = replace(mixed, id="proved", target="kept", linked_citations=("d0004-c0001",),
                              reason="存续事实")
        base = replace(base, issues=(base.issues[0], mixed, independent))
        plan = plan_withdrawal(base, "d0001")
        run = prepare_withdrawal("candidate", base, plan)
        assert run.derived_base
        reopened, resolved = run.derived_base.issues
        self.assertEqual((reopened.outcome, reopened.reason, reopened.resolution_calls), ("still_open", None, ()))
        self.assertEqual((resolved.outcome, resolved.resolution_citations), ("resolved", ("d0004-c0001",)))
        self.assertEqual([row["page_id"] for row in plan.unresolved], ["questions-d0002"])
        self.assertIn(mixed.id, plan.unresolved[0]["reason"])

    def test_only_target_is_rewritten_keep_original_proof_for_review(self) -> None:
        base, _ = _fixture(shared=True)
        pending = replace(base.issues[1], resolution_citations=("d0002-c0001",), target="shared",
                          reason="旧结论", resolution_trace="同版查读")
        base = replace(base, issues=(base.issues[0], pending))
        run = prepare_withdrawal("candidate", base, plan_withdrawal(base, "d0001"))
        assert run.derived_base
        issue, = run.derived_base.issues
        self.assertTrue(issue.review_required)
        self.assertEqual(issue.resolution_citations, pending.resolution_citations)
        page = next(p for p in run.derived_base.pages if p.info.id == "questions-d0002")
        self.assertIn("待复核", snapshot_bytes(page).decode())

    def test_replacement_proof_survives_rewrite_without_bringing_back_withdrawn_trace(self) -> None:
        base, _ = _fixture(shared=True)
        current = replace(base.issues[1], target="shared", reason="乙的独立结论",
                          linked_citations=("d0002-c0001",),
                          resolution_trace="原文 d0001 第 1 至 1 行、知识 sole 第 1 至 1 行、原文 d0002 第 1 至 1 行")
        base = replace(base, issues=(base.issues[0], current))
        plan = plan_withdrawal(base, "d0001")
        run = prepare_withdrawal("candidate", base, plan)
        assert run.derived_base
        item, = run.derived_base.issues
        self.assertTrue(item.review_required)
        self.assertEqual(item.outcome, "resolved")
        self.assertEqual(item.resolution_citations, current.linked_citations)
        self.assertEqual(item.resolution_trace, "原文 d0002 第 1 至 1 行")
        self.assertFalse(plan.unresolved)
        self.assertIn("d0001", current.resolution_trace or "")

    def test_reopening_one_question_preserves_siblings_current_link_after_reload(self) -> None:
        from backend.wiki.infrastructure.append_base import _read_issues
        base, _ = _fixture()
        sibling = replace(base.issues[2], outcome="resolved", target="kept", reason="已重定位",
                          resolution_citations=("d0003-c0001",), linked_citations=("d0004-c0001",))
        base = replace(base, issues=(*base.issues[:2], sibling, base.issues[3]))
        run = prepare_withdrawal("candidate", base, plan_withdrawal(base, "d0001"))
        assert run.derived_base
        doc = next(p for p in run.derived_base.pages if p.info.id == "questions-d0002")
        body = snapshot_bytes(doc).decode()
        self.assertIn("处置依据定位：[[kept]] [d0004-c0001]", body)
        self.assertIn("原处置证据（历史）：[d0003-c0001]", body)
        self.assertNotIn("[d0001-c0001]", body)
        fragments = {part.fragment_id: (part.doc_id, batch.batch_id)
                     for batch in run.inherited_batches for part in batch.fragments}
        citations = {c.cid for source in run.documents for c in source.citations}
        reread = _read_issues((doc,), fragments, citations, run.run_id)
        restored = next(item for item in reread if item.id == sibling.id)
        self.assertEqual(restored.linked_citations, sibling.linked_citations)
        self.assertEqual(restored.resolution_citations, sibling.resolution_citations)

    def test_unmodified_question_book_can_still_challenge_another_book(self) -> None:
        base, _ = _fixture()
        sibling = replace(base.issues[2], outcome="resolved", target="kept", reason="仍受质疑",
                          resolution_citations=("d0004-c0001",))
        challenge = replace(base.issues[3], related_issue=sibling.id)
        base = replace(base, issues=(*base.issues[:2], sibling, challenge))
        run = prepare_withdrawal("candidate", base, plan_withdrawal(base, "d0001"))
        assert run.derived_base
        doc = next(p for p in run.derived_base.pages if p.info.id == "questions-d0002")
        self.assertIn("原结论已被质疑，关联疑问 mounted", snapshot_bytes(doc).decode())

    def test_withdrawal_review_requires_historical_proof_not_new_call_numbers(self) -> None:
        from backend.wiki.runtime.build_files import _assess_links
        from backend.wiki.runtime.files import FileTools, RuntimeContext
        from backend.wiki.runtime.knowledge_editor import KnowledgeEditor
        from backend.wiki.runtime.protocol import JsonObject

        base, _ = _fixture()
        pending = replace(base.issues[1], resolution_citations=("d0002-c0001",), reason="原结论",
                          resolution_trace="原查读位置", review_required=True)
        editor = KnowledgeEditor([], {}, {"d0002-c0001": ("d0002", "合成说明")})
        files = FileTools(RuntimeContext("organizer", "candidate", True), editor=editor)
        problems: JsonObject = {}
        _assess_links(files, {pending.id: pending}, (pending.id,), problems)
        self.assertTrue(problems)
        files._withdrawal_inherited = frozenset({pending.id})
        problems.clear()
        _assess_links(files, {pending.id: pending}, (pending.id,), problems)
        self.assertFalse(problems)
        for invalid in (replace(pending, resolution_trace=None),
                        replace(pending, resolution_citations=("d0001-c0001",))):
            problems.clear()
            _assess_links(files, {pending.id: invalid}, (pending.id,), problems)
            self.assertTrue(problems)

    def test_fixed_catalog_is_rebuilt_locally_if_its_only_evidence_withdraws(self) -> None:
        base, page_manifest = _fixture(fixed=True)
        plan = WithdrawalPlan("d0001", (), (), ("sole",), (), ())
        pages = self._validate_local(base, plan, page_manifest)
        self.assertNotIn("退出件记载的规则", pages["_index"])
        self.assertIn("[[kept]]", pages["_index"])
        self.assertIn("[[questions-d0002]]", pages["_index"])

    def test_shared_fixed_page_without_execution_is_rejected(self) -> None:
        base, _ = _fixture(fixed=True)
        pages = tuple(_snapshot(page.info, "- 共同支持的规则 [d0001-c0001] [d0002-c0001]")
                      if page.info.id == "_index" else page for page in base.pages)
        base = replace(base, pages=pages)
        plan = WithdrawalPlan("d0001", (), (), ("sole",), ("_index",), ())
        with self.assertRaisesRegex(BuildError, "固定知识页"):
            prepare_withdrawal("candidate", base, plan)

        plan = replace(plan, affected_doc_ids=("d0002",))
        run = prepare_withdrawal("candidate", base, plan)
        assert run.derived_base is not None
        index = next(page for page in run.derived_base.pages if page.info.id == "_index")
        self.assertNotIn("共同支持的规则", snapshot_bytes(index).decode())
        self.assertIn("[[kept]]", snapshot_bytes(index).decode())
        self.assertEqual(index.info, next(page.info for page in base.pages if page.info.id == "_index"))

    def test_unplanned_direct_citation_prevents_preparation(self) -> None:
        base, _ = _fixture(shared=True)
        plan = WithdrawalPlan("d0001", (), (), ("sole",), (), ())
        with self.assertRaisesRegex(BuildError, "仍指向退出原件"):
            prepare_withdrawal("candidate", base, plan)

    def test_last_source_cannot_be_removed(self) -> None:
        base, _ = _fixture()
        plan = WithdrawalPlan("d0001", (), (), (), (), ())
        with self.assertRaisesRegex(BuildError, "最后一份原件"):
            prepare_withdrawal("candidate", replace(base, documents=base.documents[:1]), plan)
