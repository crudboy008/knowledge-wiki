"""原生工具循环的合成模型、授权文件和取消边界。"""

import asyncio
import json
import os
import tempfile
import traceback
import unittest
from collections.abc import AsyncIterator, Callable
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any

from pydantic import ValidationError

from backend.wiki.runtime import schema
from backend.wiki.runtime.files import (
    Document, Evidence, FileTools, Fragment, Issue, MergePlan, NewPage, Page, PageChange,
    PageInfo, PageSnapshot, RuntimeContext, Span,
)
from backend.wiki.runtime.loop import Budget, ToolLoop
from backend.wiki.runtime.protocol import (
    BatchQuota, JsonObject, ModelReply, ModelRequest, Role, RuntimeFailure, Scope, TextDelta, ToolCall, Usage,
    request_body, request_bytes, tool_content,
)


class ScriptedModel:
    def __init__(self, *replies: ModelReply | Exception) -> None:
        self.requests: list[ModelRequest] = []  # 合成请求抓取，用于断言协议字段
        self.replies = iter(replies)  # 各次合成响应或故障

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        self.requests.append(request)
        reply = next(self.replies)
        if isinstance(reply, Exception):
            raise reply
        yield reply


class PendingModel:
    def __init__(self, *, after_frame: bool = False) -> None:
        self.after_frame = after_frame  # 测试等待首段或等待后续数据
        self.entered = asyncio.Event()  # 请求已进等待窗口
        self.closed = asyncio.Event()  # 模型适配器迭代器已关闭

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply | TextDelta | None]:
        try:
            if self.after_frame:
                yield None
            self.entered.set()
            await asyncio.Event().wait()
        finally:
            self.closed.set()


class FixtureEditor:
    def __init__(self) -> None:
        self.edits = 0  # 新的写计划执行次数，用于断言编号重放

    def create(self, page_id: str, args: schema.EditPage, existing: tuple[PageInfo, ...]) -> NewPage | PageInfo:
        raise AssertionError("该夹具没有批准新页面")

    def edit(self, page: PageSnapshot, args: schema.EditPage, role: Role) -> PageChange:
        self.edits += 1
        if args.anchor != "价格" or role not in ("extractor", "resolver"):
            raise RuntimeFailure("FORBIDDEN")
        return PageChange(page.info.id, 2, 3, (args.content,),
                          tuple(Evidence(item, Span(1, 1)) for item in args.citations), "p1#价格")

    def merge(
        self, survivor: PageSnapshot, duplicate: PageSnapshot, basis: str, allowed: tuple[PageInfo, ...],
        read_page: Callable[[str], PageSnapshot],
    ) -> MergePlan:
        if basis != "登记编号相同且已核对":
            raise RuntimeFailure("INVALID_RESULT")
        if read_page(duplicate.info.id) != duplicate:
            raise AssertionError("合并计划读取到的重复页快照不一致")
        evidence = tuple(Evidence(item.id, Span(row, row))
                         for row, page in enumerate((survivor, duplicate), 1) for item in page.evidence)
        return MergePlan((PageChange(survivor.info.id, 2, 3, (survivor.lines[1], duplicate.lines[1]), evidence),), (), ())


class FilesFixture:
    def __init__(self, directory: str) -> None:
        self.root = Path(directory)  # 合成数据临时根目录
        self.raw = self.root / "raw"  # 获授权的中文标准原文区
        self.wiki = self.root / "wiki"  # 获授权的知识目录
        self.raw.mkdir()
        self.wiki.mkdir()
        (self.raw / "doc.txt").write_text("旧价格\n八美元\n调整价格\n九美元\n", encoding="utf-8")
        (self.wiki / "page.md").write_text("# 星桥交易\n旧知识\n", encoding="utf-8")
        self.document = Document(
            "d1", "v1", Path("doc.txt"),
            (Fragment("f1", "b1", Span(1, 2)), Fragment("f2", "b2", Span(3, 4))),
            (Evidence("c1", Span(1, 2)), Evidence("c2", Span(3, 4))),
        )  # 同一原文跨两个批次的例子
        self.editor = FixtureEditor()  # 合成业务局部写计划

    def tools(self, role: Role, *, issues: tuple[Issue, ...] = ()) -> FileTools:
        context = RuntimeContext(role, "v1", True, "b1" if role in ("extractor", "analyzer") else None)
        page = Page(PageInfo("p1", "entities", "星桥交易"), "v1",
                    "published" if role == "analyst" else "candidate", Path("page.md"),
                    (Evidence("k1", Span(2, 2)),), frozenset(("extractor", "resolver", "organizer")))
        return FileTools(context, raw_root=self.raw, wiki_root=self.wiki, documents=(self.document,), pages=(page,),
                         editor=self.editor, issues=issues, selected_issues=frozenset(("i1",)))

    def resolver_tools(self, *, has_page: bool = True, altered_source: bool = False) -> FileTools:
        issue = Issue("i1", "v1", "f2", "d1", "b2", "extractor", "新价格何时生效？", ("c2",), "生效时间")
        relative = Path("questions.md")
        (self.wiki / relative).write_text(
            "# 疑问页标题\n\n## 新价格何时生效？\n- 疑问编号：i1\n- 待核事项：生效时间\n\n"
            "## 其他未选疑问\n- 疑问编号：i2\n- 未选正文\n", encoding="utf-8",
        )
        page = Page(PageInfo("questions-d1", "open_questions", "疑问页标题"), "v1", "candidate", relative,
                    source_doc_id=issue.doc_id)
        document = replace(self.document, source_digest="0" * 64) if altered_source else self.document
        return FileTools(RuntimeContext("resolver", "v1", True), raw_root=self.raw, wiki_root=self.wiki,
                         documents=(document,), pages=(page,) if has_page else (), issues=(issue,),
                         selected_issues=frozenset((issue.id,)))


def _call(call_id: str, name: str, **arguments: object) -> ToolCall:
    if name == "edit_page" and "page_id" in arguments:
        arguments.setdefault("revision", 1 if arguments["page_id"] else None)
        arguments.setdefault("reason", "核对原文")
    return ToolCall(call_id, name, json.dumps(arguments, ensure_ascii=False))


