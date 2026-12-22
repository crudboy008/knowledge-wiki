"""中文阅读副本的合成离线验证。"""

import sys
import tempfile
import unittest
from pathlib import Path
from typing import IO, Literal
from unittest.mock import patch
from urllib.parse import quote

from scripts.wiki_reading_copy import Page, _output, export_reading_copy


class ReadingCopyTest(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "wiki"
        self.source.mkdir()
        self.target = self.root / "阅读副本"

    def page(self, name: str, text: str) -> bytes:
        path = self.source / name
        path.parent.mkdir(parents=True, exist_ok=True)
        data = text.encode("utf-8")
        path.write_bytes(data)
        return data

    def test_copy_names_bytes_and_catalog(self) -> None:
        title = "设备更新贷款办法 · 贷款额度与期限"
        original = self.page("entities/d0001.md", '\ufeff---\r\nmetadata: {"type":"文档"}\r\n---\r\n'
                             f"# {title}\r\n见 [[d0001]]。\r\n")
        self.page("entities/a.md", "---\nmetadata:\n  type: 机构\n---\n# 同名中心\n")
        self.page("entities/b.md", '---\nmetadata: {"type":"机构"}\n---\n# 同名中心\n')
        self.page("metrics/metrics-d0001.md", "# 指标（来源 d0001）\n")
        self.page("relations/relations-d0042.md", "# 关系（来源 d0042）\n")
        self.page("entities/d0042.md", "# d0042\n")
        self.page("open_questions/questions-d0001.md", "# 适用范围缺什么\n")
        self.page("escalations-section-credit.md", "# 授信风险\n")
        for filename in ("_schema.md", "_index.md", "SKILL.md", "raw.md", "entities/config.json"):
            self.page(filename, "# 内部文件\n")
        self.assertEqual(export_reading_copy(self.source, self.target), 8)
        self.assertEqual((self.target / f"文档 · {title}.md").read_bytes(), original)
        self.assertEqual({item.name for item in self.target.iterdir()}, {
            f"文档 · {title}.md", f"指标 · {title}.md", "机构 · 同名中心.md", "机构 · 同名中心（2）.md",
            "关系 · 来源名称待核（d0042）.md", "实体 · 名称待核（d0042）.md",
            "构建疑问 · 适用范围缺什么.md", "风险清单 · 授信风险.md", "中文阅读目录.md",
        })
        catalog = (self.target / "中文阅读目录.md").read_text(encoding="utf-8")
        self.assertIn("metrics/metrics-d0001.md", catalog)
        self.assertIn("[[知识链接]]", catalog)

    def test_ignore_system_names_and_nested_content(self) -> None:
        expected = self.page("entities/a.md", "# 机构\n")
        for category in ("entities", "metrics", "relations", "open_questions"):
            for filename in ("_index.md", "_schema.md", "sKiLl.md"):
                self.page(f"{category}/{filename}", "# 内部文件\n")
        self.page("其他目录/metrics/not-a-page.md", "# 不在分类首级\n")
        self.page("entities/archive/not-a-page.md", "# 不在分类首级\n")
        target = self.root / "待移走"
        target.mkdir()
        self.make_directory_link(self.source / "其他目录" / "断开的联接", target)
        self.make_directory_link(self.source / "entities" / "archive" / "断开的联接", target)
        target.rmdir()

        self.assertEqual(export_reading_copy(self.source, self.target), 1)
        name = "实体 · 机构.md"
        self.assertEqual((self.target / name).read_bytes(), expected)
        self.assertEqual({p.name for p in self.target.iterdir()}, {name, "中文阅读目录.md"})
        catalog = (self.target / "中文阅读目录.md").read_text(encoding="utf-8")
        self.assertIn(f"- [{name}]({quote(name)}) · 原路径：`entities/a.md`", catalog)
        self.assertNotIn("not-a-page.md", catalog)
        self.assertNotIn("_schema.md", catalog)

    def test_bare_document_titles_use_matching_entity(self) -> None:
        self.page("entities/d0001.md", "# 设备更新贷款办法\n")
        self.page("entities/d0002.md", "# 其他规定\n")
        unknown = self.page("entities/d0009.md", "# D0009\n")
        entries = (
            ("metrics/metrics-d0001.md", "d0001", "指标 · 设备更新贷款办法.md"),
            ("relations/relations-d0001.md", "D0001", "关系 · 设备更新贷款办法.md"),
            ("metrics/d0009.md", "D0009", "指标 · 来源名称待核（d0009）.md"),
            ("relations/relations-d0005.md", "D0002", "关系 · 来源名称待核（d0005）.md"),
            ("relations/example.md", "D0002", "关系 · 其他规定.md"),
        )
        for original, title, _ in entries:
            self.page(original, f"# {title}\r\n见 [[d0001]]。\r\n")

        self.assertEqual(export_reading_copy(self.source, self.target), len(entries) + 3)
        self.assertEqual((self.target / "实体 · 名称待核（d0009）.md").read_bytes(), unknown)
        catalog = (self.target / "中文阅读目录.md").read_text(encoding="utf-8")
        for original, _, name in entries:
            with self.subTest(original=original):
                self.assertEqual((self.target / name).read_bytes(), (self.source / original).read_bytes())
                self.assertIn(f"- [{name}]({quote(name)}) · 原路径：`{original}`", catalog)

    def test_keyboard_interrupt_cleans_up_and_can_retry(self) -> None:
        first = self.page("entities/a.md", "# 机构甲\n")
        second = self.page("entities/b.md", "# 机构乙\n")
        open_path = Path.open

        def interrupt(path: Path, mode: Literal["rb", "xb"], buffering: int = -1) -> IO[bytes]:
            if path.name == "实体 · 机构乙.md":
                self.assertEqual((path.parent / "实体 · 机构甲.md").read_bytes(), first)
                self.assertFalse(self.target.exists())
                with open_path(path, mode) as output:
                    output.write(b"partial")
                raise KeyboardInterrupt
            return open_path(path, mode, buffering=buffering)

        with patch.object(Path, "open", interrupt), self.assertRaises(KeyboardInterrupt):
            export_reading_copy(self.source, self.target)

        self.assertFalse(self.target.exists())
        self.assertEqual({entry.name for entry in self.root.iterdir()}, {self.source.name})
        self.assertEqual(export_reading_copy(self.source, self.target), 2)
        self.assertEqual((self.target / "实体 · 机构甲.md").read_bytes(), first)
        self.assertEqual((self.target / "实体 · 机构乙.md").read_bytes(), second)
        self.assertEqual((self.source / "entities" / "a.md").read_bytes(), first)
        self.assertEqual((self.source / "entities" / "b.md").read_bytes(), second)

    def test_windows_names(self) -> None:
        first = self.page("entities/a.md", "# 对象:/<>?* " + "长" * 260 + "甲\n")
        second = self.page("entities/b.md", "# 对象:/<>?* " + "长" * 260 + "乙\n")
        export_reading_copy(self.source, self.target)
        copies = list(self.target.glob("实体 · 对象*.md"))
        self.assertEqual({path.read_bytes() for path in copies}, {first, second})
        for path in copies:
            self.assertLessEqual(len(path.name.encode("utf-8")), 220)
            self.assertNotRegex(path.name, r'[:/<>?*]')

    def test_catalog_name_is_reserved_before_truncation(self) -> None:
        kind = "中文阅读目录" + "." * 240
        expected = self.page("entities/a.md", f"---\nmetadata:\n  type: {kind}\n---\n# 机构\n")
        self.assertEqual(export_reading_copy(self.source, self.target), 1)
        page, = (path for path in self.target.iterdir() if path.name != "中文阅读目录.md")
        self.assertEqual(page.read_bytes(), expected)
        self.assertLessEqual(len(page.name.encode("utf-8")), 220)
        catalog = (self.target / "中文阅读目录.md").read_text(encoding="utf-8")
        self.assertIn(f"({quote(page.name)}) · 原路径：`entities/a.md`", catalog)

    def test_unrelated_first_level_broken_link_does_not_hide_pages(self) -> None:
        self.page("entities/a.md", "# 机构\n")
        old_target = self.root / "临时目录"
        old_target.mkdir()
        self.make_directory_link(self.source / "entities" / "内部归档", old_target)
        old_target.rmdir()
        self.assertEqual(export_reading_copy(self.source, self.target), 1)

    def test_same_source_ids_differing_only_in_case_are_ambiguous(self) -> None:
        # 即使宿主文件系统不允许大小写同名，仍按两个不同的原始路径验证。
        pages = [
            Page(Path("entities/d0001.md"), b"first", "资料甲", "文档"),
            Page(Path("entities/D0001.md"), b"second", "资料乙", "文档"),
            Page(Path("metrics/metrics-d0001.md"), b"metric", "D0001", ""),
        ]
        output = _output(pages)
        self.assertEqual(output["指标 · 来源名称待核（d0001）.md"], b"metric")

    def test_interrupt_after_directory_creation_can_retry(self) -> None:
        self.page("entities/a.md", "# 机构\n")
        mkdir = Path.mkdir

        def interrupt(path: Path) -> None:
            mkdir(path)
            raise KeyboardInterrupt

        with patch.object(Path, "mkdir", interrupt), self.assertRaises(KeyboardInterrupt):
            export_reading_copy(self.source, self.target)
        self.assertEqual({entry.name for entry in self.root.iterdir()}, {self.source.name})
        self.assertEqual(export_reading_copy(self.source, self.target), 1)

    def test_destination_created_during_export_is_preserved(self) -> None:
        self.page("entities/a.md", "# 机构\n")
        open_path = Path.open
        marker = self.target / "保留.md"

        def open_and_create_destination(path: Path, mode: Literal["rb", "xb"], buffering: int = -1) -> IO[bytes]:
            if path.name == "中文阅读目录.md":
                self.target.mkdir()
                with open_path(marker, "xb") as stream:
                    stream.write(b"keep")
            return open_path(path, mode, buffering=buffering)

        with patch.object(Path, "open", open_and_create_destination), self.assertRaises(FileExistsError):
            export_reading_copy(self.source, self.target)
        self.assertEqual(marker.read_bytes(), b"keep")
        self.assertEqual({entry.name for entry in self.root.iterdir()}, {self.source.name, self.target.name})

    def test_refuse_existing_destination_and_overlap(self) -> None:
        self.page("entities/a.md", "# 机构\n")
        self.target.mkdir()
        keep = self.target / "保留.md"
        keep.write_bytes(b"keep")
        with self.assertRaises(FileExistsError):
            export_reading_copy(self.source, self.target)
        self.assertEqual(keep.read_bytes(), b"keep")
        with self.assertRaisesRegex(ValueError, "重叠"):
            export_reading_copy(self.source, self.source / "新副本")

    def test_refuse_source_link_escape(self) -> None:
        self.page("entities/a.md", "# 机构\n")
        outside = self.root / "外部目录"
        outside.mkdir()
        link = self.source / "越界目录"
        self.make_directory_link(link, outside)
        with self.assertRaisesRegex(ValueError, "越界"):
            export_reading_copy(self.source, self.target)
        self.assertFalse(self.target.exists())

    @staticmethod
    def make_directory_link(link: Path, target: Path) -> None:
        if sys.platform == "win32":
            import _winapi

            getattr(_winapi, "CreateJunction")(str(target), str(link))
        else:
            link.symlink_to(target, target_is_directory=True)


if __name__ == "__main__":
    unittest.main()
