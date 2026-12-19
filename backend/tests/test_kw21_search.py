"""2.1 双侧关键词搜索、查读窗口与防空转的离线回归。"""

import asyncio
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast

from pydantic import ValidationError

from backend.tests.test_inquiry_runtime import _Script, _call, _frames
from backend.wiki.application.inquiry_port import HistoryTurn, InquiryProgress, InquiryRequest, Mode, bounded_history
from backend.wiki.application.reader import PublishedPage
from backend.wiki.domain.materials import Fragment
from backend.wiki.infrastructure.version_reader import InquiryDocument, InquiryPage, VersionReader
from backend.wiki.runtime import build_files, files as runtime_files, schema
from backend.wiki.runtime.files import LookupDenied, ReadWindowFull, RuntimeContext
from backend.wiki.runtime.inquiry import InquiryEngine, _InquiryTools
from backend.wiki.runtime.loop import Budget, ToolLoop
from backend.wiki.runtime.protocol import JsonObject, ModelReply, RuntimeFailure, parse_object, tool_content


class _Snapshots:
    def read_inquiry_pages(self, run_id: str) -> tuple[InquiryPage, ...]:
        assert run_id == "v1"
        entries = [
            ("_index", ["借还业务从 [[p0]] 开始。"], None),
            ("p0", ["共同标识"] * 280, "借还业务索引中的额度条款"),
            *((f"p{i}", ["共同标识"], None) for i in range(1, 24)),
        ]
        return tuple(InquiryPage(
            PublishedPage(key, key, "说明", (), "\n".join(lines), (), (), description=description),
            (), key == "_index", f"wiki/{key}.md",
        ) for key, lines, description in entries)

    def read_inquiry_documents(self, run_id: str) -> tuple[InquiryDocument, ...]:
        assert run_id == "v1"
        entries = [
            ("d0", ["共同标识"] * 275 + ["未获授权", "授权末行"], ((1, 270), (271, 275), (277, 277))),
            *((f"d{i}", ["共同标识"], ((1, 1),)) for i in range(1, 24)),
        ]
        return tuple(InquiryDocument(
            key, tuple(lines), tuple(Fragment(f"part-{key}-{start}", key, start, end, ()) for start, end in ranges),
            (), f"{key}.txt",
        ) for key, lines, ranges in entries)


def _search(scope: Mode, query: str, number: int, **options: str | bool | None) -> tuple[ModelReply]:
    return (ModelReply(calls=(_call(number, "search", scope=scope, query=query, **options),)),)