class FileAuthorizationTests(unittest.TestCase):
    def test_catalog_shortens_long_alias_pages_and_keeps_position_across_merge(self) -> None:
        aliases = tuple("公司较长的已确认别名" * 15 + str(n) for n in range(5))
        pages = tuple(
            Page(PageInfo(f"p{i}", "entities", f"主体{i}", aliases), "v1", "candidate", Path("page.md"),
                 (Evidence(f"k{i}", Span(2, 2)),), frozenset(("organizer",))) for i in range(1, 22)
        )
        tools = FileTools(RuntimeContext("organizer", "v1", True), wiki_root=self.files.wiki,
                          pages=pages, editor=self.files.editor)
        tools.begin()
        first = tools.execute(schema.ListPages(category=None), lambda: None).data
        first_items = first["pages"]
        assert isinstance(first_items, list)
        self.assertTrue(2 <= len(first_items) < 20)
        tools.execute(schema.MergeEntity(survivor="p1", duplicate="p2", basis="登记编号相同且已核对"), lambda: None)
        tools.execute(schema.ReadLines(scope="wiki", target="p1", start=2, end=3), lambda: None)
        token = first["cursor"]
        rest: list[str] = []
        while token is not None:
            assert isinstance(token, str)
            data = tools.execute(schema.ListPages(category=None, cursor=token), lambda: None).data
            self.assertLess(len(tool_content(tool_content({"ok": True, "data": data})).encode()), Budget().round_tool_bytes)
            items = data["pages"]
            assert isinstance(items, list)
            rest.extend(str(item["page_id"]) for item in items if isinstance(item, dict))
            self.assertLessEqual(len(rest), len(pages))
            token = data["cursor"]
        self.assertEqual(rest, [p.info.id for p in pages[len(first_items):]])

    def test_large_catalog_paginates_and_cursors_are_scoped_and_not_repeat_progress(self) -> None:
        pages = tuple(Page(PageInfo(f"{i:032d}", "entities", f"示例公司{i}"), "v1", "published", Path("page.md"))
                      for i in range(250))
        tools = FileTools(RuntimeContext("analyst", "v1", True), wiki_root=self.files.wiki, pages=pages)
        tools.begin()
        cursor: str | None = None
        ids: list[str] = []
        for page_number in range(13):
            query = schema.ListPages(category="entities", cursor=cursor)
            result = tools.execute(query, lambda: None)
            self.assertTrue(result.progress)
            if page_number == 1:
                self.assertFalse(tools.execute(query, lambda: None).progress)
                with self.assertRaises(RuntimeFailure) as invalid:
                    tools.execute(schema.ListPages(category=None, cursor=cursor), lambda: None)
                self.assertEqual(invalid.exception.code, "FORBIDDEN")
            size = len(tool_content(tool_content({"ok": True, "data": result.data})).encode()) - 2
            self.assertLess(size, Budget().round_tool_bytes)
            items = result.data["pages"]
            assert isinstance(items, list)
            self.assertLessEqual(len(items), 20)
            for item in items:
                assert isinstance(item, dict)
                ids.append(str(item["page_id"]))
            token = result.data["cursor"]
            assert token is None or isinstance(token, str)
            cursor = token
        self.assertIsNone(cursor)
        self.assertEqual(ids, [page.info.id for page in pages])

    def test_replaced_snapshot_is_rejected_at_the_time_of_read(self) -> None:
        standard = self.files.raw / "doc.txt"
        source = replace(self.files.document, source_digest=sha256(standard.read_bytes()).hexdigest())
        knowledge = self.files.wiki / "page.md"
        page = Page(PageInfo("p1", "实体", "星桥交易"), "v1", "candidate", Path("page.md"),
                    content_digest=sha256(knowledge.read_bytes()).hexdigest())
        tools = FileTools(RuntimeContext("extractor", "v1", True, "b1"), raw_root=self.files.raw,
                          wiki_root=self.files.wiki, documents=(source,), pages=(page,))
        tools.begin()
        for file in (standard, knowledge):
            file.write_text("已被覆盖\n不可读\n", encoding="utf-8")
        for read in (schema.ReadLines(scope="raw", target="d1", start=1, end=2),
                     schema.ReadLines(scope="wiki", target="p1", start=1, end=2),
                     schema.Search(scope="raw", query="覆盖", cursor=None),
                     schema.Search(scope="wiki", query="覆盖", cursor=None)):
            with self.assertRaises(RuntimeFailure) as error:
                tools.execute(read, lambda: None)
            self.assertEqual(error.exception.code, "FORBIDDEN")

    def test_catalog_line_count_does_not_authorize_evidence(self) -> None:
        page = Page(PageInfo("p1", "实体", "星桥交易"), "v1", "published", Path("page.md"),
                    (Evidence("k1", Span(2, 2)),))
        tools = FileTools(RuntimeContext("analyst", "v1", True), wiki_root=self.files.wiki, pages=(page,))
        tools.begin()
        result = tools.execute(schema.ListPages(category="实体"), lambda: None)
        self.assertEqual(result.data["pages"], [
            {"page_id": "p1", "category": "实体", "title": "星桥交易", "aliases": [], "line_count": 2}
        ])
        with self.assertRaises(RuntimeFailure):
            tools.finish({"evidence": "supported", "citations": ["k1"], "gap": None})

    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory[str]()
        self.addCleanup(directory.cleanup)
        self.files = FilesFixture(directory.name)

    def test_only_actual_authorized_line_ranges_have_citation_mappings(self) -> None:
        tools = self.files.tools("extractor")
        first = tools.execute(schema.ReadLines(scope="raw", target="d1", start=1, end=1), lambda: None)
        second = tools.execute(schema.ReadLines(scope="raw", target="d1", start=2, end=2), lambda: None)
        self.assertEqual(first.data["citations"], [])
        self.assertEqual(second.data["evidence"], [{"citation_id": "c1", "start": 1, "end": 2}])
        across = tools.execute(schema.ReadLines(scope="raw", target="d1", start=2, end=3), lambda: None)
        self.assertEqual(across.data["lines"], ["八美元", "调整价格"])
        citations = across.data["citations"]
        assert isinstance(citations, list)
        self.assertNotIn("c2", citations)
        with self.assertRaisesRegex(RuntimeFailure, "授权"):
            tools.execute(schema.ReadLines(scope="raw", target="d1", start=2, end=5), lambda: None)

    def test_scope_and_version_do_not_change_on_a_link_or_resource_guess(self) -> None:
        analyst = self.files.tools("analyst")
        baseline = self.files.tools("baseline")
        checks: tuple[tuple[FileTools, Scope], ...] = ((analyst, "raw"), (baseline, "wiki"))
        for tools, scope in checks:
            with self.assertRaisesRegex(RuntimeFailure, "授权"):
                tools.execute(schema.Search(scope=scope, query="价格", cursor=None), lambda: None)
        context = RuntimeContext("baseline", "other", True)
        tools = FileTools(context, raw_root=self.files.raw, documents=(self.files.document,))
        with self.assertRaisesRegex(RuntimeFailure, "授权"):
            tools.execute(schema.ReadLines(scope="raw", target="d1", start=1, end=2), lambda: None)

    def test_literal_search_includes_other_batches_but_does_not_credit_read(self) -> None:
        tools = self.files.tools("extractor")
        hits = tools.execute(schema.Search(scope="raw", query="价格", cursor=None), lambda: None)
        self.assertEqual(hits.data["hits"], [{"target": "d1", "start": 1, "end": 1},
                                             {"target": "d1", "start": 3, "end": 3}])
        empty = tools.execute(schema.Search(scope="raw", query=".*", cursor=None), lambda: None)
        self.assertEqual(empty.data["hits"], [])
        self.assertTrue(hits.progress)
        self.assertFalse(empty.progress)
        with self.assertRaises(RuntimeFailure) as unread:
            tools.execute(schema.EditPage(revision=1, reason="核对原文", page_id="p1", anchor="价格", content="八美元", citations=["c1"]), lambda: None)
        self.assertEqual(unread.exception.code, "FORBIDDEN")

    def test_path_traversal_and_physical_hard_link_are_rejected(self) -> None:
        outside = self.files.root / "outside.txt"
        outside.write_text("隔离内容\n", encoding="utf-8")
        os.link(outside, self.files.raw / "hard.txt")
        for path in (Path("../outside.txt"), outside, Path("hard.txt")):
            with self.subTest(path=path):
                resource = Document("d1", "v1", path, (Fragment("f1", "b1", Span(1, 1)),))
                tools = FileTools(RuntimeContext("baseline", "v1", True), raw_root=self.files.raw, documents=(resource,))
                with self.assertRaisesRegex(RuntimeFailure, "授权"):
                    tools.execute(schema.ReadLines(scope="raw", target="d1", start=1, end=1), lambda: None)
        tools = self.files.tools("baseline")
        for hint in ("../outside.txt", "C:\\outside.txt", "https://example.test/"):
            with self.assertRaisesRegex(RuntimeFailure, "授权"):
                tools.execute(schema.ReadLines(scope="raw", target=hint, start=1, end=1), lambda: None)

    def test_search_cursor_is_bound_to_query_and_attempt(self) -> None:
        (self.files.raw / "many.txt").write_text("价格资料\n" * 24, encoding="utf-8")
        doc = Document("many", "v1", Path("many.txt"), (Fragment("f3", "b1", Span(1, 24)),))
        context = RuntimeContext("baseline", "v1", True)
        tools = FileTools(context, raw_root=self.files.raw, documents=(doc,))
        other = FileTools(context, raw_root=self.files.raw, documents=(doc,))
        first = tools.execute(schema.Search(scope="raw", query="价格", cursor=None), lambda: None)
        cursor = first.data["cursor"]
        assert isinstance(cursor, str)
        more = tools.execute(schema.Search(scope="raw", query="价格", cursor=cursor), lambda: None)
        self.assertEqual(more.data["cursor"], None)
        hits = more.data["hits"]
        assert isinstance(hits, list)
        self.assertEqual(len(hits), 4)
        for session, term in ((tools, "资料"), (other, "价格")):
            with self.assertRaisesRegex(RuntimeFailure, "授权"):
                session.execute(schema.Search(scope="raw", query=term, cursor=cursor), lambda: None)

    def test_issue_registration_reuses_same_fragment_and_requires_current_scope(self) -> None:
        tools = self.files.tools("extractor")
        first = tools.execute(schema.RegisterIssue(fragment_id="f1", question="交割  时间？", citations=[], needed="公告"), lambda: None)
        repeat = tools.execute(schema.RegisterIssue(fragment_id="f1", question="交割 时间？", citations=[], needed="原件"), lambda: None)
        self.assertEqual(first.data["issue_id"], repeat.data["issue_id"])
        self.assertTrue(repeat.progress)
        self.assertTrue(repeat.data["updated"])
        unchanged = tools.execute(schema.RegisterIssue(fragment_id="f1", question="交割 时间？",
                                                       citations=[], needed="原件"), lambda: None)
        self.assertFalse(unchanged.progress)
        with self.assertRaisesRegex(RuntimeFailure, "授权"):
            tools.execute(schema.RegisterIssue(fragment_id="f2", question="交割时间？", citations=[], needed="公告"), lambda: None)

    def test_explicit_cross_batch_read_grants_evidence_but_not_own_completion(self) -> None:
        doc = Document("d1", "v1", Path("doc.txt"),
                       (Fragment("f1", "b1", Span(1, 2)), Fragment("f2", "b2", Span(3, 4), (Span(1, 1),))),
                       (Evidence("header", Span(1, 1)), Evidence("c2", Span(3, 4))))
        tools = FileTools(RuntimeContext("extractor", "v1", True, "b2"), raw_root=self.files.raw, documents=(doc,))
        tools.begin()
        docs = tools.execute(schema.ListDocs(), lambda: None)
        self.assertEqual(docs.data["docs"], [{"doc_id": "d1", "fragments": [
            {"fragment_id": "f1", "start": 1, "end": 2, "context": [],
             "source_header": "", "segment": 1, "segment_count": 1},
            {"fragment_id": "f2", "start": 3, "end": 4, "context": [{"start": 1, "end": 1}],
             "source_header": "", "segment": 1, "segment_count": 1},
        ]}])
        header = tools.execute(schema.ReadLines(scope="raw", target="d1", start=1, end=1), lambda: None)
        self.assertEqual(header.data["lines"], ["旧价格"])
        self.assertEqual(header.data["citations"], ["header"])
        result = {"fragments": ["f2"], "issues": [], "pages": [],
                  "no_facts": [{"fragment_id": "f2", "reason": "只有栏目说明"}]}
        with self.assertRaises(RuntimeFailure):
            tools.finish(result)
        tools.execute(schema.ReadLines(scope="raw", target="d1", start=3, end=4), lambda: None)
        tools.finish(result)
        self.assertEqual([(read.target, read.span) for read in tools.changes().reads],
                         [("d1", Span(1, 1)), ("d1", Span(3, 4))])
        self.assertEqual(tools.changes().evidence_ids, frozenset(("header", "c2")))

    def test_extraction_disposition_requires_verified_wiki_evidence_or_one_chinese_reason(self) -> None:
        tools = self.files.tools("extractor")
        tools.begin()
        tools.execute(schema.ReadLines(scope="raw", target="d1", start=1, end=2), lambda: None)
        claimed: dict[str, object] = {"issues": [], "pages": [], "fragments": ["f1"]}
        with self.assertRaises(RuntimeFailure):
            tools.finish(claimed)
        for reason in ("   ", "headings only"):
            with self.subTest(reason=reason), self.assertRaises(ValidationError):
                tools.finish({**claimed, "no_facts": [{"fragment_id": "f1", "reason": reason}]})
        for fragment_ids in (("f1", "f1"), ("f2",)):
            with self.subTest(fragment_ids=fragment_ids), self.assertRaises(RuntimeFailure):
                tools.finish({**claimed, "no_facts": [{"fragment_id": item, "reason": "只有栏目说明"}
                                                       for item in fragment_ids]})
        result = tools.finish({**claimed, "no_facts": [{"fragment_id": "f1", "reason": " 只有栏目说明 "}]})
        self.assertEqual(result["no_facts"], [{"fragment_id": "f1", "reason": "只有栏目说明"}])

    def test_fact_write_returns_a_locator_only_on_change_and_cannot_be_reported_as_no_fact(self) -> None:
        tools = self.files.tools("extractor")
        tools.begin()
        tools.execute(schema.ReadLines(scope="raw", target="d1", start=1, end=2), lambda: None)
        args = schema.EditPage(revision=1, reason="核对原文", page_id="p1", anchor="价格", content="每股八美元", citations=["c1"])
        changed = tools.execute(args, lambda: None)
        self.assertEqual(changed.data["fact_target"], "p1#价格")
        with self.assertRaises(RuntimeFailure):
            tools.finish({"fragments": ["f1"], "pages": ["p1"], "issues": []})
        tools.execute(schema.ReadLines(scope="wiki", target="p1", start=2, end=2), lambda: None)
        unchanged = tools.execute(args, lambda: None)
        self.assertNotIn("fact_target", unchanged.data)
        claimed: dict[str, object] = {"issues": [], "pages": ["p1"], "fragments": ["f1"]}
        with self.assertRaises(RuntimeFailure):
            tools.finish({**claimed, "no_facts": [{"fragment_id": "f1", "reason": "没有事实"}]})
        self.assertEqual(tools.finish(claimed)["no_facts"], [])

    def test_batch_completion_requires_reading_the_wiki_evidence_for_the_current_fragment(self) -> None:
        page = Page(PageInfo("p1", "entities", "星桥交易"), "v1", "candidate", Path("page.md"),
                    (Evidence("c1", Span(2, 2)),))
        for role, batch, fragment, success in (("analyzer", "b1", "f1", True),
                                                ("analyzer", "b2", "f2", False),
                                                ("extractor", "b1", "f1", True),
                                                ("extractor", "b2", "f2", False)):
            resolved_role: Role = "analyzer" if role == "analyzer" else "extractor"
            tools = FileTools(RuntimeContext(resolved_role, "v1", True, batch), raw_root=self.files.raw,
                              wiki_root=self.files.wiki, documents=(self.files.document,), pages=(page,))
            tools.begin()
            start, end = (1, 2) if batch == "b1" else (3, 4)
            tools.execute(schema.ReadLines(scope="raw", target="d1", start=start, end=end), lambda: None)
            claimed: dict[str, object] = {"issues": [], "fragments": [fragment]}
            if role == "extractor":
                claimed["pages"] = []
            tools.execute(schema.ListPages(category=None), lambda: None)
            tools.execute(schema.ReadLines(scope="wiki", target="p1", start=1, end=1), lambda: None)
            with self.assertRaises(RuntimeFailure):
                tools.finish(claimed)
            tools.execute(schema.ReadLines(scope="wiki", target="p1", start=2, end=2), lambda: None)
            if success:
                tools.finish(claimed)
            else:
                with self.assertRaises(RuntimeFailure):
                    tools.finish(claimed)


