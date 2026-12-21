import unittest

from backend.wiki.runtime.files import Evidence, Issue, PageInfo, PageSnapshot, Span
from backend.wiki.runtime.knowledge_editor import header, links_for, references
from backend.wiki.runtime.knowledge_pages import render_pages, unlocatable_resolutions
from backend.wiki.runtime.markdown_edit import validate_body
from backend.wiki.runtime.resolution_workspace import ResolutionIsolationFailure, project_resolution


class ResolutionProjectionBodyTest(unittest.TestCase):
    def test_projects_valid_body_without_level_one_heading(self) -> None:
        info = PageInfo("sample", "entities", "合成主题")
        prefix = ("---", "name: sample", "---")
        section = "## 合成记录"
        existing = "已提交的合成事实 [d1-c1]"
        selected = "本题核实的合成事实，参见 [[sample]] [d1-c2]"
        isolated = "尚未提交的其他合成事实 [d1-c3]"
        lines = (*prefix, section, existing, isolated, selected)
        working = PageSnapshot(info, lines, references(lines))
        prior = (*prefix, section, existing)
        before = PageSnapshot(info, prior, references(prior))

        self.assertEqual(
            validate_body(info, "\n".join(lines[len(prefix):]), {"sample"}, {"d1-c1", "d1-c2", "d1-c3"}),
            lines[len(prefix):],
        )
        for candidate, body, evidence in (
            (before, (section, existing, selected), (Evidence("d1-c1", Span(5, 5)), Evidence("d1-c2", Span(6, 6)))),
            (None, (section, selected), (Evidence("d1-c2", Span(5, 5)),)),
        ):
            with self.subTest(existing_candidate=candidate is not None):
                projected = project_resolution(candidate, working, (7,), {"sample"})
                self.assertEqual(projected.lines, (*prefix, *body))
                self.assertEqual(projected.evidence, evidence)

    def test_projects_one_fact_replacement_in_existing_page_without_level_one_heading(self) -> None:
        info = PageInfo("sample", "entities", "合成主题")
        prefix = ("---", "name: sample", "---", "## 适用范围")
        old_fact = "- 合成条目适用于初次申请，参见 [[overview]] [d1-c1]"
        corrected_fact = "- 合成条目同时适用于初次申请和续期，参见 [[overview]] [d1-c1] [d1-c4]"
        retained_fact = "- 合成条目采用书面确认，参见 [[process]] [d1-c2]"
        unsubmitted_fact = "- 合成条目可口头确认，参见 [[draft-process]] [d1-c5]"
        suffix = ("", "## 例外情况", "- 合成条目不适用于临时调整，参见 [[exceptions]] [d1-c3]")
        before_lines = (*prefix, old_fact, retained_fact, *suffix)
        working_lines = (*prefix, corrected_fact, unsubmitted_fact, *suffix)
        before = PageSnapshot(info, before_lines, references(before_lines))
        working = PageSnapshot(info, working_lines, references(working_lines))

        projected = project_resolution(
            before, working, (5,), {"sample", "overview", "process", "draft-process", "exceptions"},
        )

        self.assertEqual(projected.lines, (*prefix, corrected_fact, retained_fact, *suffix))
        self.assertEqual(
            projected.evidence,
            (Evidence("d1-c1", Span(5, 5)), Evidence("d1-c4", Span(5, 5)),
             Evidence("d1-c2", Span(6, 6)), Evidence("d1-c3", Span(9, 9))),
        )
        self.assertEqual(links_for(projected.lines), ("overview", "process", "exceptions"))

    def test_projects_two_selected_lines_and_preserves_complete_resolution_backlink(self) -> None:
        info = PageInfo("sample", "entities", "合成设备")
        prefix = (*header(info)[:-1], "## 巡检记录")
        existing = "- 设备已登记入册 [d1-c1]"
        first = "- 巡检安排记录在日程表 [d1-c2]"
        second = "- 巡检结果登记在值班簿 [d1-c3]"
        unsubmitted = "- 工具借用登记在柜台 [d1-c4]"
        before_lines = (*prefix, existing)
        working_lines = (*before_lines, first, unsubmitted, second)
        before = PageSnapshot(info, before_lines, references(before_lines))
        working = PageSnapshot(info, working_lines, references(working_lines))
        issue = Issue(
            "q1", "version", "f1", "d1", "b1", "extractor", "巡检安排和结果分别在哪里查阅？", (), "巡检记录",
            outcome="resolved", target=info.id, reason="分别查阅日程表和值班簿",
            resolution_citations=("d1-c2", "d1-c3"), resolution_facts=(first, second),
        )

        projected = project_resolution(before, working, (8, 10), {info.id})

        self.assertEqual(projected.lines, (*before_lines, first, second))
        self.assertEqual(
            projected.evidence,
            (Evidence("d1-c1", Span(7, 7)), Evidence("d1-c2", Span(8, 8)), Evidence("d1-c3", Span(9, 9))),
        )
        issues = {issue.id: issue}
        pages = {info.id: projected}
        self.assertEqual(unlocatable_resolutions(pages, issues), ())
        rendered = render_pages(pages, issues, frozenset(issues), {issue.doc_id: "合成设备记录"}, organized=True)
        self.assertIn("- 处置依据定位：[[sample]] [d1-c2] [d1-c3]", rendered["questions-d1"].lines)

        missing_evidence = (*projected.lines[:-1], second.removesuffix(" [d1-c3]"))
        pages[info.id] = PageSnapshot(info, missing_evidence, references(missing_evidence))
        self.assertEqual(unlocatable_resolutions(pages, issues), (issue.id,))

    def test_rejects_missing_evidence_above_level_one_heading(self) -> None:
        info = PageInfo("sample", "entities", "合成主题")
        lines = ("缺少引证的合成事实", "# 合成主题", "有引证的合成事实 [d1-c1]")
        working = PageSnapshot(info, lines, references(lines))

        with self.assertRaises(ResolutionIsolationFailure):
            project_resolution(None, working, (1, 3), {"sample"})
