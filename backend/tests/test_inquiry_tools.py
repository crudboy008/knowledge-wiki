"""问答工具的脱敏定位、续页及真实读证回归。"""

import tempfile
import unittest
from pathlib import Path

from backend.wiki.runtime import schema
from backend.wiki.runtime.files import (
    Document, Evidence, FileTools, Fragment, LookupDenied, Page, PageInfo, ReadWindowFull, RuntimeContext, Span,
)
from backend.wiki.runtime.protocol import JsonObject, LineRangeFailure, Role, RuntimeFailure


class InquiryFileToolsTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory[str]()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        (root / "knowledge.md").write_text("入口\n价格依据\n有据末行\n末注\n", encoding="utf-8")
        (root / "source.txt").write_text("授权表头\n价格首行\n价格末行\n价格邻段\n价格隔离\n价格末段\n末注\n", encoding="utf-8")
        pages = tuple(Page(PageInfo(f"p{index}", "实体", "价格资料"), "v1", "published", Path("knowledge.md"),
                           (Evidence("wiki-full", Span(2, 3)), Evidence("wiki-early", Span(1, 2))))
                      for index in range(25))
        document = Document("d1", "v1", Path("source.txt"), (
            Fragment("part1", "b1", Span(2, 3), (Span(1, 1),)),
            Fragment("part2", "b2", Span(4, 4)),
            Fragment("part3", "b3", Span(6, 7)),
        ), (Evidence("raw-full", Span(2, 3)), Evidence("raw-adjacent", Span(3, 4)),
            Evidence("raw-hidden", Span(5, 5)), Evidence("raw-last", Span(6, 7))))
        self.knowledge = FileTools(RuntimeContext("analyst", "v1", True), wiki_root=root, pages=pages)
        self.source = FileTools(RuntimeContext("baseline", "v1", True), raw_root=root, documents=(document,))
        self.knowledge.begin()
        self.source.begin()

    def test_search_and_catalog_provide_exact_coordinates_without_granting_citations(self) -> None:
        directory = self.source.execute(schema.ListDocs(), lambda: None).data["docs"]
        assert isinstance(directory, list) and isinstance(directory[0], dict)
        self.assertEqual(directory[0]["line_count"], 7)
        search = self.source.execute(schema.Search(scope="raw", query="价格", cursor=None), lambda: None)
        self.assertEqual(search.data["hits"], [
            {"target": "d1", "start": number, "end": number, "line_count": 7,
             "readable_start": interval[0], "readable_end": interval[1]}
            for number, interval in ((2, (2, 3)), (3, (2, 3)), (4, (4, 4)), (6, (6, 7)))
        ])
        with self.assertRaises(RuntimeFailure):
            self.source.finish({"evidence": "supported", "citations": ["raw-full"], "gap": None})
        self.source.finish({"evidence": "missing", "citations": [], "gap": "待补资料"})
        self.assertEqual(self.source.changes().reads, ())
        self.assertEqual(self.source.changes().evidence_ids, frozenset())
        wiki_search = self.knowledge.execute(schema.Search(scope="wiki", query="价格", cursor=None), lambda: None)
        hits = wiki_search.data["hits"]
        assert isinstance(hits, list)
        self.assertEqual(hits[0], {"target": "p0", "start": 2, "end": 2, "line_count": 4,
                                   "readable_start": 1, "readable_end": 4})
        self.assertTrue(search.progress)
        self.assertTrue(wiki_search.progress)
        self.assertFalse(self.knowledge.execute(schema.Search(scope="wiki", query="价格", cursor=""), lambda: None).progress)

    def test_clip_valid_wiki_start_to_file_end_and_use_only_returned_evidence(self) -> None:
        read = self.knowledge.execute(schema.ReadLines(scope="wiki", target="p0", start=2, end=999), lambda: None)
        self.assertEqual(read.data, {"lines": ["价格依据", "有据末行", "末注"], "start": 2, "end": 4,
                                     "citations": ["wiki-full"], "evidence": [
                                         {"citation_id": "wiki-full", "start": 2, "end": 3}],
                                     "line_count": 4, "requested_end": 999, "truncation_reason": "file_end"})
        self.assertFalse(self.knowledge.execute(schema.ReadLines(scope="wiki", target="p0", start=2, end=88), lambda: None).progress)
        with self.assertRaises(LineRangeFailure):
            self.knowledge.execute(schema.ReadLines(scope="wiki", target="p0", start=5, end=999), lambda: None)
        with self.assertRaises(RuntimeFailure) as invalid:
            self.knowledge.execute(schema.ReadLines(scope="wiki", target="p0", start=0, end=2), lambda: None)
        self.assertEqual(invalid.exception.code, "INVALID_ARGUMENT")
        self.knowledge.finish({"evidence": "supported", "citations": ["wiki-full"], "gap": None})
        self.assertEqual(tuple(read.span for read in self.knowledge.changes().reads), (Span(2, 4),))

    def test_raw_clip_keeps_adjacent_authorizations_separate(self) -> None:
        for start, end, citations_after_read in ((1, 2, []), (3, 4, ["raw-full"])):
            with self.subTest(start=start, end=end):
                read = self.source.execute(schema.ReadLines(scope="raw", target="d1", start=start, end=end), lambda: None)
                self.assertEqual((read.data["start"], read.data["end"], read.data["next_start"]), (start, start, end))
                self.assertEqual(read.data["truncation_reason"], "fragment_end")
                self.assertEqual(read.data["citations"], citations_after_read)
                follow = self.source.execute(schema.ReadLines(scope="raw", target="d1", start=end, end=end), lambda: None)
                self.assertNotIn("next_start", follow.data)
                citations = follow.data["citations"]
                assert isinstance(citations, list)
                self.assertNotIn("raw-adjacent", citations)

    def test_raw_clip_never_crosses_unapproved_regions(self) -> None:
        for start, end in ((4, 6), (4, 90)):
            with self.subTest(start=start, end=end):
                with self.assertRaises(ReadWindowFull) as denied_window:
                    self.source.execute(schema.ReadLines(scope="raw", target="d1", start=start, end=end), lambda: None)
                self.assertEqual(denied_window.exception.retry,
                                 {"readable_start": 4, "readable_end": 4, "start": 4, "suggested_end": 4})
        for start, end in ((5, 7), (5, 90), (8, 90)):
            with self.subTest(start=start, end=end):
                with self.assertRaises(LookupDenied) as denied:
                    self.source.execute(schema.ReadLines(scope="raw", target="d1", start=start, end=end), lambda: None)
                self.assertEqual(denied.exception.reason, "raw_span")
        read = self.source.execute(schema.ReadLines(scope="raw", target="d1", start=6, end=18), lambda: None)
        self.assertEqual(read.data["lines"], ["价格末段", "末注"])
        self.assertEqual((read.data["requested_end"], read.data["end"], read.data["truncation_reason"]),
                         (18, 7, "file_end"))
        self.assertEqual(read.data["citations"], ["raw-last"])
        self.source.finish({"evidence": "supported", "citations": ["raw-last"], "gap": None})
        self.assertEqual(tuple(read.span for read in self.source.changes().reads), (Span(6, 7),))

    def test_query_and_directory_cursors_cannot_be_swapped(self) -> None:
        first = self.knowledge.execute(schema.Search(scope="wiki", query="价格", cursor=None), lambda: None)
        token = first.data["cursor"]
        assert isinstance(token, str)
        directory = self.knowledge.execute(schema.ListPages(category="实体", cursor=None), lambda: None)
        directory_token = directory.data["cursor"]
        assert isinstance(directory_token, str)
        for args, expected in (
            (schema.Search(scope="wiki", query="价格", cursor="unknown"), "cursor_unknown"),
            (schema.Search(scope="wiki", query="依据", cursor=token), "cursor_query"),
            (schema.Search(scope="wiki", query="价格", cursor=directory_token), "cursor_query"),
            (schema.ListPages(category=None, cursor=directory_token), "cursor_query"),
            (schema.ListPages(category="实体", cursor=token), "cursor_query"),
            (schema.ReadLines(scope="raw", target="d1", start=1, end=2), "scope"),
            (schema.ReadLines(scope="wiki", target="other-page", start=1, end=2), "page"),
        ):
            with self.subTest(args=args):
                with self.assertRaises(LookupDenied) as denied:
                    self.knowledge.execute(args, lambda: None)
                self.assertEqual(denied.exception.reason, expected)
        more_args = schema.Search(scope="wiki", query="价格", cursor=token)
        self.assertTrue(self.knowledge.execute(more_args, lambda: None).progress)
        self.assertFalse(self.knowledge.execute(more_args, lambda: None).progress)
        with self.assertRaises(LookupDenied) as unknown_doc:
            self.source.execute(schema.ReadLines(scope="raw", target="other-doc", start=1, end=2), lambda: None)
        self.assertEqual(unknown_doc.exception.reason, "raw_document")

    def test_new_cursor_for_repeated_locations_does_not_reset_stall_detection(self) -> None:
        for query, expected in (("价格", True), ("依据", False)):
            first = self.knowledge.execute(schema.Search(scope="wiki", query=query, cursor=None), lambda: None)
            token = first.data["cursor"]
            assert isinstance(token, str)
            second = self.knowledge.execute(schema.Search(scope="wiki", query=query, cursor=token), lambda: None)
            self.assertEqual((first.progress, second.progress), (expected, expected))
        for category, expected in ((None, True), ("实体", False)):
            directory = self.knowledge.execute(schema.ListPages(category=category, cursor=None), lambda: None)
            token = directory.data["cursor"]
            assert isinstance(token, str)
            second = self.knowledge.execute(schema.ListPages(category=category, cursor=token), lambda: None)
            self.assertEqual(directory.progress, expected)
            self.assertEqual(second.progress, expected)

    def test_inquiry_models_only_see_their_permitted_scope(self) -> None:
        roles: tuple[tuple[Role, list[str]], ...] = (("analyst", ["wiki"]), ("baseline", ["raw"]),
                                                     ("extractor", ["raw", "wiki"]))
        for role, scopes in roles:
            fields: dict[str, JsonObject] = {}
            for definition in schema.tool_definitions(role):
                function = definition["function"]
                assert isinstance(function, dict)
                name = function["name"]
                if name in ("search", "read_lines"):
                    parameters = function["parameters"]
                    assert isinstance(name, str) and isinstance(parameters, dict)
                    properties = parameters["properties"]
                    assert isinstance(properties, dict)
                    fields[name] = properties
            for name in ("search", "read_lines"):
                scope = fields[name]["scope"]
                assert isinstance(scope, dict)
                permitted = scope["enum"]
                assert isinstance(permitted, list) and all(isinstance(value, str) for value in permitted)
                self.assertEqual(sorted(value for value in permitted if isinstance(value, str)), scopes)
            if role != "extractor":
                cursor = fields["search"]["cursor"]
                assert isinstance(cursor, dict)
                description = cursor["description"]
                assert isinstance(description, str)
                self.assertIn("首次传 null", description)