class FailedFactory:
    def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        raise ValueError("合成密钥=初始化泄露样本")


class FailedCleanup:
    def __init__(self, *, cancelled: bool = False) -> None:
        self.cancelled = cancelled  # 模拟清理自行抛出取消或传输层异常

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        try:
            yield ModelReply(content="本次正文尚未过收尾校验")
        finally:
            if self.cancelled:
                raise asyncio.CancelledError("合成密钥=清理泄露样本")
            raise ConnectionError("合成密钥=清理泄露样本")


class ToolLoopTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory[str]()
        self.addCleanup(directory.cleanup)
        self.files = FilesFixture(directory.name)

    async def test_multiround_write_is_replayed_once_and_reread_before_finish(self) -> None:
        first = ModelReply(
            content="工具阶段正文样本", reasoning_content="私有推理样本", usage=Usage(8, 3, None),
            calls=(_call("read-1", "read_lines", scope="raw", target="d1", start=1, end=2),
                   _call("edit-1", "edit_page", page_id="p1", anchor="价格", content="每股八美元", citations=["c1"])),
        )
        replay = ModelReply(calls=(
            _call("edit-1", "edit_page", citations=["c1"], content="每股八美元", anchor="价格", page_id="p1"),
            _call("read-2", "read_lines", scope="wiki", target="p1", start=2, end=2),
        ))
        end = ModelReply(calls=(_call("finish", "finish", result={"fragments": ["f1"], "pages": ["p1"], "issues": []}),))
        model = ScriptedModel(first, replay, end)
        with self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs:
            result = await ToolLoop(model).run_tools(self.files.tools("extractor"), system="内部指令样本", task="查询密钥样本")
        self.assertEqual(self.files.editor.edits, 1)
        self.assertEqual(result.tool_calls, 5)
        self.assertEqual(result.changes.pages[0].lines[-1], "每股八美元")
        self.assertEqual((self.files.wiki / "page.md").read_text(encoding="utf-8").splitlines()[-1], "旧知识")
        self.assertEqual(model.requests[1].messages[2]["reasoning_content"], "私有推理样本")
        self.assertEqual([msg["tool_call_id"] for msg in model.requests[2].messages if msg["role"] == "tool"],
                         ["read-1", "edit-1", "edit-1", "read-2"])
        for text in ("内部指令样本", "查询密钥样本", "工具阶段正文样本", "私有推理样本", "每股八美元", "edit-1"):
            self.assertNotIn(text, "\n".join(logs.output) + repr(result) + repr(model.requests[1]))
        for request in model.requests:
            body = request_body(request, stream=True, bank_eval=False)
            self.assertNotIn("reasoning_effort", body)

    async def test_correctable_argument_error_and_unread_reference(self) -> None:
        malformed = ModelReply(calls=(_call("bad", "list_docs", extra="合成机密内容"),))
        fake_reference = ModelReply(calls=(_call("finish", "finish", result={
            "evidence": "supported", "citations": ["c1"], "gap": None,
        }),))
        model = ScriptedModel(malformed, fake_reference)
        with self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(model).run_tools(self.files.tools("baseline"), system="角色", task="任务")
        self.assertEqual(raised.exception.code, "FORBIDDEN")
        self.assertEqual(json.loads(str(model.requests[1].messages[-1]["content"]))["code"], "INVALID_ARGUMENT")
        self.assertNotIn("合成机密内容", str(model.requests[1].messages[-1]["content"]))

    async def test_same_id_with_different_arguments_stops_before_tool_execution(self) -> None:
        call = _call("x", "read_lines", scope="raw", target="d1", start=1, end=2)
        different = _call("x", "read_lines", scope="raw", target="d1", start=3, end=4)
        tools = self.files.tools("baseline")
        with self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(ScriptedModel(ModelReply(calls=(call, different)))).run_tools(tools, system="角色", task="任务")
        self.assertEqual(raised.exception.code, "INVALID_RESULT")
        with self.assertRaises(RuntimeFailure):
            tools.changes()

    async def test_caller_context_does_not_reuse_model_history_between_roles(self) -> None:
        done = ModelReply(calls=(_call("done", "finish", result={"evidence": "missing", "citations": [], "gap": "缺公告"}),))
        model = ScriptedModel(ModelReply(reasoning_content="知识侧私有过程", calls=(_call("list", "list_pages", category=None),)),
                              done, done)
        loop = ToolLoop(model)
        await loop.run_tools(self.files.tools("analyst"), system="知识侧角色", task="知识侧数据")
        await loop.run_tools(self.files.tools("baseline"), system="原文侧角色", task="原文侧数据")
        self.assertEqual(tuple(model.requests[2].messages), ({"role": "system", "content": "原文侧角色"},
                                                           {"role": "user", "content": "原文侧数据"}))
        self.assertNotIn("list_pages", repr(model.requests[2].tools))

    async def test_unconfirmed_input_terminates_before_model_request(self) -> None:
        model = ScriptedModel()
        with self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(model).generate(RuntimeContext("builder", "v1", False), system="规划角色", task="未确认数据")
        self.assertEqual(raised.exception.code, "FORBIDDEN")
        self.assertFalse(model.requests)

    async def test_no_progress_and_attempt_request_budget_terminate(self) -> None:
        replies = tuple(ModelReply(calls=(_call(f"repeat-{step}", "search", scope="raw", query="合成无匹配", cursor=None),))
                        for step in range(3))
        for budget, code in ((Budget(), "NO_PROGRESS"), (Budget(requests=1), "BUDGET_EXHAUSTED")):
            with self.subTest(code=code), self.assertRaises(RuntimeFailure) as raised:
                await ToolLoop(ScriptedModel(*replies), budget=budget).run_tools(self.files.tools("baseline"), system="角色", task="任务")
            self.assertEqual(raised.exception.code, code)

    async def test_distinct_discovery_and_replay_rounds_stop_without_new_reads(self) -> None:
        listing = _call("list", "list_docs")
        model = ScriptedModel(
            ModelReply(calls=(listing,)),
            ModelReply(calls=(_call("search", "search", scope="raw", query="合成无匹配", cursor=None),)),
            *(ModelReply(calls=(listing,)) for _ in range(3)),
        )
        with self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs, self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(model).run_tools(self.files.tools("baseline"), system="角色", task="任务")
        self.assertEqual(raised.exception.code, "NO_PROGRESS")
        self.assertEqual(len(model.requests), 5)
        self.assertIn("连续多轮重复相同操作且无进展", "\n".join(logs.output))

    async def test_new_read_resets_whole_round_streak(self) -> None:
        listing = _call("list", "list_docs")
        search = _call("search", "search", scope="raw", query="合成无匹配", cursor=None)
        read = _call("read", "read_lines", scope="raw", target="d1", start=1, end=2)
        finish = _call("finish", "finish", result={"evidence": "supported", "citations": ["c1"], "gap": None})
        model = ScriptedModel(*(ModelReply(calls=(call,)) for call in (listing, search, read, search)),
                              ModelReply(calls=(listing, finish)))
        result = await ToolLoop(model).run_tools(self.files.tools("baseline"), system="角色", task="任务")
        self.assertEqual(result.result["citations"], ["c1"])
        self.assertEqual(len(model.requests), 5)
        self.assertEqual(result.tool_calls, 6)

    async def test_page_range_correction_gives_only_maximum_and_stops_after_three(self) -> None:
        model = ScriptedModel(*(ModelReply(calls=(
            _call(f"bad-{start}", "read_lines", scope="wiki", target="p1", start=start, end=start + 2),
        )) for start in (4, 5, 6)))
        with self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs, self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(model).run_tools(self.files.tools("analyst"), system="角色", task="任务")
        self.assertEqual(raised.exception.code, "NO_PROGRESS")
        self.assertEqual(len(model.requests), 3)
        for request in model.requests[1:]:
            error = json.loads(str(request.messages[-1]["content"]))
            self.assertEqual(error, {"ok": False, "code": "NOT_FOUND",
                                     "message": "该页最大行号为 2。请将起止行调整到该页范围内后重试。"})
        self.assertIn("连续多轮读取知识页越界", "\n".join(logs.output))
        self.assertNotIn("星桥交易", "\n".join(logs.output))

    async def test_question_can_read_long_single_row_with_production_tool_budget(self) -> None:
        from backend.wiki.main import _build_worker_loop

        line = "观测" * 6000 + " [k1]"
        (self.files.wiki / "page.md").write_text(f"# 记录\n{line}\n", encoding="utf-8")
        model = ScriptedModel(
            ModelReply(calls=(_call("read", "read_lines", scope="wiki", target="p1", start=2, end=2),)),
            ModelReply(calls=(_call("finish", "finish", result={"evidence": "supported", "citations": ["k1"], "gap": None}),)),
        )
        result = await _build_worker_loop(model).run_tools(self.files.tools("analyst"), system="角色", task="任务")
        self.assertEqual(result.result["citations"], ["k1"])
        self.assertEqual(json.loads(str(model.requests[1].messages[-1]["content"]))["data"]["lines"], [line])

    async def test_page_range_correction_allows_read_and_citation_at_maximum(self) -> None:
        model = ScriptedModel(
            ModelReply(calls=(_call("too-far", "read_lines", scope="wiki", target="p1", start=3, end=3),)),
            ModelReply(calls=(_call("read", "read_lines", scope="wiki", target="p1", start=2, end=2),)),
            ModelReply(calls=(_call("finish", "finish", result={"evidence": "supported", "citations": ["k1"], "gap": None}),)),
        )
        result = await ToolLoop(model).run_tools(self.files.tools("analyst"), system="角色", task="任务")
        self.assertEqual(result.result["citations"], ["k1"])
        self.assertEqual(json.loads(str(model.requests[2].messages[-1]["content"]))["data"]["lines"], ["旧知识"])

    async def test_build_returns_three_bad_reads_together_and_lets_the_next_round_correct_them(self) -> None:
        bad = ModelReply(reasoning_content="合成私有推理", calls=tuple(
            _call(f"bad-{end}", "read_lines", scope="wiki", target="p1", start=1, end=end) for end in (6, 8, 9)
        ) + (_call("premature", "finish", result={"pages": ["p1"], "issues": []}),))
        corrected = ModelReply(calls=(
            _call("read", "read_lines", scope="wiki", target="p1", start=1, end=2),
            _call("finish", "finish", result={"pages": ["p1"], "issues": []}),
        ))
        model = ScriptedModel(bad, corrected)
        events: list[tuple[str, str]] = []

        async def record(name: str, message: str, _: int) -> None:
            events.append((name, message))

        result = await ToolLoop(model).run_tools(self.files.tools("organizer"), system="整理", task="合成资料", on_tool=record)
        self.assertEqual(result.result["pages"], ["p1"])
        self.assertEqual(len(model.requests), 2)
        errors = [json.loads(str(message["content"])) for message in model.requests[1].messages if message["role"] == "tool"]
        self.assertEqual([error["code"] for error in errors], ["NOT_FOUND"] * 3 + ["INVALID_RESULT"])
        self.assertTrue(all("最大行号为 2" in error["message"] for error in errors[:3]))
        self.assertTrue(all("模型第 1 轮" in message and "拒绝" in message for _, message in events[:4]))
        self.assertNotIn("合成私有推理", repr(events))
        self.assertNotIn("p1", repr(events))

    async def test_question_can_correct_multiple_failed_reads_and_then_finish(self) -> None:
        finish = _call("end", "finish", result={"evidence": "supported", "citations": ["k1"], "gap": None})
        bad = tuple(_call(f"bad-{line}", "read_lines", scope="wiki", target="p1", start=line, end=line)
                    for line in (3, 4, 5))
        premature = _call("premature", "finish", result={"evidence": "missing", "citations": [], "gap": "合成"})
        read = _call("read", "read_lines", scope="wiki", target="p1", start=2, end=2)
        model = ScriptedModel(ModelReply(calls=(*bad, premature)), ModelReply(calls=(read, finish)))
        with self.assertLogs("backend.wiki.runtime.loop", level="WARNING") as logs:
            result = await ToolLoop(model).run_tools(self.files.tools("analyst"), system="问答", task="合成资料")
        self.assertEqual(result.result["citations"], ["k1"])
        self.assertEqual(len(model.requests), 2)
        errors = [json.loads(str(message["content"])) for message in model.requests[1].messages if message["role"] == "tool"]
        self.assertEqual([error["code"] for error in errors], ["NOT_FOUND"] * 3 + ["INVALID_RESULT"])
        self.assertIn("本轮有工具失败", errors[-1]["message"])
        self.assertEqual(len(logs.output), 4)
        self.assertTrue(all("角色=analyst 轮次=1" in message for message in logs.output))

    async def test_question_finish_cannot_cite_an_unread_location_after_a_same_round_error(self) -> None:
        model = ScriptedModel(ModelReply(calls=(
            _call("bad", "read_lines", scope="wiki", target="p1", start=3, end=3),
            _call("end", "finish", result={"evidence": "supported", "citations": ["k1"], "gap": None}),
        )))
        tools = self.files.tools("analyst")
        with self.assertLogs("backend.wiki.runtime.loop", level="WARNING") as logs, self.assertRaises(RuntimeFailure) as stopped:
            await ToolLoop(model).run_tools(tools, system="问答", task="合成任务")
        self.assertEqual(stopped.exception.code, "FORBIDDEN")
        self.assertEqual(len(model.requests), 1)
        self.assertIn("轮次=1 工具=finish", logs.output[-1])
        self.assertIn("引用未获本次已读证据授权", logs.output[-1])
        self.assertNotIn("k1", "\n".join(logs.output))
        with self.assertRaises(RuntimeFailure):
            tools.changes()

    async def test_build_corrects_repeated_line_range_errors_on_the_fourth_round(self) -> None:
        replies = []
        for round_number, ends in enumerate(((7, 8), (8, 7), (7, 8)), 1):
            replies.append(ModelReply(calls=tuple(
                _call(f"attempt-{round_number}-{end}", "read_lines", scope="wiki", target="p1", start=1, end=end)
                for end in ends
            )))
        replies.append(ModelReply(calls=(
            _call("corrected", "read_lines", scope="wiki", target="p1", start=1, end=2),
            _call("end", "finish", result={"pages": ["p1"], "issues": []}),
        )))
        model = ScriptedModel(*replies)
        result = await ToolLoop(model).run_tools(self.files.tools("organizer"), system="整理", task="合成任务")
        self.assertEqual(result.result["pages"], ["p1"])
        self.assertEqual(len(model.requests), 4)
        errors = [json.loads(str(message["content"])) for message in model.requests[-1].messages
                  if message["role"] == "tool"]
        self.assertEqual(len(errors), 6)
        self.assertTrue(all(error["code"] == "NOT_FOUND" and "最大行号为 2" in error["message"] for error in errors))

    async def test_build_can_finish_after_repeated_known_reads_without_stop_notices(self) -> None:
        def read(key: str, start: int, end: int) -> ToolCall:
            return _call(key, "read_lines", scope="wiki", target="p1", start=start, end=end)

        model = ScriptedModel(ModelReply(calls=(read("all", 1, 2),)),
                              ModelReply(calls=(read("one", 1, 1), read("two", 2, 2))),
                              ModelReply(calls=(read("again", 2, 2),)),
                              ModelReply(calls=(read("last", 1, 1),)),
                              ModelReply(calls=(_call("end", "finish", result={"pages": ["p1"], "issues": []}),)))
        result = await ToolLoop(model).run_tools(self.files.tools("organizer"), system="整理", task="合成任务")
        self.assertEqual(result.result["pages"], ["p1"])
        self.assertEqual(len(model.requests), 5)
        messages = [json.loads(str(m["content"])) for m in model.requests[-1].messages if m["role"] == "tool"]
        self.assertEqual(len(messages), 5)
        self.assertTrue(all(m["ok"] and "progress_notice" not in m for m in messages))

    async def test_build_can_make_progress_between_replayed_failures(self) -> None:
        bad = _call("retry", "read_lines", scope="wiki", target="p1", start=1, end=7)
        first = _call("first", "read_lines", scope="wiki", target="p1", start=1, end=1)
        second = _call("second", "read_lines", scope="wiki", target="p1", start=2, end=2)
        finish = _call("end", "finish", result={"pages": ["p1"], "issues": []})
        model = ScriptedModel(*(ModelReply(calls=(call,)) for call in (bad, bad, first, bad, bad)),
                              ModelReply(calls=(second, finish)))
        result = await ToolLoop(model).run_tools(self.files.tools("organizer"), system="整理", task="合成任务")
        self.assertEqual(len(result.requests), 6)
        self.assertEqual(result.result["pages"], ["p1"])

    async def test_build_retains_correctable_write_drafts_in_live_history_and_archive(self) -> None:
        from backend.tests.test_knowledge import KnowledgeFixtureModel, Script, knowledge_fixture_run
        from backend.wiki.application.build_ports import Progress, StageTask
        from backend.wiki.application.build_records import recording
        from backend.wiki.infrastructure.build_records import LocalRecords
        from backend.tests.test_knowledge import LegacyKnowledgeWorker
        from backend.wiki.runtime.limits import BuildLimits, BuildMeter, build_scope

        test = self
        drafts = ("草稿首版漏加引证。", "草稿二版漏加引证。", "草稿三版漏加引证。")
        private_markers = ("offline-secret-fixture", "合成越权正文", "合成未知参数")
        reasoning = "合成私有推理"
        assistant_text = "合成拒绝回合自由正文"
        preserved: list[tuple[str, str]] = []
        credential_ids: list[str] = []
        forbidden_ids: list[str] = []
        events: list[Progress] = []

        class DraftModel(KnowledgeFixtureModel):
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                async for reply in super().receive(request):
                    text = assistant_text if any(draft in call.arguments for call in reply.calls for draft in drafts) else None
                    yield replace(reply, content=text, reasoning_content=reasoning)

            def _extractor(self, part: dict[str, Any], attempt: int) -> Script:
                test.assertEqual(attempt, 1)
                yield (("search", {"scope": "wiki", "query": "星桥登记", "cursor": None}),)
                for number, draft in enumerate(drafts):
                    command = self._write("draft-target", "星桥登记", draft)
                    extras = () if number != 1 else (
                        self._write("credential-target", "合成凭据页", "password: " + private_markers[0]),
                        self._edit("_schema", private_markers[1]),
                        ("unknown-tool", {"content": private_markers[2]}),
                    )
                    error, *redacted = yield (command, *extras)
                    test.assertFalse(error["ok"])
                    test.assertIn("引证", error["message"])
                    test.assertNotIn(draft, error["message"])
                    preserved.append((error["_call"], json.dumps(command[1], ensure_ascii=False)))
                    for denied in redacted:
                        test.assertFalse(denied["ok"])
                        if denied["code"] == "FORBIDDEN":
                            test.assertTrue(denied["_call"].startswith("call_denied_"))
                            forbidden_ids.append(denied["_call"])
                        else:
                            credential_ids.append(denied["_call"])
                content = self._fact("星桥科技登记编号为 AB-771。", part["citations"])
                written, = yield (self._write("draft-target", "星桥登记", content),)
                test.assertTrue(written["ok"])
                read, = yield (self._read_changed(written["data"]),)
                test.assertTrue(read["ok"])

        async def emit(event: Progress) -> None:
            events.append(event)

        prepared = knowledge_fixture_run()
        for document in prepared.documents:
            self.files.raw.joinpath(document.doc_id + ".txt").write_bytes(document.text.encode("utf-8"))
        model = DraftModel()
        wiki = self.files.root / "draft-wiki"
        worker = LegacyKnowledgeWorker(ToolLoop(model), prepared, self.files.raw, wiki, emit)
        batch = prepared.batches[0]
        with (recording(LocalRecords(self.files.root)), build_scope(BuildMeter(BuildLimits(requests=16))),
              self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs):
            await worker.execute(StageTask("extractor", "合成草稿纠错", batch.batch_id, 1), asyncio.Event())
        self.assertEqual(worker.audit().extracted, frozenset(part.fragment_id for part in batch.fragments))
        self.assertIn("星桥科技登记编号为 AB-771。", wiki.joinpath("entities", "draft-target.md").read_text(encoding="utf-8"))
        self.assertEqual(len(preserved), 3)
        self.assertEqual(len(credential_ids), 1)
        self.assertEqual(len(forbidden_ids), 2)

        live = model.requests[-1].messages
        live_calls: dict[str, str] = {}
        for message in live:
            if message["role"] != "assistant":
                continue
            calls = message["tool_calls"]
            assert isinstance(calls, list)
            for call in calls:
                assert isinstance(call, dict) and isinstance(call["function"], dict)
                live_calls[str(call["id"])] = str(call["function"]["arguments"])
        for call_id, arguments in preserved:
            self.assertFalse(call_id.startswith("call_denied_"))
            self.assertEqual(live_calls[call_id], arguments)
            self.assertEqual(sum(message.get("tool_call_id") == call_id for message in live), 1)
        for call_id in (*forbidden_ids, *credential_ids):
            self.assertEqual(live_calls[call_id], "{}")
        self.assertIn(reasoning, repr(live))  # 同次模型协议继续使用已有的推理字段。
        for marker in (*private_markers, assistant_text):
            self.assertNotIn(marker, repr(live))

        trace = self.files.root.joinpath("records", "trace.jsonl").read_text(encoding="utf-8")
        requests = [row["data"]["request"]["messages"] for row in map(json.loads, trace.splitlines())
                    if row["kind"] == "模型请求"]
        self.assertEqual(len(requests), len(model.requests))
        rejected = {row["data"]["call_id"]: row["data"] for row in map(json.loads, trace.splitlines())
                    if row["kind"] == "工具拒绝"}
        denied_ids = list(rejected)
        self.assertEqual(len(denied_ids), len(preserved) + len(forbidden_ids) + len(credential_ids))
        self.assertEqual(len(set(denied_ids)), len(denied_ids))
        self.assertEqual(denied_ids, [m["tool_call_id"] for m in requests[-1] if m.get("tool_call_id") in denied_ids])
        for call_id, arguments in preserved:
            self.assertEqual(rejected[call_id]["arguments"], arguments)
            live_result, = (m["content"] for m in live if m.get("tool_call_id") == call_id)
            self.assertEqual(rejected[call_id]["result"], json.loads(str(live_result)))
        for call_id in forbidden_ids:
            self.assertNotIn("arguments", rejected[call_id])
        credential, = credential_ids
        self.assertIn("合成凭据页", rejected[credential]["arguments"])
        self.assertIn("已排除敏感内容", rejected[credential]["arguments"])
        for messages in requests:
            calls = [call["id"] for message in messages if message["role"] == "assistant" for call in message["tool_calls"]]
            receipts = [message["tool_call_id"] for message in messages if message["role"] == "tool"]
            self.assertEqual(calls, receipts)
        for marker in (*private_markers, assistant_text, reasoning, "reasoning_content"):
            self.assertNotIn(marker, trace)
        for marker in (*drafts, *private_markers, assistant_text, reasoning, "reasoning_content"):
            self.assertNotIn(marker, repr(events) + "\n".join(logs.output))

    async def test_build_archives_mixed_replayed_and_last_round_rejections(self) -> None:
        from backend.wiki.application.build_ports import StageTask
        from backend.wiki.application.build_records import attempt_scope, recording
        from backend.wiki.infrastructure.build_records import LocalRecords
        from backend.wiki.runtime.limits import BuildLimits, BuildMeter, build_scope

        good = _call("read-original", "read_lines", scope="wiki", target="p1", start=1, end=1)
        malformed = ToolCall("bad-json-original", "list_pages", '{"category":"合成普通参数",')
        invalid = _call("invalid-finish-original", "finish", result={"pages": "合成异常提交", "issues": []})
        model = ScriptedModel(ModelReply(calls=(good, malformed, malformed)), ModelReply(calls=(invalid,)))
        events: list[tuple[str, str]] = []

        async def notify(name: str, message: str, _: int) -> None:
            events.append((name, message))

        with (recording(LocalRecords(self.files.root)), build_scope(BuildMeter(BuildLimits(requests=3))),
              attempt_scope(StageTask("organizer", "离线故障", None, 2)),
              self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs):
            with self.assertRaises(RuntimeFailure) as stopped:
                await ToolLoop(model, budget=Budget(requests=2)).run_tools(
                    self.files.tools("organizer"), system="整理", task="合成任务", on_tool=notify,
                )
        self.assertEqual(stopped.exception.code, "BUDGET_EXHAUSTED")
        trace = (self.files.root / "records/trace.jsonl").read_text(encoding="utf-8")
        rows = [json.loads(line) for line in trace.splitlines()]
        tool_rows = [row["data"] for row in rows if row["kind"] in ("工具回执", "工具拒绝")]
        expected = ((1, 1, good, False), (1, 2, malformed, False), (1, 3, malformed, True), (2, 1, invalid, False))
        for saved, (round_number, position, call, replay) in zip(tool_rows, expected, strict=True):
            self.assertEqual((saved["round"], saved["position"], saved["replay"]), (round_number, position, replay))
            self.assertEqual((saved["agent"], saved["batch"], saved["attempt"]), ("organizer", None, 2))
            self.assertEqual((saved["call_id"], saved["tool"], saved["arguments"]), (call.id, call.name, call.arguments))
        assistant, *receipts = model.requests[1].messages[2:]
        self.assertEqual(assistant["tool_calls"], [call.message() for call in (good, malformed, malformed)])
        for received, saved in zip(receipts, tool_rows[:-1], strict=True):
            self.assertEqual(received["tool_call_id"], saved["call_id"])
            self.assertEqual(json.loads(str(received["content"])), saved["result"])
        self.assertEqual(tool_rows[-1]["result"]["code"], "INVALID_RESULT")
        self.assertEqual(len([row for row in rows if row["kind"] == "模型请求"]), 2)
        for marker in ("合成普通参数", "合成异常提交"):
            self.assertNotIn(marker, repr(events) + "\n".join(logs.output))

    def test_build_replay_requires_the_revision_that_authorized_edit_feedback(self) -> None:
        from unittest.mock import patch

        from backend.wiki.runtime.build_files import _EditMatchError
        from backend.wiki.runtime.loop import _correction

        path = "wiki/entities/example.md"
        feedback: JsonObject = {"file_path": path, "matches": [{"start": 5, "end": 5, "lines": ["合成旧行"]}]}
        outcome = _correction(_EditMatchError("需要复核", feedback, revision=14))
        files = self.files.tools("organizer")
        with patch("backend.wiki.runtime.build_files.current_edit_feedback_revision", return_value=14) as check:
            self.assertIs(ToolLoop._replay(files, outcome), outcome)
            check.assert_called_once_with(files, path)
        with patch("backend.wiki.runtime.build_files.current_edit_feedback_revision", return_value=15):
            replay = ToolLoop._replay(files, outcome)
        self.assertIn("重新读取待改行", str(replay.data["message"]))
        self.assertNotIn("合成旧行", repr(replay.data))
        self.assertEqual(outcome.data["next_action"], feedback)

    async def test_build_only_sends_current_copyable_edit_feedback_that_fits_the_round(self) -> None:
        from unittest.mock import patch

        from backend.wiki.application.build_records import recording
        from backend.wiki.infrastructure.build_records import LocalRecords
        from backend.wiki.runtime.build_files import _EditMatchError
        from backend.wiki.runtime.limits import BuildLimits, BuildMeter, build_scope
        from backend.wiki.runtime.loop import _ToolResult, _correction

        changed_path = "wiki/entities/changed.md"
        other_path = "wiki/entities/unchanged.md"
        old_line = "写入前的合成原文"
        secret_line = "Authorization: Bearer private-feedback-fixture"
        long_line = "合成正文" * 310
        lines = {"stale": old_line, "private": secret_line, **{f"long-{i}": long_line for i in range(9)}}
        calls = tuple(_call(call_id, "edit_page") for call_id in (*lines, "write"))
        revision = 14

        def run_tool(_files: FileTools, call: ToolCall, _checkpoint: Callable[[], None], **_kwargs: object) -> _ToolResult:
            nonlocal revision
            if call.id == "write":
                revision += 1
            if call.id not in lines:
                return _ToolResult({"ok": True, "data": {}})
            path = changed_path if call.id == "stale" else other_path
            feedback: JsonObject = {"file_path": path, "matches": [{"start": 5, "end": 5, "lines": [lines[call.id]]}]}
            return _correction(_EditMatchError("现行文件未找到原字符串。", feedback, revision=revision))

        def current_revision(_files: FileTools, path: str) -> int:
            return revision if path == changed_path else 14

        model = ScriptedModel(ModelReply(calls=calls), ModelReply(calls=(_call("last", "list_pages"),)))
        budget = Budget(requests=2)
        with (patch.object(ToolLoop, "_execute", side_effect=run_tool),
              patch("backend.wiki.runtime.build_files.current_edit_feedback_revision", side_effect=current_revision),
              recording(LocalRecords(self.files.root)), build_scope(BuildMeter(BuildLimits(requests=3)))):
            with self.assertRaises(RuntimeFailure) as stopped:
                await ToolLoop(model, budget=budget).run_tools(self.files.tools("organizer"), system="整理", task="合成任务")
        self.assertEqual(stopped.exception.code, "BUDGET_EXHAUSTED")
        self.assertEqual(len(model.requests), 2)
        live = {row["tool_call_id"]: str(row["content"]) for row in model.requests[1].messages if row["role"] == "tool"}
        self.assertEqual(list(live), [call.id for call in calls])
        self.assertLessEqual(sum(len(tool_content(content).encode("utf-8")) - 2 for content in live.values()),
                             budget.round_tool_bytes)
        visible: list[str] = []
        for call_id in lines:
            feedback = json.loads(live[call_id])["next_action"]
            if "matches" in feedback:
                visible.append(call_id)
                self.assertEqual(feedback["matches"][0]["lines"], [long_line])
            else:
                self.assertIn("重新查看待改行", feedback["instruction"])
        self.assertTrue(visible)
        self.assertLess(len(visible), 9)
        self.assertEqual(visible, [f"long-{i}" for i in range(len(visible))])
        self.assertNotIn(old_line, live["stale"])
        self.assertNotIn("已排除", live["private"])

        trace = (self.files.root / "records/trace.jsonl").read_text(encoding="utf-8")
        rows = [json.loads(line) for line in trace.splitlines()]
        rejected = {row["data"]["call_id"]: row["data"]["result"] for row in rows if row["kind"] == "工具拒绝"}
        self.assertEqual(rejected["stale"]["next_action"]["matches"][0]["lines"], [old_line])
        self.assertNotIn("private-feedback-fixture", trace)
        for index in range(9):
            self.assertEqual(rejected[f"long-{index}"]["next_action"]["matches"][0]["lines"], [long_line])
        archived_messages, = (row["data"]["request"]["messages"] for row in rows
                              if row["kind"] == "模型请求" and row["data"]["round"] == 2)
        self.assertEqual({row["tool_call_id"]: row["content"] for row in archived_messages if row["role"] == "tool"}, live)

    async def test_tool_limit_applies_to_each_reply_for_build_and_question(self) -> None:
        reads = tuple(_call(str(line), "read_lines", scope="wiki", target="p1", start=line, end=line)
                      for line in (1, 2))
        finish = ModelReply(calls=(_call("end", "finish", result={"pages": ["p1"], "issues": []}),))
        budget = Budget(tool_calls=1)
        build = ScriptedModel(*(ModelReply(calls=(read,)) for read in reads), finish)
        result = await ToolLoop(build, budget=budget).run_tools(self.files.tools("organizer"), system="整理", task="合成任务")
        self.assertEqual(result.tool_calls, 3)
        self.assertEqual(len(build.requests), 3)

        invalid = ScriptedModel(ModelReply(calls=reads))
        with self.assertRaises(RuntimeFailure) as stopped:
            await ToolLoop(invalid, budget=budget).run_tools(self.files.tools("organizer"), system="整理", task="合成任务")
        self.assertEqual(stopped.exception.code, "BUDGET_EXHAUSTED")
        self.assertIn("本轮工具调用数", str(stopped.exception))

        inquiry = ScriptedModel(*(ModelReply(calls=(read,)) for read in reads), ModelReply(calls=(
            _call("end", "finish", result={"evidence": "supported", "citations": ["k1"], "gap": None}),
        )))
        result = await ToolLoop(inquiry, budget=budget).run_tools(self.files.tools("analyst"), system="问答", task="合成任务")
        self.assertEqual(result.tool_calls, 3)
        self.assertEqual(len(inquiry.requests), 3)

        inquiry = ScriptedModel(ModelReply(calls=reads))
        with self.assertRaises(RuntimeFailure) as stopped:
            await ToolLoop(inquiry, budget=budget).run_tools(self.files.tools("analyst"), system="问答", task="合成任务")
        self.assertEqual(stopped.exception.code, "BUDGET_EXHAUSTED")
        self.assertIn("单轮工具调用数", str(stopped.exception))
        self.assertEqual(len(inquiry.requests), 1)

    async def test_new_search_pages_count_as_progress_but_repeated_locations_do_not(self) -> None:
        (self.files.wiki / "page.md").write_text("合成匹配结果\n" * 61, encoding="utf-8")

        class SearchModel:
            def __init__(self, *, repeat: bool) -> None:
                self.requests = 0
                self.repeat = repeat
                self.first_hit_by_page: list[int] = []

            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                self.requests += 1
                cursor = None
                if self.requests > 1 and not self.repeat:
                    previous = json.loads(str(request.messages[-1]["content"]))
                    self.first_hit_by_page.append(previous["data"]["hits"][0]["start"])
                    cursor = previous["data"]["cursor"]
                    if cursor is None:
                        result: dict[str, object] = {"pages": ["p1"], "issues": []}
                        if request.role == "analyst":
                            result = {"evidence": "missing", "citations": [], "gap": "搜索位置未提供可用事实"}
                        yield ModelReply(calls=(_call("done", "finish", result=result),))
                        return
                # 换一个同样能命中首屏所有行的词，已经交付的位置应继续算重复。
                query = "匹配" if not self.repeat or self.requests == 1 else "结果"
                yield ModelReply(calls=(_call(str(self.requests), "search", scope="wiki", query=query, cursor=cursor),))

        build = SearchModel(repeat=False)
        result = await ToolLoop(build).run_tools(self.files.tools("organizer"), system="整理", task="合成任务")
        self.assertEqual(result.result["pages"], ["p1"])
        self.assertEqual(build.requests, 5)
        self.assertEqual(build.first_hit_by_page, [1, 21, 41, 61])

        inquiry = SearchModel(repeat=False)
        result = await ToolLoop(inquiry).run_tools(self.files.tools("analyst"), system="问答", task="合成任务")
        self.assertEqual(result.result["citations"], [])
        self.assertEqual(result.changes.reads, ())
        self.assertEqual(inquiry.requests, 5)
        self.assertEqual(inquiry.first_hit_by_page, [1, 21, 41, 61])

        cases: tuple[tuple[Role, int, str], ...] = (("organizer", 5, "BUDGET_EXHAUSTED"), ("analyst", 4, "NO_PROGRESS"))
        for role, count, code in cases:
            repeat = SearchModel(repeat=True)
            with self.subTest(role=role), self.assertRaises(RuntimeFailure) as stopped:
                await ToolLoop(repeat, budget=Budget(requests=5)).run_tools(
                    self.files.tools(role), system="角色", task="合成任务",
                )
            self.assertEqual(stopped.exception.code, code)
            self.assertEqual(repeat.requests, count)

    async def test_build_permissions_are_redacted_and_allow_the_same_attempt_to_continue(self) -> None:
        cases: tuple[tuple[Role, ToolCall, str, str], ...] = (
            ("organizer", _call("page", "read_lines", scope="wiki", target="secret-page", start=1, end=1),
             "read_lines", "授权目录无法定位可读页面"),
            ("organizer", _call("cursor", "list_pages", category=None, cursor="secret-cursor"),
             "list_pages", "续页游标无效或不属于本次相同查询"),
            ("organizer", _call("secret-call", "secret-tool", path="C:/secret-path/token.txt"),
             "", "角色请求了未授权的工具"),
            ("organizer", _call("raw", "read_lines", scope="raw", target="secret-doc", start=1, end=1),
             "read_lines", "当前角色不允许读取所请求的范围"),
            ("resolver", _call("raw", "read_lines", scope="raw", target="secret-doc", start=1, end=1),
             "read_lines", "当前构建版本无法定位请求的原文资料编号"),
            ("extractor", _call("raw", "read_lines", scope="raw", target="d1", start=2, end=5),
             "read_lines", "请求的起止行超出该资料本次授权的原文可读片段"),
            ("extractor", _call("issue", "register_issue", fragment_id="f2", question="secret-question",
                               citations=[], needed="secret-material"), "register_issue", "请使用本批授权资料目录中的片段编号"),
            ("resolver", _call("issue", "resolve_issue", issue_id="secret-issue", outcome="still_open",
                              target=None, reason="secret-reason", calls=[], citations=[], needed=None),
             "resolve_issue", "请从本次入选疑问清单选择"),
        )
        finishes = {
            "organizer": {"pages": ["p1"], "issues": []},
            "resolver": {"resolved": [], "unresolvable": [], "still_open": []},
            "extractor": {"fragments": ["f1"], "pages": [], "issues": [],
                          "no_facts": [{"fragment_id": "f1", "reason": "离线夹具不提取事实"}]},
        }
        for role, call, tool, expected in cases:
            with self.subTest(tool=tool, expected=expected):
                scope, target = ("raw", "d1") if role == "extractor" else ("wiki", "p1")
                read = _call("call_denied_1_1", "read_lines", scope=scope, target=target, start=1, end=2)
                early = _call("finish-early", "finish", result=finishes[role])
                final = _call("finish-final", "finish", result=finishes[role])
                model = ScriptedModel(ModelReply(calls=(call, read, early), content="secret-content"),
                                      ModelReply(calls=(final,)))
                events: list[tuple[str, str]] = []

                async def record(name: str, message: str, _: int) -> None:
                    events.append((name, message))

                with self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs:
                    result = await ToolLoop(model).run_tools(self.files.tools(role), system="合成角色", task="合成任务", on_tool=record)
                self.assertEqual(len(result.requests), 2)
                self.assertEqual(len(events), 4)
                self.assertEqual(events[0][0], tool)
                self.assertIn(expected, events[0][1])
                self.assertIn("模型第 1 轮", events[0][1])
                assistant, denied, allowed, early_receipt = model.requests[1].messages[-4:]
                denied_data = json.loads(str(denied["content"]))
                self.assertEqual(denied_data["code"], "FORBIDDEN")
                self.assertIn(expected, denied_data["message"])
                self.assertNotIn("data", denied_data)
                self.assertTrue(json.loads(str(allowed["content"]))["ok"])
                self.assertEqual(json.loads(str(early_receipt["content"]))["code"], "INVALID_RESULT")
                paired_calls = assistant["tool_calls"]
                assert isinstance(paired_calls, list)
                self.assertEqual([item["id"] for item in paired_calls if isinstance(item, dict)],
                                 [denied["tool_call_id"], allowed["tool_call_id"], early_receipt["tool_call_id"]])
                self.assertNotEqual(denied["tool_call_id"], allowed["tool_call_id"])
                logged = "\n".join(logs.output)
                self.assertIn(expected, logged)
                self.assertNotIn("secret-", repr(events) + repr(model.requests[1].messages) + logged)
                self.assertNotIn("八美元", logged)

    async def test_question_permissions_immediately_stop_and_log_only_fixed_reasons(self) -> None:
        cases: tuple[tuple[Role, ToolCall, str, str], ...] = (
            ("analyst", _call("id", "secret-tool", secret="secret-value"), "无", "角色请求了未授权的工具"),
            ("analyst", _call("id", "read_lines", scope="wiki", target="secret-page", start=1, end=1),
             "read_lines", "授权目录无法定位可读页面"),
            ("analyst", _call("id", "search", scope="raw", query="secret-value", cursor=None),
             "search", "无权访问请求的范围"),
            ("analyst", _call("id", "search", scope="raw", query="secret-value", cursor="secret-cursor"),
             "search", "无权访问请求的范围"),
            ("baseline", _call("id", "read_lines", scope="raw", target="secret-doc", start=1, end=1),
             "read_lines", "无法定位请求的原文资料编号"),
            ("baseline", _call("id", "read_lines", scope="raw", target="d1", start=6, end=7),
             "read_lines", "起止行超出"),
        )
        for role, call, tool, reason in cases:
            model = ScriptedModel(ModelReply(calls=(call,), content="secret-text", reasoning_content="secret-chain"))
            with self.subTest(role=role, reason=reason):
                with self.assertLogs("backend.wiki.runtime.loop", level="WARNING") as logs, self.assertRaises(RuntimeFailure) as stopped:
                    await ToolLoop(model).run_tools(self.files.tools(role), system="合成角色", task="secret-task")
                self.assertEqual(stopped.exception.code, "FORBIDDEN")
                self.assertEqual(len(model.requests), 1)
                logged, = logs.output
                self.assertIn(f"角色={role} 轮次=1 工具={tool}", logged)
                self.assertIn(reason, logged)
                self.assertNotIn("secret-", logged)

    async def test_question_logs_fixed_field_type_and_never_an_arbitrary_key(self) -> None:
        bad_row = _call("invalid", "read_lines", scope="wiki", target="p1", start="secret-type", end=2)
        extra_key = _call("extra", "list_pages", category=None, **{"secret-key": "secret-value"})
        finish = _call("end", "finish", result={"evidence": "clarify", "citations": [], "gap": None})
        model = ScriptedModel(ModelReply(calls=(bad_row, extra_key), reasoning_content="secret-chain"),
                              ModelReply(calls=(finish,)))
        with self.assertLogs("backend.wiki.runtime.loop", level="WARNING") as logs:
            result = await ToolLoop(model).run_tools(self.files.tools("analyst"), system="问答", task="secret-question")
        self.assertEqual(result.result["evidence"], "clarify")
        self.assertIn("轮次=1 工具=read_lines 类别=INVALID_ARGUMENT 原因=起行须为整数", logs.output[0])
        self.assertIn("轮次=1 工具=list_pages 类别=INVALID_ARGUMENT 原因=工具参数包含定义之外的字段", logs.output[1])
        self.assertNotIn("secret-", "\n".join(logs.output))

    async def test_invalid_cursor_preserves_prior_read_but_blocks_same_round_finish(self) -> None:
        def finish(call_id: str) -> ToolCall:
            return _call(call_id, "finish", result={"evidence": "supported", "citations": ["k1"], "gap": None})

        model = ScriptedModel(
            ModelReply(calls=(_call("read", "read_lines", scope="wiki", target="p1", start=2, end=2),)),
            ModelReply(calls=(_call("bad", "search", scope="wiki", query="价格", cursor="unknown"), finish("early"))),
            ModelReply(calls=(_call("retry", "search", scope="wiki", query="价格", cursor=None), finish("end"))),
        )
        with self.assertLogs("backend.wiki.runtime.loop", level="WARNING"):
            result = await ToolLoop(model).run_tools(self.files.tools("analyst"), system="问答", task="合成任务")
        self.assertEqual(json.loads(str(model.requests[2].messages[-1]["content"]))["code"], "INVALID_RESULT")
        self.assertEqual(result.result["citations"], ["k1"])

    async def test_invalid_cursor_does_not_reset_question_limits(self) -> None:
        replies = tuple(ModelReply(calls=(
            _call(f"bad-{step}", "search", scope="wiki", query="价格", cursor=f"unknown-{step}"),
        )) for step in range(3))
        for budget, code in ((Budget(), "NO_PROGRESS"), (Budget(requests=1), "BUDGET_EXHAUSTED")):
            with self.subTest(code=code), self.assertRaises(RuntimeFailure) as raised:
                await ToolLoop(ScriptedModel(*replies), budget=budget).run_tools(
                    self.files.tools("analyst"), system="问答", task="合成任务")
            self.assertEqual(raised.exception.code, code)

    async def test_question_can_restart_after_unknown_cursor(self) -> None:
        cases: tuple[tuple[Role, str, dict[str, Any]], ...] = (
            ("analyst", "search", {"scope": "wiki", "query": "价格"}),
            ("analyst", "list_pages", {"category": None}),
            ("baseline", "search", {"scope": "raw", "query": "价格"}),
            ("baseline", "list_docs", {}),
        )
        for role, tool, args in cases:
            with self.subTest(tool=tool, role=role):
                model = ScriptedModel(
                    ModelReply(calls=(_call("bad", tool, cursor="secret-token", **args),)),
                    ModelReply(calls=(_call("retry", tool, cursor=None, **args),)),
                    ModelReply(calls=(_call("end", "finish", result={
                        "evidence": "clarify", "citations": [], "gap": None}),)),
                )
                with self.assertLogs("backend.wiki.runtime.loop", level="WARNING") as logs:
                    await ToolLoop(model).run_tools(self.files.tools(role), system="问答", task="合成任务")
                receipt = model.requests[1].messages[-1]
                self.assertEqual(receipt["tool_call_id"], "bad")
                error = json.loads(str(receipt["content"]))
                self.assertEqual(error["code"], "INVALID_ARGUMENT")
                self.assertIn("第一页", error["message"])
                self.assertNotIn("data", error)
                self.assertNotIn("secret-token", repr(error) + repr(logs.output))
                self.assertTrue(json.loads(str(model.requests[2].messages[-1]["content"]))["ok"])

    async def test_question_rejects_a_valid_cursor_used_for_a_different_query(self) -> None:
        (self.files.wiki / "page.md").write_text("合成搜索命中\n" * 21, encoding="utf-8")
        delivered: list[str] = []

        class SwitchedQuery:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                if len(request.messages) == 2:
                    yield ModelReply(calls=(_call("first", "search", scope="wiki", query="搜索", cursor=None),))
                    return
                receipt = json.loads(str(request.messages[-1]["content"]))
                if not delivered:
                    cursor = receipt["data"]["cursor"]
                    delivered.append(str(cursor))
                    yield ModelReply(calls=(_call("other", "search", scope="wiki", query="命中", cursor=cursor),))
                elif not receipt["ok"]:
                    corrections.append(receipt)
                    yield ModelReply(calls=(_call("retry", "search", scope="wiki", query="命中", cursor=None),))
                else:
                    yield ModelReply(calls=(
                        _call("read", "read_lines", scope="wiki", target="p1", start=2, end=2),
                        _call("end", "finish", result={"evidence": "supported", "citations": ["k1"], "gap": None}),
                    ))

        corrections: list[dict[str, Any]] = []
        with self.assertLogs("backend.wiki.runtime.loop", level="WARNING") as logs:
            result = await ToolLoop(SwitchedQuery()).run_tools(self.files.tools("analyst"), system="问答", task="合成任务")
        self.assertEqual(result.result["citations"], ["k1"])
        error, = corrections
        self.assertEqual(error["code"], "INVALID_ARGUMENT")
        self.assertNotIn("data", error)
        cursor, = delivered
        logged, = logs.output
        self.assertIn("轮次=2 工具=search", logged)
        self.assertIn("续页游标与当前查询、分类或工具不一致", logged)
        self.assertNotIn(cursor, logged)

    async def test_full_request_byte_boundary_uses_actual_body_including_protocol_fields(self) -> None:
        system, task = "角色", '中文任务\n"原文"'
        request = ModelRequest("builder", ({"role": "system", "content": system}, {"role": "user", "content": task}))
        size = request_bytes(request)
        model = ScriptedModel(ModelReply(content="计划正文"))
        output = await ToolLoop(model, budget=Budget(context_bytes=size)).generate(
            RuntimeContext("builder", "v1", True), system=system, task=task,
        )
        self.assertEqual(output.text, "计划正文")
        blocked = ScriptedModel()
        with self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs, self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(blocked, budget=Budget(context_bytes=size - 1)).generate(
                RuntimeContext("builder", "v1", True), system=system, task=task,
            )
        self.assertEqual(raised.exception.code, "BUDGET_EXHAUSTED")
        self.assertEqual(blocked.requests, [])
        self.assertIn("完整模型请求字节数", "\n".join(logs.output))
        self.assertNotIn("中文任务", "\n".join(logs.output))
        self.assertEqual(str(raised.exception), "完整模型请求过长，触及请求体字节数上限。本次失败与构建费用无关。")

    async def test_model_history_can_exhaust_request_bytes_before_a_second_send(self) -> None:
        first = ModelReply(reasoning_content="私有过程" * 100, calls=(_call("list", "list_docs"),))
        second = ModelReply(calls=(_call("finish", "finish", result={"evidence": "missing", "citations": [], "gap": "缺公告"}),))
        probe = ScriptedModel(first, second)
        await ToolLoop(probe).run_tools(self.files.tools("baseline"), system="角色", task="任务")
        blocked = ScriptedModel(first, second)
        with self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs, self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(blocked, budget=Budget(context_bytes=request_bytes(probe.requests[1]) - 1)).run_tools(
                self.files.tools("baseline"), system="角色", task="任务",
            )
        self.assertEqual(raised.exception.code, "BUDGET_EXHAUSTED")
        self.assertEqual(blocked.requests, probe.requests[:1])
        self.assertIn("完整模型请求字节数", "\n".join(logs.output))
        self.assertNotIn("私有过程", "\n".join(logs.output))
        self.assertIn("完整模型请求超过字节上限", str(raised.exception))

    async def test_round_byte_boundary_counts_multiple_escaped_contents_and_discards_writes(self) -> None:
        (self.files.raw / "doc.txt").write_text('旧价格\n“中文” \\ "报价"\n调整价格\n九美元\n', encoding="utf-8")
        edits = ModelReply(calls=(
            _call("raw", "read_lines", scope="raw", target="d1", start=1, end=2),
            _call("edit", "edit_page", page_id="p1", anchor="价格", content="八美元", citations=["c1"]),
        ))
        end = ModelReply(calls=(
            _call("back", "read_lines", scope="wiki", target="p1", start=2, end=2),
            _call("finish", "finish", result={"fragments": ["f1"], "pages": ["p1"], "issues": []}),
        ))
        probe = ScriptedModel(edits, end)
        await ToolLoop(probe).run_tools(self.files.tools("extractor"), system="角色", task="任务")
        contents = [str(message["content"]) for message in probe.requests[1].messages if message["role"] == "tool"]
        self.assertIn("中文", contents[0])
        self.assertNotIn("\\u4e2d", contents[0])
        sizes = [len(json.dumps(content, ensure_ascii=False).encode("utf-8")) - 2 for content in contents]
        exact = ScriptedModel(edits, end)
        await ToolLoop(exact, budget=Budget(round_tool_bytes=sum(sizes))).run_tools(
            self.files.tools("extractor"), system="角色", task="任务",
        )
        blocked = ScriptedModel(edits, end)
        tools = self.files.tools("extractor")
        with self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs, self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(blocked, budget=Budget(round_tool_bytes=sum(sizes) - 1)).run_tools(
                tools, system="角色", task="任务",
            )
        self.assertEqual(raised.exception.code, "BUDGET_EXHAUSTED")
        self.assertEqual(len(blocked.requests), 1)
        self.assertIn("单轮工具回填字节数", "\n".join(logs.output))
        self.assertNotIn("报价", "\n".join(logs.output))
        self.assertEqual(str(raised.exception), "单轮工具内容过长，触及回填字节数上限。本次失败与构建费用无关。")
        with self.assertRaises(RuntimeFailure):
            tools.changes()
        self.assertEqual((self.files.wiki / "page.md").read_text(encoding="utf-8").splitlines()[-1], "旧知识")

    async def test_question_round_byte_limit_identifies_the_local_protection(self) -> None:
        model = ScriptedModel(ModelReply(calls=(_call("list", "list_docs"),)))
        with self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(model, budget=Budget(round_tool_bytes=1)).run_tools(
                self.files.tools("baseline"), system="原文对照", task="合成问题",
            )
        self.assertEqual(raised.exception.code, "BUDGET_EXHAUSTED")
        self.assertIn("单轮工具回填超过字节上限", str(raised.exception))
        self.assertEqual(len(model.requests), 1)

    async def test_batch_quota_counts_correctable_failures_replays_and_failed_requests_across_attempts(self) -> None:
        quota = BatchQuota(requests_left=2, tools_left=4)
        malformed = _call("bad", "list_docs", extra="拒绝参数")
        first = ScriptedModel(ModelReply(calls=(malformed, malformed)), ConnectionError("合成断开"))
        with self.assertRaises(RuntimeFailure) as upstream:
            await ToolLoop(first).run_tools(self.files.tools("baseline"), system="角色", task="任务", batch_quota=quota)
        self.assertEqual(upstream.exception.code, "UPSTREAM_ERROR")
        self.assertEqual((quota.requests_left, quota.tools_left), (0, 2))
        retry = ScriptedModel()
        with self.assertRaises(RuntimeFailure) as exhausted:
            await ToolLoop(retry).run_tools(self.files.tools("baseline"), system="角色", task="任务", batch_quota=quota)
        self.assertEqual(exhausted.exception.code, "BUDGET_EXHAUSTED")
        self.assertEqual(retry.requests, [])

    async def test_batch_tool_budget_stops_before_executing_extra_tool(self) -> None:
        quota = BatchQuota(requests_left=2, tools_left=1)
        model = ScriptedModel(ModelReply(calls=(
            _call("read", "read_lines", scope="raw", target="d1", start=1, end=2),
            _call("write", "edit_page", page_id="p1", anchor="价格", content="八美元", citations=["c1"]),
        )))
        with self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(model).run_tools(self.files.tools("extractor"), system="角色", task="任务", batch_quota=quota)
        self.assertEqual(raised.exception.code, "BUDGET_EXHAUSTED")
        self.assertEqual((quota.requests_left, quota.tools_left), (1, 0))
        self.assertEqual(self.files.editor.edits, 0)

    async def test_attempt_deadline_covers_tool_callback_and_prevents_next_request(self) -> None:
        model = ScriptedModel(ModelReply(calls=(_call("list", "list_docs"),)))

        async def blocked_callback(name: str, result: str, elapsed_ms: int) -> None:
            await asyncio.Event().wait()

        with self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs, self.assertRaises(RuntimeFailure) as raised:
            await asyncio.wait_for(ToolLoop(model, budget=Budget(attempt_timeout=0.05)).run_tools(
                self.files.tools("baseline"), system="角色", task="任务", on_tool=blocked_callback,
            ), timeout=1)
        self.assertEqual(raised.exception.code, "BUDGET_EXHAUSTED")
        self.assertEqual(len(model.requests), 1)
        self.assertIn("单次尝试总时限", "\n".join(logs.output))

    async def test_upstream_disconnect_is_redacted_and_never_retries(self) -> None:
        model = ScriptedModel(ConnectionError("合成密钥=sk-测试"), AssertionError("意外重试"))
        with self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs, self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(model).run_tools(self.files.tools("baseline"), system="角色", task="任务")
        self.assertEqual(raised.exception.code, "UPSTREAM_ERROR")
        self.assertEqual(len(model.requests), 1)
        self.assertNotIn("sk-测试", str(raised.exception) + repr(logs.output))

    async def test_factory_and_async_cleanup_errors_are_both_redacted(self) -> None:
        for model in (FailedFactory(), FailedCleanup(), FailedCleanup(cancelled=True)):
            with self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs:
                with self.assertRaises(RuntimeFailure) as raised:
                    await ToolLoop(model).generate(RuntimeContext("builder", "v1", True), system="角色", task="任务")
            self.assertEqual(raised.exception.code, "UPSTREAM_ERROR")
            self.assertNotIn("泄露样本", "".join(traceback.format_exception(raised.exception)) + repr(logs.output))

    async def test_storage_exception_is_redacted_and_aborts(self) -> None:
        (self.files.raw / "doc.txt").unlink()
        model = ScriptedModel(ModelReply(calls=(_call("read", "read_lines", scope="raw", target="d1", start=1, end=2),)))
        with self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs, self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(model).run_tools(self.files.tools("baseline"), system="角色", task="任务")
        self.assertEqual(raised.exception.code, "TOOL_ERROR")
        self.assertNotIn("doc.txt", str(raised.exception) + repr(logs.output))

    async def test_first_frame_and_idle_frame_timeouts_close_the_adapter(self) -> None:
        for after_frame in (False, True):
            model = PendingModel(after_frame=after_frame)
            with self.subTest(after_frame=after_frame), self.assertRaises(RuntimeFailure) as raised:
                await ToolLoop(model, budget=Budget(request_timeout=0.02)).run_tools(
                    self.files.tools("baseline"), system="角色", task="任务",
                )
            self.assertEqual(raised.exception.code, "UPSTREAM_TIMEOUT")
            self.assertTrue(model.closed.is_set())

    async def test_accepted_stop_closes_model_and_prevents_late_return(self) -> None:
        model = PendingModel()
        stop = asyncio.Event()
        execution = asyncio.create_task(ToolLoop(model).run_tools(
            self.files.tools("baseline"), system="角色", task="任务", stop=stop,
        ))
        await asyncio.wait_for(model.entered.wait(), timeout=1)
        stop.set()
        with self.assertRaises(RuntimeFailure) as raised:
            await asyncio.wait_for(execution, timeout=1)
        self.assertEqual(raised.exception.code, "CANCELLED")
        await asyncio.wait_for(model.closed.wait(), timeout=1)

    async def test_missing_write_readback_is_not_a_success(self) -> None:
        model = ScriptedModel(
            ModelReply(calls=(_call("raw", "read_lines", scope="raw", target="d1", start=1, end=2),
                              _call("edit", "edit_page", page_id="p1", anchor="价格", content="八美元", citations=["c1"]))),
            ModelReply(calls=(_call("finish", "finish", result={"fragments": ["f1"], "pages": ["p1"], "issues": []}),)),
        )
        with self.assertRaises(RuntimeFailure) as raised:
            await ToolLoop(model, budget=Budget(requests=2)).run_tools(self.files.tools("extractor"), system="角色", task="任务")
        self.assertEqual(raised.exception.code, "BUDGET_EXHAUSTED")
        self.assertEqual(json.loads(str(model.requests[1].messages[-1]["content"]))["ok"], True)

    async def test_resolution_requires_selected_issue_and_readback_of_real_fact(self) -> None:
        issue = Issue("i1", "v1", "f1", "d1", "b1", "extractor", "费用多少？", (), "交割公告")
        excluded = Issue("i2", "old", "f1", "d1", "b1", "extractor", "旧版问题", (), "原件")
        select = _call("resolve", "resolve_issue", issue_id="i1", outcome="resolved", target="p1#价格", reason="公告有据", calls=["back"], citations=["c1"], needed=None)
        model = ScriptedModel(
            ModelReply(calls=(select,)),
            ModelReply(calls=(_call("docs", "read_lines", scope="raw", target="d1", start=1, end=2),
                              _call("edit", "edit_page", page_id="p1", anchor="价格", content="八美元", citations=["c1"]),
                              _call("back", "read_lines", scope="wiki", target="p1", start=2, end=2))),
            ModelReply(calls=(_call("resolve-again", "resolve_issue", issue_id="i1", outcome="resolved", target="p1#价格", reason="公告有据", calls=["back"], citations=["c1"], needed=None),
                              _call("finish", "finish", result={"resolved": ["i1"], "unresolvable": [], "still_open": []}))),
        )
        result = await ToolLoop(model).run_tools(self.files.tools("resolver", issues=(issue, excluded)), system="角色", task="任务")
        self.assertEqual(json.loads(str(model.requests[1].messages[-1]["content"]))["code"], "INVALID_RESULT")
        self.assertEqual([(value.id, value.target) for value in result.changes.issues], [("i1", "p1#价格")])

    async def test_resolution_preloads_issue_page_then_actual_noninitial_original_lines(self) -> None:
        model = ScriptedModel(ModelReply(calls=(
            _call("resolve", "resolve_issue", issue_id="i1", outcome="unresolvable", target=None, reason="未取得生效日期", calls=[], citations=[], needed="生效公告"),
            _call("finish", "finish", result={"resolved": [], "unresolvable": ["i1"], "still_open": []}),
        )))
        tools = self.files.resolver_tools()
        result = await ToolLoop(model).run_tools(tools, system="合成解疑", task="{}", automate_build=True)
        preload = json.loads(str(model.requests[0].messages[1]["content"]))["程序预读"]
        fragments = preload["原文目录"]["docs"][0]["fragments"]
        self.assertEqual((fragments[1]["start"], fragments[1]["end"]), (3, 4))
        knowledge, original = preload["疑问回查"]["已读"]
        self.assertEqual(knowledge["target"], "questions-d1")
        self.assertEqual(knowledge["lines"], ["## 新价格何时生效？", "- 疑问编号：i1", "- 待核事项：生效时间"])
        self.assertEqual((original["doc_id"], original["target"], original["fragment_id"]), ("d1", "d1", "f2"))
        self.assertEqual((original["start"], original["end"], original["lines"]), (3, 4, ["调整价格", "九美元"]))
        self.assertEqual(original["citations"], ["c2"])
        self.assertEqual(result.changes.evidence_ids, frozenset(("c2",)))
        self.assertEqual([(read.scope, read.target, read.span) for read in result.changes.reads],
                         [("wiki", "questions-d1", Span(3, 5)), ("raw", "d1", Span(3, 4))])
        self.assertEqual(result.changes.issues[0].outcome, "unresolvable")

    async def test_resolution_preload_budget_and_missing_page_leave_unshown_evidence_unread(self) -> None:
        for has_page in (True, False):
            with self.subTest(has_page=has_page):
                (self.files.raw / "doc.txt").write_text(
                    "旧价格\n八美元\n调整价格\n" + "正文内容" * 3000 + "\n", encoding="utf-8",
                )
                model = ScriptedModel(ModelReply(calls=(
                    _call("finish", "finish", result={"resolved": [], "unresolvable": [], "still_open": ["i1"]}),
                )))
                result = await ToolLoop(model).run_tools(self.files.resolver_tools(has_page=has_page),
                                                         system="解疑", task="{}", automate_build=True)
                task = json.loads(str(model.requests[0].messages[1]["content"]))
                preload = task["程序预读"]["疑问回查"]
                self.assertIn("补读", preload["补查指引"])
                self.assertEqual([entry["scope"] for entry in preload["已读"]], ["wiki"] if has_page else [])
                self.assertNotIn("正文内容", str(task))
                self.assertEqual([read.scope for read in result.changes.reads], ["wiki"] if has_page else [])
                self.assertFalse(result.changes.evidence_ids)

    async def test_resolution_preload_propagates_snapshot_denial_before_model_send(self) -> None:
        model = ScriptedModel()
        with self.assertRaises(RuntimeFailure) as rejected:
            await ToolLoop(model).run_tools(self.files.resolver_tools(altered_source=True),
                                            system="解疑", task="{}", automate_build=True)
        self.assertEqual(rejected.exception.code, "FORBIDDEN")
        self.assertEqual(model.requests, [])

    async def test_resolution_preload_stays_within_complete_request_budget(self) -> None:
        finish = ModelReply(calls=(
            _call("finish", "finish", result={"resolved": [], "unresolvable": [], "still_open": ["i1"]}),
        ))
        probe = ScriptedModel(finish)
        await ToolLoop(probe).run_tools(self.files.resolver_tools(), system="解疑", task="{}", automate_build=True)
        request = probe.requests[0]
        task = json.loads(str(request.messages[1]["content"]))
        task["程序预读"]["疑问回查"]["已读"] = []
        without_reads = replace(request, messages=(request.messages[0], {**request.messages[1], "content": tool_content(task)}))
        limit = request_bytes(without_reads)
        model = ScriptedModel(finish)
        result = await ToolLoop(model, budget=Budget(context_bytes=limit)).run_tools(
            self.files.resolver_tools(), system="解疑", task="{}", automate_build=True,
        )
        self.assertLessEqual(request_bytes(model.requests[0]), limit)
        self.assertEqual(result.changes.reads, ())
        self.assertFalse(result.changes.evidence_ids)

    async def test_merge_preserves_aliases_and_both_sources_in_staged_survivor(self) -> None:
        (self.files.wiki / "duplicate.md").write_text("# 星桥集团\n独立来源\n", encoding="utf-8")
        pages = (
            Page(PageInfo("p1", "entities", "星桥交易"), "v1", "candidate", Path("page.md"),
                 (Evidence("k1", Span(2, 2)),), frozenset(("organizer",))),
            Page(PageInfo("p2", "entities", "星桥集团", ("星桥",)), "v1", "candidate", Path("duplicate.md"),
                 (Evidence("k2", Span(2, 2)),), frozenset(("organizer",))),
        )
        model = ScriptedModel(ModelReply(calls=(
            _call("merge", "merge_entity", survivor="p1", duplicate="p2", basis="登记编号相同且已核对"),
            _call("back", "read_lines", scope="wiki", target="p1", start=2, end=3),
            _call("finish", "finish", result={"pages": ["p1"], "issues": []}),
        )))
        tools = FileTools(RuntimeContext("organizer", "v1", True), wiki_root=self.files.wiki, pages=pages, editor=self.files.editor)
        result = await ToolLoop(model).run_tools(tools, system="角色", task="任务")
        self.assertEqual(result.changes.deleted_pages, ("p2",))
        self.assertEqual(result.changes.pages[0].info.aliases, ("星桥集团", "星桥"))
        self.assertEqual([value.id for value in result.changes.pages[0].evidence], ["k1", "k2"])
