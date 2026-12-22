"""批次草稿的离线转译、文件工具权限和证据覆盖测试。"""

import json
from asyncio import Event
from collections.abc import Callable, Generator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from pydantic import ValidationError

from backend.tests.test_knowledge import Command, KnowledgeFixtureModel, Script
from backend.tests.test_runtime import ScriptedModel, _call
from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.domain.materials import PreparedRun, SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.runtime.batch_draft import Draft, ExistingFactError, Fact, Metric, Relation, record_batch_definition, translate_draft
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.files import Document, Evidence, FileTools, Fragment, Page, PageInfo, RuntimeContext, Span
from backend.tests.test_knowledge import LegacyKnowledgeWorker
from backend.wiki.runtime.knowledge_editor import KnowledgeEditor
from backend.wiki.runtime.limits import BuildLimitReached
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.prompts.knowledge import SYSTEM
from backend.wiki.runtime.protocol import BatchQuota, JsonObject, ModelReply, Role, RuntimeFailure, ToolCall, tool_content
from backend.wiki.runtime.schema import EditPage, Finish, NoFact, RegisterIssue, tool_definitions

_SUBJECT = "远川制造 ACME"
_PARTNER = "林原物流"
_PRIVATE = "不准进入日志的合成原值"
_PRIVATE_ID = "SYNTHETIC-9911"


def checkpoint() -> None:
    """合成测试期间允许继续。"""


def metric(name: str, source: str, citation: str) -> Metric:
    return Metric(name=name, value="18", unit="千克", currency="不适用", period="试运行期间",
                  definition="单件测试记录", nature="实测", links=[_SUBJECT], source=source, citations=[citation])


class BatchDraftTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory[str]()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        self.raw = root / "raw"
        self.wiki = root / "wiki"
        self.raw.mkdir()
        self.wiki.mkdir()
        self.norm = PageInfo("_schema", "schema", "知识规范")
        (self.wiki / "_schema.md").write_text("# 规范\n核对身份与证据。\n", encoding="utf-8")
        self.evidence = {
            "ca": ("da", "远川制造 ACME 公司登记编号为 A1234，委托林原物流承运，试测重量 18 千克。"),
            "cz": ("da", "附录标题"),
            "cb": ("db", "远川制造 ACME 的复核记录重量 18 千克，之后交由林原物流保管。"),
            "cc": ("dc", "其他批次资料。"),
        }
        self.source_names = {"da": "试测记录", "db": "复核记录", "dc": "单独批次"}
        self.docs = (
            self._document("da", ("ca", "cz"), "ba"),
            self._document("db", ("cb",), "ba"),
            self._document("dc", ("cc",), "bb"),
        )

    def _document(self, source: str, citations: tuple[str, ...], batch: str) -> Document:
        name = Path(source + ".txt")
        (self.raw / name).write_text("\n".join(self.evidence[cid][1] for cid in citations) + "\n", encoding="utf-8")
        spans = [(cid, Span(index, index)) for index, cid in enumerate(citations, 1)]
        return Document(source, "v1", name,
                        tuple(Fragment("f" + cid, batch, span) for cid, span in spans),
                        tuple(Evidence(cid, span) for cid, span in spans))

    def _new_tools(
        self, role: Role = "extractor", *, documents: tuple[Document, ...] | None = None, pages: tuple[Page, ...] = (),
    ) -> FileTools:
        pages = (Page(self.norm, "v1", "candidate", Path("_schema.md")), *pages)
        tools = FileTools(RuntimeContext(role, "v1", True, "ba"), raw_root=self.raw, wiki_root=self.wiki,
                          documents=self.docs if documents is None else documents, pages=pages,
                          editor=KnowledgeEditor(tuple(page.info for page in pages), self.source_names, self.evidence))
        self.addCleanup(tools.discard)
        return tools

    def test_plain_finish_declares_optional_strict_review_flag_only_for_analyzer(self) -> None:
        roles: tuple[Role, ...] = ("extractor", "analyzer", "resolver", "organizer", "analyst", "baseline")
        for receipt in (False, True):
            for role in roles:
                with self.subTest(role=role, batch_receipt=receipt):
                    definitions = tool_definitions(role, batch_receipt=receipt)
                    exported = tool_content(list(definitions))
                    self.assertEqual('"invalid_existing"' in exported, role == "analyzer")
                    if role == "analyzer":
                        self.assertIn('"type":"boolean"', exported)

    async def test_plain_analyzer_false_or_omitted_uses_normal_result_and_retains_unresolved_issue(self) -> None:
        path = self.wiki / "entity.md"
        path.write_text(f"# {_SUBJECT}\n已记录试测重量 18 千克。\n", encoding="utf-8")
        page = Page(PageInfo("entity", "entities", _SUBJECT), "v1", "candidate", Path(path.name),
                    (Evidence("ca", Span(2, 2)),))
        for payload in ({}, {"invalid_existing": False}):
            with self.subTest(result=payload):
                tools = self._new_tools("analyzer", documents=(self._document("da", ("ca",), "ba"),), pages=(page,))
                model = ScriptedModel(
                    ModelReply(calls=(
                        _call("issue", "register_issue", fragment_id="fca", question="是否需要复测？", needed="复测报告", citations=[]),
                        _call("bad-finish", "finish", result={"invalid_existing": "true"}),
                    )),
                    ModelReply(calls=(_call("finish", "finish", result=payload),)),
                )
                result = await ToolLoop(model).run_tools(tools, system="合成普通核查", task="{}", automate_build=True)
                self.assertEqual(json.loads(str(model.requests[1].messages[-1]["content"]))["code"], "INVALID_RESULT")
                self.assertEqual(result.result["fragments"], ["fca"])
                self.assertNotIn("invalid_existing", result.result)
                issue, = result.changes.issues
                self.assertEqual(issue.outcome, "still_open")

    async def test_plain_analyzer_conflict_survives_diagnostic_callback_failure(self) -> None:
        stop_review = _call("finish", "finish", result={"invalid_existing": True})
        model = ScriptedModel(ModelReply(calls=(stop_review,)))

        async def on_tool(name: str, message: str, elapsed_ms: int) -> None:
            if name == "finish":
                raise RuntimeFailure("TOOL_ERROR")

        with self.assertRaises(ExistingFactError):
            await ToolLoop(model).run_tools(self._new_tools("analyzer"), system="合成普通核查", task="{}",
                                            automate_build=True, on_tool=on_tool)
        self.assertEqual(len(model.requests), 1)

    async def test_batch_conflict_diagnostic_preserves_cancellation_or_build_limit(self) -> None:
        for cancel in (True, False):
            with self.subTest(cancel=cancel):
                stop = Event()
                limit = BuildLimitReached("时间")
                stop_review = ToolCall("conflict", "record_batch", tool_content({"invalid_existing": True}))
                model = ScriptedModel(ModelReply(calls=(stop_review,)))

                async def on_tool(name: str, message: str, elapsed_ms: int) -> None:
                    if name == "record_batch":
                        if cancel:
                            stop.set()
                            raise RuntimeFailure("TOOL_ERROR")
                        raise limit

                with self.assertRaises(RuntimeFailure) as terminal:
                    await ToolLoop(model).run_tools(self._new_tools("analyzer"), system="合成整批核查", task="{}",
                                                    automate_build=True, draft_batch=True, stop=stop, on_tool=on_tool)
                if cancel:
                    self.assertEqual(terminal.exception.code, "CANCELLED")
                else:
                    self.assertIs(terminal.exception, limit)
                self.assertEqual(len(model.requests), 1)

    def _tools(self) -> FileTools:
        tools = self._new_tools()
        tools.begin()
        tools.prepare_batch(checkpoint)
        return tools

    @staticmethod
    def _run(tools: FileTools, draft: Draft) -> None:
        for args in translate_draft(draft, tools._page_infos):
            if isinstance(args, Finish):
                tools.finish({**tools.batch_receipt(), **args.result})
            else:
                tools.execute(args, checkpoint)
                tools.read_back(checkpoint)

    def _expect_error(self, code: str, action: Callable[[], object]) -> None:
        with self.assertRaises(RuntimeFailure) as failure:
            action()
        self.assertEqual(failure.exception.code, code)

    async def test_tool_loop_accepts_idempotent_duplicate_after_verifying_first_write(self) -> None:
        tools = self._new_tools(documents=(self._document("da", ("ca",), "ba"),))
        fact: JsonObject = {"title": _SUBJECT, "text": "试测重量为18千克。", "citations": ["ca"]}
        payload = tool_content({"entities": [{**fact, "new": True}, fact]})
        model = ScriptedModel(ModelReply(calls=(ToolCall("draft-1", "record_batch", payload),)))
        quota = BatchQuota()

        with patch.object(tools, "read_back", wraps=tools.read_back) as read_back:
            result = await ToolLoop(model).run_tools(tools, system="合成提取", task="{}", automate_build=True,
                                                     draft_batch=True, batch_quota=quota)

        read_back.assert_called_once()
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(model.requests[0].tools, (record_batch_definition(),))
        prompt = str(model.requests[0].messages[0]["content"])
        self.assertIn("逐片提取有据的重要并购尽调事实", prompt)
        self.assertNotIn("确实没有重要事实的片段必须逐一给出无事实理由", prompt)
        self.assertNotIn("一至两条", prompt)
        self.assertNotIn("一千词元", prompt)
        self.assertEqual(result.result["fragments"], ["fca"])
        (page,) = result.changes.pages
        self.assertEqual(page.info.title, _SUBJECT)
        self.assertEqual([line for line in page.lines if line.startswith("- ")], ["- 试测重量为18千克。 [ca]"])
        self.assertEqual([entry.id for entry in page.evidence], ["ca"])
        self.assertEqual([read.span for read in result.changes.reads if read.target == page.info.id],
                         [Span(1, len(page.lines))])

    async def test_tool_loop_rejects_invalid_existing_and_discards_edits_and_issues(self) -> None:
        existing = PageInfo("entity", "entities", _SUBJECT)
        path = self.wiki / "entity.md"
        before = f"# {_SUBJECT}\n- 试测重量为19千克。 [ca]\n".encode("utf-8")
        path.write_bytes(before)
        page = Page(existing, "v1", "candidate", Path(path.name), (Evidence("ca", Span(2, 2)),),
                    frozenset(("analyzer",)))
        tools = self._new_tools("analyzer", documents=(self._document("da", ("ca",), "ba"),), pages=(page,))
        payload = tool_content({
            "invalid_existing": True,
            "entities": [{"title": _SUBJECT, "text": "试测重量为18千克。", "citations": ["ca"]}],
            "issues": [{"fragment_id": "fca", "question": "是否存在复测报告？", "needed": "复测报告", "citations": []}],
        })
        model = ScriptedModel(ModelReply(calls=(ToolCall("draft-1", "record_batch", payload),)))

        with patch.object(tools, "execute", wraps=tools.execute) as execute:
            with self.assertRaises(ExistingFactError) as failure:
                await ToolLoop(model).run_tools(tools, system="合成核查", task="{}", automate_build=True,
                                                draft_batch=True, batch_quota=BatchQuota())

        self.assertEqual(failure.exception.code, "INVALID_RESULT")
        execute.assert_not_called()
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(model.requests[0].tools, (record_batch_definition(),))
        prompt = str(model.requests[0].messages[0]["content"])
        self.assertIn("重点核对重要关系有无漏记层级、方向或时点", prompt)
        self.assertIn("指标有无漏记性质或口径", prompt)
        self.assertNotIn("一千词元", prompt)
        self.assertIn("试测重量为19千克", tool_content(list(model.requests[0].messages)))
        self._expect_error("FORBIDDEN", tools.batch_directory)
        self._expect_error("INVALID_RESULT", tools.changes)
        self.assertEqual(path.read_bytes(), before)

    def test_build_prompts_follow_authorized_read_and_merge_boundaries(self) -> None:
        for role, prompt in SYSTEM.items():
            with self.subTest(role=role):
                self.assertIn("wiki/", prompt)
                self.assertIn("证据编号", prompt)
                self.assertIn("finish", prompt)
                self.assertNotIn("no_facts", prompt)
                self.assertNotIn("/mnt/memory", prompt)
        self.assertIn("documents_filed", SYSTEM["extractor"])
        from backend.wiki.runtime.prompts.product import SYSTEM as product_prompts
        for prompts in (SYSTEM, product_prompts):
            self.assertNotIn("resolve_issue", prompts["resolver"])
            self.assertIn("edit（编辑）替换完整原行", prompts["resolver"])
            self.assertIn("实际收到的查读回执", prompts["resolver"])
        self.assertIn("三轮冲突", SYSTEM["analyzer"])
        self.assertIn("MOVED TO", SYSTEM["organizer"])
        self.assertIn("index_entries", SYSTEM["organizer"])

    def test_real_tools_append_facts_and_keep_sources_separate(self) -> None:
        tools = self._tools()
        draft = Draft(
            entities=[Fact(title=_SUBJECT, text="复核记录重量为18千克。", citations=["cb"]),
                      Fact(title=_SUBJECT, text="已登记制造企业。", citations=["ca"], new=True, identity="A1234"),
                      Fact(title=_SUBJECT, text="委托林原物流承运。", citations=["ca"]),
                      Fact(title=_PARTNER, text="承运试测件。", citations=["ca"], new=True)],
            metrics=[metric("试测重量", "da", "ca"), metric("货件重量", "da", "ca"), metric("复核重量", "db", "cb")],
            relations=[Relation(subject=_SUBJECT, object=_PARTNER, relation="委托承运", effective="试运行期间",
                                source="da", citations=["ca"]),
                       Relation(subject=_SUBJECT, object=_PARTNER, relation="委托保管", effective="复核后",
                                source="db", citations=["cb"])],
            issues=[RegisterIssue(fragment_id="fcb", question="何时完成保管交接？", citations=["cb"], needed="交接单")],
            no_facts=[NoFact(fragment_id="fcz", reason="该片只有附录标题")],
        )
        self._run(tools, draft)
        changes = tools.changes()
        pages = {(page.info.category, page.source_doc_id or page.info.title): page for page in changes.pages}
        subject = pages["entities", _SUBJECT]
        self.assertEqual(len([line for line in subject.lines if line.startswith("- ")]), 3)
        self.assertEqual({item.id for item in subject.evidence}, {"ca", "cb"})
        self.assertIn("身份标识：A1234", "\n".join(subject.lines))
        first_metrics = pages["metrics", "da"]
        self.assertIn("试测重量", "\n".join(first_metrics.lines))
        self.assertIn("货件重量", "\n".join(first_metrics.lines))
        self.assertEqual([item.id for item in first_metrics.evidence], ["ca", "ca"])
        self.assertEqual([item.id for item in pages["metrics", "db"].evidence], ["cb"])
        for source, citation in (("da", "ca"), ("db", "cb")):
            relation = pages["relations", source]
            self.assertEqual([item.id for item in relation.evidence], [citation])
            self.assertIn(f"[[{subject.info.id}]]", "\n".join(relation.lines))
        self.assertEqual([issue.fragment_id for issue in changes.issues], ["fcb"])

    def test_missing_ambiguous_and_alias_only_entity_references_are_rejected_before_writing(self) -> None:
        primary = PageInfo("p1", "entities", _SUBJECT, ("远川简称",))
        same_alias = PageInfo("p2", "entities", _PARTNER, (_SUBJECT.lower(),))
        cases = (
            (_SUBJECT, (primary, same_alias), False), ("远川简称", (primary,), False),
            (_SUBJECT.lower(), (primary,), False), ("待核实体", (), False), ("远川简称", (primary,), True),
        )
        for title, pages, new in cases:
            with self.subTest(title=title, pages=pages, new=new):
                draft = Draft(entities=[Fact(title=title, text="工商登记已确认。", citations=["ca"], new=new)])
                self._expect_error("INVALID_ARGUMENT", lambda: next(translate_draft(draft, lambda: pages)))
        fact = Fact(title=_SUBJECT, text="工商登记已确认。", citations=["ca"], new=True)
        self._expect_error("INVALID_ARGUMENT", lambda: next(translate_draft(Draft(entities=[fact, fact]), tuple)))

    def test_existing_source_page_is_edited_and_ambiguous_source_is_rejected(self) -> None:
        subject = PageInfo("p1", "entities", _SUBJECT)
        existing = PageInfo("p2", "metrics", "指标 · 试测记录（da）")
        draft = Draft(metrics=[metric("重量", "da", "ca")])
        args = next(translate_draft(draft, lambda: (subject, existing)))
        assert isinstance(args, EditPage)
        self.assertEqual(args.page_id, "p2")
        shadow = PageInfo("p3", "metrics", "指标 · 同一个来源（da）")
        self._expect_error("INVALID_ARGUMENT", lambda: next(translate_draft(draft, lambda: (subject, existing, shadow))))

    def test_finish_preserves_no_fact_reason_and_keeps_empty_result_compact(self) -> None:
        gap = NoFact(fragment_id="fcz", reason="仅有标题")
        self.assertEqual(list(translate_draft(Draft(), tuple)), [Finish(result={})])
        self.assertEqual(list(translate_draft(Draft(no_facts=[gap]), tuple)),
                         [Finish(result={"no_facts": [{"fragment_id": "fcz", "reason": "仅有标题"}]})])

    def test_atomic_attempt_needs_verified_facts_or_gap_for_each_fragment(self) -> None:
        tools = self._tools()
        self._expect_error("INVALID_RESULT", lambda: self._run(tools, Draft()))

    def test_tool_rejects_unread_evidence_and_out_of_batch_issue(self) -> None:
        first = Fact(title=_SUBJECT, text="已登记制造企业。", citations=["ca"], new=True)
        unread = Fact(title=_SUBJECT, text="其他批次信息。", citations=["cc"])
        issue = RegisterIssue(fragment_id="fcc", question="还有其他材料吗？", citations=[], needed="复核记录")
        for draft in (Draft(entities=[first, unread]), Draft(issues=[issue])):
            with self.subTest(draft=draft):
                tools = self._tools()
                self._expect_error("FORBIDDEN", lambda: self._run(tools, draft))
                tools.discard()

    def test_source_page_accepts_read_evidence_from_another_document(self) -> None:
        tools = self._tools()
        first = Fact(title=_SUBJECT, text="已登记制造企业。", citations=["ca"], new=True)
        draft = Draft(entities=[first], metrics=[metric("重量", "db", "ca")], no_facts=[
            NoFact(fragment_id="fcz", reason="仅有标题"), NoFact(fragment_id="fcb", reason="本用例仅记录试测重量"),
        ])
        self._run(tools, draft)
        metrics, = (page for page in tools.changes().pages if page.info.category == "metrics")
        self.assertEqual(metrics.source_doc_id, "db")
        self.assertEqual([item.id for item in metrics.evidence], ["ca"])

    def test_strict_draft_schema_rejects_raw_tool_arguments(self) -> None:
        definition = record_batch_definition()["function"]
        assert isinstance(definition, dict)
        self.assertEqual(definition["name"], "record_batch")
        schema = definition["parameters"]
        assert isinstance(schema, dict)
        self.assertIs(schema["additionalProperties"], False)
        for raw in ({"page_id": "_schema"}, {"entities": "无"}, {"entities": [{"title": _SUBJECT, "text": "描述",
                    "citations": ["ca"], "new": "true"}]}, {"entities": [{"title": _SUBJECT, "text": "描述",
                    "citations": []}]}, {"metrics": [{**metric("重量", "da", "ca").model_dump(), "source": "../dc"}]}):
            with self.subTest(raw=raw), self.assertRaises(ValidationError):
                Draft.model_validate(raw)

    async def _rejected_batch(self, tool_json: str, *, pages: tuple[Page, ...] = ()) -> tuple[str, str, int]:
        batch_doc = self._document("da", ("ca",), "ba")
        tools = self._new_tools(documents=(batch_doc,), pages=pages)
        model = ScriptedModel(ModelReply(calls=(ToolCall("draft-1", "record_batch", tool_json),)))
        before = {path.name: path.read_bytes() for path in self.wiki.iterdir()}
        quota = BatchQuota()
        with self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs:
            with self.assertRaises(RuntimeFailure) as failure:
                await ToolLoop(model).run_tools(tools, system="合成提取", task="{}", automate_build=True,
                                                draft_batch=True, batch_quota=quota)
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(quota.requests_left, 11)
        self._expect_error("INVALID_RESULT", tools.changes)
        self.assertEqual({path.name: path.read_bytes() for path in self.wiki.iterdir()}, before)
        detail = str(failure.exception)
        for private in (_PRIVATE, _PRIVATE_ID, _PRIVATE.encode().hex()):
            self.assertNotIn(private, detail)
            self.assertNotIn(private, "\n".join(logs.output))
        return failure.exception.code, detail, 120 - quota.tools_left

    async def test_batch_schema_diagnostics_render_only_registered_labels(self) -> None:
        fact: JsonObject = {"title": _SUBJECT, "text": "实际测重。", "citations": ["ca"]}
        measure: JsonObject = metric("重量", "da", "ca").model_dump()
        cases = (
            (f'{{"../{_PRIVATE}":', "整批对象：须提交合法的 JSON 对象且字段不可重复"),
            (f'{{"../{_PRIVATE}": 1, "../{_PRIVATE}": 2}}', "整批对象：须提交合法的 JSON 对象且字段不可重复"),
            (tool_content({f"../{_PRIVATE}": "私有值"}), "整批对象：存在未知字段"),
            (tool_content({"entities": _PRIVATE}), "实体事实：类型不符"),
            (tool_content({"entities": [fact, {f"../{_PRIVATE}": {"text": _PRIVATE}, **fact}]}),
             "实体事实第 2 条：存在未知字段"),
            (tool_content({"metrics": [measure, {key: value for key, value in measure.items() if key != "unit"}]}),
             "指标第 2 条，unit（单位）：缺少必填字段"),
            (tool_content({"metrics": [{**measure, "value": 18}]}), "指标第 1 条，value（金额或数值）：类型不符"),
            (tool_content({"metrics": [{**measure, "links": [_SUBJECT, {"value": _PRIVATE}]}]}),
             "指标第 1 条，links（指标主体标题）第 2 项：类型不符"),
        )
        for arguments, expected in cases:
            with self.subTest(expected=expected):
                code, message, tools = await self._rejected_batch(arguments)
                self.assertEqual(code, "INVALID_ARGUMENT")
                self.assertEqual(tools, 0)
                self.assertEqual(message, f"整批工具参数结构校验失败，{expected}")

    async def test_batch_preflight_distinguishes_creation_and_reference_errors(self) -> None:
        primary = PageInfo("primary", "entities", _SUBJECT, ("远川简称",))
        shadow = PageInfo("shadow", "entities", _PARTNER, (_SUBJECT.lower(),))
        for info in (primary, shadow):
            (self.wiki / f"{info.id}.md").write_text(f"# {info.title}\n", encoding="utf-8")
        pages = tuple(Page(info, "v1", "candidate", Path(f"{info.id}.md")) for info in (primary, shadow))
        fact: JsonObject = {"title": _SUBJECT, "text": _PRIVATE, "citations": ["ca"]}
        relation: JsonObject = {"subject": _SUBJECT, "object": _PARTNER, "relation": "委托承运", "effective": "当日",
                                "source": "da", "citations": ["ca"]}
        cases: tuple[tuple[JsonObject, tuple[Page, ...], str], ...] = (
            ({"entities": [{**fact, "new": True}]}, pages[:1],
             "实体事实第 1 条，new（新建标记）：与候选中已存在的实体标题或登记别名冲突"),
            ({"entities": [fact, {**fact, "new": True}, {**fact, "new": True}]}, (),
             "实体事实第 3 条，new（新建标记）：与本批较早条目的新建声明重复"),
            ({"entities": [{**fact, "title": "远川简称"}]}, pages[:1],
             "实体事实第 1 条，title（实体标题）：引用未使用候选规范标题"),
            ({"entities": [fact]}, pages, "实体事实第 1 条，title（实体标题）：引用匹配多个候选实体"),
            ({"relations": [{**relation, "object": _PRIVATE}]}, pages[:1],
             "关系第 1 条，object（终点实体标题）：引用未登记的实体"),
        )
        for supplied, candidates, expected in cases:
            with self.subTest(expected=expected):
                code, message, tools = await self._rejected_batch(tool_content(supplied), pages=candidates)
                self.assertEqual((code, tools), ("INVALID_ARGUMENT", 0))
                self.assertEqual(message, f"整批工具转译预检失败，{expected}")

    async def test_batch_actual_editor_diagnostics_keep_original_array_order_and_permissions(self) -> None:
        fact: JsonObject = {"title": _SUBJECT, "text": "委托林原物流承运。", "citations": ["ca"]}
        partner: JsonObject = {"title": _PARTNER, "text": "接受委托承运。", "citations": ["ca"], "new": True}
        ordered: list[JsonObject] = [fact, {**fact, "new": True}]
        cases: tuple[tuple[JsonObject, str], ...] = (
            ({**partner, "text": f"[{_PRIVATE}]"}, "text（事实正文）：文本不符合受限编辑要求"),
            ({**partner, "text": " "}, "text（事实正文）：文本不符合受限编辑要求"),
            ({**partner, "citations": ["ca", "ca"]}, "citations（证据编号）：证据编号有重复"),
        )
        for entry, expected in cases:
            with self.subTest(expected=expected):
                code, message, tools = await self._rejected_batch(tool_content({"entities": [*ordered, entry]}))
                self.assertEqual((code, tools), ("INVALID_ARGUMENT", 2))
                self.assertEqual(message, f"整批工具实际编辑失败，实体事实第 3 条，{expected}")

        code, message, tools = await self._rejected_batch(tool_content({"entities": [
            *ordered, {**partner, "citations": [_PRIVATE.encode().hex()]},
        ]}))
        self.assertEqual((code, tools), ("FORBIDDEN", 2))
        self.assertEqual(message, "局部编辑候选页 · 模型第 1 轮：引用未在当前授权范围内完整读到，或已从候选页移除。"
                         "请查读授权行段并按回执更正引证。")
        self.assertNotIn(_PRIVATE.encode().hex(), message)

    async def test_truncated_entity_directory_falls_back_to_regular_tools(self) -> None:
        pages = []
        for num in range(33):
            page = PageInfo(f"entity{num}", "entities", f"候选主体 {num}")
            path = self.wiki / f"{page.id}.md"
            path.write_text(f"# {page.title}\n", encoding="utf-8")
            pages.append(Page(page, "v1", "candidate", Path(path.name)))
        batch_doc = self._document("da", ("cz",), "ba")
        tools = self._new_tools(documents=(batch_doc,), pages=tuple(pages))
        finish = ModelReply(calls=(ToolCall("finish-1", "finish", tool_content({
            "result": {"no_facts": [{"fragment_id": "fcz", "reason": "仅有附录标题"}]},
        })),))
        model = ScriptedModel(finish)
        await ToolLoop(model).run_tools(tools, system="合成提取", task='{"补跑指引":"核对既有主体。"}',
                                       automate_build=True, draft_batch=True, include_batch_entities=True,
                                       batch_quota=BatchQuota())
        request, = model.requests
        self.assertNotEqual(request.tools, (record_batch_definition(),))
        metadata = json.loads(str(request.messages[-1]["content"]))
        self.assertTrue(metadata["程序预读"]["候选页截断"])
        self.assertIn("search（查找片段）", metadata["补跑指引"])
        self.assertIn("finish（提交结果）", metadata["补跑指引"])
        self.assertNotIn("record_batch", metadata["补跑指引"])


