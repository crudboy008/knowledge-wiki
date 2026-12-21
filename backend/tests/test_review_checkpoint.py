"""核查角色在本次尝试内使用的候选查读范围。"""

import unittest
from dataclasses import replace

from backend.wiki.runtime.files import PageInfo, PageSnapshot, Evidence, Span
from backend.wiki.runtime.review_checkpoint import ReviewRead, valid_reads


class ReviewReadTests(unittest.TestCase):
    def setUp(self) -> None:
        self.page = PageSnapshot(PageInfo("a", "entity", "合成甲"), ("首段", "依据", "尾段"),
                                 (Evidence("c1", Span(2, 2)),))
        self.read = ReviewRead.capture("a", 2, Span(2, 2), ("依据",), self.page.evidence, None)

    def test_later_paginated_reads_must_cover_original_range_in_one_revision(self) -> None:
        old = ReviewRead.capture("a", 1, Span(1, 3), ("旧", "旧", "旧"), (), None)
        front = ReviewRead.capture("a", 2, Span(1, 2), self.page.lines[:2], self.page.evidence, None)
        end = ReviewRead.capture("a", 2, Span(3, 3), self.page.lines[2:], self.page.evidence, None)
        head = ReviewRead.capture("a", 2, Span(1, 1), self.page.lines[:1], self.page.evidence, None)
        pages = {"a": self.page}
        self.assertTrue(valid_reads((old, front, end), pages))
        self.assertTrue(valid_reads((old, end, front), pages))
        self.assertFalse(valid_reads((old, head, end), pages))
        self.assertFalse(valid_reads((old, front, replace(end, revision=3)), pages))
        self.assertFalse(valid_reads((front, old, end), pages))
        self.assertFalse(valid_reads((old, front, end), {"a": replace(self.page, evidence=())}))
        self.assertFalse(valid_reads((old, front, end), {"a": replace(self.page, source_doc_id="b")}))
        self.assertFalse(valid_reads((old, front, replace(end, stamp="bad")), pages))

    def test_shorter_directory_needs_full_new_read_and_never_replaces_fact_proof(self) -> None:
        page = PageSnapshot(PageInfo("_index", "index", "导航"), ("甲", "乙"), ())
        pages = {"_index": page}
        old = ReviewRead.capture("_index", 1, Span(1, 3), ("甲", "乙", "丙"), (), None)
        first = ReviewRead.capture("_index", 2, Span(1, 1), ("甲",), (), None)
        second = ReviewRead.capture("_index", 2, Span(2, 2), ("乙",), (), None)
        self.assertTrue(valid_reads((old, first, second), pages))
        self.assertFalse(valid_reads((old, first), pages))
        self.assertFalse(valid_reads((old, first, replace(second, revision=3)), pages))
        self.assertFalse(valid_reads((old, first, second), {"_index": replace(page, lines=("甲", "丙"))}))
        self.assertFalse(valid_reads((old, first, second), {"_index": replace(page, source_doc_id="原件")}))
        self.assertFalse(valid_reads((old, first, second), {"_index": replace(page, evidence=self.page.evidence)}))
        fact = replace(page, info=self.page.info)
        before = ReviewRead.capture("a", 1, Span(1, 3), ("甲", "乙", "丙"), (), None)
        after = ReviewRead.capture("a", 2, Span(1, 2), fact.lines, (), None)
        self.assertTrue(valid_reads((after,), {"a": fact}))
        self.assertFalse(valid_reads((before, after), {"a": fact}))

    def test_only_actual_dependency_is_rechecked(self) -> None:
        self.assertTrue(valid_reads((self.read,), {"a": replace(self.page, lines=("变动", "依据", "尾段"))}))
        self.assertFalse(valid_reads((self.read,), {"a": replace(self.page, lines=("首段", "变化", "尾段"))}))
        self.assertFalse(valid_reads((self.read,), {"a": replace(self.page, evidence=())}))
        self.assertFalse(valid_reads((self.read,), {"a": replace(self.page, source_doc_id="b")}))
        self.assertFalse(valid_reads((self.read,), {}))

    def test_missing_lines_revision_or_repeated_content_elsewhere_cannot_substitute(self) -> None:
        self.assertFalse(valid_reads((replace(self.read, revision=0),), {"a": self.page}))
        self.assertFalse(valid_reads((replace(self.read, end=3),), {"a": self.page}))
        self.assertFalse(valid_reads((self.read,), {"a": replace(self.page, lines=("依据",))}))
        self.assertTrue(valid_reads((self.read,), {"a": self.page}))

    def test_replacement_requires_later_full_readback(self) -> None:
        page = replace(self.page, lines=("首段", "更正", "尾段"))
        latest = ReviewRead.capture("a", 3, Span(2, 2), ("更正",), page.evidence, None)
        self.assertTrue(valid_reads((self.read, latest), {"a": page}))
        self.assertFalse(valid_reads((latest, self.read), {"a": page}))
        wider = ReviewRead.capture("a", 2, Span(1, 2), ("首段", "依据"), page.evidence, None)
        self.assertFalse(valid_reads((wider, latest), {"a": page}))
