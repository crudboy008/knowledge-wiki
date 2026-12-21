"""隔离验证共享候选、逐项解疑和来源条款，不发模型请求。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase
from unittest.mock import patch

from backend.tests.test_knowledge import KnowledgeFixtureModel, LegacyKnowledgeWorker
from backend.wiki.application.build_ports import Progress
from backend.wiki.domain.materials import BilingualMap, LineMapping, SourceInput, digest
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.runtime.files import FileTools, PageInfo, PageSnapshot, ResolutionFailure, RuntimeContext, StaleRevision
from backend.wiki.runtime.knowledge import _SharedAttempt
from backend.wiki.runtime.knowledge_editor import KnowledgeEditor, header, links_for, references
from backend.wiki.runtime.knowledge_pages import initial_pages, issue_summaries, legacy_render_pages, snapshot_bytes, split_long_pages
from backend.wiki.runtime.loop import ToolLoop, _tool_reason
from backend.wiki.runtime.protocol import Role, RuntimeFailure, Scope
from backend.wiki.runtime.schema import (
    EditPage, EditText, ListIssues, ListPages, ReadLines, RegisterIssue, RelinkIssue, ResolveIssue, Search, Strict, WritePage,
)


class SharedKnowledgeTest(TestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        self.raw = root / "text"
        self.raw.mkdir()
        zh = "第一条甲可出售资产。\n\n1. 出售前须取得乙书面同意。\n".encode()
        en = b"Sale provision.\nPrior written consent from the other party is required.\n"
        bilingual = BilingualMap(digest(zh), digest(en), (LineMapping((1, 1), (1, 1)), LineMapping((3, 3), (2, 2))))
        docs = (
            prepare_document("d1", SourceInput("合同.txt", "第一条甲可出售资产。\n\n但须获得书面同意。\n".encode())),
            prepare_document("d2", SourceInput("主体披露.txt", "另一来源确认乙事项。美国特拉华州公司登记编号为 ZZ-002。\n".encode())),
            prepare_document("d3", SourceInput("初始主体.txt", "甲事项涉及英国英格兰主体登记编号 ZZ-001。星桥交易于十月十七日完成。\n".encode())),
            prepare_document("d4", SourceInput("双语合同.txt", zh, en_bytes=en, bilingual=bilingual)),
            prepare_document("d5", SourceInput("交割信息.txt", "星桥交易的交割收款银行为甲银行。\n".encode())),
        )
        # 每份资料单独落批，分别核对跨批知识编辑和原文阅读授权。
        self.prepared = prepare_batches("fixture", docs, batch_chars=max(len(doc.text) for doc in docs))
        self.assertEqual([[p.doc_id for p in b.fragments] for b in self.prepared.batches],
                         [[doc.doc_id] for doc in docs])
        for doc in docs:
            self.raw.joinpath(doc.doc_id + ".txt").write_bytes(doc.text.encode())

        async def emit(progress: Progress) -> None:
            pass

        model = KnowledgeFixtureModel()
        self.worker = LegacyKnowledgeWorker(ToolLoop(model), self.prepared, self.raw, root / "wiki", emit)
        self.worker._files.initialize()
        self.worker._commit(initial_pages(), {}, "隔离夹具初始化")
        self.addCleanup(lambda: self.assertEqual(model.requests, []))

    def open(self, role: Role, batch: str | None = None, *, public_build: bool = False) -> tuple[_SharedAttempt, FileTools]:
        attempt = _SharedAttempt(self.worker)
        pages = attempt.pages()
        source_parts = None
        if role == "organizer":
            source_parts = {doc.id: frozenset(part.segment if part.segment_count > 1 else None for part in doc.fragments)
                            for doc in self.worker._documents}
        tools = FileTools(RuntimeContext(role, "fixture", True, batch),
                          raw_root=self.raw if role != "organizer" else None,
                          wiki_root=self.worker._files.root, pages=pages,
                          documents=self.worker._documents if role != "organizer" else (), source_parts=source_parts,
                          editor=KnowledgeEditor([page.info for page in pages], self.worker._source_names,
                                                 self.worker._evidence_text), shared=attempt,
                          selected_issues=frozenset(self.worker._issues), public_build=public_build)
        tools.begin()
        return attempt, tools

    @staticmethod
    def tool(tools: FileTools, command: Strict, call: str = "合成调用") -> dict[str, Any]:
        tools.set_call_id(call)
        return tools.execute(command, lambda: None).data

    def read(self, tools: FileTools, target: str, start: int, end: int, *, scope: Scope = "wiki",
             call: str = "合成读取") -> dict[str, Any]:
        return self.tool(tools, ReadLines(scope=scope, target=target, start=start, end=end), call)

    def edit(self, tools: FileTools, page: str | None, anchor: str, content: dict[str, Any], citations: list[str],
             revision: int | None = None) -> dict[str, Any]:
        return self.tool(tools, EditPage(page_id=page, anchor=anchor, revision=revision, reason="保留独立合成事实",
                                         content=json.dumps(content, ensure_ascii=False), citations=citations))

    def create(self, tools: FileTools, name: str, text: str, citations: list[str], *,
               identity: str | None = None) -> dict[str, Any]:
        self.tool(tools, Search(scope="wiki", query=name, cursor=None))
        body = {"text": text}
        if identity is not None:
            body["identity"] = identity
        return self.edit(tools, None, f"实体:{name}", body, citations)

    def seed(self) -> str:
        _, tools = self.open("extractor", "b0003")
        proof = self.read(tools, "d3", 1, 1, scope="raw")["citations"]
        edit = self.create(tools, "共享主体", "甲事项来自初始主体", proof, identity="ZZ-001")
        self.read(tools, edit["page_id"], edit["start"], edit["end"])
        return str(edit["page_id"])

    def test_build_catalog_guides_category_and_page_range_without_authorizing_a_guess(self) -> None:
        page = self.seed()
        _, tools = self.open("analyzer", "b0002")
        for wrong in ("null", "实体"):
            failed = self.tool(tools, ListPages(category=wrong))
            self.assertEqual(failed["pages"], [])
            self.assertIn("null", failed["next_action"])
            self.assertNotIn(page, failed["next_action"])
        catalog = self.tool(tools, ListPages(category=None))
        item = next(p for p in catalog["pages"] if p["page_id"] == page)
        self.assertEqual(item["category"], "entities")
        self.assertIn("line_count", catalog["next_action"])
        self.assertRegex(page, r"^p[0-9a-f]{12}$")
        with self.assertRaises(RuntimeFailure) as denied:
            self.read(tools, page[:-1], 1, 1)
        self.assertEqual(denied.exception.code, "FORBIDDEN")
        self.assertEqual(len(self.read(tools, page, 1, item["line_count"])["lines"]), item["line_count"])

    def test_legacy_organizer_payload_cannot_bypass_the_current_format_or_echo_input(self) -> None:
        page = self.seed()
        _, tools = self.open("organizer")
        before = self.read(tools, page, 1, 8)
        with self.assertRaises(RuntimeFailure) as denied:
            self.edit(tools, page, "追加事实", {"text": "无权输入的敏感内容"}, before["citations"], before["revision"])
        self.assertEqual(denied.exception.code, "FORBIDDEN")
        notice = _tool_reason(denied.exception, "edit_page")
        self.assertIn("整理", notice)
        self.assertNotIn("敏感内容", notice)
        self.assertEqual(before["lines"], self.read(tools, page, 1, 8)["lines"])

    def test_navigation_accepts_model_topics_but_only_real_targets(self) -> None:
        page = self.seed()
        _, tools = self.open("organizer")
        for target in ("_index", "skill"):
            self.read(tools, target, 1, 1)
            with self.assertRaises(RuntimeFailure):
                self.tool(tools, EditText(page_id=target, content="海底观测 [[../unknown]]"))
            written = self.tool(tools, EditText(page_id=target, content=f"海底观测 [[{page}]]"))
            checked = self.read(tools, target, written["start"], written["end"])
            self.assertIn("海底观测", str(checked["lines"]))

    def test_stale_revision_rejected_and_both_committed_edits_survive_attempt_closure(self) -> None:
        page = self.seed()
        failed, first = self.open("extractor", "b0001")
        _, second = self.open("extractor", "b0002")
        old_first = self.read(first, page, 1, 8)["revision"]
        old_second = self.read(second, page, 1, 8)["revision"]
        raw_first = self.read(first, "d1", 1, 3, scope="raw")["citations"]
        raw_second = self.read(second, "d2", 1, 1, scope="raw")["citations"]
        changed = self.edit(first, page, "追加事实", {"text": "甲参与临时尝试"}, raw_first, old_first)
        with self.assertRaises(StaleRevision):
            self.edit(second, page, "追加事实", {"text": "乙独立事实"}, raw_second, old_second)
        latest = self.read(second, page, 1, 8)["revision"]
        self.assertEqual(latest, changed["revision"])
        kept = self.edit(second, page, "追加事实", {"text": "乙独立事实"}, raw_second, latest)
        self.read(second, page, kept["start"], kept["end"])
        failed.active = False
        after = "\n".join(self.worker._pages[page].lines)
        self.assertIn("乙独立事实", after)
        self.assertIn("甲参与临时尝试", after)

    def test_committed_target_remains_available_for_an_existing_deferred_link(self) -> None:
        _, source = self.open("extractor", "b0001")
        first = self.read(source, "d1", 1, 3, scope="raw")["citations"][0]
        self.tool(source, ListPages(category=None))
        saved = self.tool(source, WritePage(page_id="source-entry", title="原有条目", aliases=[],
                                          content=f"- 补充资料见 [[later-entry]]。[{first}]"))
        self.read(source, "source-entry", saved["start"], saved["end"])
        failed, reviewer = self.open("analyzer", "b0002")
        second = self.read(reviewer, "d2", 1, 1, scope="raw")["citations"][0]
        self.tool(reviewer, ListPages(category=None))
        self.tool(reviewer, WritePage(page_id="later-entry", title="补充条目", aliases=[],
                                      content=f"- 另一来源确认乙事项。[{second}]"))
        failed.active = False
        self.assertIn("later-entry", self.worker._pages)
        self.assertIn("later-entry", links_for(self.worker._pages["source-entry"].lines))

    def test_cross_page_change_can_use_committed_edit_from_closed_attempt(self) -> None:
        page = self.seed()
        failed, first = self.open("extractor", "b0001")
        _, second = self.open("extractor", "b0002")
        old = self.read(first, page, 1, 8)["revision"]
        raw_first = self.read(first, "d1", 1, 3, scope="raw")["citations"]
        changed = self.edit(first, page, "追加事实", {"text": "甲参与临时尝试"}, raw_first, old)
        self.assertIn("甲参与临时尝试", self.read(second, page, changed["end"], changed["end"])["lines"][0])
        raw_second = self.read(second, "d2", 1, 1, scope="raw")["citations"]
        derived = self.create(second, "依赖主体", "乙事实依赖已读候选内容", raw_second)
        failed.active = False
        self.assertIn("甲参与临时尝试", self.read(second, page, changed["end"], changed["end"])["lines"][0])
        self.assertIn("乙事实依赖已读候选内容", self.read(second, derived["page_id"], derived["end"], derived["end"])["lines"][0])

    def test_committed_issue_and_dependent_page_survive_attempt_closure(self) -> None:
        failed, first = self.open("analyzer", "b0001")
        before = self.read(first, "d1", 1, 3, scope="raw")["citations"]
        pending = self.tool(first, RegisterIssue(fragment_id="f0001", question="是否需要股东同意？",
                                                 citations=before, needed="股东约定"))
        _, second = self.open("analyzer", "b0002")
        queue = self.tool(second, ListIssues(cursor=None))
        self.assertEqual(queue["issues"][0]["issue_id"], pending["issue_id"])
        own = self.read(second, "d2", 1, 1, scope="raw")["citations"]
        derived = self.create(second, "关联材料", "同意事项依赖刚读到的疑问", own)
        failed.active = False
        self.assertIn(pending["issue_id"], self.worker._issues)
        self.assertIn(derived["page_id"], self.worker._pages)

    def test_verified_different_registration_numbers_preserve_both_similar_names(self) -> None:
        original = self.seed()
        _, tools = self.open("extractor", "b0002")
        proof = self.read(tools, "d2", 1, 1, scope="raw")["citations"]
        separate = self.create(tools, "共享主体", "另一家公司", proof, identity="ZZ-002")["page_id"]
        self.assertNotEqual(original, separate)
        self.assertEqual("共享主体", self.worker._pages[separate].info.title)
        self.assertIn("ZZ-002", self.worker._pages[separate].lines[-1])

    def test_announcement_edit_reports_safe_corrections_without_relaxing_scope(self) -> None:
        _, tools = self.open("extractor", "b0002")
        ids = self.read(tools, "d2", 1, 1, scope="raw")["citations"]
        self.tool(tools, Search(scope="wiki", query="合成主体", cursor=None))
        for anchor, body, refs, expected in (
            ("来源:d2", {"text": "摘要"}, ids, "来源登记由程序维护"),
            ("实体:合成主体", {"text": "摘要"}, ["禁止回显"], "完整读到"),
        ):
            with self.subTest(anchor=anchor), self.assertRaises(RuntimeFailure) as failure:
                self.edit(tools, None, anchor, body, refs)
            reason = _tool_reason(failure.exception, "edit_page")
            self.assertIn(expected, reason)
            self.assertNotIn("禁止回显", reason)
            self.assertEqual(failure.exception.code, "FORBIDDEN" if refs != ids else "INVALID_ARGUMENT")

        # 来源名与正文没有合同格式，仍允许由模型明确选择页类，绝不替它判定事实。
        page = self.tool(tools, WritePage(page_id="contract-d2", title="分类由提取者决定", content=f"模型判断。[{ids[0]}]"))
        self.assertEqual("contract-d2", page["page_id"])
        existing_source = self.tool(tools, WritePage(page_id="amendment-d1", title="跨批候选", content=f"模型判断。[{ids[0]}]"))
        self.read(tools, existing_source["page_id"], existing_source["start"], existing_source["end"])
        with self.assertRaises(RuntimeFailure):
            self.tool(tools, WritePage(page_id="amendment-d999", title="资料不存在", content=f"模型判断。[{ids[0]}]"))

    def test_rejected_edit_explains_readback_and_existing_page_anchor(self) -> None:
        _, tools = self.open("extractor", "b0002")
        ids = self.read(tools, "d2", 1, 1, scope="raw")["citations"]
        created = self.create(tools, "乙机构", "另一来源确认乙事项", ids)
        page = created["page_id"]
        body = {"text": "乙登记地点为美国特拉华州"}
        with self.assertRaises(RuntimeFailure) as pending:
            self.edit(tools, page, "追加事实", body, ids, created["revision"])
        self.assertEqual(pending.exception.code, "INVALID_RESULT")
        self.assertIn(f"第 {created['start']} 至 {created['end']} 行", _tool_reason(pending.exception, "edit_page"))
        revision = self.read(tools, page, created["start"], created["end"])["revision"]
        with self.assertRaises(RuntimeFailure) as anchor:
            self.edit(tools, page, "实体:乙机构", body, ids, revision)
        self.assertEqual(anchor.exception.code, "INVALID_ARGUMENT")
        self.assertIn("追加事实", _tool_reason(anchor.exception, "edit_page"))
        saved = self.edit(tools, page, "追加事实", body, ids, revision)
        checked = self.read(tools, page, saved["start"], saved["end"])
        self.assertIn(body["text"], checked["lines"][-1])

    def test_legacy_entity_edit_keeps_pending_links_and_rejects_paths(self) -> None:
        target = self.seed()
        _, tools = self.open("extractor", "b0002")
        ids = self.read(tools, "d2", 1, 1, scope="raw")["citations"]
        self.tool(tools, Search(scope="wiki", query="乙机构", cursor=None))
        pages = set(self.worker._pages)
        unknown = "unknown-page-do-not-echo"
        invalid = f"../../{unknown}.md"
        body = {"text": "乙机构涉及甲事项", "links": [invalid]}
        with self.assertRaises(RuntimeFailure) as failure:
            self.edit(tools, None, "实体:乙机构", body, ids)
        self.assertEqual(failure.exception.code, "INVALID_ARGUMENT")
        reason = _tool_reason(failure.exception, "edit_page")
        self.assertIn("未满足字段格式、长度或内容要求", reason)
        self.assertNotIn(invalid, reason)
        self.assertEqual(set(self.worker._pages), pages)

        hits = self.tool(tools, Search(scope="wiki", query="共享主体", cursor=None))["hits"]
        self.assertEqual(hits[0]["target"], target)
        saved = self.edit(tools, None, "实体:乙机构", {**body, "links": [hits[0]["target"], unknown]}, ids)
        checked = self.read(tools, saved["page_id"], saved["start"], saved["end"])
        self.assertEqual(links_for(checked["lines"]), (target, unknown))

    def test_metric_edit_rejects_nonentity_link_and_retries_with_entity_directory(self) -> None:
        target = self.seed()
        _, tools = self.open("extractor", "b0002")
        ids = self.read(tools, "d2", 1, 1, scope="raw")["citations"]
        self.tool(tools, Search(scope="wiki", query="合成指标", cursor=None))
        index = self.tool(tools, ListPages(category="index"))["pages"][0]["page_id"]
        body = {"name": "合成指标", "value": "1", "currency": "不适用", "unit": "项", "period": "未披露",
                "definition": "合成事项总数", "nature": "披露", "links": [index]}
        with self.assertRaises(RuntimeFailure) as failure:
            self.edit(tools, None, "指标:d2", body, ids)
        self.assertEqual(failure.exception.code, "INVALID_ARGUMENT")
        reason = _tool_reason(failure.exception, "edit_page")
        self.assertIn("关联页不属于实体分类", reason)
        self.assertIn("列出页面时指定 entities（实体分类）", reason)
        self.assertNotIn(index, reason)
        self.assertNotIn("pending_links", reason)
        self.assertNotIn("metrics-d2", self.worker._pages)

        entities = self.tool(tools, ListPages(category="entities"))["pages"]
        self.assertEqual(entities[0]["page_id"], target)
        saved = self.edit(tools, None, "指标:d2", {**body, "links": [entities[0]["page_id"]]}, ids)
        checked = self.read(tools, saved["page_id"], saved["start"], saved["end"])
        self.assertEqual(links_for(checked["lines"]), (target,))

    def test_readback_hint_skips_read_lines_and_obeys_each_read_limit(self) -> None:
        _, tools = self.open("extractor", "b0002")
        proof = self.read(tools, "d2", 1, 1, scope="raw")["citations"]
        with patch("backend.wiki.runtime.files._MAX_LINES", 3):
            saved = self.create(tools, "合成主体", "另一来源确认乙事项", proof)
            page = saved["page_id"]
            self.assertIn("第 1 至 3 行", saved["next_action"])
            # 先跳读中间一行。补齐前段后，提示必须跳过已经读完的位置。
            middle = self.read(tools, page, 3, 3)
            self.assertIn("第 1 至 2 行", middle["next_action"])
            first = self.read(tools, page, 1, 2)
            self.assertIn("第 4 至 6 行", first["next_action"])
        lines = self.worker._pages[page].lines
        limit = max(len(line.encode("utf-8")) for line in lines)
        with patch("backend.wiki.runtime.files._MAX_READ_BYTES", limit):
            receipt = self.read(tools, page, 4, 4)
            for start in range(5, len(lines) + 1):
                end = start
                while end < len(lines) and sum(len(line.encode()) for line in lines[start-1:end+1]) <= limit:
                    end += 1
                self.assertIn(f"第 {start} 至 {end} 行", receipt["next_action"])
                receipt = self.read(tools, page, start, start)
            self.assertNotIn("next_action", receipt)  # 完整回读无需继续指路。

    def test_explicit_quote_must_be_real_and_the_model_chooses_its_span(self) -> None:
        _, tools = self.open("extractor", "b0001")
        raw = self.read(tools, "d1", 1, 3, scope="raw")
        self.tool(tools, Search(scope="wiki", query="合同", cursor=None))
        fields = {"section": "第一条", "quotation": "并不存在的引文。", "language": "中文原件",
                  "status": "原条款", "text": "资产处置约定"}
        with self.assertRaises(RuntimeFailure):
            self.edit(tools, None, "合同:d1", fields, raw["citations"])
        fields["quotation"] = "第一条甲可出售资产。 但须获得书面同意。"
        edit = self.edit(tools, None, "合同:d1", fields, raw["citations"])
        page_id, start, end = edit["page_id"], edit["start"], edit["end"]
        clause = self.read(tools, page_id, end, end)
        self.assertIn("但须获得书面同意", clause["lines"][0])
        self.assertIn(f"第 {start} 至 {end - 1} 行", clause["next_action"])
        self.assertNotIn("追加条款", clause["next_action"])
        verified = self.read(tools, page_id, start, end)
        self.assertIn("追加条款", verified["next_action"])
        self.assertIn("资料 d1", verified["next_action"])

        _, other_batch = self.open("extractor", "b0002")
        existing = self.read(other_batch, page_id, start, end)
        self.assertEqual(existing["lines"], verified["lines"])
        self.assertIn("资料 d1", existing["next_action"])
        other_source = self.read(other_batch, "d1", 1, 1, scope="raw")
        self.assertTrue(other_source["citations"])
        own = self.read(other_batch, "d2", 1, 1, scope="raw")["citations"]
        added = self.tool(other_batch, EditText(page_id=page_id, content=f"另一来源确认乙事项。[{own[0]}]"))
        self.assertIn("另一来源确认乙事项", self.read(other_batch, page_id, added["end"], added["end"])["lines"][0])

    def test_unconfirmed_names_do_not_acquire_links_by_filename(self) -> None:
        _, author = self.open("extractor", "b0003")
        source = self.read(author, "d3", 1, 1, scope="raw")["citations"]
        self.tool(author, Search(scope="wiki", query="公告中的交易", cursor=None))
        announcement = self.edit(author, None, "实体:公告中的交易", {
            "text": "本公告提及另行订立的协议", "pending_links": ["合同", "未导入附件"],
        }, source)
        _, extractor = self.open("extractor", "b0001")
        proof = self.read(extractor, "d1", 1, 3, scope="raw")["citations"]
        self.tool(extractor, Search(scope="wiki", query="合同", cursor=None))
        target = self.edit(extractor, None, "合同:d1", {"section": "第一条",
                           "quotation": "第一条甲可出售资产。 但须获得书面同意。", "language": "中文原件",
                           "status": "原条款", "text": "资产处置约定"}, proof)
        finalized = legacy_render_pages(self.worker._pages, {}, frozenset(), self.worker._source_names, organized=True)
        report = finalized[announcement["page_id"]]
        self.assertNotIn(target["page_id"], links_for(report.lines))
        self.assertIn("未导入附件", "\n".join(report.lines))
        self.assertGreaterEqual(len(report.lines), len(self.worker._pages[announcement["page_id"]].lines))

    def test_bilingual_citations_are_independent_and_may_be_combined_explicitly(self) -> None:
        _, tools = self.open("extractor", "b0004")
        raw = self.read(tools, "d4", 1, 3, scope="raw")
        self.assertEqual(raw["citations"], ["d4-c0001", "d4-c0002"])
        self.tool(tools, Search(scope="wiki", query="双语合同", cursor=None))
        accepted = self.tool(tools, WritePage(page_id="contract-d4", title="独立引用",
                                             content="原文仅引首段。[d4-c0001]"))
        receipt = self.read(tools, accepted["page_id"], accepted["start"], accepted["end"])
        self.assertEqual(receipt["citations"], ["d4-c0001"])
        both = self.tool(tools, EditText(page_id="contract-d4", content="主动并列两处依据。[d4-c0001] [d4-c0002]"))
        self.assertCountEqual(self.read(tools, both["page_id"], both["start"], both["end"])["citations"], raw["citations"])

    def test_shared_name_without_registration_keeps_evidenced_jurisdictions_separate(self) -> None:
        page_ids = []
        for doc, batch, place in (("d2", "b0002", "美国特拉华州"), ("d3", "b0003", "英国英格兰")):
            _, tools = self.open("extractor", batch)
            source = self.read(tools, doc, 1, 1, scope="raw")["citations"]
            self.tool(tools, Search(scope="wiki", query="同名主体", cursor=None))
            written = self.edit(tools, None, "实体:同名主体", {"text": f"所在辖区为{place}", "identity_context": place}, source)
            page_ids.append(written["page_id"])
        self.assertEqual(len(set(page_ids)), 2)
        self.assertEqual("同名主体", self.worker._pages[page_ids[-1]].info.title)
        self.assertIn("英国英格兰", self.worker._pages[page_ids[-1]].lines[-1])

    def test_wrong_price_stays_visible_for_evaluation_without_changing_the_real_reference(self) -> None:
        _, extractor = self.open("extractor", "b0003")
        proof = self.read(extractor, "d3", 1, 1, scope="raw")["citations"]
        page = self.create(extractor, "星桥交易", "星桥交易于十月十七日完成。", proof)
        self.read(extractor, page["page_id"], page["start"], page["end"])
        registered = self.tool(extractor, RegisterIssue(fragment_id="f0003", question="星桥交易的交割价格是多少？",
                                                        citations=proof, needed="交割价格"))
        _, resolver = self.open("resolver")
        self.tool(resolver, ListIssues(cursor=None))
        self.read(resolver, page["page_id"], page["end"], page["end"], call="交割信息回执")
        result = ResolveIssue(issue_id=registered["issue_id"], outcome="resolved", target=page["page_id"],
                              reason="确认每股价格为人民币37元", calls=["交割信息回执"], citations=proof, needed=None)
        receipt = self.tool(resolver, result)
        self.assertIn(result.reason, receipt["reason"])
        self.assertEqual(receipt["resolution_citations"], proof)
        self.assertEqual(self.worker._issues[registered["issue_id"]].outcome, "resolved")

    def test_changed_evidence_requires_model_to_reselect_delivered_rows(self) -> None:
        _, extractor = self.open("extractor", "b0004")
        self.read(extractor, "d4", 1, 3, scope="raw")
        target = "contract-d4"
        self.tool(extractor, Search(scope="wiki", query="试用范围", cursor=None))
        edit = self.tool(extractor, WritePage(page_id=target, title="试用范围",
                         content="许可已经生效。[d4-c0001]\n附件允许编辑。[d4-c0001]"))
        row = edit["end"] - 1
        self.read(extractor, target, edit["start"], edit["end"])
        issue = self.tool(extractor, RegisterIssue(fragment_id="f0004", question="许可是否已生效？",
                          citations=["d4-c0001"], needed="实施记录"))["issue_id"]
        _, resolver = self.open("resolver")
        self.tool(resolver, ListIssues(cursor=None))
        self.read(resolver, target, row, row + 1, call="读两条")
        decision = ResolveIssue(issue_id=issue, outcome="resolved", target=target, reason="材料记载已经生效",
                                calls=["读两条"], citations=["d4-c0001"], needed=None)
        for rows in (None, [], [row - 1], [row, row]):
            with self.subTest(rows=rows), self.assertRaises(ResolutionFailure):
                self.tool(resolver, decision.model_copy(update={"rows": rows}))
        self.tool(resolver, decision.model_copy(update={"rows": [row]}))
        prior = self.worker._issues[issue]
        self.assertEqual(len(prior.resolution_facts), 1)
        _, checker = self.open("analyzer", "b0004")
        self.tool(checker, ListIssues(cursor=None))
        self.read(checker, "d4", 1, 3, scope="raw")
        self.read(checker, target, row, row + 1)
        checker.begin_response()
        self.tool(checker, EditText(page_id=target, start=row, end=row, content="许可尚未生效。[d4-c0001]"))
        self.read(checker, target, row, row + 1)
        self.assertEqual(checker._lost_resolutions(), [{"issue_id": issue, "target": target}])
        self.assertEqual(self.worker._issues[issue], prior)
        checker.begin_response()
        self.tool(checker, EditText(page_id=target, start=row, end=row + 1,
                                   content="许可已启用。[d4-c0002]\n可编辑附件。[d4-c0001]"))
        self.read(checker, target, row, row + 1)
        update = RelinkIssue(issue_id=issue, target=target, rows=[row], citations=["d4-c0002"])
        _, other = self.open("analyzer", "b0003")
        self.tool(other, ListIssues(cursor=None))
        self.read(other, "d4", 1, 3, scope="raw")
        self.read(other, target, row, row + 1)
        other.begin_response()
        with self.assertRaises(RuntimeFailure) as denied:
            self.tool(other, update)
        self.assertEqual(denied.exception.code, "FORBIDDEN")
        self.assertEqual(self.worker._issues[issue], prior)
        with self.assertRaises(RuntimeFailure):  # 回读尚未交付。
            self.tool(checker, update)
        checker.begin_response()
        with self.assertRaises(RuntimeFailure):
            self.tool(checker, update.model_copy(update={"rows": [row + 1]}))
        self.tool(checker, update)
        self.assertFalse(checker._lost_resolutions())
        current = self.worker._issues[issue]
        self.assertEqual((current.reason, current.resolution_trace, current.resolution_citations),
                         (prior.reason, prior.resolution_trace, prior.resolution_citations))
        self.assertEqual(current.linked_citations, ("d4-c0002",))
        rendered = legacy_render_pages(self.worker._pages, self.worker._issues, frozenset((issue,)),
                                self.worker._source_names, organized=True)["questions-d4"]
        self.assertIn("- 处置依据定位：[[contract-d4]] [d4-c0002]", rendered.lines)
        self.assertIn("- 原处置证据（历史）：[d4-c0001]", rendered.lines)

    def test_unrelated_claim_with_own_read_receipt_is_a_model_error(self) -> None:
        _, extractor = self.open("extractor", "b0003")
        proof = self.read(extractor, "d3", 1, 1, scope="raw")["citations"]
        page = self.create(extractor, "星桥交易", "星桥交易已完成。", proof)
        self.read(extractor, page["page_id"], page["start"], page["end"])
        registered = self.tool(extractor, RegisterIssue(fragment_id="f0003", question="星桥交易选择哪家交割银行？",
                                                        citations=proof, needed="交割银行"))
        _, resolver = self.open("resolver")
        self.tool(resolver, ListIssues(cursor=None))
        self.read(resolver, page["page_id"], page["end"], page["end"], call="交割信息回执")
        result = ResolveIssue(issue_id=registered["issue_id"], outcome="resolved", target=page["page_id"],
                              reason="收款银行为乙银行", calls=["交割信息回执"], citations=proof, needed=None)
        receipt = self.tool(resolver, result)
        self.assertIn(result.reason, receipt["reason"])
        self.assertEqual(receipt["resolution_citations"], proof)
        self.assertEqual(self.worker._issues[registered["issue_id"]].outcome, "resolved")

    def test_resolution_does_not_parse_or_rewrite_named_parties(self) -> None:
        _, extractor = self.open("extractor", "b0005")
        proof = self.read(extractor, "d5", 1, 1, scope="raw")["citations"]
        page = self.create(extractor, "星桥交易", "星桥交易的交割收款银行为甲银行。", proof)
        self.read(extractor, page["page_id"], page["start"], page["end"])
        item = self.tool(extractor, RegisterIssue(fragment_id="f0005", question="交割收款银行是哪家？",
                                                   citations=proof, needed="收款银行名称"))
        _, resolver = self.open("resolver")
        self.tool(resolver, ListIssues(cursor=None))
        self.read(resolver, page["page_id"], page["end"], page["end"], call="本项回执")
        args = ResolveIssue(issue_id=item["issue_id"], outcome="resolved", target=page["page_id"],
                            reason="交割收款银行为甲银行", calls=["本项回执"], citations=proof, needed=None)
        for wrong in ("交割收款银行为乙银行", "交割收款银行是乙银行", "交割收款银行：乙银行"):
            with self.subTest(reason=wrong):
                saved = self.tool(resolver, args.model_copy(update={"reason": wrong}))
                self.assertIn(wrong, saved["reason"])
                self.assertEqual(saved["resolution_citations"], proof)
        self.assertEqual(self.tool(resolver, args)["outcome"], "resolved")

    def test_resolver_rejects_invented_receipts_then_accepts_actual_lookup_ids(self) -> None:
        _, extractor = self.open("extractor", "b0005")
        proof = self.read(extractor, "d5", 1, 1, scope="raw")["citations"]
        page = self.create(extractor, "星桥交易", "星桥交易的交割收款银行为甲银行。", proof)
        self.read(extractor, page["page_id"], page["start"], page["end"])
        item = self.tool(extractor, RegisterIssue(fragment_id="f0005", question="交割收款银行是哪家？",
                                                   citations=proof, needed="收款银行名称"))
        _, resolver = self.open("resolver")
        self.tool(resolver, ListIssues(cursor=None), "目录回执-1")
        search = self.tool(resolver, Search(scope="wiki", query="交割收款银行", cursor=None), "lookup-search")
        read = self.read(resolver, page["page_id"], page["end"], page["end"], call="lookup-read")
        report = ResolveIssue(issue_id=item["issue_id"], outcome="resolved", target=page["page_id"],
                              reason="交割收款银行为甲银行", calls=[search["lookup_id"], read["lookup_id"]],
                              citations=read["citations"], needed=None)
        for invalid in ("read_lines", "查看合成文件说明", "17", "目录回执-1"):
            with self.subTest(receipt=invalid):
                with self.assertRaises(ResolutionFailure) as failure:
                    self.tool(resolver, report.model_copy(update={"calls": [search["lookup_id"], invalid]}))
                detail = _tool_reason(failure.exception, "resolve_issue")
                self.assertEqual(failure.exception.code, "INVALID_ARGUMENT")
                self.assertIn("lookup_id（查读回执编号）", detail)
                self.assertNotIn(invalid, detail)
                self.assertEqual(self.worker._issues[item["issue_id"]].outcome, "still_open")
        with self.assertRaises(ResolutionFailure) as missing_read:
            self.tool(resolver, report.model_copy(update={"calls": [search["lookup_id"]]}))
        self.assertIn("按行读取本项证据", _tool_reason(missing_read.exception, "resolve_issue"))
        result = self.tool(resolver, report)
        self.assertEqual((result["outcome"], result["target"]), ("resolved", page["page_id"]))

    def test_resolver_can_share_a_lookup_between_issues_but_rejects_duplicates_within_one(self) -> None:
        page = self.seed()
        _, extractor = self.open("extractor", "b0003")
        proof = self.read(extractor, "d3", 1, 1, scope="raw")["citations"]
        question_ids = [self.tool(extractor, RegisterIssue(fragment_id="f0003", question=question, citations=proof,
                                                          needed="核对甲事项"))["issue_id"]
                        for question in ("甲事项来自哪里？", "初始主体涉及哪项事项？")]
        _, resolver = self.open("resolver")
        self.tool(resolver, ListIssues(cursor=None))
        read = self.read(resolver, page, 8, 8, call="共同依据查读")
        lookup = read["lookup_id"]
        first = ResolveIssue(issue_id=question_ids[0], outcome="resolved", target=page, reason="甲事项来自初始主体",
                             calls=[lookup], citations=read["citations"], needed=None)
        second = first.model_copy(update={"issue_id": question_ids[1], "reason": "初始主体涉及甲事项"})
        self.tool(resolver, first, "提交第一个疑问")
        self.assertEqual(self.worker._issues[question_ids[1]].outcome, "still_open")
        with self.assertRaises(ResolutionFailure) as duplicate:
            self.tool(resolver, second.model_copy(update={"calls": [lookup, lookup]}), "提交重复回执")
        self.assertIn("在本项重复", _tool_reason(duplicate.exception, "resolve_issue"))
        self.assertEqual(self.worker._issues[question_ids[1]].outcome, "still_open")
        self.tool(resolver, second, "提交第二个疑问")

        for report in (first, second):
            with self.subTest(issue=report.issue_id):
                saved = self.worker._issues[report.issue_id]
                self.assertEqual((saved.outcome, saved.target, saved.reason), ("resolved", page, report.reason))
                self.assertEqual(saved.resolution_citations, tuple(read["citations"]))
                self.assertIn(f"所选依据行：{page} 第8行", saved.resolution_trace or "")

    def test_challenge_is_explicit_even_when_several_statements_share_a_reference(self) -> None:
        _, extractor = self.open("extractor", "b0003")
        proof = self.read(extractor, "d3", 1, 1, scope="raw")["citations"]
        endpoints = []
        for name in ("卢森堡合伙企业", "共同持有方", "管理公司"):
            page = self.create(extractor, name, f"合成主体为{name}", proof)
            self.read(extractor, page["page_id"], page["start"], page["end"])
            endpoints.append(page["page_id"])
        left, common, manager = endpoints
        claim = {"subject": left, "relation": "直接控制", "object": common, "effective": "披露日"}
        other = {"subject": left, "relation": "直接持有管理公司", "object": manager, "effective": "披露日"}
        created = self.edit(extractor, None, "关系:d3", claim, proof)
        page_id = created["page_id"]
        self.read(extractor, page_id, created["start"], created["end"])
        added = self.edit(extractor, page_id, "追加事实", other, proof, created["revision"])
        self.read(extractor, page_id, added["start"], added["end"])
        question = "是否直接控制共同持有方？"
        registered = self.tool(extractor, RegisterIssue(fragment_id="f0003", question=question,
                                                        citations=proof, needed="控制关系"))
        _, resolver = self.open("resolver")
        self.tool(resolver, ListIssues(cursor=None))
        self.read(resolver, page_id, created["end"], created["end"], call="控制关系查读")
        self.tool(resolver, ResolveIssue(issue_id=registered["issue_id"], outcome="resolved", target=page_id,
                                         reason="候选页记录为直接控制", calls=["控制关系查读"], citations=proof, needed=None))
        attempt, analyzer = self.open("analyzer", "b0003")
        self.tool(analyzer, ListIssues(cursor=None))
        self.read(analyzer, "d3", 1, 1, scope="raw")
        revision = self.read(analyzer, page_id, 1, added["end"])["revision"]
        revised_other = self.edit(analyzer, page_id, f"修订:{added['end']}",
                                  {**other, "qualifier": "管理公司登记原文明确"}, proof, revision)
        self.read(analyzer, page_id, revised_other["start"], revised_other["end"])
        incoming = RegisterIssue(fragment_id="f0003", question=question, citations=proof, needed="持股层级",
                                 related_issue=registered["issue_id"])
        challenge = self.tool(analyzer, incoming)
        self.assertTrue(challenge["registered"])
        revised_claim = self.edit(analyzer, page_id, f"修订:{created['end']}",
                                  {**claim, "relation": "持有经济权益", "qualifier": "未披露直接持有层级"},
                                  proof, revised_other["revision"])
        self.read(analyzer, page_id, revised_claim["start"], revised_claim["end"])
        repeated = self.tool(analyzer, incoming)
        self.assertFalse(repeated["registered"])
        self.assertEqual(challenge["issue_id"], repeated["issue_id"])
        self.assertNotEqual(registered["issue_id"], challenge["issue_id"])
        summaries = issue_summaries(self.worker._issues, frozenset((registered["issue_id"],)))
        self.assertIn("原结论已被质疑", summaries[0])
        self.assertNotIn("直接控制", "\n".join(self.worker._pages[page_id].lines))
        self.assertIn("直接持有管理公司", "\n".join(self.worker._pages[page_id].lines))
        organized = legacy_render_pages(self.worker._pages, self.worker._issues, frozenset((registered["issue_id"],)),
                                 self.worker._source_names, organized=True)
        self.assertIn(page_id, links_for(organized[left].lines))
        self.assertIn(page_id, links_for(organized[common].lines))
        self.assertIn(page_id, links_for(organized[manager].lines))
        self.assertIn("未披露直接持有层级", "\n".join(organized[page_id].lines))
        question_text = "\n".join(organized["questions-d3"].lines)
        self.assertIn("原结论已被质疑", question_text)
        self.assertNotIn("已解决：", question_text)
        _, organizer = self.open("organizer")
        self.tool(organizer, ListIssues(cursor=None))
        catalog = self.tool(organizer, ListPages(category=None))
        for entry in catalog["pages"]:
            self.read(organizer, entry["page_id"], 1, entry["line_count"])
        receipt = organizer.catalog_receipt()
        unresolved = receipt["issues"]
        assert isinstance(unresolved, list)
        self.assertCountEqual(unresolved, [registered["issue_id"], challenge["issue_id"]])
        self.assertEqual(organizer.finish(dict(receipt))["issues"], unresolved)
        attempt.active = False
        self.assertEqual(len(self.worker._issues), 2)
        self.assertIn("原结论已被质疑", issue_summaries(self.worker._issues, frozenset())[0])

    def test_long_pages_split_preserving_facts_and_final_index(self) -> None:
        info = PageInfo("large", "entities", "测试主体")
        facts = tuple(line for index in range(60) for line in (
            f'<a id="fact-{index:032x}"></a>', f"- 事实 {index} " + "实" * 590 + " [d1-c0001]",
        ))
        lines = (*header(info), *facts)
        pages = {**initial_pages(), info.id: PageSnapshot(info, lines, references(lines))}
        changed, issues = split_long_pages(pages, {})
        self.assertEqual(len(changed), 2)
        self.assertFalse(issues)
        self.assertIn(changed[1].info.id, links_for(changed[0].lines))
        self.assertIn(info.id, links_for(changed[1].lines))
        self.assertEqual(sum(len(page.evidence) for page in changed), 60)
        final = legacy_render_pages({**pages, **{page.info.id: page for page in changed}}, {}, frozenset(), {}, organized=True)
        self.assertTrue({page.info.id for page in changed}.issubset(links_for(final["_index"].lines)))
        self.assertTrue(all(len(snapshot_bytes(final[page.info.id])) < 100 * 1024 for page in changed))

    def test_resolver_reads_full_frozen_queue_and_processes_beyond_ten(self) -> None:
        _, extractor = self.open("extractor", "b0003")
        evidence = self.read(extractor, "d3", 1, 1, scope="raw")["citations"]
        records = [self.tool(extractor, RegisterIssue(fragment_id="f0003", question=f"记录 {i} 何在？",
                                                      citations=evidence, needed="补附件"))["issue_id"] for i in range(21)]
        major = self.tool(extractor, RegisterIssue(fragment_id="f0003", question="甲事项的前置批准是否通过？",
                                                   citations=evidence, needed="前置批准凭证"))["issue_id"]
        _, resolver = self.open("resolver")
        first = self.tool(resolver, ListIssues(cursor=None))
        self.assertEqual(len(first["issues"]), 20)
        self.assertIsNotNone(first["cursor"])
        direction = ResolveIssue(issue_id=major, outcome="still_open", target=None, reason="后续继续核对",
                                  calls=[], citations=[], needed=None)
        with self.assertRaises(RuntimeFailure):
            self.tool(resolver, direction)
        second = self.tool(resolver, ListIssues(cursor=first["cursor"]))
        self.assertEqual(len(second["issues"]), 2)
        self.tool(resolver, direction)
        for issue_id in records:
            self.tool(resolver, direction.model_copy(update={"issue_id": issue_id}))
        self.assertEqual(resolver.selected_issues(), frozenset((major, *records)))

    def test_split_source_receipts_follow_the_authorized_part_not_the_file_name(self) -> None:
        from backend.wiki.runtime.knowledge_pages import legacy_render_pages

        doc = self.prepared.documents[3]
        prepared = prepare_batches("fixture", (doc,), batch_chars=4)
        self.assertEqual(len(prepared.batches), 2)
        self.worker = LegacyKnowledgeWorker(self.worker._loop, prepared, self.raw, self.raw.parent / "split", self.worker._emit)
        self.worker._files.initialize()
        self.worker._commit(initial_pages(), {}, "独立分段资料")
        for ordinal, batch in enumerate(prepared.batches, 1):
            _, tools = self.open("extractor", batch.batch_id)
            part, = batch.fragments
            raw = self.read(tools, doc.doc_id, part.start, part.end, scope="raw")
            self.tool(tools, ListPages(category=None))
            key = f"d4-part-{ordinal}"
            self.assertEqual(raw["source_key"], key)
            self.assertIn("metrics-" + key, raw["source_rule"])
            self.assertIn("relations-" + key, raw["source_rule"])
            proof = raw["citations"][0]
            body = f"本片证据。[{proof}]"
            for prefix in ("contract", "metrics", "relations"):
                with self.assertRaises(RuntimeFailure):
                    self.tool(tools, WritePage(page_id=f"{prefix}-d4", title="错误的归属", content=body))
                if ordinal == 2:
                    earlier = f"{prefix}-d4-part-1"
                    self.read(tools, earlier, 1, 7)
                    edit = EditText(page_id=earlier, content=f"同资料跨段。[{proof}]")
                    if prefix == "contract":
                        added = self.tool(tools, edit)
                        self.assertIn("同资料跨段", self.read(tools, earlier, added["end"], added["end"])["lines"][0])
                    else:
                        with self.assertRaises(RuntimeFailure) as denied:
                            self.tool(tools, edit)
                        self.assertEqual(denied.exception.code, "FORBIDDEN")
                page = self.tool(tools, WritePage(page_id=f"{prefix}-{key}", title="采样结果", content=body))
                self.read(tools, page["page_id"], page["start"], page["end"])
        views = legacy_render_pages(self.worker._pages, {}, frozenset(), self.worker._source_names, organized=True)
        for prefix in ("contract", "metrics", "relations"):
            first, second = f"{prefix}-d4-part-1", f"{prefix}-d4-part-2"
            self.assertIn(second, links_for(views[first].lines))
            self.assertIn(first, links_for(views[second].lines))