class Kw21InquiryTests(unittest.IsolatedAsyncioTestCase):
    async def _answer(
        self, model: _Script, scope: Mode, *, budget: Budget = Budget(),
        progress: InquiryProgress | None = None, stop: asyncio.Event | None = None,
    ) -> str:
        async def emit(_: str) -> None:
            pass

        request = InquiryRequest("v1", scope, "借款限额怎么算？", progress=progress or InquiryProgress())
        result = await InquiryEngine(ToolLoop(model, budget=budget), cast(VersionReader, _Snapshots())).answer(
            request, emit, stop or asyncio.Event(),
        )
        self.assertEqual(result.citations, ())
        return result.answer

    def test_regex_matches_exact_lines_and_escaped_literals(self) -> None:
        lines = ("保证金账户已冻结", "冻结部分保证金", "仅保证金", "冻结", "T+1", "TT1", "Ref 28", "Ref AB")
        page = InquiryPage(PublishedPage("p", "p", "说明", (), "\n".join(lines), (), ()), (), False, "wiki/p.md")
        wiki = _InquiryTools(RuntimeContext("analyst", "v1", True), pages=(page,))
        wiki.begin()
        for query, expected in (
            ("保证金.*冻结|冻结.*保证金", [1, 2]),
            ("保证金 冻结", []),
            ("^(保证金|冻结).+保证金$", [2]),
            (r"^ref\s+\d{2}$", [7]),
            (r"^ref\s+\D{2}$", [8]),
            ("T+1", [6]), (r"T\+1", [5]),
        ):
            with self.subTest(query=query):
                args = schema.Search(scope="wiki", query=query, target="p")
                hits = cast(list[JsonObject], wiki.execute(args, lambda: None).data["hits"])
                self.assertEqual([hit["start"] for hit in hits], expected)
        changes = wiki.complete_inquiry()
        self.assertFalse(changes.reads)
        self.assertFalse(changes.evidence_ids)

    def test_regex_repeated_attempts_preserve_escape_semantics(self) -> None:
        wiki = _InquiryTools(RuntimeContext("analyst", "v1", True), pages=_Snapshots().read_inquiry_pages("v1"))
        wiki.begin()
        for pattern, expected in ((r"Code \d", True), (r"CODE  \d", False), (r"Code \D", True), (r"code \D", False)):
            result = wiki.execute(schema.Search(scope="wiki", query=pattern), lambda: None)
            self.assertEqual(result.new_query, expected)
            self.assertFalse(result.progress)

    def test_regex_cursor_and_authorized_raw_ranges(self) -> None:
        raw = _InquiryTools(RuntimeContext("baseline", "v1", True), documents=_Snapshots().read_inquiry_documents("v1"))
        raw.begin()
        query = schema.Search(scope="raw", query="共同.*标识", view="files")
        result = raw.execute(query, lambda: None)
        hits = cast(list[JsonObject], result.data["hits"])
        self.assertEqual([hit["target"] for hit in hits], [f"d{i}" for i in range(20)])
        token = result.data["cursor"]
        self.assertIsInstance(token, str)
        next_args = query.model_copy(update={"cursor": token})
        more = raw.execute(next_args, lambda: None)
        self.assertEqual([hit["target"] for hit in cast(list[JsonObject], more.data["hits"])],
                         ["d20", "d21", "d22", "d23"])
        with self.assertRaises(LookupDenied):
            raw.execute(next_args.model_copy(update={"directory": "other"}), lambda: None)
        allowed = raw.execute(schema.Search(scope="raw", query="授权", target="d0"), lambda: None)
        self.assertEqual([hit["start"] for hit in cast(list[JsonObject], allowed.data["hits"])], [277])
        with self.assertRaises(LookupDenied):
            raw.execute(schema.Search(scope="wiki", query=".*"), lambda: None)

    async def test_regex_invalid_pattern_is_correctable_before_read(self) -> None:
        model = _Script(
            _search("wiki", "错误表达式[", 1),
            _search("wiki", "^共同(标识|说明)$", 2, target="p1"),
            (ModelReply(calls=(_call(3, "read_lines", scope="wiki", target="p1", start=1, end=1),)),),
            _frames("已查读共同标识。"),
        )
        self.assertEqual(await self._answer(model, "wiki"), "已查读共同标识。")
        results = [parse_object(str(req.messages[-1]["content"])) for req in model.requests[1:]]
        self.assertEqual(results[0]["code"], "INVALID_ARGUMENT")
        self.assertIn("正则", str(results[0]["message"]))
        self.assertNotIn("错误表达式", str(results[0]))
        hits = cast(list[JsonObject], cast(JsonObject, results[1]["data"])["hits"])
        self.assertEqual([(hit["target"], hit["start"]) for hit in hits], [("p1", 1)])
        self.assertNotIn("共同标识", str(results[1]))
        self.assertIn("共同标识", str(results[2]))

    def test_inquiry_tool_schema_has_no_match_switch(self) -> None:
        with self.assertRaises(ValidationError):
            schema.parse_arguments("search", '{"scope":"wiki","query":"x","regex":true}')
        for role in ("analyst", "baseline", "extractor"):
            definitions = schema.tool_definitions(role)
            funcs = [cast(JsonObject, item["function"]) for item in definitions]
            search = next(func for func in funcs if func["name"] == "search")
            fields = cast(JsonObject, cast(JsonObject, search["parameters"])["properties"])
            self.assertNotIn("regex", fields)
            self.assertNotIn("literal", fields)
            self.assertEqual("directory" in fields, role != "extractor")
            for func in funcs:
                if func["name"] in ("list_pages", "list_docs"):
                    props = cast(JsonObject, cast(JsonObject, func["parameters"])["properties"])
                    self.assertEqual("pattern" in props, role != "extractor")

    def test_glob_directory_and_metadata_are_scoped_to_authorized_snapshots(self) -> None:
        pages = _Snapshots().read_inquiry_pages("v1")
        paths = ("metrics/d0020.md", "metrics/sub/rates-d0020.md", "metrics-old/d0020.md", "d0020.md")
        wiki = _InquiryTools(RuntimeContext("analyst", "v1", True), pages=tuple(
            replace(pages[i + 1], path="wiki/" + path) for i, path in enumerate(paths)
        ))
        wiki.begin()
        for pattern, ids in (("metrics/*.md", ["p0"]), ("metrics/**/rates-?????.md", ["p1"]),
                             ("**/*d0020*.md", ["p0", "p1", "p2", "p3"]), ("*.md", ["p3"]),
                             ("**/*共同标识*", [])):
            catalog = wiki.execute(schema.ListPages(category=None, pattern=pattern), lambda: None)
            items = cast(list[JsonObject], catalog.data["pages"])
            self.assertEqual([item["page_id"] for item in items], ids)
            if ids == ["p0"]:
                self.assertEqual(items[0]["description"], "借还业务索引中的额度条款")
                self.assertEqual(items[0]["file_name"], paths[0])
        for directory in ("metrics", "metrics/"):
            found = wiki.execute(schema.Search(scope="wiki", query="^共同.*", directory=directory, view="files"),
                                 lambda: None)
            self.assertEqual([hit["target"] for hit in cast(list[JsonObject], found.data["hits"])], ["p0", "p1"])
        changes = wiki.complete_inquiry()
        self.assertFalse(changes.reads)
        self.assertFalse(changes.evidence_ids)

    def test_glob_cursors_and_search_directories_do_not_cross_boundaries(self) -> None:
        pages = tuple(replace(p, path=f"wiki/a/{p.page.page_id}.md") for p in _Snapshots().read_inquiry_pages("v1"))
        wiki = _InquiryTools(RuntimeContext("analyst", "v1", True), pages=pages)
        wiki.begin()
        catalog = schema.ListPages(category=None, pattern="a/p*.md")
        first = wiki.execute(catalog, lambda: None)
        token = first.data["cursor"]
        assert isinstance(token, str)
        follow = catalog.model_copy(update={"cursor": token})
        self.assertEqual(len(cast(list[JsonObject], wiki.execute(follow, lambda: None).data["pages"])), 4)
        with self.assertRaises(LookupDenied):
            wiki.execute(follow.model_copy(update={"pattern": "**/*.md"}), lambda: None)
        query = schema.Search(scope="wiki", query="共同", directory="a")
        token = wiki.execute(query, lambda: None).data["cursor"]
        assert isinstance(token, str)
        with self.assertRaises(LookupDenied):
            wiki.execute(query.model_copy(update={"directory": None, "cursor": token}), lambda: None)
        for path in ("../secret", "a/../b", "/root", "C:/other", "a\\b", "a//b", ""):
            with self.subTest(path=path), self.assertRaises(runtime_files.InvalidInquiryPath):
                wiki.execute(schema.ListPages(category=None, pattern=path), lambda: None)
            with self.assertRaises(runtime_files.InvalidInquiryPath):
                wiki.execute(query.model_copy(update={"directory": path}), lambda: None)
        with self.assertRaises(runtime_files.InvalidInquiryPath):
            wiki.execute(query.model_copy(update={"target": "p0"}), lambda: None)

    def test_raw_glob_and_directory_use_display_paths_only(self) -> None:
        docs = _Snapshots().read_inquiry_documents("v1")
        raw = _InquiryTools(RuntimeContext("baseline", "v1", True), documents=(
            replace(docs[0], file_name="公开/手册.txt"), replace(docs[1], file_name="其他/手册.txt"),
        ))
        raw.begin()
        listed = raw.execute(schema.ListDocs(pattern="公开/*.txt"), lambda: None)
        self.assertEqual([item["doc_id"] for item in cast(list[JsonObject], listed.data["docs"])], ["d0"])
        hits = raw.execute(schema.Search(scope="raw", query="授权|共同", directory="公开", view="files"), lambda: None)
        self.assertEqual([item["target"] for item in cast(list[JsonObject], hits.data["hits"])], ["d0"])
        hidden = raw.execute(schema.Search(scope="raw", query="未获.*", directory="公开"), lambda: None)
        self.assertEqual(hidden.data["hits"], [])
        with self.assertRaises(RuntimeFailure):
            raw.execute(schema.ListPages(category=None, pattern="**/*"), lambda: None)

    def test_file_mode_deduplicates_and_cursors_bind_scope_target_and_granularity(self) -> None:
        snapshots = _Snapshots()
        wiki = _InquiryTools(RuntimeContext("analyst", "v1", True), pages=snapshots.read_inquiry_pages("v1"))
        raw = _InquiryTools(RuntimeContext("baseline", "v1", True), documents=snapshots.read_inquiry_documents("v1"))
        cases: tuple[tuple[Mode, _InquiryTools, str, str], ...] = (("wiki", wiki, "p0", "p20"), ("raw", raw, "d0", "d20"))
        for scope, files, first, later in cases:
            files.begin()
            global_query = schema.Search(scope=scope, query="共同标识", view="files")
            result = files.execute(global_query, lambda: None)
            hits = cast(list[JsonObject], result.data["hits"])
            targets = [item["target"] for item in hits]
            self.assertEqual(targets, [f"{first[0]}{index}" for index in range(20)])
            token = result.data["cursor"]
            assert isinstance(token, str)
            next_page = files.execute(global_query.model_copy(update={"cursor": token}), lambda: None)
            self.assertEqual(cast(list[JsonObject], next_page.data["hits"])[0]["target"], later)
            for changed in ({"target": first}, {"view": "lines"}, {"query": "另一词"}):
                with self.assertRaises(LookupDenied) as denied:
                    files.execute(global_query.model_copy(update={**changed, "cursor": token}), lambda: None)
                self.assertEqual(denied.exception.reason, "cursor_query")
            with self.assertRaises(LookupDenied):
                files.execute(global_query.model_copy(update={"target": "other-version"}), lambda: None)
            line_query = global_query.model_copy(update={"target": first, "view": "lines"})
            hits = cast(list[JsonObject], files.execute(line_query, lambda: None).data["hits"])
            self.assertEqual([(hit["target"], hit["start"]) for hit in hits], [(first, row) for row in range(1, 21)])
            changes = files.complete_inquiry()
            self.assertFalse(changes.reads)
            self.assertFalse(changes.evidence_ids)

    async def test_three_empty_rewrites_continue_to_first_directory_and_read(self) -> None:
        choices: tuple[tuple[Mode, str, str], ...] = (("wiki", "list_pages", "p0"), ("raw", "list_docs", "d0"))
        for side, directory, target in choices:
            events: list[dict[str, object]] = []

            def observe(kind: str, event: dict[str, object]) -> None:
                if kind == "工具":
                    events.append(event)

            catalog = _call(4, directory, **({"category": None} if side == "wiki" else {}))
            read = _call(5, "read_lines", scope=side, target=target, start=1, end=1)
            model = _Script(
                _search(side, "借款限额", 1, view="files"), _search(side, "最高给付", 2, view="files"),
                _search(side, "核定金额", 3, view="files"), (ModelReply(calls=(catalog,)),),
                (ModelReply(calls=(read,)),), _frames("已核对资料，当前没有借款限额的信息。"),
            )
            self.assertIn("没有借款限额", await self._answer(model, side, progress=InquiryProgress(observer=observe)))
            self.assertEqual([event["有进展"] for event in events], [False, False, False, True, True])
            definitions = tool_content(list(model.requests[0].tools))
            self.assertIn('"files"', definitions)
            self.assertIn('"lines"', definitions)
            self.assertNotIn('"name":"finish"', definitions)
            self.assertNotIn("共同标识", tool_content(list(model.requests[0].messages)))
            if side == "wiki":
                self.assertIn("借还业务索引中的额度条款", tool_content(list(model.requests[4].messages)))

    async def test_replay_case_spacing_and_switching_view_cannot_refresh_attempts(self) -> None:
        sides: tuple[Mode, ...] = ("wiki", "raw")
        for side in sides:
            first_query = _call(1, "search", scope=side, query="Alpha Beta", view="files")
            second_query = _call(2, "search", scope=side, query="Other", view="lines")
            model = _Script(
                (ModelReply(calls=(first_query, second_query)),), _search(side, "ALPHA\u3000beta", 3, view="lines"),
                (ModelReply(calls=(second_query,)),), _search(side, " alpha    BETA  ", 4, view="files"),
            )
            with self.assertRaises(RuntimeFailure) as stopped:
                await self._answer(model, side)
            self.assertEqual(stopped.exception.code, "NO_PROGRESS")
            self.assertEqual(len(model.requests), 4)

    async def test_budget_and_cancel_still_stop_new_queries(self) -> None:
        model = _Script(_search("wiki", "新词一", 1), _search("wiki", "新词二", 2))
        with self.assertRaises(RuntimeFailure) as stopped:
            await self._answer(model, "wiki", budget=Budget(requests=2))
        self.assertEqual(stopped.exception.code, "BUDGET_EXHAUSTED")
        stop = asyncio.Event()
        stop.set()
        canceled = _Script()
        with self.assertRaises(RuntimeFailure) as canceled_error:
            await self._answer(canceled, "raw", stop=stop)
        self.assertEqual(canceled_error.exception.code, "CANCELLED")
        self.assertEqual(canceled.requests, [])

    async def test_read_too_large_returns_current_legal_window_and_grants_no_read(self) -> None:
        options: tuple[tuple[Mode, str, int], ...] = (("wiki", "p0", 280), ("raw", "d0", 270))
        for side, target, end in options:
            model = _Script(
                (ModelReply(calls=(_call(1, "read_lines", scope=side, target=target, start=1, end=end),)),),
                (ModelReply(calls=(_call(2, "read_lines", scope=side, target=target, start=1, end=240),)),),
                (ModelReply(calls=(_call(3, "read_lines", scope=side, target=target, start=241, end=end),)),),
                _frames("分两次核对了同一授权区间。"),
            )
            await self._answer(model, side)
            first = parse_object(str(model.requests[1].messages[-1]["content"]))
            self.assertEqual(first["code"], "INVALID_ARGUMENT")
            self.assertNotIn("data", first)
            self.assertEqual(first["retry"], {"readable_start": 1, "readable_end": end, "start": 1, "suggested_end": 240})

    async def test_adjacent_raw_parts_offer_continuation_and_gap_has_no_continuation(self) -> None:
        ranges = ((269, 272), (271, 272), (275, 277), (275, 275))
        rounds = tuple((ModelReply(calls=(_call(number, "read_lines", scope="raw", target="d0", start=start, end=end),)),)
                       for number, (start, end) in enumerate(ranges, 1))
        model = _Script(*rounds, _frames("已逐段核对获授权的原文。"))
        await self._answer(model, "raw")
        receipts = [parse_object(str(message["content"])) for message in model.requests[-1].messages
                    if message["role"] == "tool"]
        first, second, gap, repaired = receipts
        first_result = cast(JsonObject, first["data"])
        self.assertEqual((first_result["start"], first_result["end"], first_result["next_start"]), (269, 270, 271))
        self.assertEqual(first_result["truncation_reason"], "fragment_end")
        second_result = cast(JsonObject, second["data"])
        self.assertEqual((second_result["start"], second_result["end"]), (271, 272))
        self.assertNotIn("next_start", second_result)
        self.assertEqual(gap["code"], "INVALID_ARGUMENT")
        self.assertEqual(gap["retry"], {"readable_start": 271, "readable_end": 275, "start": 275, "suggested_end": 275})
        self.assertNotIn("data", gap)
        self.assertTrue(repaired["ok"])
        for receipt in receipts:
            self.assertNotIn("未获授权", tool_content(receipt))

        start_in_gap = _Script((ModelReply(calls=(_call(1, "read_lines", scope="raw", target="d0", start=276, end=277),)),))
        with self.assertRaises(RuntimeFailure) as forbidden:
            await self._answer(start_in_gap, "raw")
        self.assertEqual(forbidden.exception.code, "FORBIDDEN")

    async def test_round_backfill_shortage_can_be_retried_and_only_success_exposes_lines(self) -> None:
        events: list[dict[str, object]] = []

        def observe(kind: str, event: dict[str, object]) -> None:
            if kind == "工具":
                events.append(event)

        reads = tuple((ModelReply(calls=(_call(number, "read_lines", scope="raw", target="d0", start=start, end=end),)),)
                      for number, (start, end) in enumerate(((1, 120), (1, 60), (61, 120)), 1))
        model = _Script(*reads, _frames("分轮查读结束。"))
        await self._answer(model, "raw", budget=Budget(round_tool_bytes=2400), progress=InquiryProgress(observer=observe))
        error = cast(JsonObject, events[0]["回执"])
        self.assertEqual(error["code"], "INVALID_ARGUMENT")
        self.assertEqual(error["retry"], {"readable_start": 1, "readable_end": 270, "start": 1, "suggested_end": 60})
        self.assertNotIn("实际原文区间", events[0])
        self.assertEqual([(entry["中文起行"], entry["中文末行"])
                          for event in events[1:] if isinstance(entry := event["实际原文区间"], dict)], [(1, 60), (61, 120)])

    def test_build_read_error_reports_fragment_relative_coordinates(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "d.txt").write_text("未授权\n" + ("a" * 70_000 + "\n") * 2, encoding="utf-8")
            part = runtime_files.Fragment("f1", "b1", runtime_files.Span(2, 3))
            doc = runtime_files.Document("d1", "v1", Path("d.txt"), (part,), ())
            files = runtime_files.FileTools(RuntimeContext("extractor", "v1", True, "b1"), raw_root=root, documents=(doc,))
            files.begin()
            command = schema.BuildRead(file_path="batches/b1/d1.txt", view_range=[1, 2])
            with self.assertRaises(ReadWindowFull) as limited:
                build_files._read(files, command)
            self.assertEqual(limited.exception.retry, {"readable_start": 1, "readable_end": 2, "start": 1, "suggested_end": 1})
            self.assertEqual(files._read_ranges, {})

    async def test_query_capacity_uses_bytes_and_accepts_more_than_old_character_limit(self) -> None:
        model = _Script(_search("wiki", "共同标识" * 80, 1), _search("wiki", "长词" * 600, 2),
                        _search("wiki", "共同标识", 3, target="p1"), _frames("已核对位置，还需查读正文。"))
        await self._answer(model, "wiki", budget=Budget(round_tool_bytes=3072))
        first = parse_object(str(model.requests[1].messages[-1]["content"]))
        second = parse_object(str(model.requests[2].messages[-1]["content"]))
        self.assertEqual(first["data"], {"cursor": None, "hits": []})
        self.assertEqual(second["code"], "INVALID_ARGUMENT")
        self.assertIn("请缩短搜索词", str(second["message"]))

    def test_history_keeps_last_complete_original_questions_and_character_bound(self) -> None:
        turns = tuple(HistoryTurn(question) for question in ("最早", "前两轮", "  那一条呢？  ", "新" * 1591))
        self.assertEqual(bounded_history(turns), turns[-2:])
        self.assertEqual(bounded_history((*turns, HistoryTurn("超" * 1601))), ())
