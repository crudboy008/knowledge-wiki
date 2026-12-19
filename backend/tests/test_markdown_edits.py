"""通过生产共享候选和角色工具验证合写、纠错和并发安全，使用临时文件与合成材料。"""

from __future__ import annotations

import json
from typing import Any
from unittest import TestCase

from backend.tests import test_knowledge_shared as fixtures
from backend.wiki.runtime.build_files import execute_file
from backend.wiki.runtime.files import FileTools, PageInfo, PendingReadback, Span, StaleRevision
from backend.wiki.runtime.knowledge_pages import manifest, pending_links
from backend.wiki.runtime.markdown_edit import DraftTextError, PageTextError, create_text
from backend.wiki.runtime.protocol import Role, RuntimeFailure
from backend.wiki.runtime.schema import (
    BuildEdit, BuildGlob, BuildRead, BuildWrite, EditText, ListPages, MergeEntity, RenamePage, Strict, WritePage,
    parse_arguments, tool_definitions,
)


class PageEditingTests(TestCase):
    def setUp(self) -> None:
        scenario = fixtures.SharedKnowledgeTest()
        self.addCleanup(scenario.doCleanups)
        scenario.setUp()
        self.worker = scenario.worker
        self.read = scenario.read
        self.tool = scenario.tool
        self.open = scenario.open
        self.seed = scenario.seed

    def _review(self, tools: FileTools, key: str) -> dict[str, Any]:
        return self.read(tools, key, 1, len(self.worker._pages[key].lines))

    def _check(self, tools: FileTools, result: dict[str, Any]) -> dict[str, Any]:
        return self.read(tools, result["page_id"], result["start"], result["end"])

    @staticmethod
    def _file(tools: FileTools, command: Strict) -> dict[str, Any]:
        tools.set_call_id("合成文件调用")
        return execute_file(tools, command, lambda: None).data

    def _create(self, *, count: int = 1) -> tuple[FileTools, str, dict[str, Any]]:
        _, first = self.open("extractor", "b0003")
        self.tool(first, ListPages(category=None))
        proof = self.read(first, "d3", 1, 1, scope="raw")["citations"][0]
        content = "## 主体登记\n" + "\n".join(
            f"- 记录 {number + 1}，甲公司登记编号 ZZ-001。[{proof}]" for number in range(count)
        )
        return first, proof, self.tool(first, WritePage(
            page_id="harbor-uk", title="甲公司", content=content, aliases=["甲方"],
        ))

    def test_exposed_tools_use_markdown_and_organizer_owns_renames(self) -> None:
        def shapes(role: Role) -> dict[str, Any]:
            tools: list[dict[str, Any]] = json.loads(json.dumps(tool_definitions(role)))
            return {item["function"]["name"]: item["function"]["parameters"]["properties"] for item in tools}

        for role in ("extractor", "resolver", "analyzer", "organizer"):
            current = shapes(role)
            self.assertEqual(set(current["write_page"]), {"page_id", "title", "content", "aliases"})
            self.assertEqual(set(current["edit_page"]), {"page_id", "start", "end", "content"})
            self.assertEqual("rename_page" in current, role == "organizer")
        for reader in ("analyst", "baseline"):
            self.assertTrue({"write_page", "edit_page", "rename_page"}.isdisjoint(shapes(reader)))

    def test_multiple_facts_are_persisted_in_one_change_and_one_real_read(self) -> None:
        first, proof, saved = self._create(count=32)
        page = self.worker._pages["harbor-uk"]
        self.assertEqual(len(page.evidence), 32)
        self.assertEqual([item.span for item in page.evidence], [Span(i, i) for i in range(8, 40)])
        self.assertFalse(any("<a id=" in line for line in page.lines))
        self.assertEqual((saved["start"], saved["end"]), (1, 39))
        self.assertIn("第 1 至 39 行", saved["next_action"])
        self.assertEqual(first._pending["harbor-uk"].span, Span(1, 39))
        with self.assertRaises(PendingReadback):
            self.tool(first, EditText(page_id="harbor-uk", content=f"未读不能追加。[{proof}]"))
        self._check(first, saved)
        self.assertFalse(first._pending)
        self.assertEqual(len([item for item in first._reads if item.target == "harbor-uk"]), 1)
        follow = self.tool(first, EditText(page_id="harbor-uk", content=f"甲位于英格兰。[{proof}]\n甲于十月完成交易。[{proof}]"))
        self.assertEqual((follow["start"], follow["end"]), (40, 41))
        self._check(first, follow)
        first.finish({"fragments": ["f0003"]})

    def test_one_invalid_line_rejects_entire_change_without_exposing_other_sources(self) -> None:
        first, proof, saved = self._create()
        self._check(first, saved)
        before = self.worker._pages["harbor-uk"]
        for bad in ("无引证", "未读取的依据 [d2-c0001]", f"路径 [[../ghost]] [{proof}]",
                    f"扩展名 [[ghost.md]] [{proof}]", f"协议 [[https://ghost]] [{proof}]",
                    f"无效裸名 [[Ghost_Company]] [{proof}]", f"保留设备名 [[nul]] [{proof}]",
                    "无效的依据 [ghost]", f"假标记 <a> [{proof}]"):
            with self.subTest(bad=bad), self.assertRaises(PageTextError):
                self.tool(first, EditText(page_id="harbor-uk", content=f"合规行。[{proof}]\n{bad}"))
            self.assertEqual(self.worker._pages["harbor-uk"], before)
            self.assertFalse(first._pending)
        with self.assertRaises(RuntimeFailure):
            self.tool(first, EditText(page_id="_schema", content=f"越权。[{proof}]"))

    def test_mixed_markdown_is_preserved_on_create_and_edit_and_read_back(self) -> None:
        _, writer = self.open("extractor", "b0003")
        self.tool(writer, ListPages(category=None))
        proof = self.read(writer, "d3", 1, 1, scope="raw")["citations"][0]
        save = self.tool(writer, WritePage(
            page_id="harbor-uk", title="甲公司", content=(
                f"\r\n### 甲公司 ###\r\n\r\n  ## 登记\r\n登记编号为 ZZ-001。[{proof}]\r\n"
                f"#### 管辖区\r\n* 位于英格兰。[{proof}]\r\n\r\n##### 交易事项 #####\r\n"
                f"1. 星桥交易于十月十七日完成。[{proof}]"
            ),
        ))
        self._check(writer, save)
        _, reviewer = self.open("analyzer", "b0003")
        self._review(reviewer, "harbor-uk")
        edit = self.tool(reviewer, EditText(
            page_id="harbor-uk", start=11, end=12, content=(
                f"## 甲公司\n# 交割 ##\n\n2) 星桥交易于十月十七日完成。[{proof}]\n"
                f"###### 关联登记\n+ 甲公司登记编号为 ZZ-001。[{proof}]"
            ),
        ))
        self.assertEqual(self._check(reviewer, edit)["citations"], [proof])
        page = self.worker._pages["harbor-uk"]
        self.assertEqual(page.lines[5:], (
            "# 甲公司", "", "### 甲公司 ###", "", "  ## 登记", "## 甲公司", "# 交割 ##", "",
            f"2) 星桥交易于十月十七日完成。[{proof}]", "###### 关联登记", f"+ 甲公司登记编号为 ZZ-001。[{proof}]",
            f"* 位于英格兰。[{proof}]", "", "##### 交易事项 #####", f"1. 星桥交易于十月十七日完成。[{proof}]",
        ))
        self.assertEqual([item.span for item in page.evidence], [Span(i, i) for i in (14, 16, 17, 20)])

    def test_file_write_and_exact_edit_preserve_literals_links_and_evidence_on_readback(self) -> None:
        _, writer = self.open("extractor", "b0003")
        self._file(writer, BuildGlob(path="wiki", pattern="**/*.md"))
        raw_paths = self._file(writer, BuildGlob(path="batches/b0003", pattern="*.txt"))["file_paths"]
        proof = self._file(writer, BuildRead(file_path=raw_paths[0]))["citations"][0]
        path = "wiki/entities/harbor-uk.md"
        literal = (
            r"登记编号为 `ZZ-001` [原件备注]，地址 C:\记录，示例 < 50 万元 > 0 元。"
            r"文本 \[ d2-c0001 ] \[[escaped-entry]]，参考 https://invalid.example/a?q=[d2-c0001]&page=[[url-entry]]"
        )
        provenance = "[ 来源　： 初始主体.txt ｜ 截至： 2026-12-17 ]"
        saved = self._file(writer, BuildWrite(file_path=path, content=(
            f"# 甲公司\r\n\r\n## 登记\r\n- {literal}\t见 [[later-entry]] {provenance} [ {proof} ]"
        )))
        expected = f"- {literal}\t见 [[later-entry]] {provenance} [{proof}]"
        row = saved["end"]
        before = self._file(writer, BuildRead(file_path=path))
        self.assertEqual(before["lines"][-2:], [f"{row - 1}│## 登记", f"{row}│{expected}"])
        self.assertEqual(before["citations"], [proof])
        self.assertEqual(pending_links(self.worker._pages), (("harbor-uk", "later-entry"),))

        current = literal.replace("`ZZ-001`", "`ZZ-001` [正式编号]")
        self._file(writer, BuildEdit(file_path=path, old_string=literal, new_string=current))
        after = self._file(writer, BuildRead(file_path=path))
        self.assertEqual(after["lines"][-1], f"{row}│{expected.replace(literal, current)}")
        self.assertEqual(after["citations"], [proof])
        page = self.worker._pages["harbor-uk"]
        self.assertEqual([(item.id, item.span) for item in page.evidence], [(proof, Span(row, row))])

    def test_literal_notation_keeps_security_and_evidence_checks(self) -> None:
        author, proof, saved = self._create()
        self._check(author, saved)
        before = self.worker._pages["harbor-uk"]
        for content, expected_error, cause in (
            (f"核对 [尚待读取] [ d2-c0001 ] [{proof}]", DraftTextError, "不在本次已读集合"),
            (f"核对 [d2 ： c0001] [{proof}]", DraftTextError, "引证编号写法有误"),
            (f"核对 [ 1 ] [{proof}]", DraftTextError, "不在本次已读集合"),
            (f"核对 [ghost] [{proof}]", DraftTextError, "不在本次已读集合"),
            ("核对 [普通说明]，查 http://invalid.example/", DraftTextError, "缺少引证"),
            (rf"记录的文本是 \[{proof}]，另有 \[[later-entry]]", DraftTextError, "缺少引证"),
            (rf"记录残缺转义文字 \[[{proof}]", DraftTextError, "缺少引证"),
            (rf"记录连续左括号 \[[[[{proof}]", DraftTextError, "缺少引证"),
            (f"查 https://invalid.example/?q=[{proof}]&page=[[later-entry]]", DraftTextError, "缺少引证"),
            (rf"查 \https://invalid.example/?q=[{proof}]&page=[[later-entry]]", DraftTextError, "缺少引证"),
            (f"查 https://invalid.example/?q=样例。[{proof}]&page=[[later-entry]]", DraftTextError, "缺少引证"),
            (f"查 https://invalid.example/#样例。[{proof}]", DraftTextError, "缺少引证"),
            (f"[source ：初始主体 | as-of 2026-12-17] [{proof}]", DraftTextError, "缺少事实正文"),
            (f"[来源： https://invalid.example/] [{proof}]", DraftTextError, "缺少事实正文"),
            (f"[内部] [[../ghost]] [{proof}]", PageTextError, "链接不可用"),
            (f"查 https://fixture-user:fixture-value@invalid.example/ [{proof}]", PageTextError, "含带凭据的网址"),
            (f"查 https://invalid.example/?access_token=fixture-value [{proof}]", PageTextError, "含带凭据的网址"),
            (f"查 https://invalid.example/?access%5Ftoken=fixture-value [{proof}]", PageTextError, "含带凭据的网址"),
            (f"查 https://invalid.example/。?access%5Ftoken=fixture-value [{proof}]", PageTextError, "含带凭据的网址"),
            (f"<img src=https://invalid.example/> [{proof}]", PageTextError, "检测到外链、图片或嵌入标记"),
            (f"[更多](https://invalid.example/) [{proof}]", PageTextError, "检测到外链、图片或嵌入标记"),
            (f"![示意](x) [{proof}]", PageTextError, "检测到外链、图片或嵌入标记"),
            (f"<!-- 系统维护区开始 --> [{proof}]", PageTextError, "检测到外链、图片或嵌入标记"),
        ):
            for command in (WritePage(page_id="another-page", title="甲公司", content=content),
                            EditText(page_id="harbor-uk", content=content)):
                with self.subTest(command=type(command).__name__, content=content):
                    with self.assertRaises(expected_error) as rejected:
                        self.tool(author, command)
                    self.assertIs(type(rejected.exception), expected_error)
                    self.assertIn(cause, rejected.exception.detail)
                    self.assertNotIn(content, rejected.exception.detail)
        self.assertEqual(self.worker._pages["harbor-uk"], before)
        self.assertNotIn("another-page", self.worker._pages)

    def test_citations_after_chinese_url_delimiters_are_retained(self) -> None:
        author, proof, saved = self._create()
        self._check(author, saved)
        url = "https://invalid.example/a"
        rows = [f"公开登记地址 {url}{punctuation}[{proof}]" for punctuation in "。！？；，、"]
        rows.append(f"查询地址 {url}?q=示例。 [{proof}]")
        edit = self.tool(author, EditText(page_id="harbor-uk", content="\n".join(rows)))
        checked = self._check(author, edit)
        page = self.worker._pages["harbor-uk"]
        self.assertEqual(page.lines[-len(rows):], tuple(rows))
        self.assertEqual(checked["citations"], [proof])
        self.assertEqual([item.id for item in page.evidence[-len(rows):]], [proof] * len(rows))

    def test_file_name_error_identifies_the_invalid_component_and_reason(self) -> None:
        _, writer = self.open("extractor", "b0003")
        self._file(writer, BuildGlob(path="wiki", pattern="**/*.md"))
        for name, reason in (
            ("Invalid_Name", "小写字母和数字"),
            ("a" * 129, "超过一百二十八个字符"),
            ("nul", "系统保留名称"),
            ("contract-not-a-source", "来源页专用前缀"),
        ):
            with self.subTest(name=name), self.assertRaises(PageTextError) as rejected:
                self._file(writer, BuildWrite(file_path=f"wiki/entities/{name}.md", content="# 甲公司"))
            self.assertIn(".md 之前的部分", rejected.exception.detail)
            self.assertIn("完整文件路径", rejected.exception.detail)
            self.assertIn(reason, rejected.exception.detail)
            self.assertNotIn(name, rejected.exception.detail)
        self.assertFalse(self.worker._pages.keys() - {"_schema", "_index", "escalations", "skill"})

    def test_varied_industries_and_markdown_markers_use_the_same_grammar(self) -> None:
        for page_id, title, body, expected in (
            ("rain-station", "雨量站", "## 雨量站\n# 采样\n   * 翻斗每跳采样 0.2 毫米。[d1-c0001]",
             ("## 雨量站", "# 采样", "   * 翻斗每跳采样 0.2 毫米。[d1-c0001]")),
            ("museum-guide", "展馆", "#展厅名为展馆 - 临时展厅。[d1-c0001]\n###### 闭馆 #\n7) 周一闭馆。[d1-c0001]",
             ("#展厅名为展馆 - 临时展厅。[d1-c0001]", "###### 闭馆 #", "7) 周一闭馆。[d1-c0001]")),
        ):
            with self.subTest(page=page_id):
                info = PageInfo(page_id, "entities", title)
                draft = WritePage(page_id=page_id, title=title, content=body)
                page = create_text(info, None, draft, (), {"d1-c0001"})
                self.assertEqual(page.change.lines[6:], expected)

    def test_draft_errors_report_input_lines_and_do_not_reveal_unread_citations(self) -> None:
        first, proof, saved = self._create()
        self._check(first, saved)
        before = self.worker._pages["harbor-uk"]
        prefix = f"\n# 甲公司\n   \n+ 甲公司登记编号为 ZZ-001。[{proof}]\n"
        for bad, reason in (
            ("无引证的普通正文", "缺少引证"),
            ("未读事实 [d2-c0001]", "不在本次已读集合"),
            ("虚构编号 [not-a-known-citation]", "不在本次已读集合"),
            (" ## ###", "标题为空"),
            ("## 含未读引证的标题 [d2-c0001]", "不在本次已读集合"),
        ):
            with self.subTest(bad=bad):
                raw = prefix + bad
                for command in (
                    WritePage(page_id="another-page", title="甲公司", content=raw),
                    EditText(page_id="harbor-uk", content=raw),
                ):
                    with self.assertRaises(DraftTextError) as caught:
                        self.tool(first, command)
                    detail = caught.exception.detail
                    self.assertIn("本次提交正文第 5 行", detail)
                    self.assertIn(reason, detail)
                    self.assertNotIn(bad, detail)
                    self.assertNotIn("d2-c0001", detail)
                    self.assertNotIn("not-a-known-citation", detail)
                self.assertEqual(self.worker._pages["harbor-uk"], before)
                self.assertNotIn("another-page", self.worker._pages)
                self.assertFalse(first._pending)
        unsafe = prefix + f"不安全内容 ![图](https://invalid.example/) [{proof}]"
        with self.assertRaises(PageTextError) as rejected:
            self.tool(first, EditText(page_id="harbor-uk", content=unsafe))
        self.assertNotIsInstance(rejected.exception, DraftTextError)
        self.assertIn("本次提交正文第 5 行", rejected.exception.detail)

    def test_unread_legacy_anchor_is_checked_before_returning_any_draft(self) -> None:
        key = self.seed()
        _, tools = self.open("analyzer", "b0003")
        last = len(self.worker._pages[key].lines)
        self.read(tools, key, last, last)
        draft = EditText(page_id=key, content="尚未给出引证的草稿", start=last, end=last)
        with self.assertRaises(PageTextError) as denied:
            self.tool(tools, draft)
        self.assertNotIsInstance(denied.exception, DraftTextError)
        self.assertIn("全部旧行", denied.exception.detail)
        self.read(tools, key, last - 1, last)
        with self.assertRaises(DraftTextError):
            self.tool(tools, draft)

    def test_later_prohibited_markup_prevents_retaining_an_earlier_correctable_draft(self) -> None:
        first, proof, saved = self._create()
        self._check(first, saved)
        before = self.worker._pages["harbor-uk"]
        for fixable, prohibited in (
            ("无引证的普通正文", f"![图](https://invalid.example/) [{proof}]"),
            ("未读事实 [d2-c0001]", f"非法页名 [[Ghost_Company]] [{proof}]"),
        ):
            raw = f"## 登记\n{fixable}\n\n{prohibited}"
            for command in (
                WritePage(page_id="another-page", title="甲公司", content=raw),
                EditText(page_id="harbor-uk", content=raw),
            ):
                with self.subTest(tool=type(command).__name__, fixable=fixable):
                    with self.assertRaises(PageTextError) as rejected:
                        self.tool(first, command)
                    self.assertNotIsInstance(rejected.exception, DraftTextError)
                    self.assertIn("本次提交正文第 4 行", rejected.exception.detail)
                    self.assertNotIn(prohibited, rejected.exception.detail)
        self.assertEqual(self.worker._pages["harbor-uk"], before)
        self.assertNotIn("another-page", self.worker._pages)

    def test_same_response_can_create_mutually_linked_pages_and_later_fill_a_target(self) -> None:
        _, extractor = self.open("extractor", "b0003")
        self.tool(extractor, ListPages(category=None))
        proof = self.read(extractor, "d3", 1, 1, scope="raw")["citations"][0]
        extractor.begin_response()
        authored = (f"- [[harbor-uk]] 登记编号为 ZZ-001，见 [[registration-note]]；"
                    f"星桥交易在十月十七日交割，见 [[closing-event]]。[{proof}]")
        first = self.tool(extractor, WritePage(page_id="harbor-uk", title="合成主体", content=authored))
        self.assertEqual(pending_links(self.worker._pages), (("harbor-uk", "registration-note"),
                                                           ("harbor-uk", "closing-event")))
        second = self.tool(extractor, WritePage(page_id="closing-event", title="合成交割",
                                               content=f"星桥交易在十月十七日完成。关联披露见 [[harbor-uk]]。 [{proof}]"))
        extractor.begin_response()
        self.assertEqual(self._check(extractor, first)["lines"][-1], f'{first["end"]}│{authored}')
        self._check(extractor, second)
        self.assertEqual(pending_links(self.worker._pages), (("harbor-uk", "registration-note"),))
        self.assertEqual(self.worker._pages["harbor-uk"].evidence[0].id, proof)

        _, organizer = self.open("organizer")
        self.tool(organizer, ListPages(category=None))
        self._review(organizer, "harbor-uk")
        organizer.begin_response()
        with self.assertRaises(PageTextError):
            self.tool(organizer, WritePage(page_id="registration-note", title="主体登记", content="登记资料尚待核对。"))
        self.assertEqual(pending_links(self.worker._pages), (("harbor-uk", "registration-note"),))
        added = self.tool(organizer, WritePage(page_id="registration-note", title="主体登记",
                                              content=f"[[harbor-uk]] 的登记编号为 ZZ-001。 [{proof}]"))
        organizer.begin_response()
        self._check(organizer, added)
        self.assertEqual(self.worker._pages["harbor-uk"].lines[-1], authored)
        self.assertFalse(pending_links(self.worker._pages))

    def test_navigation_preserves_introductions_groups_and_safe_pending_links(self) -> None:
        first, _, saved = self._create()
        self._check(first, saved)
        _, organizer = self.open("organizer")
        for page_id in ("_index", "skill"):
            self._review(organizer, page_id)
            intro = "导读说明\n\n### 业务分组"
            intro_edit = self.tool(organizer, EditText(page_id=page_id, content=intro))
            self.assertTrue(self._check(organizer, intro_edit)["lines"][-1].endswith("│### 业务分组"))
            with self.assertRaises(PageTextError):
                self.tool(organizer, EditText(page_id=page_id, content="非法导航 [[../future-record]]"))
            edit = self.tool(organizer, EditText(page_id=page_id, content="先查 [[harbor-uk]]；后续资料 [[future-record]]。"))
            self.assertIn("[[future-record]]", self._check(organizer, edit)["lines"][-1])
        guidance = self.tool(organizer, EditText(page_id="skill", content="重要结论须复核当时的资料。"))
        self.assertIn("重要结论须复核当时的资料。", self._check(organizer, guidance)["lines"][-1])

    def test_revision_cannot_be_refreshed_with_header_only_or_in_same_response(self) -> None:
        first, proof, saved = self._create(count=3)
        self._check(first, saved)
        _, left = self.open("extractor", "b0003")
        _, right = self.open("resolver")
        for tools in (left, right):
            self._review(tools, "harbor-uk")
        change = self.tool(left, EditText(page_id="harbor-uk", start=8, end=8,
                                          content=f"甲登记编号 ZZ-001。[{proof}]\n辖区为英格兰。[{proof}]"))
        self._check(left, change)
        old = EditText(page_id="harbor-uk", start=10, end=10, content=f"重新核对记录 3。[{proof}]")
        with self.assertRaises(StaleRevision):
            self.tool(right, old)
        self.read(right, "harbor-uk", 1, 2)
        with self.assertRaises(PageTextError):
            self.tool(right, old)
        right.begin_response()
        self.read(right, "harbor-uk", 10, 11)
        with self.assertRaises(PageTextError):
            self.tool(right, old)
        right.begin_response()
        fixed = self.tool(right, old.model_copy(update={"start": 11, "end": 11}))
        self._check(right, fixed)
        current = self.worker._pages["harbor-uk"]
        self.assertIn("记录 2", current.lines[9])
        self.assertIn("重新核对记录 3", current.lines[10])

    def test_extractor_can_close_a_historical_fact_and_write_its_successor(self) -> None:
        author, proof, saved = self._create(count=2)
        self._check(author, saved)
        key = saved["page_id"]
        before = self.worker._pages[key]
        row = saved["end"] - 1
        historical = f"历史值：记录 1，甲公司登记编号 ZZ-001，有效至十月十七日。[{proof}]"
        current = f"现值：自十月十七日起，甲公司登记编号 ZZ-001。[{proof}]"
        with self.assertRaises(PageTextError):
            self.tool(author, EditText(page_id=key, start=1, end=saved["end"], content=current))
        revised = self.tool(author, EditText(page_id=key, start=row, end=row, content=f"{historical}\n{current}"))
        self.assertEqual(self._check(author, revised)["lines"], [f"{row}│{historical}", f"{row + 1}│{current}"])
        self.assertEqual(self.worker._pages[key].lines, (*before.lines[:row - 1], historical, current, before.lines[-1]))

    def test_correcting_relation_and_risk_can_replace_an_incorrect_citation(self) -> None:
        _, writer = self.open("extractor", "b0004")
        self.tool(writer, ListPages(category=None))
        initial, exception = self.read(writer, "d4", 1, 3, scope="raw")["citations"]
        self._review(writer, "escalations")
        risk = self.tool(writer, EditText(page_id="escalations", content=f"【重大】未说明审批人。[{initial}]"))
        self._check(writer, risk)
        agreement = self.tool(writer, WritePage(
            page_id="relations-d4", title="资产处置关系", content=f"甲可自行决定出售。[{initial}]",
        ))
        self._check(writer, agreement)
        _, review = self.open("analyzer", "b0004")
        self.read(review, "d4", 1, 3, scope="raw")
        for key, row, line in (("relations-d4", 7, "甲须先取得书面同意。"),
                               ("escalations", risk["start"], "【提示】甲须获书面同意，签字文件仍待查。")):
            self._review(review, key)
            corrected = self.tool(review, EditText(
                page_id=key, start=row, end=row, content=f"{line}[{exception}]",
            ))
            new = self._check(review, corrected)
            self.assertEqual(new["citations"], [exception])
            self.assertNotIn(initial, new["lines"][0])
            self.assertEqual(len(self.worker._pages[key].evidence), 1)
        _, organizer = self.open("organizer")
        self._review(organizer, "escalations")
        update = self.tool(organizer, EditText(
            page_id="escalations", start=risk["start"], end=risk["start"],
            content=f"【关注】甲的书面审批凭证待补。[{exception}]",
        ))
        self._check(organizer, update)
        self.assertIn("【关注】", self.worker._pages["escalations"].lines[-1])

    def test_organizer_can_restructure_add_an_evidenced_page_and_rename_with_inbound_links(self) -> None:
        first, proof, saved = self._create()
        self._check(first, saved)
        _, organizer = self.open("organizer")
        self.tool(organizer, ListPages(category=None))
        self._review(organizer, "harbor-uk")
        new = self.tool(organizer, WritePage(
            page_id="landmark", title="交割事件",
            content=f"[[harbor-uk]] 关联披露称星桥交易于十月十七日完成，交割细节见待补 [[closing-log]]。[{proof}]",
        ))
        self._check(organizer, new)
        self._review(organizer, "_index")
        nav = self.tool(organizer, EditText(page_id="_index", content="查阅交割与登记 [[landmark]] [[harbor-uk]]"))
        self._check(organizer, nav)
        rename = self.tool(organizer, RenamePage(page_id="harbor-uk", new_id="harbor", title="甲正式名称"))
        self.assertEqual({c["page_id"] for c in rename["changes"]}, {"_index", "harbor", "landmark"})
        for change in rename["changes"]:
            self._check(organizer, change)
        self.assertIn("甲公司", self.worker._pages["harbor"].info.aliases)
        self.assertIn("[[harbor]]", self.worker._pages["landmark"].lines[-1])
        self.assertNotIn("harbor-uk", {p["page_id"] for p in self.tool(organizer, ListPages(category=None))["pages"]})
        active = {key: page for key, page in self.worker._pages.items() if key != "harbor-uk"}
        self.assertEqual(pending_links(active), (("landmark", "closing-log"),))
        entries = json.loads(manifest(active, "fixture", {proof: "d3"}))["pages"]
        self.assertEqual(next(page["links"] for page in entries if page["page_id"] == "landmark"), ["harbor"])

    def test_matching_alias_does_not_decide_identity_and_only_the_organizer_explicitly_merges(self) -> None:
        first, proof, saved = self._create()
        self._check(first, saved)
        _, other = self.open("extractor", "b0002")
        self.tool(other, ListPages(category=None))
        us = self.read(other, "d2", 1, 1, scope="raw")["citations"][0]
        separate = WritePage(page_id="harbor-us", title="美国甲公司", aliases=["甲方"],
                             content=f"乙方的公司登记编号 ZZ-002。[{us}]")
        candidate = self.tool(other, separate)
        self.assertNotIn("existing", candidate)
        self._check(other, candidate)
        collision = self.tool(other, separate)
        self.assertTrue(collision["existing"])
        duplicate = self.tool(first, WritePage(
            page_id="uk-alt", title="英国正式全称",
            content=f"公司登记编号为 ZZ-001。更完整的登记材料 [[registration-file]] 待补。[{proof}]",
        ))
        self._check(first, duplicate)
        _, organizer = self.open("organizer")
        self._review(organizer, "harbor-uk")
        with self.assertRaises(RuntimeFailure):
            self.tool(organizer, MergeEntity(survivor="harbor-uk", duplicate="harbor-us", basis="未读"))
        for key in ("harbor-us", "uk-alt"):
            self._review(organizer, key)
        with self.assertRaises(RuntimeFailure):
            self.tool(organizer, MergeEntity(survivor="harbor-uk", duplicate="uk-alt", basis=" "))
        merged = self.tool(organizer, MergeEntity(survivor="harbor-uk", duplicate="uk-alt", basis="按两页资料判断是同一主体"))
        for change in merged["changes"]:
            self._check(organizer, change)
        self.assertIn("英国正式全称", self.worker._pages["harbor-uk"].lines[3])
        self.assertIn("英国正式全称", self.worker._pages["harbor-uk"].info.aliases)
        self.assertIn(("harbor-uk", "registration-file"), pending_links(self.worker._pages))

        # 故意提交一个错误的身份判断，保留反证供验收暴露，不用编号推翻模型。
        wrong = self.tool(organizer, MergeEntity(survivor="harbor-uk", duplicate="harbor-us", basis="此为故意错误的判断"))
        for change in wrong["changes"]:
            self._check(organizer, change)
        combined = self.worker._pages["harbor-uk"]
        self.assertEqual({item.id for item in combined.evidence}, {proof, us})
        for code in ("ZZ-001", "ZZ-002"):
            self.assertIn(code, "\n".join(combined.lines))

    def test_wire_contract_rejects_legacy_payload_instead_of_hidden_routing(self) -> None:
        payload = json.dumps({"page_id": None, "anchor": "实体:穹顶", "revision": None,
                              "reason": "现场记录", "content": "{}", "citations": ["d1-c0001"]})
        with self.assertRaises(ValueError):
            parse_arguments("edit_page", payload)

    def test_repeated_headings_keep_their_group_on_append_and_merge(self) -> None:
        author, proof, saved = self._create()
        self._check(author, saved)
        current = f"## 主体登记\n场地上周开放。[{proof}]"
        historical = f"## 历史沿革\n原来只在周末开放。[{proof}]"
        for part in (historical, current, historical):
            self._check(author, self.tool(author, EditText(page_id="harbor-uk", content=part)))
        other = self.tool(author, WritePage(page_id="remote", title="另一登记",
                                            content=f"## 主体登记\n本周另开新馆。[{proof}]"))
        self._check(author, other)
        _, organizer = self.open("organizer")
        for key in ("harbor-uk", "remote"):
            self._review(organizer, key)
        change = self.tool(organizer, MergeEntity(survivor="harbor-uk", duplicate="remote", basis="有两条记录"))
        for changed in change["changes"]:
            self._check(organizer, changed)
        lines = self.worker._pages["harbor-uk"].lines
        self.assertEqual(lines[-2:], ("## 主体登记", f"本周另开新馆。[{proof}]"))
        self.assertEqual(lines.count("## 历史沿革"), 2)
        self.assertEqual(lines.count("## 主体登记"), 3)
