from __future__ import annotations

import unittest
from dataclasses import replace

from backend.wiki.runtime.files import Issue, PageInfo, PageSnapshot
from backend.wiki.runtime.knowledge_editor import header, links_for, references
from backend.wiki.runtime.knowledge_pages import (
    initial_pages, manifest, redirect_issue_resolutions, legacy_render_pages, snapshot_bytes, split_long_pages,
    unlocatable_resolutions,
)
from backend.wiki.runtime.markdown_edit import PageTextError, compose_text
from backend.wiki.runtime.protocol import RuntimeFailure
from backend.wiki.runtime.schema import EditText


def snapshot(info: PageInfo, *body: str, source: str | None = None) -> PageSnapshot:
    lines = (*header(info), *body)
    return PageSnapshot(info, lines, references(lines), source)


def anchor(index: int) -> str:
    return f'<a id="fact-{index:032x}"></a>'


class PageRenderingTests(unittest.TestCase):
    def test_model_risk_digest_and_entries_keep_order_wording_and_subject(self) -> None:
        pages = initial_pages()
        pages["amber"] = snapshot(PageInfo("amber", "entities", "琥珀巡检组"), "- 登记在册 [d0001-c0001]")
        pages["violet"] = snapshot(PageInfo("violet", "entities", "紫堇观测组"), "- 提供对照 [d0001-c0001]")
        digest = "- 一、南区积露，[[amber]] 观察，[[violet]] 只提供先前照片 [d0001-c0001]"
        first = "- 一般留档：琥珀巡检组有积露线索；涉及 [[violet]] 的旧笔记仅供排除 [d0001-c0001]"
        second = "- 要紧：北区读数缺少单位；受影响主体未确认，[[amber]] 仅转交日志 [d0001-c0002]"
        incorrect = "- 北区读数已有统一单位 [d0001-c0001]"
        original = snapshot(pages["escalations"].info, "## 风险摘要", digest, "", "## 南区积露", anchor(1), first,
                            "## 北区单位", incorrect)
        row = original.lines.index(incorrect) + 1
        change = compose_text(original, EditText(page_id="escalations", content=second, start=row, end=row),
                              "analyzer", pages, {"d0001-c0002"})
        lines = (*original.lines[:change.start - 1], *change.lines, *original.lines[change.stop - 1:])
        edited = replace(original, lines=lines, evidence=references(lines))
        pages["escalations"] = edited
        result = legacy_render_pages(pages, {}, frozenset(), {}, organized=True)
        self.assertEqual(change.lines, (second,))
        self.assertEqual(result["escalations"], edited)
        self.assertEqual(legacy_render_pages(result, {}, frozenset(), {}, organized=True), result)
        manifest(result, "run", {"d0001-c0001": "d0001", "d0001-c0002": "d0001"})

    def test_long_page_keeps_model_overview_and_does_not_select_body_facts(self) -> None:
        pages = initial_pages()
        authored = "- 雨计仍用双刻度，校准须看标记甲 [d0001-c0001]"
        ordinary = "- 特殊代称标记甲：只在湿态下表示校准 [d0001-c0002]"
        filler = tuple(f"- 当前记录 {i} {'详' * 220} [d0001-c0001]" for i in range(40))
        info = PageInfo("rain-meter", "entities", "三棱雨计")
        pages[info.id] = snapshot(info, "## 现状概览", authored, "## 刻度", ordinary, *filler)
        other = PageInfo("fog-meter", "entities", "双棱雾计")
        pages[other.id] = snapshot(other, "## 既往记载", *filler)
        rendered = legacy_render_pages(pages, {}, frozenset(), {}, organized=True)
        self.assertEqual(rendered[info.id], pages[info.id])
        self.assertEqual(rendered[other.id], pages[other.id])
        self.assertNotIn("## 现状概览", rendered[other.id].lines)
        self.assertEqual(legacy_render_pages(rendered, {}, frozenset(), {}, organized=True), rendered)

    def test_long_mixed_body_splits_and_redirects_both_kinds_of_issue(self) -> None:
        plain = "- 尾段主体资格核查 [d0001-c0001]"
        legacy = "- 尾段历史约定 [d0001-c0002]"
        filler = tuple(f"- 事实 {i} {'详' * 960} [d0001-c0001]" for i in range(43))
        pages = initial_pages()
        pages["deal"] = snapshot(PageInfo("deal", "entities", "泽川交易"), "## 业务条款", *filler,
                                 "## 历史事项", plain, anchor(5), legacy)
        plain_issue = Issue("q1", "version", "f1", "d0001", "b1", "extractor", "主体资格？", (), "原件",
                            outcome="resolved", target="deal", resolution_facts=(plain,), resolution_citations=("d0001-c0001",))
        anchored_issue = replace(plain_issue, id="q2", question="历史约定？", target=f"deal#fact-{5:032x}",
                                 resolution_facts=(legacy,), resolution_citations=("d0001-c0002",))
        both = replace(plain_issue, id="q3", question="首末段核查？", resolution_facts=(filler[0], plain))
        issues = {issue.id: issue for issue in (plain_issue, anchored_issue, both)}
        changed, moved = split_long_pages(pages, issues)
        self.assertEqual(len(changed), 2)
        self.assertEqual(sum(len(page.evidence) for page in changed), len(filler) + 2)
        continuation = changed[1]
        self.assertIn("## 业务条款", continuation.lines)
        self.assertEqual(continuation.lines.index(anchor(5)) + 1, continuation.lines.index(legacy))
        self.assertEqual([issue.target for issue in moved], [continuation.info.id, f"{continuation.info.id}#fact-{5:032x}"])

        all_pages = {**pages, **{page.info.id: page for page in changed}}
        issues.update((issue.id, issue) for issue in moved)
        selected = frozenset(issues)
        sources = {"d0001": "事项目录"}
        intermediate = legacy_render_pages(all_pages, issues, selected, sources)
        result = legacy_render_pages(intermediate, issues, selected, sources, organized=True)
        self.assertIn("deal", links_for(result[continuation.info.id].lines))
        self.assertIn(continuation.info.id, links_for(result["deal"].lines))
        question = result["questions-d0001"]
        self.assertIn(f"- 处置依据定位：[[{continuation.info.id}]] [d0001-c0001]", question.lines)
        self.assertIn(f"- 处置依据定位：[[deal]] [[{continuation.info.id}]] [d0001-c0001]", question.lines)
        self.assertIn(f"[定位事实](../entities/{continuation.info.id}.md#fact-{5:032x})", "\n".join(question.lines))
        self.assertTrue(all(len(snapshot_bytes(result[page.info.id])) < 100 * 1024 for page in changed))
        self.assertEqual(legacy_render_pages(result, issues, selected, sources, organized=True), result)

    def test_grown_root_and_continuation_reuse_family_without_overwriting_reserved_parts(self) -> None:
        base = "contract-d0001"
        part_two = base + "-part-2"
        reserved = base + "-part-3"
        sources = {"d0001": "隔离协议"}
        pages = initial_pages()
        info = PageInfo(base, "entities", "隔离协议")
        source = "d0001"
        root_facts = tuple(f"- 原约定 {i} {'录' * 715} [d0001-c0001]" for i in range(55))
        pages[base] = snapshot(info, "## 原约定", *root_facts, source=source)
        first_split, _ = split_long_pages(pages, {})
        self.assertEqual([page.info.id for page in first_split], [base, part_two])
        pages.update((page.info.id, page) for page in first_split)
        pages[reserved] = snapshot(PageInfo(reserved, "entities", "隔离协议 · 第 3 段"),
                                  "- 独立保留的条款 [d0001-c0001]", source=source)
        before_reserved = pages[reserved]

        tail_root = f"- 主入口补充了付款条件，参见 [[{part_two}]] [d0001-c0001]"
        former_tail = f"- 续页采用修订日期，参见 [[{base}]] [d0001-c0002]"
        tail_part = f"- 新工序按书面日期起算，另见 [[{base}]] [d0001-c0002]"
        for key, tail in ((base, tail_root), (part_two, tail_part)):
            page = pages[key]
            extra = tuple(f"- {key} 整理新增 {i} {'述' * 725} [d0001-c0001]" for i in range(47))
            peer = part_two if key == base else base
            lines = (*page.lines[:6], f"- 合同另述 [[{peer}]] [d0001-c0001]", *page.lines[6:], "## 整理追加", *extra, tail)
            pages[key] = replace(page, lines=lines, evidence=references(lines))
        issue = Issue("q1", "version", "f1", source, "b1", "extractor", "付款条件与修订日？", (), "完整条款",
                      outcome="resolved", target=base, resolution_citations=("d0001-c0001", "d0001-c0002"),
                      resolution_facts=(tail_root, former_tail))
        # 原位修订有明确行级映射，先按实际编辑迁移定位，再独立测试拆页。
        mapped = replace(issue, resolution_facts=(tail_root, tail_part))
        issues = {issue.id: mapped}
        selected = frozenset(issues)
        preview = legacy_render_pages(pages, issues, selected, sources, organized=True)
        self.assertGreater(len(snapshot_bytes(preview[base])), 100 * 1024)
        self.assertGreater(len(snapshot_bytes(preview[part_two])), 100 * 1024)
        pending_removal = base + "-part-4"
        second_split, moved = split_long_pages(pages, issues, rendered=preview, reserved_ids={pending_removal})
        self.assertEqual(len({page.info.id for page in second_split}), len(second_split))
        self.assertNotIn(reserved, {page.info.id for page in second_split})
        self.assertNotIn(pending_removal, {page.info.id for page in second_split})
        self.assertTrue(all(page.source_doc_id == source for page in second_split))
        self.assertTrue({base + "-part-5", base + "-part-6"}.issubset(page.info.id for page in second_split))
        after = {**pages, **{page.info.id: page for page in second_split}}
        issues.update((item.id, item) for item in moved)
        self.assertEqual(after[reserved], before_reserved)
        root_tail = next(page.info.id for page in second_split if tail_root in page.lines)
        part_tail = next(page.info.id for page in second_split if tail_part in page.lines)
        self.assertEqual(issues[issue.id].target, root_tail)

        product = legacy_render_pages(after, issues, selected, sources, organized=True)
        self.assertIn(f"<!-- 连续阅读页号：[[{part_two}]] -->", product[base].lines)
        self.assertIn(f"<!-- 连续阅读页号：[[{base}]] -->", product[part_two].lines)
        self.assertIn(part_two, links_for(product[base].lines))
        self.assertIn(root_tail, links_for(product[base].lines))
        self.assertIn(part_tail, links_for(product[part_two].lines))
        self.assertIn(part_two, links_for(product[part_tail].lines))
        self.assertIn(f"- 处置依据定位：[[{root_tail}]] [[{part_tail}]] [d0001-c0001] [d0001-c0002]",
                      product["questions-d0001"].lines)
        self.assertEqual(product, legacy_render_pages(product, issues, selected, sources, organized=True))
        self.assertEqual(split_long_pages(after, issues, rendered=product), ((), ()))
        manifest(product, "fixture", {"d0001-c0001": source, "d0001-c0002": source})

    def test_preview_includes_structural_links_in_final_size_and_excludes_system_pages(self) -> None:
        pages = initial_pages()
        pages["_schema"] = snapshot(pages["_schema"].info, "规" * 42_000)
        pages["deal"] = snapshot(PageInfo("deal", "entities", "泽川交易"),
                                 *(f"- 整理补充 {i} {'录' * 490} [d0001-c0001]" for i in range(67)))
        for number in range(1, 6):
            key = f"metrics-d{number:04d}"
            title = f"计量记录{number}" + "名" * 160
            pages[key] = snapshot(PageInfo(key, "metrics", title), "- 汇入 [[deal]] [d0001-c0001]", source="d0001")
        self.assertLess(len(snapshot_bytes(pages["deal"])), 100 * 1024)
        preview = legacy_render_pages(pages, {}, frozenset(), {}, organized=True)
        self.assertGreater(len(snapshot_bytes(preview["deal"])), 100 * 1024)
        self.assertGreater(len(snapshot_bytes(preview["_schema"])), 100 * 1024)
        with self.assertRaises(RuntimeFailure):
            manifest(preview, "fixture", {"d0001-c0001": "d0001"})
        split, _ = split_long_pages(pages, {}, rendered=preview)
        self.assertEqual([page.info.id for page in split], ["deal", "deal-part-2"])
        pages.update((page.info.id, page) for page in split)
        product = legacy_render_pages(pages, {}, frozenset(), {}, organized=True)
        manifest(product, "fixture", {"d0001-c0001": "d0001"})
        self.assertEqual(split_long_pages(pages, {}, rendered=product), ((), ()))

    def test_challenged_old_issue_uses_original_evidence_after_fact_replacement(self) -> None:
        pages = initial_pages()
        pages["deal"] = snapshot(PageInfo("deal", "entities", "泽川交易"), "- 付款安排仍待核实 [d0001-c0002]")
        old = Issue("q1", "version", "f1", "d0001", "b1", "extractor", "已付款？", (), "凭证",
                    outcome="resolved", target=f"deal#fact-{5:032x}", resolution_citations=("d0001-c0001",),
                    resolution_facts=("- 已确认付款 [d0001-c0001]",))
        new = Issue("q2", "version", "f1", "d0001", "b1", "analyzer", "款项待核实？", ("d0001-c0002",),
                    "银行回单", related_issue=old.id)
        result = legacy_render_pages(pages, {old.id: old, new.id: new}, frozenset((old.id,)), {"d0001": "事项目录"}, organized=True)
        question = result["questions-d0001"]
        self.assertIn("- 原处置回链（历史）：[[deal]] [d0001-c0001]", question.lines)
        self.assertIn("- 未处理：原结论已被质疑，关联疑问 q2", question.lines)

    def test_reworded_resolution_accepts_locatable_basis_and_preserves_partial_history(self) -> None:
        old_one = "- 芽芽舱门的闭合记录在晨报 [d0001-c0001]"
        old_two = "- 舱门滑块按组另行登记 [d0001-c0002]"
        new_one = "- 晨间简报记录了芽芽号舱盖闭合 [d0001-c0001]"
        info = PageInfo("sprout", "entities", "芽芽号舱盖")
        pages = initial_pages()
        pages[info.id] = snapshot(info, new_one)
        issue = Issue("q1", "version", "f1", "d0001", "b1", "extractor", "芽芽号舱门查阅？", (), "设备晨报",
                      outcome="resolved", target=info.id, resolution_citations=("d0001-c0001", "d0001-c0002"),
                      resolution_facts=(old_one, old_two))
        issues = {issue.id: issue}
        sources = {"d0001": "合成设备记录"}
        # 单凭引证相同，不能将一条已消失的事实自动换绑到另一句。
        self.assertEqual(unlocatable_resolutions(pages, issues), (issue.id,))
        moved = replace(issue, resolution_facts=(new_one,), linked_citations=("d0001-c0001",))
        issues[issue.id] = moved
        self.assertEqual(unlocatable_resolutions(pages, issues), ())
        question = legacy_render_pages(pages, issues, frozenset(issues), sources, organized=True)["questions-d0001"]
        self.assertIn("- 处置依据定位：[[sprout]] [d0001-c0001]", question.lines)
        self.assertIn("- 原处置证据（历史）：[d0001-c0001] [d0001-c0002]", question.lines)

        pages["other"] = snapshot(PageInfo("other", "entities", "其他实验"), new_one)
        pages[info.id] = snapshot(info, "<!-- 系统维护区开始 -->", old_one, "<!-- 系统维护区结束 -->",
                                  "- 未见影像 [d0001-c0003]")
        self.assertEqual(unlocatable_resolutions(pages, issues), (issue.id,))
        self.assertIn("questions-d0001", legacy_render_pages(pages, issues, frozenset(issues), sources))
        with self.assertRaises(RuntimeFailure) as blocked:
            legacy_render_pages(pages, issues, frozenset(issues), sources, organized=True)
        self.assertEqual(blocked.exception.code, "INVALID_RESULT")

    def test_rename_and_merge_redirect_stored_fact_links_on_all_target_pages(self) -> None:
        pages = initial_pages()
        old = "- 机关 [[old-name]] 指定 [[old-peer]] 代收 [d0001-c0001]"
        current = "- 机关 [[new-name]] 指定 [[new-peer]] 代收 [d0001-c0001]"
        pages["new-name"] = snapshot(PageInfo("new-name", "entities", "新机关"), anchor(2), current)
        pages["new-peer"] = snapshot(PageInfo("new-peer", "entities", "代收主体"), current)
        anchored = Issue("q1", "version", "f1", "d0001", "b1", "extractor", "谁代收？", (), "披露", outcome="resolved",
                         target=f"old-name#fact-{2:032x}", resolution_citations=("d0001-c0001",), resolution_facts=(old,))
        bare = replace(anchored, id="q2", target="new-peer", question="代收方在哪份披露？")
        issues = {item.id: item for item in (anchored, bare)}
        renamed = redirect_issue_resolutions(issues, {"old-name": "intermediate", "intermediate": "new-name",
                                                      "old-peer": "new-peer"}, ("old-name", "intermediate", "old-peer"))
        self.assertEqual(renamed["q1"].target, f"new-name#fact-{2:032x}")
        self.assertEqual(renamed["q2"].target, "new-peer")
        self.assertTrue(all(item.resolution_facts == (current,) for item in renamed.values()))
        self.assertEqual(unlocatable_resolutions(pages, renamed), ())
        result = legacy_render_pages(pages, renamed, frozenset(renamed), {"d0001": "合成披露"}, organized=True)
        question = result["questions-d0001"]
        self.assertIn("- 处置依据定位：[[new-peer]] [d0001-c0001]", question.lines)
        self.assertIn(f"[定位事实](../entities/new-name.md#fact-{2:032x})", "\n".join(question.lines))

    def test_legacy_resolution_without_stored_facts_still_uses_anchor_or_citation(self) -> None:
        pages = initial_pages()
        pages["deal"] = snapshot(PageInfo("deal", "entities", "泽川交易"), anchor(1), "- 进展曾披露 [d0001-c0001]")
        legacy = Issue("q1", "version", "f1", "d0001", "b1", "extractor", "是否披露？", (), "披露", outcome="resolved",
                       target=f"deal#fact-{1:032x}", resolution_citations=("d0001-c0001",))
        bare = replace(legacy, id="q2", target="deal")
        self.assertEqual(unlocatable_resolutions(pages, {legacy.id: legacy, bare.id: bare}), ())
        absent = replace(bare, resolution_citations=("d0001-c0002",))
        self.assertEqual(unlocatable_resolutions(pages, {legacy.id: legacy, absent.id: absent}), (absent.id,))
        old_with_only_anchor = replace(legacy, resolution_citations=())
        no_location_or_citations = replace(bare, resolution_citations=())
        self.assertEqual(unlocatable_resolutions(pages, {legacy.id: old_with_only_anchor, bare.id: no_location_or_citations}),
                         (bare.id,))

    def test_pending_reference_never_links_by_matching_label_or_source_name(self) -> None:
        pages = initial_pages()
        fact = "- 木犀舱的采露薄片尚待核对；待补链接：星子 [d0001-c0001]"
        pages["mood"] = snapshot(PageInfo("mood", "entities", "木犀舱"), fact)
        pages["record-a"] = snapshot(PageInfo("record-a", "entities", "星子"), "- 珠点图 [d0002-c0001]",
                                     source="d0002")
        sources = {"d0001": "合成仪器录", "d0002": "星子"}
        result = legacy_render_pages(pages, {}, frozenset(), sources, organized=True)
        self.assertEqual(result["mood"], pages["mood"])
        self.assertNotIn("record-a", links_for(result["mood"].lines))

        pages["record-b"] = snapshot(PageInfo("record-b", "entities", "星子"), "- 光斑图 [d0003-c0001]",
                                     source="d0003")
        authored = "- 整理核实只关联 [[record-b]]；每人独立登记 [d0001-c0001]"
        pages["mood"] = snapshot(pages["mood"].info, authored)
        corrected = legacy_render_pages(pages, {}, frozenset(), {**sources, "d0003": "星子"}, organized=True)
        self.assertEqual(corrected["mood"].lines[-1], authored)
        self.assertNotIn("record-a", links_for(corrected["mood"].lines))

    def test_opening_map_precedes_generated_sections(self) -> None:
        pages = initial_pages()
        pages["_index"] = snapshot(pages["_index"].info, "## 从哪里开始", "- 风险先看 [[escalations]]")
        for _ in range(2):
            pages = legacy_render_pages(pages, {}, frozenset(), {}, organized=True)
            headings = [line for line in pages["_index"].lines if line.startswith("## ")]
            self.assertEqual(headings[0], "## 从哪里开始")
            self.assertEqual(headings.count("## 从哪里开始"), 1)

    def test_topic_navigation_preserves_authored_order_without_ranking_linked_pages(self) -> None:
        pages = initial_pages()
        for i in range(4):
            pages[f"group-{i}"] = snapshot(PageInfo(f"group-{i}", "entities", f"标本 {i}"),
                                            "## 主体身份", f"- 标本 {i} 已登记 [d0001-c0001]")
        for i in range(2):
            key = f"metrics-d000{i + 1}"
            pages[key] = snapshot(PageInfo(key, "metrics", f"来源指标 {i}"),
                                  f"- 记录见 [[group-3]]；相邻记录见 [[metrics-d000{2 - i}]] [d000{i + 1}-c0001]",
                                  source=f"d000{i + 1}")
        native_backlink = "- 已有关联指标 [[metrics-d0001]] [d0001-c0001]"
        pages["group-3"] = snapshot(pages["group-3"].info, native_backlink)
        base = legacy_render_pages(pages, {}, frozenset(), {}, organized=True)
        index = base["_index"]
        intro = index.lines[index.lines.index("## 按问题进入"):index.lines.index("## 实体")]
        self.assertNotIn("group-3", links_for(intro))

        topics = ("## 毛月标本", "- 先查低曝光页 [[group-1]]", "- 再看两次读数 [[metrics-d0002]]")
        pages["_index"] = snapshot(index.info, *topics)
        result = legacy_render_pages(pages, {}, frozenset(), {}, organized=True)
        index = result["_index"]
        authored = index.lines.index(topics[0])
        self.assertEqual(index.lines[authored:authored + len(topics)], topics)
        self.assertLess(authored, index.lines.index("## 实体"))
        for i in range(4):
            self.assertIn(f"group-{i}", links_for(index.lines))
        self.assertEqual(legacy_render_pages(result, {}, frozenset(), {}, organized=True), result)

        row = index.lines.index(topics[-1]) + 1
        compose_text(index, EditText(page_id="_index", content="- 查另一指标 [[metrics-d0001]]",
                                     start=row, end=row), "organizer", result, ())
        for heading in ("## 按问题进入", "## 实体"):
            # 旧导航标题在新版中也是可修订的正文。
            heading_row = index.lines.index(heading) + 1
            compose_text(index, EditText(page_id="_index", content=topics[-1],
                                         start=heading_row, end=heading_row), "organizer", result, ())
        group = result["group-3"]
        self.assertLess(group.lines.index(native_backlink), group.lines.index("## 按来源回查指标与关系"))
        self.assertEqual("\n".join(group.lines).count("[[metrics-d0001]]"), 1)
        self.assertEqual("\n".join(group.lines).count("[[metrics-d0002]]"), 1)

    def test_navigation_preserves_model_words_and_lists_recorded_shared_alias(self) -> None:
        pages = initial_pages()
        pages["rain-meter"] = snapshot(PageInfo("rain-meter", "entities", "三棱雨计", ("白盒",)),
                                      "- 已登记 [d0001-c0001]")
        pages["fog-meter"] = snapshot(PageInfo("fog-meter", "entities", "雾计", ("白盒",)), "- 已登记 [d0001-c0001]")
        index_entry = "- 先开双棱读数 [[rain-meter]]，再看对照点 [[fog-meter]]。"
        guide_entry = "- 逐行比较同名仪表，暂以下列页为起点 [[fog-meter]]。"
        pages["_index"] = snapshot(pages["_index"].info, index_entry)
        pages["skill"] = snapshot(pages["skill"].info, guide_entry)
        result = legacy_render_pages(pages, {}, frozenset(), {}, organized=True)
        self.assertIn(index_entry, result["_index"].lines)
        self.assertIn(guide_entry, result["skill"].lines)
        self.assertIn("- 白盒：三棱雨计 [[rain-meter]]、雾计 [[fog-meter]]", result["_index"].lines)
        self.assertEqual(legacy_render_pages(result, {}, frozenset(), {}, organized=True), result)
        manifest(result, "run", {"d0001-c0001": "d0001"})

    def test_source_segment_entry_does_not_require_an_unsplit_root(self) -> None:
        pages = initial_pages()
        one, two = "metrics-d0001-part-1", "metrics-d0001-part-2"
        for index, key in enumerate((one, two), 1):
            info = PageInfo(key, "metrics", "海湾记录", source_segment=index)
            pages[key] = snapshot(info, f"- 合成数据 [d0001-c000{index}]", source="d0001")
        output = legacy_render_pages(pages, {}, frozenset(), {"d0001": "海湾记录"}, organized=True)
        self.assertIn(two, links_for(output[one].lines))
        self.assertIn(one, links_for(output[two].lines))
        self.assertEqual(output[two].info.source_segment, 2)

    def test_disappeared_fact_does_not_retarget_an_unrelated_row_or_continuation(self) -> None:
        original = "- 设备签收完毕 [d0001-c0001]"
        remaining = "- 设备已发货 [d0001-c0001]"
        sample = Issue("q", "v", "f", "d0001", "b", "extractor", "签收？", (), "回单", outcome="resolved",
                       target="device", resolution_facts=(original,), resolution_citations=("d0001-c0001",))
        issues = {sample.id: sample}
        body = [f"- 观测点{i} {'实' * 700} [d0001-c0001]" for i in range(54)]
        page = snapshot(PageInfo("device", "entities", "设备"), *body, remaining)
        split, relocated = split_long_pages({"device": page}, issues)
        self.assertGreater(len(split), 1)
        self.assertEqual(relocated, ())
        self.assertEqual(unlocatable_resolutions({item.info.id: item for item in split}, issues), ("q",))
