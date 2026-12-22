"""模型可见的整理反馈与旧版阅读指南离线核验。"""

from dataclasses import replace
from unittest import TestCase
from unittest.mock import patch

from backend.tests import test_knowledge_shared as fixtures
from backend.wiki.runtime import build_files
from backend.wiki.runtime.files import FinishFailure
from backend.wiki.runtime.knowledge_pages import (
    _MAX_PAGE_BYTES, initial_pages, legacy_render_pages, render_pages, snapshot_bytes,
)


class ProductGuidanceTest(TestCase):
    def test_oversized_file_guidance_keeps_evaluation_wording(self) -> None:
        fixture = fixtures.SharedKnowledgeTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        worker = fixture.worker
        page = worker._pages["escalations"]
        oversized = replace(page, lines=(*page.lines, "测" * _MAX_PAGE_BYTES))
        worker._commit({"escalations": oversized}, {}, "模拟整理超限文件")
        size = len(snapshot_bytes(oversized))

        for bank_eval, item in ((False, "每项内容"), (True, "每条条款")):
            with self.subTest(bank_eval=bank_eval), patch.object(build_files, "BANK_EVAL", bank_eval):
                _, tools = fixture.open("organizer", public_build=True)
                with self.assertRaises(FinishFailure) as rejected:
                    build_files.finish_build(tools, {"index_entries": 0}, lambda: None)
                self.assertEqual(rejected.exception.missing["文件超限"], {
                    "当前字节数": {"escalations": size},
                    "单文件上限字节": _MAX_PAGE_BYTES,
                    "处理": f"请按主题拆分超限文件，保持{item}与其适用条件完整，保留来源和历史。更新入口及链接、回读后再提交。",
                })

    def test_legacy_guide_text_is_stable_and_modern_view_preserves_written_guide(self) -> None:
        pages = initial_pages()
        legacy = legacy_render_pages(pages, {}, frozenset(), {})
        self.assertIn(
            "- 事实行的证据编号可回查本版资料。历史值按期间核对，估计与披露口径分别阅读。",
            legacy["skill"].lines,
        )
        self.assertEqual(render_pages(pages, {}, frozenset(), {})["skill"], pages["skill"])