ScriptWithPage = Generator[tuple[Command, ...], list[dict[str, Any]], dict[str, Any]]


class _RecoveryFixture(KnowledgeFixtureModel):
    """复用正式工具回执夹具，给故障用例注入阶段内的读写脚本。"""

    def __init__(
        self, *, extract: Callable[[dict[str, Any], dict[str, Any]], Script] | None = None,
        analyze: Callable[[dict[str, Any]], Script] | None = None, titles: tuple[str, ...] = (_SUBJECT,),
    ) -> None:
        super().__init__()
        self.extract = extract  # 替换默认的提取脚本，按原生工具往返。
        self.analyze = analyze  # 核查脚本由用例提供。
        self.titles = titles  # 成功提取时创建的合成主体。
        self.starts: list[tuple[str, dict[str, Any]]] = []  # 只保留各尝试最初收到的任务。

    def _stage(self, role: str, task: dict[str, Any]) -> Script:
        self.starts.append((role, task))
        self._require_fixture(role in ("extractor", "analyzer"))
        catalog, = yield (("list_pages", {"category": "schema", "cursor": None}),)
        spec, = catalog["data"]["pages"]
        specification, = yield (self._read_page(spec),)
        self._require_fixture(specification["ok"] and bool(specification["data"]["lines"]))
        entry, = task["本批入口"]
        part = dict(entry)
        raw, = yield (self._read_raw(part),)
        self._require_fixture(raw["ok"])
        part.update(raw["data"])
        if role == "analyzer":
            assert self.analyze is not None
            yield from self.analyze(part)
            return
        if self.extract is not None:
            yield from self.extract(task, part)
        else:
            for index, title in enumerate(self.titles, 1):
                yield from self.create(f"synthetic-subject-{index}", title, "披露试运行记录。", part["citations"])
        yield (("finish", {"result": {"fragments": [part["fragment_id"]]}}),)

    def create(
        self, key: str, title: str, text: str, evidence: list[str], *, aliases: list[str] | None = None,
    ) -> Script:
        yield (self.search(title),)
        yield from self.write_and_read(self._write(key, title, self._fact(text, evidence), aliases=aliases))

    def write_and_read(self, command: Command) -> Script:
        result, = yield (command,)
        self._require_fixture(result["ok"])
        observed, = yield (self._read_changed(result["data"]),)
        self._require_fixture(observed["ok"] and observed["data"]["revision"] == result["data"]["revision"])

    def matching_page(self, name: str) -> ScriptWithPage:
        pages = yield from self._pages()
        page, = (item for item in pages if name == item["title"] or name in item["aliases"])
        observed, = yield (self._read_page(page),)
        self._require_fixture(observed["ok"])
        return page

    @staticmethod
    def search(query: str) -> Command:
        return "search", {"scope": "wiki", "query": query, "cursor": None}

    @staticmethod
    def interrupted_finish() -> tuple[Command, ...]:
        # 提交工具必须在本轮最后，外层只能传递经解释的协议拒绝。
        return (("finish", {"result": {}}), ("list_pages", {"category": None, "cursor": None}))


class BatchRecoveryTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory[str]()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        self.raw = root / "raw"
        self.raw.mkdir()
        self.wiki = root / "wiki"
        self.events: list[Progress] = []

    def _prepare(self, *texts: str, last_name: str | None = None) -> PreparedRun:
        documents = []
        for number, text in enumerate(texts, 1):
            source_id = f"d{number:04d}"
            name = last_name if last_name is not None and number == len(texts) else f"合成公告{number}.txt"
            source = SourceInput(name, (text + "\n").encode(), simulated=True)
            doc = prepare_document(source_id, source)
            (self.raw / f"{source_id}.txt").write_text(doc.text, encoding="utf-8", newline="")
            documents.append(doc)
        # 给合成资料独立批次，保持每份一段完整证据。
        target = max(len(doc.text) for doc in documents)
        return prepare_batches("batch-draft-test", tuple(documents), batch_chars=target)

    async def _emit(self, event: Progress) -> None:
        self.events.append(event)

    def _snapshot(self) -> dict[Path, bytes]:
        return {path.relative_to(self.wiki): path.read_bytes() for path in self.wiki.rglob("*.md")}

    async def test_retry_rereads_committed_facts_and_keeps_safe_failure_detail(self) -> None:
        prepared = self._prepare("远川制造披露试运行记录。", "远川制造复核货件重量。林原物流受托承运。")
        intermediate: list[dict[Path, bytes]] = []
        registered_issues: list[str] = []
        retained_fact = "林原物流受托承运。"
        question = "运输批次编号何在？"
        rejected_edits: list[dict[str, Any]] = []

        def extract(task: dict[str, Any], part: dict[str, Any]) -> Script:
            evidence = part["citations"]
            if part["doc_id"] == "d0001":
                yield from model.create("yuanchuan", _SUBJECT, "披露试运行记录。", evidence)
                return
            registration = ("register_issue", {"fragment_id": part["fragment_id"], "question": question,
                                                "citations": evidence, "needed": "运输回执"})
            if task["本次尝试"] == 2:
                pages = yield from model._pages()
                page, = (page for page in pages if page["title"] == _SUBJECT)
                rejected, = yield (model._edit(page["page_id"], model._fact("未回读时不得编辑。", evidence)),)
                self.assertFalse(rejected["ok"])
                yield from model.matching_page(_SUBJECT)
                yield from model.matching_page(_PARTNER)
                reused, = yield (registration,)
                self.assertTrue(reused["ok"])
                self.assertEqual(reused["data"], {"issue_id": registered_issues[0], "registered": False, "updated": False})
                return

            page = yield from model.matching_page(_SUBJECT)
            yield from model.write_and_read(model._edit(page["page_id"], model._fact("复核货件重量。", evidence)))
            yield from model.create("linyuan", _PARTNER, retained_fact, evidence)
            saved, = yield (registration,)
            self.assertTrue(saved["ok"])
            self.assertTrue(saved["data"]["registered"])
            registered_issues.append(saved["data"]["issue_id"])
            intermediate.append(self._snapshot())
            invalid = model._write("other-subject", "另一主体",
                                   model._fact(f"![{_PRIVATE_ID}!{_PRIVATE}](https://invalid.example/)", evidence))
            for _ in range(3):
                rejected, = yield (invalid,)
                rejected_edits.append(rejected)
            raise ConnectionError("合成传输中断")

        model = _RecoveryFixture(extract=extract)
        worker = LegacyKnowledgeWorker(ToolLoop(model), prepared, self.raw, self.wiki, self._emit)
        await worker.execute(StageTask("extractor", "合成提取", "b0001", 1), Event())
        with self.assertRaisesRegex(RuntimeFailure, "模型响应异常或连接中断") as failure:
            await worker.execute(StageTask("extractor", "合成提取", "b0002", 1), Event())
        self.assertEqual([item["code"] for item in rejected_edits], ["INVALID_ARGUMENT"] * 3)
        for item in rejected_edits:
            self.assertFalse(item["ok"])
            self.assertIn("检测到外链、图片或嵌入标记", item["message"])
            self.assertNotIn(_PRIVATE, item["message"])
        self.assertIn(retained_fact.encode(), b"\n".join(intermediate[0].values()))
        self.assertIn("复核货件重量".encode(), b"\n".join(intermediate[0].values()))
        self.assertEqual(self._snapshot(), intermediate[0])
        self.assertEqual(worker.audit().extracted, frozenset({"f0001"}))

        await worker.execute(StageTask("extractor", "合成提取", "b0002", 2), Event())
        task = model.starts[-1][1]
        self.assertEqual(task["上次中止原因"], str(failure.exception))
        self.assertIn("重新读取规范、本批正文和相关页", task["补跑指引"])
        self.assertNotIn("程序预读", task)
        self.assertNotIn("本批剩余工具上限", task)
        self.assertEqual(worker.audit().extracted, frozenset({"f0001", "f0002"}))
        self.assertEqual(self._snapshot(), intermediate[0])
        self.assertEqual(len(worker.audit().issues), 1)
        saved = b"\n".join(self._snapshot().values()).decode()
        self.assertIn("披露试运行记录", saved)
        self.assertIn("复核货件重量", saved)
        for private in (_PRIVATE, _PRIVATE_ID):
            self.assertNotIn(private, repr(task) + repr(self.events) + saved)

    async def test_name_retry_can_recover_canonical_title_missing_from_batch_body(self) -> None:
        canonical = "Long Corporate Title, Inc."
        alias = "Historic Holdings"
        prepared = self._prepare(f"{canonical} 披露试运行记录，简称 {alias}。", "The Company 复核货件重量。",
                                 last_name=f"{alias}.txt")
        routed_pages: list[str] = []

        def extract(task: dict[str, Any], part: dict[str, Any]) -> Script:
            evidence = part["citations"]
            if part["doc_id"] == "d0001":
                yield from model.create("long-corporate-title", canonical, "披露试运行记录。", evidence, aliases=[alias])
            elif task["本次尝试"] == 1:
                # 由模拟模型查别名、确认候选，并记录原页号，不依赖程序做身份路由。
                chosen = yield from model.matching_page(alias)
                routed_pages.append(chosen["page_id"])
                yield model.interrupted_finish()
            else:
                self.assertNotIn(canonical, tool_content(part["lines"]))
                self.assertIn(alias, task["本批入口"][0]["source_header"])
                page = yield from model.matching_page(alias)
                self.assertEqual(page["title"], canonical)
                yield from model.write_and_read(model._edit(page["page_id"], model._fact("复核货件重量。", evidence)))

        model = _RecoveryFixture(extract=extract)
        worker = LegacyKnowledgeWorker(ToolLoop(model), prepared, self.raw, self.wiki, self._emit)
        await worker.execute(StageTask("extractor", "合成提取", "b0001", 1), Event())
        before = self._snapshot()
        original_page, = (page.info.id for page in worker._pages.values() if page.info.title == canonical)
        with self.assertRaisesRegex(RuntimeFailure, "结束工具不在本轮的最后一项"):
            await worker.execute(StageTask("extractor", "合成提取", "b0002", 1), Event())
        self.assertEqual(routed_pages, [original_page])
        self.assertEqual(self._snapshot(), before)
        await worker.execute(StageTask("extractor", "合成提取", "b0002", 2), Event())

        self.assertEqual(worker.audit().extracted, frozenset({"f0001", "f0002"}))
        self.assertNotIn(canonical, tool_content(model.starts[-1][1]))
        self.assertEqual([page.info.title for page in worker._pages.values() if page.info.category == "entities"], [canonical])
        self.assertIn("复核货件重量".encode(), b"\n".join(self._snapshot().values()))

    async def test_legacy_review_signal_retries_and_fails_without_successful_batch(self) -> None:
        prepared = self._prepare("远川制造披露试运行记录。")

        def analyze(part: dict[str, Any]) -> Script:
            yield from model.matching_page(_SUBJECT)
            yield (("finish", {"result": {"invalid_existing": True}}),)

        model = _RecoveryFixture(analyze=analyze)
        loop = ToolLoop(model)
        worker = LegacyKnowledgeWorker(loop, prepared, self.raw, self.wiki, self._emit)
        result = await BuildGraph(loop).run(prepared, worker, self._emit, Event())

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.analyzed, ())
        self.assertEqual([role for role, _ in model.starts], ["extractor", "analyzer", "analyzer"])
        self.assertNotEqual(model.requests[-1].tools, (record_batch_definition(),))
        self.assertFalse(any(event.agent == "organizer" for event in self.events))
        self.assertGreaterEqual(len(result.failures), 1)
        failure = result.failures[0]
        self.assertIn("已有事实与依据不符，停止发布", failure)
        rejected = next(event.message for event in self.events if event.tool == "finish" and event.agent == "analyzer")
        self.assertRegex(rejected, r"拒绝 · 模型第 \d+ 轮")
        self.assertNotIn(_PRIVATE, repr(self.events) + repr(result.failures))

    async def test_graph_retains_native_review_conflict_when_diagnostic_callback_fails(self) -> None:
        prepared = self._prepare("远川制造披露试运行记录。")
        callback_failures: list[Progress] = []

        def analyze(part: dict[str, Any]) -> Script:
            yield from model.matching_page(_SUBJECT)
            yield (("finish", {"result": {"invalid_existing": True}}),)

        async def emit(event: Progress) -> None:
            if event.tool == "finish" and event.agent == "analyzer" and not callback_failures:
                callback_failures.append(event)
                raise RuntimeFailure("TOOL_ERROR")
            await self._emit(event)

        model = _RecoveryFixture(analyze=analyze)
        loop = ToolLoop(model)
        worker = LegacyKnowledgeWorker(loop, prepared, self.raw, self.wiki, emit)
        result = await BuildGraph(loop).run(prepared, worker, emit, Event())

        failed_callback, = callback_failures
        self.assertIn("已有事实与依据不符", failed_callback.message)
        self.assertEqual([role for role, _ in model.starts], ["extractor", "analyzer", "analyzer"])
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.analyzed, ())
        self.assertFalse(any(event.agent == "organizer" for event in self.events))
        self.assertIn("已有事实与依据不符，停止发布", result.failures[0])

    async def test_graph_keeps_review_writes_but_blocks_publish_after_invalid_fact(self) -> None:
        prepared = self._prepare("这些合成主体披露了试运行记录。")
        titles = tuple(f"合成主体{index}" for index in range(1, 22))
        snapshots: list[dict[Path, bytes]] = []

        def analyze(part: dict[str, Any]) -> Script:
            page = yield from model.matching_page(titles[-1])
            yield from model.write_and_read(model._edit(page["page_id"], model._fact(_PRIVATE, part["citations"])))
            yield (("register_issue", {"fragment_id": part["fragment_id"], "question": _PRIVATE,
                                        "needed": "复测披露", "citations": part["citations"]}),)
            self.assertIn(_PRIVATE.encode(), b"\n".join(self._snapshot().values()))
            snapshots.append(self._snapshot())
            yield (("read_lines", {"scope": "wiki", "target": page["page_id"], "start": 0, "end": 1}),
                   ("finish", {"result": {"invalid_existing": True}}))

        model = _RecoveryFixture(analyze=analyze, titles=titles)
        loop = ToolLoop(model)
        worker = LegacyKnowledgeWorker(loop, prepared, self.raw, self.wiki, self._emit)
        with self.assertLogs("backend.wiki.runtime.loop", level="INFO") as logs:
            result = await BuildGraph(loop).run(prepared, worker, self._emit, Event())

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.analyzed, ())
        self.assertEqual([role for role, _ in model.starts], ["extractor", "analyzer", "analyzer"])
        catalog = [event for event in self.events if event.agent == "analyzer" and event.tool == "list_pages"]
        self.assertGreater(len(catalog), 1)
        self.assertTrue(any(event.tool == "edit_page" and event.agent == "analyzer" and "成功" in event.message
                            for event in self.events))
        self.assertTrue(any(event.tool == "register_issue" and "成功" in event.message for event in self.events))
        self.assertTrue(any(event.tool == "read_lines" and "拒绝" in event.message for event in self.events))
        self.assertTrue(any(event.tool == "finish" and "已有事实与依据不符" in event.message for event in self.events))
        self.assertFalse(any(event.agent == "organizer" for event in self.events))
        self.assertGreaterEqual(len(result.failures), 1)
        failure = result.failures[0]
        self.assertIn("已有事实与依据不符，停止发布", failure)
        self.assertEqual(self._snapshot(), snapshots[-1])
        self.assertIn(_PRIVATE, str(worker.audit().issues))
        for private in (_PRIVATE, _PRIVATE_ID):
            self.assertNotIn(private, repr(self.events) + repr(result.failures) + "\n".join(logs.output))

    async def test_graph_emits_safe_diagnostics_and_reports_only_the_unrecovered_failure(self) -> None:
        prepared = self._prepare("远川制造披露试运行记录。")
        rejected_edits: list[dict[str, Any]] = []

        def extract(task: dict[str, Any], part: dict[str, Any]) -> Script:
            evidence = part["citations"]
            if task["本次尝试"] == 1:
                bad_arguments = {"category": None, "cursor": None, f"../{_PRIVATE}": _PRIVATE}
                bad, = yield (("list_pages", bad_arguments),)
                self.assertFalse(bad["ok"])
                yield model.interrupted_finish()
            else:
                yield from model.create("yuanchuan", _SUBJECT, "披露试运行记录。", evidence)
                invalid = model._write("linyuan", _PARTNER,
                                       model._fact(f"![{_PRIVATE}](https://invalid.example/)", evidence))
                for _ in range(3):
                    rejected, = yield (invalid,)
                    rejected_edits.append(rejected)
                raise ConnectionError("合成传输中断")

        model = _RecoveryFixture(extract=extract)
        loop = ToolLoop(model)
        worker = LegacyKnowledgeWorker(loop, prepared, self.raw, self.wiki, self._emit)
        result = await BuildGraph(loop).run(prepared, worker, self._emit, Event())
        self.assertEqual(result.status, "failed")
        self.assertEqual([role for role, _ in model.starts], ["extractor", "extractor"])
        self.assertEqual(worker.audit().extracted, frozenset())
        saved, = (self.wiki / "entities").iterdir()
        self.assertIn("披露试运行记录", saved.read_text(encoding="utf-8"))
        first, final = (event.message for event in self.events if "执行失败" in event.message)
        self.assertIn("结束工具不在本轮的最后一项", first)
        self.assertIn("模型响应异常或连接中断", final)
        self.assertEqual([item["code"] for item in rejected_edits], ["INVALID_ARGUMENT"] * 3)
        for item in rejected_edits:
            self.assertFalse(item["ok"])
            self.assertIn("检测到外链、图片或嵌入标记", item["message"])
            self.assertNotIn(_PRIVATE, item["message"])
        self.assertEqual(result.failures, (final,))
        retry = model.starts[-1][1]
        self.assertIn(retry["上次中止原因"], first)
        self.assertIn("重新读取规范、本批正文和相关页", retry["补跑指引"])
        self.assertNotIn(_PRIVATE, repr(first) + repr(final) + repr(retry) + repr(self.events))
