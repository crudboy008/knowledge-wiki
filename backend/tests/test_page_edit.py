"""使用合成页面核对人工维护时的稳定身份、入链和引证。"""

from unittest import TestCase

from backend.wiki.application.page_edit import apply_edit
from backend.wiki.domain.materials import BuildError
from backend.wiki.domain.wiki_layout import catalog_entries
from backend.wiki.infrastructure.page_manifest import PageEntry, PageEvidence, PageManifest, delivery_text


def _entry(
    identifier: str, title: str, path: str, *, links: tuple[str, ...] = (), row: int | None = None,
) -> PageEntry:
    evidence = (PageEvidence(cid="d0001-c0001", start=row, end=row),) if row else ()
    return PageEntry(page_id=identifier, title=title, category="实体", path=path,
                     aliases=(), source_doc_id=None, links=links, evidence=evidence)


class PageEditTest(TestCase):
    def test_edit_keeps_identity_recomputes_evidence_and_leaves_others(self) -> None:
        target = _entry("rule", "规则", "wiki/entities/rule.md", row=2)
        other = _entry("other", "其他", "wiki/entities/other.md", row=2)
        current = {
            "rule": (target, "# 规则\n十元 [d0001-c0001]。\n"),
            "other": (other, "# 其他\n另有事实 [d0001-c0001]。\n"),
        }
        text = '---\nname: rule\ndescription: "不是引用 [d0001-c0003]"\n---\n# 新规则\n\n调整为十二元 [d0001-c0001]。\n'
        candidate = apply_edit(current, "rule", "edit", content=text)
        updated, actual = candidate["rule"]
        self.assertEqual((updated.page_id, updated.path, updated.title), ("rule", target.path, "新规则"))
        self.assertEqual(updated.evidence, (PageEvidence(cid="d0001-c0001", start=7, end=7),))
        self.assertEqual(actual, text)
        self.assertEqual(updated.description, "不是引用 [d0001-c0003]")
        self.assertEqual(candidate["other"], current["other"])
        with self.assertRaises(BuildError) as caught:
            apply_edit(current, "rule", "edit", content=text.replace("name: rule", "name: other"))
        self.assertEqual(caught.exception.code, "INVALID_INPUT")
        self.assertIs(current["rule"][0], target)
        restored = apply_edit(candidate, "rule", "restore", restore=current["rule"], stable_link_ids=True)
        self.assertEqual(restored["rule"], current["rule"])
        self.assertEqual(restored["other"], candidate["other"])

    def test_rename_retargets_legacy_inbound_reference_without_changing_heading(self) -> None:
        rule = _entry("rule", "原名称", "wiki/entities/old-rule.md")
        source = _entry("notice", "通知", "wiki/entities/notice.md", links=("rule",))
        raw = "# 通知\n适用 [[old-rule]]，原样示例 \\[[old-rule]]。\n"
        pages = {"rule": (rule, "# 原名称\n"), "notice": (source, raw)}
        candidate = apply_edit(pages, "rule", "rename", name="new_rule.md")
        renamed, text = candidate["rule"]
        self.assertEqual((renamed.page_id, renamed.path, renamed.title, text),
                         ("rule", "wiki/entities/new_rule.md", "原名称", "# 原名称\n"))
        self.assertEqual(candidate["notice"][0].links, ("rule",))
        self.assertEqual(candidate["notice"][1], "# 通知\n适用 [[rule]]，原样示例 \\[[old-rule]]。\n")
        self.assertEqual(pages["notice"][1], raw)

    def test_delete_then_restore_at_new_path_does_not_steal_reused_name(self) -> None:
        directory = _entry("_index", "索引", "wiki/_index.md", links=("old", "reader"), row=None)
        old = _entry("old", "旧页", "wiki/entities/old.md", row=2)
        reader = _entry("reader", "入口", "wiki/entities/reader.md", links=("old",))
        initial = {
            "_index": (directory, "# 索引\n- [[old]] — 旧页\n- [[reader]] — 入口\n"),
            "old": (old, "# 旧页\n旧来源 [d0001-c0001]。\n"),
            "reader": (reader, "# 入口\n另请查看 [[old]]。\n"),
        }
        deleted = apply_edit(initial, "old", "delete")
        self.assertNotIn("old", deleted)
        self.assertNotIn("[[old]]", deleted["_index"][1])
        self.assertEqual(deleted["reader"][0].links, ())
        self.assertIn("已删除知识页", deleted["reader"][1])
        self.assertIn("old", initial)

        replacement = _entry("replacement", "同名新页", "wiki/entities/old.md", row=2)
        deleted["replacement"] = (replacement, "# 同名新页\n新来源 [d0001-c0001]。\n")
        deleted["_index"] = (deleted["_index"][0].model_copy(update={"links": ("reader", "replacement")}),
                             deleted["_index"][1] + "- [[replacement]] — 同名新页\n")
        linked = deleted["reader"][0].model_copy(update={"links": ("replacement",)})
        # 旧路径名与恢复页编号相同，另一页已登记指向占用者。
        deleted["reader"] = (linked, deleted["reader"][1] + "新增入口 [[old]]。\n")

        for name in (None, "OLD.md"):
            with self.subTest(name=name), self.assertRaises(BuildError) as caught:
                apply_edit(deleted, "old", "restore", restore=initial["old"], name=name, stable_link_ids=True)
            self.assertEqual(caught.exception.code, "PAGE_PATH_CONFLICT")

        candidate = apply_edit(deleted, "old", "restore", restore=initial["old"],
                               name="old-restored.md", stable_link_ids=True)
        self.assertEqual(candidate["old"][0].page_id, "old")
        self.assertEqual(candidate["old"][0].path, "wiki/entities/old-restored.md")
        self.assertEqual(candidate["old"][1], initial["old"][1])
        self.assertEqual(candidate["replacement"], deleted["replacement"])
        self.assertEqual(candidate["reader"][0].links, ("replacement",))
        self.assertEqual(candidate["reader"][1], deleted["reader"][1])
        self.assertEqual(catalog_entries(candidate["_index"][1].splitlines()), {"old", "reader", "replacement"})
        manifest = PageManifest(run_id="candidate", pages=tuple(page for page, _ in candidate.values()),
                                layout_version=21, stable_link_ids=True, url_marker_version=2)
        index_page, index_body = candidate["_index"]
        rendered = delivery_text(index_body, index_page, manifest, strict=True)
        self.assertIn("[[old]] — 旧页", rendered)
        self.assertIn("[[replacement]] — 同名新页", rendered)
        reader_page, reader_body = candidate["reader"]
        self.assertIn("[[replacement]]", delivery_text(reader_body, reader_page, manifest, strict=True))

    def test_restore_explains_missing_historical_link_and_does_not_borrow_same_name(self) -> None:
        historical = _entry("a", "甲", "wiki/entities/a.md", links=("original",))
        other = _entry("other", "同名替代页", "wiki/entities/original.md")
        current = {"other": (other, "# 同名替代页\n")}
        with self.assertRaises(BuildError) as caught:
            apply_edit(current, "a", "restore", restore=(historical, "# 甲\n[[original]]\n"))
        self.assertEqual(caught.exception.code, "PAGE_LINK_UNAVAILABLE")
        self.assertNotIn("a", current)


    def test_deleted_resolution_remains_traceable_on_next_append(self) -> None:
        from backend.wiki.infrastructure.append_base import _read_issues
        from backend.wiki.runtime.files import PageInfo, PageSnapshot

        q = "questions-d0001"
        entry = _entry(q, "构建疑问", "wiki/open_questions/d0001.md", links=("rule",))
        entry = entry.model_copy(update={"category": "构建疑问", "source_doc_id": "d0001"})
        target = _entry("rule", "规则", "wiki/entities/rule.md")
        text = ("## 开放时间\n- 疑问编号：q1\n- 发现于提取，资料 d0001，批次 b1，片段 f1。\n"
                "- 待核事项或待补材料：营业时间\n- 发现证据：[d0001-c0001]\n- 已解决：九时\n"
                "- 处置依据定位：[[rule]] [d0001-c0001]\n")
        updated = apply_edit({q: (entry, text), "rule": (target, "规则")}, "rule", "delete")
        edited, content = updated[q]
        self.assertEqual(edited.links, ())
        self.assertNotIn("[[rule]]", content)
        info = PageInfo(q, "open_questions", "构建疑问")
        page = PageSnapshot(info, tuple(content.splitlines()), (), "d0001")
        issues = _read_issues((page,), {"f1": ("d0001", "b1")}, {"d0001-c0001"}, "run")
        self.assertTrue(issues[0].review_required)
        self.assertEqual((issues[0].target, issues[0].reason, issues[0].resolution_citations),
                         ("rule", "九时", ("d0001-c0001",)))
