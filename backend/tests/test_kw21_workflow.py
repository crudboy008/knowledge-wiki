"""2.1 目录、拆分、逐项查证及改判，使用本地合成资料和正式工具。"""
from asyncio import Event, run
from unittest import TestCase
from unittest.mock import patch

from backend.tests import test_kw21_author as author
from backend.wiki.application.build_ports import StageTask
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.limits import BuildLimitReached
from backend.wiki.domain.wiki_layout import catalog_entries
from backend.wiki.runtime.build_files import finish_build
from backend.wiki.runtime.files import FinishFailure, Issue, ResolutionFailure
from backend.wiki.runtime.knowledge_pages import observed_splits, redirect_issue_resolutions, render_pages
from backend.wiki.runtime.protocol import RuntimeFailure
from backend.wiki.runtime.schema import BuildEdit, BuildGlob, BuildWrite, ResolveIssue


class WorkflowTests(TestCase):
    def test_actual_directory_does_not_count_map_header_or_explanatory_link(self) -> None:
        rows = ["---", "description: [[extra]]", "---", "# 索引", "## 从哪里开始（导读）",
                "- 先读 [[map]]", "### 操作", "[[example]]", "## 建议阅读顺序", "- 第一轮先看 [[intro]] 和版本说明。",
                "- 第一轮先看：[[aside]] 和版本说明。", "## 实体", "- 随后读：[[extra]] 和版本说明。",
                "- 登记：[[registry]] — 申请主体和材料",
                "- [[main]] — 业务详情，相关内容见 [[extra]]", "- [[main]] — 重复引用", "| [[other]] | 用途 |"]
        self.assertEqual(catalog_entries(rows), {"main", "other", "registry"})

    def test_fenced_examples_do_not_count_or_change_catalog_section(self) -> None:
        for marker, other in (("`", "~"), ("~", "`")):
            with self.subTest(marker=marker):
                rows = ["## 导读", f"  {marker * 4}markdown", "## 实体", "- [[example]]",
                        other * 4, "- [[different-marker]]", marker * 3, "- [[short-marker]]",
                        f"{marker * 4} tail", "- [[closing-with-text]]", f"   {marker * 5} \t",
                        "- [[guide-example]]", "## 实体", "- [[before]] — 用途",
                        marker * 3, "## 导读", "- [[before]]", marker * 3, "- [[after]] — 用途",
                        marker * 3, "- [[unclosed-example]]"]
                notes: list[str] = []
                self.assertEqual(catalog_entries(rows, notes=notes), {"before", "after"})
                self.assertEqual(notes, [])

    def test_list_fences_and_indented_code_do_not_count_as_catalog_entries(self) -> None:
        for label, rows, expected in (
            ("列表内缩进围栏", ["- 格式示例", "", "    ```markdown", "    - [[missing]] — 仅示例。",
                            "    ```", "- [[outside]] — 用途"], {"outside"}),
            ("列表段落的无缩进续行", ["- 格式说明", "接着介绍示例。", "    ```markdown",
                                 "    - [[missing]] — 仅示例。", "    ```", "- [[outside]] — 用途"], {"outside"}),
            ("列表标记后开围栏", ["1. ~~~markdown", "   - [[missing]] — 仅示例。",
                              "   ~~~", "2. ~~~", "   - [[unclosed]] — 仅示例。",
                              "3. [[outside]] — 用途"], {"outside"}),
            ("缩进代码及正常二级列表", ["    - [[missing]] — 仅示例。", "", "- 一级",
                                  "", "      - [[also-missing]] — 仅示例。", "    - [[nested]] — 用途",
                                  "- [[outside]] — 用途"], {"outside", "nested"}),
            ("普通段落内的缩进", ["[[outside]] — 用途", "    [[continuation]] — 用途"],
             {"outside", "continuation"}),
            ("引用块内的围栏", ["> ```markdown", "> - 格式：[[missing]] — 仅示例。", "> ```",
                            "- [[outside]] — 用途"], {"outside"}),
            ("多层引用退出未闭合围栏", ["> > ~~~markdown", "> > - 格式：[[missing]] — 仅示例。",
                                    "- [[outside]] — 用途"], {"outside"}),
        ):
            with self.subTest(label=label):
                self.assertEqual(catalog_entries(["## 正式目录", *rows]), expected)

    def test_merge_chain_retargets_evidence_and_rejects_cycles(self) -> None:
        issue = Issue("q", "fixture", "f0003", "d3", "b0003", "extractor", "主体是谁？",
                      ("d3-c0001",), "公告", outcome="resolved", target="old",
                      resolution_facts=("主体 [[interim]] [d3-c0001]",), resolution_citations=("d3-c0001",))
        retired = ("old", "interim")
        revised = redirect_issue_resolutions({"q": issue}, {"old": "interim", "interim": "final"}, retired)["q"]
        self.assertEqual(revised.target, "final")
        self.assertEqual(revised.resolution_facts, ("主体 [[final]] [d3-c0001]",))
        for broken in ({"old": "interim", "interim": "old"}, {"old": "interim"}):
            with self.assertRaises(RuntimeFailure):
                redirect_issue_resolutions({"q": issue}, broken, retired)
        self.assertEqual(issue.target, "old")

    def test_interrupted_frozen_queue_keeps_all_items_visible(self) -> None:
        helper = author.KnowledgeAuthorTests()
        self.addCleanup(helper.doCleanups)
        helper.setUp()
        _, writer = helper.open("extractor", "b0003")
        _, source = helper.source(writer)
        path = f"wiki/open_questions/questions-{source}.md"
        helper.call(writer, BuildWrite(file_path=path, content="\n".join(
            f"事项 {i} 的依据？" for i in range(12))))
        helper.read(writer, path)
        worker = helper.worker
        questions = worker._issues.copy()
        self.assertEqual(len(questions), 12)
        worker._extracted.update(worker._expected)
        with patch.object(type(worker), "_public_file_tools", True), patch.object(
                worker._loop, "run_tools", side_effect=BuildLimitReached("时间")) as run_tools:
            with self.assertRaises(BuildLimitReached):
                run(KnowledgeWorker.execute(worker, StageTask("resolver", "查证", None, 1), Event()))
        run_tools.assert_called_once()
        self.assertEqual(worker._issues, questions)
        self.assertEqual(worker._resolver_frozen, frozenset(questions))
        self.assertEqual(worker._selected, frozenset())
        self.assertEqual(worker._resolver_target, 10)
        audit = worker.audit()
        self.assertCountEqual(audit.issues, [
            f"未处理 · {key} · {issue.question} · 保留待解决，当前无查证结论"
            for key, issue in questions.items()
        ])
        self.assertIn("集中解疑未完成。整次构建的时间预算已耗尽。按实际有效处置核对，"
                      "已解决 0 项，材料不足 0 项，未处理 12 项。", audit.checks)

    def test_all_issues_revision_evidence_and_organizer_chosen_parts(self) -> None:
        helper = author.KnowledgeAuthorTests()
        self.addCleanup(helper.doCleanups)
        helper.setUp()
        _, writer = helper.open("extractor", "b0003")
        proof, source = helper.source(writer)
        fact = f"登记编号 ZZ-001。[{proof}]"
        keep = f"星桥交易于十月十七日完成。[{proof}]"
        entity = "wiki/entities/registry.md"
        helper.call(writer, BuildWrite(file_path=entity, content=f"# 主体\n{fact}\n{keep}"))
        helper.read(writer, entity)
        questions = f"wiki/open_questions/questions-{source}.md"
        helper.call(writer, BuildWrite(file_path=questions, content="\n".join(
            f"登记附件 {i} 是否齐全？" for i in range(12))))
        helper.read(writer, questions)
        worker = helper.worker
        ids = list(worker._issues)
        self.assertEqual(len(ids), 12)
        shared, resolver = helper.open("resolver")
        resolver.public_build = True
        helper.read(resolver, questions)
        resolver.set_call_id("read-fact")
        receipt = helper.read(resolver, entity)
        call = str(receipt["lookup_id"])
        first = ResolveIssue(issue_id=ids[0], outcome="unresolvable", reason="附件缺失",
                             needed="请补登记附件", target=None, calls=[call], citations=[proof])
        def resolve(args: ResolveIssue) -> None:
            # 旧的独立查证工具已下线，直接覆盖同一业务校验。正式文件编辑见跨文件优先级用例。
            resolver._resolve(args, lambda: None)

        with patch.object(shared, "commit", wraps=shared.commit) as archive:
            resolve(first)
            with self.assertRaises(FinishFailure):
                finish_build(resolver, {"resolved": 0, "unresolvable": 1, "still_open": 11}, lambda: None)
            revised = first.model_copy(update={"outcome": "resolved", "target": "registry", "rows": [2],
                                               "needed": None, "reason": "查到登记记录"})
            resolve(revised)
            with self.assertRaises(ResolutionFailure):
                resolve(first.model_copy(update={"calls": ["unknown"]}))
            with self.assertRaises(ResolutionFailure):
                resolve(first.model_copy(update={"outcome": "still_open", "calls": [],
                                                               "citations": [], "needed": None}))
            self.assertEqual([c.args[2][0].outcome for c in archive.call_args_list], ["unresolvable", "resolved"])
        for key in ids[1:]:
            resolve(first.model_copy(update={"issue_id": key}))
        final = finish_build(resolver, {"resolved": 1, "unresolvable": 11, "still_open": 0}, lambda: None)
        self.assertEqual(final["resolved"], [ids[0]])
        self.assertEqual(final["unresolvable"], sorted(ids[1:]))
        _, organizer = helper.open("organizer")
        organizer.public_build = True
        old = helper.read(organizer, questions)["lines"]
        assert isinstance(old, list) and isinstance(old[0], str)
        helper.call(organizer, BuildEdit(file_path=questions, old_string=old[0], new_string=old[0] + f"\n分至：{source}-filing"))
        helper.read(organizer, questions.replace(".md", "-filing.md"))
        self.assertFalse(organizer._question_pending)
        original = worker._pages.copy()
        helper.call(organizer, BuildGlob(pattern="**/*.md", path="wiki"))
        helper.read(organizer, entity)
        moved = "wiki/entities/filing.md"
        helper.call(organizer, BuildWrite(file_path=moved, content=f"# 登记\n{fact}"))
        helper.read(organizer, moved)
        helper.call(organizer, BuildEdit(file_path=entity, old_string=fact + "\n", new_string=""))
        helper.read(organizer, entity)
        self.assertEqual(observed_splits(original, worker._pages)["registry"], {"filing"})
        result = render_pages(worker._pages, worker._issues, frozenset(ids), worker._source_names,
                              organized=True, baseline=original)
        self.assertIn("[[filing]]", "\n".join(result[f"questions-{source}-filing"].lines))
        self.assertIn("查证依据", "\n".join(result[f"questions-{source}"].lines))
        self.assertEqual(result["registry"], worker._pages["registry"])
        self.assertEqual(result["_index"], original["_index"])
