"""使用临时构建验证跨批编辑、真实读证和候选发布校验。"""

from __future__ import annotations

from typing import Any
from unittest import TestCase

from backend.tests import test_knowledge_shared as fixtures
from backend.wiki.domain.materials import digest
from backend.wiki.infrastructure.material_files import SourceManifest, write_preparation
from backend.wiki.infrastructure.page_manifest import validate_pages
from backend.wiki.runtime.files import FileTools, LookupDenied, PendingReadback, RuntimeContext, StaleRevision
from backend.wiki.runtime.knowledge_editor import KnowledgeEditor
from backend.wiki.runtime.knowledge_pages import candidate_bytes, manifest, render_pages
from backend.wiki.runtime.markdown_edit import PageTextError
from backend.wiki.runtime.protocol import RuntimeFailure
from backend.wiki.runtime.schema import EditText, ListPages, WritePage


class SharedEditAccessTest(TestCase):
    def setUp(self) -> None:
        self.scenario = fixtures.SharedKnowledgeTest()
        self.scenario.setUp()
        self.addCleanup(self.scenario.doCleanups)
        self.worker = self.scenario.worker
        self.open = self.scenario.open
        self.read = self.scenario.read
        self.tool = self.scenario.tool

    def read_back(self, tools: FileTools, result: dict[str, Any]) -> dict[str, Any]:
        return self.read(tools, result["page_id"], result["start"], result["end"])

    def test_cross_batch_metric_edit_reads_back_and_passes_release_validation(self) -> None:
        _, first = self.open("extractor", "b0001")
        self.tool(first, ListPages(category=None))
        proof, *_ = self.read(first, "d1", 1, 3, scope="raw")["citations"]
        key = "metrics-d1"
        created = self.tool(first, WritePage(page_id=key, title="合成披露",
                                              content=f"甲可出售资产。 [{proof}]\n乙事项等待其他来源核实。 [{proof}]"))
        self.read_back(first, created)

        _, second = self.open("extractor", "b0002")
        old_page = self.worker._pages[key]
        row = created["end"]
        self.read(second, key, 1, len(old_page.lines))
        self.assertIn(proof, self.read(second, "d1", 1, 3, scope="raw")["citations"])
        with self.assertRaises(LookupDenied) as error:
            self.read(second, "d99", 1, 3, scope="raw")
        self.assertEqual(error.exception.reason, "raw_document")
        other = self.read(second, "d2", 1, 1, scope="raw")["citations"][0]
        second.begin_response()
        with self.assertRaises(LookupDenied) as denied:
            self.tool(second, EditText(page_id=key, start=row, end=row, content=f"另份披露确认乙事项。 [{other}]"))
        self.assertEqual(denied.exception.reason, "source_scope")
        self.assertEqual(self.worker._pages[key], old_page)
        # 跨批原文可供引用，指标页只有本来源的负责批次能改，且只交付本批片段。
        self.assertIn(other, self.read(first, "d2", 1, 1, scope="raw")["citations"])
        self.read(first, key, 1, len(old_page.lines))
        first.begin_response()
        for bad in ("d3-c0001", "d99-c1000"):
            with self.subTest(citation=bad), self.assertRaises(PageTextError):
                self.tool(first, EditText(page_id=key, start=row, end=row,
                                           content=f"有据事实 [{other}]\n未经查证 [{bad}]"))
            self.assertEqual(self.worker._pages[key], old_page)
        updated = self.tool(first, EditText(page_id=key, start=row, end=row,
                                            content=f"另份披露确认乙事项。 [{other}]"))
        with self.assertRaises(PendingReadback):
            self.tool(first, EditText(page_id=key, content=f"继续追加。 [{other}]"))
        self.assertEqual(self.read_back(first, updated)["citations"], [other])
        self.assertEqual(first.finish({"fragments": ["f0001"]})["pages"], [key])

        current = self.worker._pages[key]
        self.assertEqual(current.source_doc_id, "d1")
        self.assertEqual(current.lines[:-1], old_page.lines[:-1])
        self.assertEqual(current.lines[-1], f"另份披露确认乙事项。 [{other}]")
        self.assertEqual([item.id for item in current.evidence], [proof, other])
        index = self.worker._pages["_index"]
        catalog = ("## 规范与风险", "- [[_schema]] — 规范", "- [[escalations]] — 风险",
                   "## 披露", f"- [[{key}]] — 主体披露")
        pages = render_pages({**self.worker._pages, "_index": type(index)(index.info, index.lines + catalog, ())},
                             {}, frozenset(), self.worker._source_names, organized=True)
        owners = {cid: source for cid, (source, _) in self.worker._evidence_text.items()}
        content = manifest(pages, self.scenario.prepared.run_id, owners, model_catalog=True)
        root = self.scenario.raw.parent / "release-check"
        root.mkdir()
        write_preparation(root, self.scenario.prepared)
        source_manifest = SourceManifest.model_validate_json((root / "sources.json").read_bytes())
        digests: dict[str, str] = {}
        for path, body in candidate_bytes(pages).items():
            target = root / "wiki" / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(body)
            digests[target.relative_to(root).as_posix()] = digest(body)
        delivery = validate_pages(root, source_manifest, content, digests, publishing=True)
        released = next(page for page in delivery.pages if page.page_id == key)
        self.assertEqual([item.cid for item in released.evidence], [proof, other])

    def test_reserving_a_known_source_page_checks_role_version_and_actual_revision(self) -> None:
        _, author = self.open("extractor", "b0002")
        self.tool(author, ListPages(category=None))
        proof = self.read(author, "d2", 1, 1, scope="raw")["citations"][0]
        command = WritePage(page_id="contract-d1", title="合成合同", content=f"另一来源涉及该合同。 [{proof}]")
        with self.assertRaises(LookupDenied):
            self.tool(author, command.model_copy(update={"page_id": "contract-d99"}))
        with self.assertRaises(LookupDenied):
            self.tool(author, command.model_copy(update={"page_id": "contract-d1-part-2"}))
        created = self.tool(author, command)
        self.read_back(author, created)

        shared, reviewer = self.open("analyzer", "b0003")
        self.tool(reviewer, ListPages(category=None))
        other = self.read(reviewer, "d3", 1, 1, scope="raw")["citations"][0]
        contract = command.model_copy(update={"page_id": "contract-d3", "content": f"核查关联原件。 [{other}]"})
        self.assertEqual(self.read_back(reviewer, self.tool(reviewer, contract))["citations"], [other])
        key = created["page_id"]
        row = created["end"]
        correction = EditText(page_id=key, start=row, end=row, content=f"英格兰主体登记信息。 [{other}]")
        pages = shared.pages()
        for context in (RuntimeContext("analyzer", "other-version", True, "b0003"),
                        RuntimeContext("analyst", self.scenario.prepared.run_id, True)):
            tools = FileTools(context, wiki_root=self.worker._files.root, pages=pages, shared=shared,
                              editor=KnowledgeEditor([page.info for page in pages], self.worker._source_names,
                                                     self.worker._evidence_text))
            with self.assertRaises(RuntimeFailure):
                self.read(tools, key, row, row)
            with self.assertRaises(RuntimeFailure):
                self.tool(tools, correction)
        self.read(reviewer, key, row, row)
        second_edit = self.tool(author, EditText(page_id=key, content=f"仍应保留另一来源。 [{proof}]"))
        self.read_back(author, second_edit)
        with self.assertRaises(StaleRevision):
            self.tool(reviewer, correction)
        self.read(reviewer, key, row, row)
        saved = self.tool(reviewer, correction)
        self.assertEqual(self.read_back(reviewer, saved)["citations"], [other])
        self.assertEqual([item.id for item in self.worker._pages[key].evidence], [other, proof])

    def test_overlapped_pending_write_reopens_after_current_rows_are_read(self) -> None:
        _, author = self.open("extractor", "b0001")
        _, reviewer = self.open("analyzer", "b0002")
        self.tool(author, ListPages(category=None))
        own = self.read(author, "d1", 1, 3, scope="raw")["citations"][0]
        other = self.read(reviewer, "d2", 1, 1, scope="raw")["citations"][0]
        key = "shared-disclosure"
        self.read_back(author, self.tool(author, WritePage(page_id=key, title="共同披露",
                                                           content=f"原有事实。 [{own}]")))
        pending = self.tool(author, EditText(page_id=key, content=f"需要修正。 [{own}]\n甲的另一事实。 [{own}]"))
        start, end = pending["start"], pending["end"]
        self.read(reviewer, key, start, end)
        fixed = self.tool(reviewer, EditText(page_id=key, start=start, end=start, content=f"乙核查补正。 [{other}]"))
        self.read_back(reviewer, fixed)

        more = EditText(page_id=key, content=f"甲重读后补充背景。 [{own}]")
        with self.assertRaises(PendingReadback) as blocked:
            self.tool(author, more)
        self.assertEqual((blocked.exception.start, blocked.exception.end), (start, end))
        partial = self.read(author, key, end, end)
        self.assertIn(f"第 {start} 至 {start} 行", partial["next_action"])
        self.assertEqual(author.read_back(lambda: None), 0)
        missing = author.missing_reads()["待补读区间"]
        assert isinstance(missing, list)
        self.assertIn({"scope": "wiki", "target": key, "start": start, "end": start}, missing)
        with self.assertRaises(PendingReadback):
            self.tool(author, more)
        with self.assertRaises(RuntimeFailure):
            author.finish({"fragments": ["f0001"]})
        reread = self.read(author, key, start, start)
        self.assertIn("乙核查补正", reread["lines"][0])
        added = self.tool(author, more)
        self.read_back(author, added)
        author.finish({"fragments": ["f0001"]})
        final = self.worker._pages[key].lines
        self.assertEqual(final[start - 1:], (f"乙核查补正。 [{other}]", f"甲的另一事实。 [{own}]",
                                             f"甲重读后补充背景。 [{own}]"))

    def test_concurrent_edit_before_pending_rows_only_shifts_original_readback(self) -> None:
        _, author = self.open("extractor", "b0001")
        _, reviewer = self.open("analyzer", "b0002")
        self.tool(author, ListPages(category=None))
        own = self.read(author, "d1", 1, 3, scope="raw")["citations"][0]
        other = self.read(reviewer, "d2", 1, 1, scope="raw")["citations"][0]
        key = "shared-disclosure"
        created = self.tool(author, WritePage(page_id=key, title="共同披露", content=f"旧条目。 [{own}]"))
        self.read_back(author, created)
        pending = self.tool(author, EditText(page_id=key, content=f"待回读事实。 [{own}]"))
        row = created["end"]
        self.read(reviewer, key, row, row)
        fixed = self.tool(reviewer, EditText(page_id=key, start=row, end=row,
                                            content=f"乙补正第一行。 [{other}]\n乙补正第二行。 [{other}]"))
        self.read_back(reviewer, fixed)

        more = EditText(page_id=key, content=f"继续追加。 [{own}]")
        with self.assertRaises(PendingReadback) as blocked:
            self.tool(author, more)
        actual = pending["start"] + 1
        self.assertFalse(blocked.exception.recheck)
        self.assertEqual((blocked.exception.start, blocked.exception.end), (actual, actual))
        self.assertIn("待回读事实", self.read(author, key, actual, actual)["lines"][0])
        self.read_back(author, self.tool(author, more))
        self.assertIn(f"乙补正第二行。 [{other}]", self.worker._pages[key].lines)

    def test_organizer_has_source_names_for_writing_and_only_wiki_evidence(self) -> None:
        _, author = self.open("extractor", "b0002")
        self.tool(author, ListPages(category=None))
        proof = self.read(author, "d2", 1, 1, scope="raw")["citations"][0]
        source = self.tool(author, WritePage(page_id="disclosure", title="披露", content=f"确认乙事项。 [{proof}]"))
        self.read_back(author, source)
        shared, _ = self.open("organizer")
        pages = shared.pages()
        tools = FileTools(
            RuntimeContext("organizer", self.scenario.prepared.run_id, True),
            wiki_root=self.worker._files.root, pages=pages, shared=shared, source_parts={"d1": {None}},
            editor=KnowledgeEditor([page.info for page in pages], self.worker._source_names, self.worker._evidence_text),
        )
        tools.begin()
        self.tool(tools, ListPages(category=None))
        command = WritePage(page_id="relations-d1", title="关联披露", content=f"乙事项得到确认。 [{proof}]")
        with self.assertRaises(LookupDenied):
            self.read(tools, "d1", 1, 3, scope="raw")
        with self.assertRaises(PageTextError):
            self.tool(tools, command)
        self.read_back(tools, source)
        self.assertEqual(self.read_back(tools, self.tool(tools, command))["citations"], [proof])

    def test_structured_contract_append_requires_quote_from_its_cited_source_text(self) -> None:
        _, author = self.open("extractor", "b0001")
        self.tool(author, ListPages(category=None))
        proof = self.read(author, "d1", 1, 3, scope="raw")["citations"]
        clause = {"section": "第一条", "quotation": "第一条甲可出售资产。 但须获得书面同意。",
                  "language": "中文原件", "status": "原条款", "text": "资产处置约定"}
        created = self.scenario.edit(author, None, "合同:d1", clause, proof)
        self.read_back(author, created)

        _, reader = self.open("extractor", "b0002")
        revision = self.read_back(reader, created)["revision"]
        other = self.read(reader, "d2", 1, 1, scope="raw")["citations"]
        target = created["page_id"]
        with self.assertRaises(RuntimeFailure):
            self.scenario.edit(reader, target, "追加条款", clause, other, revision)
        excerpt = {**clause, "quotation": "另一来源确认乙事项。", "text": "另份披露补充事项"}
        saved = self.scenario.edit(reader, target, "追加条款", excerpt, other, revision)
        self.assertEqual(self.read_back(reader, saved)["citations"], other)

    def test_kept_fact_counts_only_after_this_attempt_reads_current_fact_and_full_fragment(self) -> None:
        _, original = self.open("extractor", "b0001")
        self.tool(original, ListPages(category=None))
        proof, *_ = self.read(original, "d1", 1, 3, scope="raw")["citations"]
        fact = self.tool(original, WritePage(page_id="contract-d1", title="资产处置",
                                             content=f"甲可出售资产。 [{proof}]"))
        self.read_back(original, fact)
        _, retry = self.open("extractor", "b0001")
        self.tool(retry, ListPages(category=None))
        self.read(retry, "d1", 1, 1, scope="raw")
        result: dict[str, object] = {"fragments": ["f0001"]}
        with self.assertRaises(RuntimeFailure):
            retry.finish(result)
        self.read_back(retry, fact)
        with self.assertRaises(RuntimeFailure):
            retry.finish(result)
        self.read(retry, "d1", 2, 3, scope="raw")
        self.assertEqual(retry.finish(result)["pages"], [])
        self.assertEqual(retry.changes().pages, ())
