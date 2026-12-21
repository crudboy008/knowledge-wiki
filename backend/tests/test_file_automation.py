"""构建专用文件自动化的离线权限、实际读写和篡改验证。"""

from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from backend.tests.test_runtime import FixtureEditor
from backend.wiki.runtime import schema
from backend.wiki.runtime.files import Document, Evidence, FileTools, Fragment, Issue, Page, PageInfo, RuntimeContext, Span
from backend.wiki.runtime.loop import initial_messages
from backend.wiki.runtime.prompts.knowledge import SYSTEM
from backend.wiki.runtime.protocol import ModelRequest, Role, RuntimeFailure, request_bytes, tool_content


def checkpoint() -> None:
    """允许当前合成阶段继续。"""


class FileAutomationTests(TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory[str]()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.raw = root / "raw"
        self.wiki = root / "wiki"
        self.raw.mkdir()
        self.wiki.mkdir()
        source = self.raw / "doc.txt"
        source.write_text("单位｜金额\n星桥收购每股八美元\n下一批资料的独有正文\n本批第二个正文片\n", encoding="utf-8")
        self.document = Document(
            "d1", "v1", Path(source.name),
            (Fragment("f1", "b1", Span(2, 2), (Span(1, 1),)), Fragment("f2", "b2", Span(3, 3)),
             Fragment("f3", "b1", Span(4, 4))),
            (Evidence("header", Span(1, 1)), Evidence("c1", Span(2, 2)), Evidence("c2", Span(3, 3)),
             Evidence("c3", Span(4, 4))),
            sha256(source.read_bytes()).hexdigest(),
        )
        self.spec = self.make_page("_schema", "知识规范", "# 规范\n保留出处\n", category="schema")
        self.primary = self.make_page(
            "p1", "星桥交易", "# 星桥交易\n既有成交价\n未读取的其他事实\n", aliases=("星桥收购",),
            evidence=(Evidence("c1", Span(2, 2)), Evidence("hidden", Span(3, 3))),
        )
        self.source_page = self.make_page("p2", "原资料的指标", "# 指标\n来源页的其他正文\n", source="d1",
                                          evidence=(Evidence("c2", Span(2, 2)),))
        self.other = self.make_page("p3", "无关公司", "# 无关公司\n无关正文\n",
                                    evidence=(Evidence("other", Span(2, 2)),))

    def make_page(
        self, page_id: str, title: str, text: str, *, category: str = "entities", aliases: tuple[str, ...] = (),
        evidence: tuple[Evidence, ...] = (), source: str | None = None,
    ) -> Page:
        content = text.encode("utf-8")
        relative = Path(f"{page_id}.md")
        (self.wiki / relative).write_bytes(content)
        return Page(
            PageInfo(page_id, category, title, aliases), "v1", "candidate", relative, evidence,
            frozenset(("extractor", "resolver", "organizer")), source, sha256(content).hexdigest(),
        )

    def tools(self, role: Role, pages: tuple[Page, ...] | None = None) -> FileTools:
        context = RuntimeContext(role, "v1", True, "b1" if role in ("extractor", "analyzer") else None)
        return FileTools(
            context, raw_root=self.raw, wiki_root=self.wiki, documents=(self.document,), editor=FixtureEditor(),
            pages=(self.spec, self.primary, self.source_page, self.other) if pages is None else pages,
        )

    def assert_failure(self, code: str, action: Callable[[], object]) -> None:
        with self.assertRaises(RuntimeFailure) as failure:
            action()
        self.assertEqual(failure.exception.code, code)

    def test_preloaded_catalog_has_scoped_cursors_and_does_not_grant_evidence(self) -> None:
        pages = tuple(self.make_page(f"entry{index}", f"候选{index}", "不可用目录代替原文\n",
                                     evidence=(Evidence("c1", Span(1, 1)),)) for index in range(21))
        organizer = self.tools("organizer", pages)
        organizer.begin()
        preload = organizer.prepare_catalog(checkpoint)
        self.assertEqual(set(preload), {"候选目录", "疑问清单"})
        catalog = preload["候选目录"]
        assert isinstance(catalog, dict) and isinstance(catalog["pages"], list)
        self.assertEqual(len(catalog["pages"]), 20)
        self.assertNotIn("不可用目录代替原文", tool_content(preload))
        cursor = catalog["cursor"]
        assert isinstance(cursor, str)
        next_page = schema.ListPages(category=None, cursor=cursor)
        self.assert_failure("FORBIDDEN", lambda: organizer.execute(schema.ListIssues(cursor=cursor), checkpoint))
        resolver = self.tools("resolver", pages)
        resolver.begin()
        self.assertIn("原文目录", resolver.prepare_catalog(checkpoint))
        self.assert_failure("FORBIDDEN", lambda: resolver.execute(next_page, checkpoint))
        self.assert_failure("INVALID_RESULT", organizer.catalog_receipt)
        self.assertIsNone(organizer.execute(next_page, checkpoint).data["cursor"])
        self.assertEqual(organizer.catalog_receipt(), {"pages": [page.info.id for page in pages], "issues": []})
        organizer.finish({"pages": [page.info.id for page in pages], "issues": []})
        self.assertEqual(organizer.changes().reads, ())
        for role in ("extractor", "analyzer", "analyst", "baseline"):
            restricted = self.tools(role)
            restricted.begin()
            self.assert_failure("FORBIDDEN", lambda: restricted.prepare_catalog(checkpoint))

    def test_long_issues_use_byte_limited_pages_including_first_request(self) -> None:
        issues = tuple(Issue(f"i{i}", "v1", "f1", "d1", "b1", "extractor",
                             "价格？" * 800, ("c1",), "核实披露口径") for i in range(20))
        tools = FileTools(RuntimeContext("resolver", "v1", True), wiki_root=self.wiki, raw_root=self.raw,
                          pages=(self.primary,), documents=(self.document,), issues=issues,
                          selected_issues=frozenset({"i0"}))
        tools.begin()
        preload = tools.prepare_catalog(checkpoint)
        task = tool_content({"程序预读": preload})
        messages = initial_messages(SYSTEM["resolver"], task)
        request = ModelRequest("resolver", tuple(messages), schema.tool_definitions("resolver"))
        self.assertLess(request_bytes(request), 128 * 1024)
        current = preload["疑问清单"]
        assert isinstance(current, dict)
        self.assertIsNotNone(current["cursor"])
        received = []
        while True:
            page = current["issues"]
            assert isinstance(page, list)
            self.assertTrue(page)
            for item in page:
                assert isinstance(item, dict)
                received.append(item["issue_id"])
            cursor = current["cursor"]
            if cursor is None:
                break
            assert isinstance(cursor, str)
            self.assertLess(len(received), len(issues))
            current = tools.execute(schema.ListIssues(cursor=cursor), checkpoint).data
        self.assertEqual(received, [item.id for item in issues])
        oversized = "长" * 9000
        resolve = schema.ResolveIssue(issue_id="i0", outcome="still_open", target=None, reason=oversized,
                                      calls=[], citations=[], needed=None)
        self.assertEqual(tools.execute(resolve, checkpoint).data["reason"], oversized)
        extractor = self.tools("extractor")
        extractor.begin()
        extractor.prepare_batch(checkpoint)
        register = schema.RegisterIssue(fragment_id="f1", question=oversized, citations=["c1"], needed="补充说明")
        registered = extractor.execute(register, checkpoint).data["issue_id"]
        self.assertEqual(extractor.batch_receipt()["issues"], [registered])

    def test_automation_requires_active_attempt_and_authorized_roles(self) -> None:
        tools = self.tools("extractor")
        self.assert_failure("FORBIDDEN", lambda: tools.prepare_batch(checkpoint))
        self.assert_failure("FORBIDDEN", lambda: tools.read_back(checkpoint))
        self.assert_failure("FORBIDDEN", tools.batch_receipt)
        tools.begin()
        self.assertEqual(tools.batch_receipt(), {"fragments": [], "issues": [], "pages": []})
        tools.discard()
        self.assert_failure("FORBIDDEN", lambda: tools.prepare_batch(checkpoint))
        for role in ("resolver", "analyst", "baseline"):
            restricted = self.tools(role)
            restricted.begin()
            self.assert_failure("FORBIDDEN", lambda: restricted.prepare_batch(checkpoint))
            self.assert_failure("FORBIDDEN", restricted.batch_receipt)
            if role != "resolver":
                self.assert_failure("FORBIDDEN", lambda: restricted.read_back(checkpoint))

    def test_preparation_includes_only_authorized_batch_and_related_data(self) -> None:
        tools = self.tools("analyzer")
        tools.begin()
        task = tools.prepare_batch(checkpoint)
        self.assertEqual(task["规范"], ["# 规范", "保留出处"])
        self.assertEqual(task["片段"], [
            {"doc_id": "d1", "fragment_id": "f1", "start": 2, "end": 2, "lines": ["星桥收购每股八美元"],
             "citations": ["c1"], "evidence": [{"citation_id": "c1", "start": 2, "end": 2}],
             "context": [{"start": 1, "end": 1, "lines": ["单位｜金额"]}]},
            {"doc_id": "d1", "fragment_id": "f3", "start": 4, "end": 4, "lines": ["本批第二个正文片"],
             "citations": ["c3"], "evidence": [{"citation_id": "c3", "start": 4, "end": 4}], "context": []},
        ])
        self.assertEqual(task["候选页"], [
            {"page_id": "p1", "title": "星桥交易", "aliases": ["星桥收购"], "category": "entities", "line_count": 3},
            {"page_id": "p2", "title": "原资料的指标", "aliases": [], "category": "entities", "line_count": 2},
        ])
        self.assertEqual(task["已读取候选事实"], [
            {"page_id": "p1", "start": 2, "end": 2, "lines": ["既有成交价"], "citations": ["c1"],
             "evidence": [{"citation_id": "c1", "start": 2, "end": 2}]},
        ])
        self.assertEqual(task["待补读位置"], [])
        self.assertFalse(task["待补读位置截断"])
        for forbidden in ("无关正文", "未读取的其他事实", "下一批资料的独有正文", "来源页的其他正文"):
            self.assertNotIn(forbidden, tool_content(task))
        self.assert_failure("FORBIDDEN", lambda: tools.execute(
            schema.ReadLines(scope="raw", target="not-mounted", start=2, end=3), checkpoint))
        for citation in ("header", "c2", "hidden", "other"):
            self.assert_failure("FORBIDDEN", lambda: tools.execute(
                schema.RegisterIssue(fragment_id="f1", question="需要核对", citations=[citation], needed="证明文件"),
                checkpoint))
        cross = tools.execute(schema.ReadLines(scope="raw", target="d1", start=2, end=3), checkpoint)
        self.assertEqual(cross.data["citations"], ["c1", "c2"])
        issue = tools.execute(
            schema.RegisterIssue(fragment_id="f1", question="需要核对", citations=["c1"], needed="证明文件"), checkpoint,
        ).data["issue_id"]
        receipt = tools.batch_receipt()
        self.assertEqual(receipt, {"fragments": ["f1", "f3"], "issues": [issue]})
        tools.finish({**receipt, "no_facts": [{"fragment_id": "f3", "reason": "仅有标题"}]})
        self.assertEqual([(read.target, read.span) for read in tools.changes().reads],
                         [("_schema", Span(1, 2)), ("d1", Span(2, 2)), ("d1", Span(4, 4)), ("p1", Span(2, 2)),
                          ("d1", Span(2, 2)), ("d1", Span(3, 3))])

    def test_draft_preloads_more_rows_without_ignoring_gaps(self) -> None:
        pages = tuple(self.make_page(
            f"p{n:02}", "同笔成交", "# 候选\n本批价格与说明\n", evidence=(Evidence("c1", Span(2, 2)),),
        ) for n in range(33))
        for total in (19, 33):
            tools = self.tools("analyzer", (self.spec, *pages[:total]))
            tools.begin()
            task = tools.prepare_batch(checkpoint, draft=True)
            facts = task["已读取候选事实"]
            assert isinstance(facts, list)
            self.assertEqual(len(facts), min(total, 32))
            self.assertEqual(task["候选页截断"], total > 32)
            self.assertEqual(bool(task["待补读位置"]), total > 32)

    def test_draft_entity_directory_keeps_relevant_first_and_existing_limits(self) -> None:
        unrelated = tuple(self.make_page(f"unrelated{number}", f"目录额外主体 {number}", "不可外发的非本批事实\n",
                                         evidence=(Evidence("old", Span(1, 1)),)) for number in range(33))
        oversized = self.make_page("oversized", "超长别名候选", "旧事实\n", aliases=("额" * 3_000,))
        foreign = replace(self.make_page("foreign", "其他版本实体", "外版事实\n"), version_id="v2")
        metric = self.make_page("metric", "无关指标", "无关指标事实\n", category="metrics")
        for extras, count in (((*unrelated, foreign, metric), 32), ((oversized, unrelated[0]), 2)):
            with self.subTest(count=count):
                tools = self.tools("extractor", (self.spec, *extras, self.primary))
                tools.begin()
                task = tools.prepare_batch(checkpoint, draft=True, include_entity_directory=True)
                pages = task["候选页"]
                assert isinstance(pages, list) and isinstance(pages[0], dict)
                self.assertEqual(len(pages), count)
                self.assertEqual(pages[0]["page_id"], self.primary.info.id)
                self.assertTrue(task["候选页截断"])
                self.assertFalse(task["候选事实截断"])
                for absent in ("其他版本实体", "无关指标", "额额额", "不可外发的非本批事实", '"old"'):
                    self.assertNotIn(absent, tool_content(task))

    def test_candidate_limits_leave_omitted_facts_for_explicit_read(self) -> None:
        fact = self.make_page("long", "旧成交价", "长" * 4_000 + "\n",
                              evidence=(Evidence("c1", Span(1, 1)), Evidence("cited_only_here", Span(1, 1))))
        oversized = self.make_page("titles", "海洋观测", "# 长别名页\n", source="d1", aliases=("长" * 3_000,))
        pages = tuple(self.make_page(f"candidate{index}", "海洋观测", "# 候选\n", source="d1") for index in range(13))
        tools = self.tools("analyzer", (self.spec, fact, oversized, *pages))
        tools.begin()
        task = tools.prepare_batch(checkpoint)
        self.assertTrue(task["候选页截断"])
        self.assertTrue(task["候选事实截断"])
        self.assertEqual(task["已读取候选事实"], [])
        self.assertEqual(task["待补读位置"], [{"page_id": "long", "start": 1, "end": 1}])
        self.assertFalse(task["待补读位置截断"])
        listed = task["候选页"]
        assert isinstance(listed, list)
        self.assertEqual(len(listed), 12)
        self.assertNotIn('"titles"', tool_content(task))
        self.assertNotIn("长长长", tool_content(task))
        args = schema.RegisterIssue(fragment_id="f1", question="缺少明细", citations=["cited_only_here"], needed="明细")
        self.assert_failure("FORBIDDEN", lambda: tools.execute(args, checkpoint))
        self.assert_failure("INVALID_RESULT", lambda: tools.finish({
            **tools.batch_receipt(), "no_facts": [
                {"fragment_id": "f1", "reason": "未发现事实"},
                {"fragment_id": "f3", "reason": "仅有标题"},
            ],
        }))
        tools.execute(schema.ReadLines(scope="wiki", target="long", start=1, end=1), checkpoint)
        self.assertTrue(tools.execute(args, checkpoint).progress)
        tools.finish({**tools.batch_receipt(), "no_facts": [{"fragment_id": "f3", "reason": "仅有标题"}]})

    def test_analyzer_must_read_every_candidate_with_the_same_batch_citation(self) -> None:
        included = self.make_page(
            "included", "已收录成交", "# 候选\n已收录本批价格与说明\n",
            evidence=(Evidence("c1", Span(2, 2)), Evidence("c3", Span(2, 2))),
        )
        pages = tuple(self.make_page(
            f"omitted{index}", "同笔成交", "# 候选\n本批价格与说明\n下一批事实\n", aliases=("长" * 3_000,),
            evidence=(Evidence("c1", Span(2, 2)), Evidence("c3", Span(2, 2)), Evidence("c2", Span(3, 3))),
        ) for index in range(13))
        tools = self.tools("analyzer", (self.spec, included, *pages))
        tools.begin()
        task = tools.prepare_batch(checkpoint)
        self.assertTrue(task["候选页截断"])
        self.assertEqual(task["已读取候选事实"], [
            {"page_id": "included", "start": 2, "end": 2, "lines": ["已收录本批价格与说明"], "citations": ["c1", "c3"],
             "evidence": [{"citation_id": "c1", "start": 2, "end": 2}, {"citation_id": "c3", "start": 2, "end": 2}]},
        ])
        self.assertEqual(task["待补读位置"], [
            {"page_id": page.info.id, "start": 2, "end": 2} for page in pages[:12]
        ])
        self.assertTrue(task["待补读位置截断"])
        self.assertNotIn('"本批价格与说明"', tool_content(task))
        result: dict[str, object] = {**tools.batch_receipt()}
        self.assert_failure("INVALID_RESULT", lambda: tools.finish(result))
        for page in pages:
            tools.execute(schema.ReadLines(scope="wiki", target=page.info.id, start=2, end=2), checkpoint)
        tools.finish(result)

    def test_read_back_verifies_staged_lines_and_receipt_keeps_finish_checks(self) -> None:
        tools = self.tools("extractor")
        tools.begin()
        tools.prepare_batch(checkpoint)
        change = schema.EditPage(page_id="p1", anchor="价格", revision=1, reason="记录已读价格",
                                 content="八美元", citations=["c1"])
        self.assertTrue(tools.execute(change, checkpoint).progress)
        self.assert_failure("INVALID_RESULT", tools.batch_receipt)
        self.assertEqual(tools.read_back(checkpoint), 1)
        self.assertEqual(tools.read_back(checkpoint), 0)
        self.assertEqual((self.wiki / "p1.md").read_text(encoding="utf-8").splitlines()[1], "既有成交价")
        receipt = tools.batch_receipt()
        self.assertEqual(receipt, {"fragments": ["f1", "f3"], "issues": [], "pages": ["p1"]})
        self.assert_failure("INVALID_RESULT", lambda: tools.finish({**receipt}))
        tools.finish({**receipt, "no_facts": [{"fragment_id": "f3", "reason": "仅有标题"}]})
        self.assertEqual(tools.changes().pages[0].lines[1], "八美元")
        self.assertEqual(tools.changes().reads[-1].span, Span(2, 2))

    def test_tampered_staged_lines_cannot_clear_pending_read(self) -> None:
        tools = self.tools("extractor")
        tools.begin()
        tools.prepare_batch(checkpoint)
        tools.execute(schema.EditPage(page_id="p1", anchor="价格", revision=1, reason="记录已读价格",
                                      content="八美元", citations=["c1"]), checkpoint)
        page = tools._staged["p1"]
        tools._staged["p1"] = replace(page, lines=(page.lines[0], "篡改金额", *page.lines[2:]))
        self.assert_failure("INVALID_RESULT", lambda: tools.read_back(checkpoint))
        self.assert_failure("INVALID_RESULT", tools.batch_receipt)

    def test_read_back_covers_merge_without_exposing_extra_citations(self) -> None:
        survivor = replace(self.primary, evidence=(Evidence("c1", Span(2, 2)),))
        tools = self.tools("organizer", (survivor, self.source_page))
        tools.begin()
        merged = tools.execute(schema.MergeEntity(survivor="p1", duplicate="p2", basis="登记编号相同且已核对"), checkpoint)
        self.assertTrue(merged.progress)
        self.assertEqual(tools.read_back(checkpoint), 1)
        tools.finish({"pages": ["p1"], "issues": []})
        changes = tools.changes()
        self.assertEqual(changes.deleted_pages, ("p2",))
        self.assertEqual(changes.reads[0].span, Span(2, 3))
        self.assertFalse(changes.evidence_ids)

    def test_altered_authorized_source_and_wrong_schema_version_fail_preparation(self) -> None:
        wrong_version = replace(self.spec, version_id="v2")
        tools = self.tools("extractor", (wrong_version, self.primary))
        tools.begin()
        self.assert_failure("FORBIDDEN", lambda: tools.prepare_batch(checkpoint))
        self.assert_failure("FORBIDDEN", tools.batch_receipt)

        (self.raw / "doc.txt").write_text("标题\n内容已改\n", encoding="utf-8")
        tools = self.tools("extractor")
        tools.begin()
        self.assert_failure("FORBIDDEN", lambda: tools.prepare_batch(checkpoint))
        self.assert_failure("FORBIDDEN", tools.batch_receipt)
        self.assert_failure("FORBIDDEN", lambda: tools.execute(
            schema.RegisterIssue(fragment_id="f1", question="缺少明细", citations=["c1"], needed="明细"), checkpoint))

    def test_cancellation_stops_before_entering_raw_read(self) -> None:
        tools = self.tools("extractor")
        tools.begin()
        calls = 0

        def cancel() -> None:
            nonlocal calls
            calls += 1
            if calls >= 3:
                raise RuntimeFailure("CANCELLED")

        self.assert_failure("CANCELLED", lambda: tools.prepare_batch(cancel))
        self.assert_failure("FORBIDDEN", tools.batch_receipt)
