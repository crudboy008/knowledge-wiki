"""建库 25 解疑工具的本机反例。"""

import json
import re
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock, patch

from backend.wiki.application.build_ports import Progress
from backend.wiki.application.build_records import recording
from backend.wiki.domain.materials import SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.runtime import schema
from backend.wiki.runtime.archive import PhysicalRequest, current_request
from backend.wiki.runtime.build_files import _question_line, _read_questions, execute_file
from backend.wiki.runtime.files import (
    Evidence, FileTools, Issue, LookupReceipt, PageInfo, PageSnapshot, ResolutionFailure, RuntimeContext, Span, StaleRevision,
)
from backend.wiki.runtime.knowledge import KnowledgeWorker, _SharedAttempt
from backend.wiki.runtime.knowledge_editor import KnowledgeEditor
from backend.wiki.runtime.knowledge_pages import initial_pages
from backend.wiki.runtime.context_budget import Window
from backend.wiki.runtime.loop import Budget, ToolLoop
from backend.wiki.runtime.protocol import JsonObject, ModelReply, ModelRequest, RuntimeFailure, ToolCall
from backend.wiki.runtime.restore_resolved import ResolutionReplay


class Kw25ResolutionTests(TestCase):
    def test_long_frozen_question_can_be_read_with_a_byte_limit(self) -> None:
        question = Issue("q1", "fixture", "f1", "d1", "b1", "extractor", '核对"\\🧾' * 20_000, (), "附件")
        tools = Mock(spec=FileTools)
        tools.context = Mock(role="resolver")
        tools.public_build = True
        tools._lookups = {}
        tools._sent_lookups = set()
        tools._read_room = 4096
        tools._question_reads = {}
        tools._question_segments = {}
        tools._question_pending = {}
        tools._acknowledged_issues = set()
        tools._viewed_issues = {}
        tools._shared = Mock()
        result = _read_questions(tools, [question], "wiki/open_questions/questions-d1.md", Span(1, 1), 1)
        segment, lines = result.data["question_segment"], result.data["lines"]
        assert isinstance(segment, dict) and isinstance(lines, list) and isinstance(lines[0], str)
        self.assertEqual(segment["issue_id"], question.id)
        self.assertTrue(_question_line(question).startswith(lines[0]))
        self.assertNotIn(question.id, tools._acknowledged_issues)

    def test_relocated_lookup_keeps_scope_and_requires_unchanged_context(self) -> None:
        from backend.wiki.runtime.resolution_receipts import anchor_read, relocate_read

        original = PageSnapshot(PageInfo("star", "entities", "合成登记"),
                                ("# 合成登记", "## 甲类", "- 九时开放 [c1]", "## 乙类"),
                                (Evidence("c1", Span(3, 3)),))
        receipt = LookupReceipt("wiki", target="star", span=Span(3, 3), citations=frozenset({"c1"}),
                                lines=(original.lines[2],), revision=1)
        anchor = anchor_read(receipt, original.lines, original.evidence)
        moved = replace(original, lines=(original.lines[0], "\n", *original.lines[1:]),
                        evidence=(Evidence("c1", Span(4, 4)),))
        self.assertEqual(relocate_read(anchor, moved.lines, moved.evidence, 2).span, Span(4, 4))
        for lines, citations in (
            ((original.lines[0], "## 乙类", *original.lines[2:]), original.evidence),
            ((original.lines[0], original.lines[1], "- 十时开放 [c1]", original.lines[3]), original.evidence),
            (original.lines, (Evidence("c2", Span(3, 3)),)),
            ((*original.lines[:3], original.lines[2], original.lines[-1]),
             (*original.evidence, Evidence("c1", Span(4, 4)))),
        ):
            with self.subTest(lines=lines), self.assertRaises(ResolutionFailure):
                relocate_read(anchor, lines, citations, 2)

    def test_zero_search_requires_completed_knowledge_and_raw_coverage(self) -> None:
        from backend.wiki.runtime.resolution_receipts import search_receipt, verify_missing

        knowledge = search_receipt("wiki", "登记附件", "wiki", 0, None, [], ("wiki/entities/star.md",))
        raw = search_receipt("raw", "登记附件", "batches", 0, None, [], ("batches/b0001/d0001.txt",))
        verify_missing((knowledge, raw))
        verify_missing((knowledge, knowledge, raw, raw))
        verify_missing((knowledge, replace(raw, results=(("d0001", 5),))))
        first = replace(raw, next_offset=1, results=(("d0001", 5),))
        second = replace(raw, offset=1, results=(("d0001", 6),))
        verify_missing((knowledge, first, first, second))
        for receipts in ((knowledge,), (knowledge, replace(raw, next_offset=20)),
                         (knowledge, replace(raw, coverage=())), (knowledge, first, replace(second, offset=2)),
                         (knowledge, first, replace(second, query="登记批复")),
                         (knowledge, raw, first, second)):
            with self.subTest(receipts=receipts), self.assertRaises(ResolutionFailure):
                verify_missing(receipts)

    def test_search_recheck_keeps_matches_with_the_same_scope_only(self) -> None:
        from backend.wiki.runtime.resolution_receipts import content_version, recheck_search, search_receipt, search_signature

        path = "wiki/entities/star.md"
        original = ("# 合成登记", "## 甲类", "- 九时登记 [c1]", "## 乙类", "- 另一个主题")
        query = re.compile("九时登记")
        receipt = search_receipt("wiki", query.pattern, path, 0, None, [("star", 3)], (path,), literal=True,
                                 versions=((path, content_version(original)),),
                                 signatures=((path, search_signature(original, query)),))
        moved = (original[0], "- 独立说明", *original[1:])
        recheck_search(receipt, (path,), lambda _: moved, verify_contents=True)
        for changed in ((original[0], "## 仅乙类", *original[2:]),
                        (*original[:2], "- 九时登记时须另行审核 [c1]", *original[3:])):
            with self.assertRaises(ResolutionFailure):
                recheck_search(receipt, (path,), lambda _: changed, verify_contents=True)

    def test_segmented_disposition_is_atomic_and_bound_to_current_revision(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        raw = root / "text"
        raw.mkdir()
        source = prepare_document("d0001", SourceInput("合成登记.txt", "已登记。".encode(), simulated=True))
        (raw / "d0001.txt").write_bytes(source.text.encode())
        run = prepare_batches("fixture", (source,))

        async def emit(_: Progress) -> None:
            pass

        worker = KnowledgeWorker(ToolLoop(Mock()), run, raw, root / "wiki", emit)
        worker._files.initialize()
        doc, = worker._documents
        fragment, = doc.fragments
        original = Issue("q1", run.run_id, fragment.id, doc.id, fragment.batch_id, "extractor", '登记"\\🧾？' * 2400, (), "附件")
        pages = initial_pages()
        index = pages["_index"]
        pages["_index"] = replace(index, lines=(*index.lines, *(f"- 合成重复背景 {number}" for number in range(25))))
        worker._commit(pages, {original.id: original}, "初始化合成候选")
        question_file = "wiki/open_questions/questions-d0001.md"

        def open_tools() -> FileTools:
            shared = _SharedAttempt(worker)
            shared.resolving = True
            pages = shared.pages()
            editor = KnowledgeEditor(tuple(page.info for page in pages), {doc.id: source.source.display_name}, {})
            tools = FileTools(RuntimeContext("resolver", run.run_id, True), raw_root=raw, wiki_root=worker._files.root,
                              documents=(doc,), pages=pages, editor=editor, issues=(worker._issues[original.id],),
                              selected_issues=frozenset({original.id}), shared=shared, public_build=True)
            tools.resolver_pages = shared.resolver_pages
            tools.submit_resolution = shared.submit_resolution
            tools.begin()
            return tools

        def read_question(tools: FileTools) -> tuple[str, str]:
            parts: list[str] = []
            offset: int | None = None
            tools.set_read_room(4096)
            while True:
                result = execute_file(tools, schema.BuildRead(file_path=question_file, view_range=[1, 1],
                                                              question_offset=offset), lambda: None).data
                segment = cast(JsonObject, result["question_segment"])
                current, = cast(list[str], result["lines"])
                parts.append(current)
                offset = cast(int | None, segment["next_offset"])
                if offset is None:
                    tools.begin_response()
                    return "".join(parts), cast(str, segment["revision"])

        tools = open_tools()
        old, revision = read_question(tools)
        self.assertEqual(old, _question_line(original))
        events: list[tuple[str, dict[str, Any]]] = []
        replay = ResolutionReplay(run)
        with recording(lambda label, event: events.append((label, event))):
            for number, (call_id, path, query) in enumerate((
                ("prior-broad", "wiki", "重复背景"),
                ("wiki-proof", "wiki", "未提供的登记批复"),
                ("raw-proof", "batches", "未提供的登记批复"),
            ), 1):
                tools.set_call_id(call_id)
                looked = execute_file(tools, schema.BuildGrep(pattern=query, path=path), lambda: None)
                if call_id == "prior-broad":
                    self.assertIsNotNone(looked.data["cursor"])
                else:
                    self.assertEqual(looked.data["hits"], [])
                label, event = events[-1]
                self.assertEqual(label, "通用文件核验")
                replay.prepare(event, worker._pages, worker._revisions)
                replay.confirm({"tool": "grep", "call_id": call_id, "round": number,
                                "result": {"data": looked.data}})
        replay.sent_feedback({"call_ids": ["prior-broad", "wiki-proof", "raw-proof"], "round": 4})
        tools.begin_response()
        incomplete = schema.ResolveIssue(issue_id=original.id, outcome="unresolvable", reason="查证说明", needed="登记批复",
                                         target=None, calls=["prior-broad", "wiki-proof", "raw-proof"], citations=[])
        with self.assertRaises(ResolutionFailure):
            tools._resolution_locations(incomplete, current_revision=True)
        index = worker._pages["_index"]
        unchanged_search = replace(index, lines=(*index.lines, "- 合成目录说明，另附更新时间"))
        changed_search = replace(index, lines=(*index.lines, "- 未提供的登记批复后来列入目录"))
        worker._commit({"_index": changed_search}, {}, "新增原查询会命中的候选正文")
        tools._refresh()
        with self.assertRaises(ResolutionFailure):
            tools._current_lookup(tools._lookups["wiki-proof"])
        worker._commit({"_index": unchanged_search}, {}, "改变与登记批复检索无关的段落")
        new = old.replace("状态：待解决", "状态：当前资料不足", 1) + (
            " | 说明：查过授权知识和原件，均未找到登记批复 | 待补：登记批复 | 查读：wiki-proof、raw-proof"
        )
        split = len(old) // 2
        first = schema.BuildEdit(file_path=question_file, old_string=old[:split], new_string=new[:split],
                                 question_part=schema.QuestionEditPart(issue_id=original.id, line=1, revision=revision,
                                                                      old_offset=0, new_offset=0))
        second = schema.BuildEdit(file_path=question_file, old_string=old[split:], new_string=new[split:],
                                  question_part=schema.QuestionEditPart(issue_id=original.id, line=1, revision=revision,
                                                                       old_offset=split, new_offset=split, final=True))
        execute_file(tools, first, lambda: None)
        self.assertEqual(worker._issues[original.id], original)
        other = open_tools()
        read_question(other)
        with self.assertRaises(StaleRevision):
            execute_file(other, second, lambda: None)
        worker._commit({}, {original.id: replace(original, needed="修订后补件")}, "改变合成疑问修订")
        with self.assertRaises(StaleRevision):
            execute_file(tools, second, lambda: None)
        worker._commit({}, {original.id: original}, "复原合成疑问正文")
        with self.assertRaises(StaleRevision):
            execute_file(tools, second, lambda: None)
        same, new_revision = read_question(tools)
        self.assertEqual(same, old)
        self.assertNotEqual(new_revision, revision)
        assert first.question_part is not None and second.question_part is not None
        first = first.model_copy(update={"question_part": first.question_part.model_copy(update={"revision": new_revision})})
        second = second.model_copy(update={"question_part": second.question_part.model_copy(update={"revision": new_revision})})
        execute_file(tools, first, lambda: None)
        token = current_request.set(PhysicalRequest(4, 1))
        try:
            with recording(lambda label, event: events.append((label, event))):
                completed = execute_file(tools, second, lambda: None)
        finally:
            current_request.reset(token)
        self.assertTrue(completed.data["assembled_question"])
        current = worker._issues[original.id]
        self.assertEqual(current.question, original.question)
        self.assertEqual(current.resolution_needed, "登记批复")
        self.assertEqual(current.outcome, "unresolvable")
        submission, = (event for label, event in events if label == "解疑逐问提交")
        self.assertEqual(replay.verify(submission, original, worker._pages, worker._revisions), current)
        with self.assertRaises(ResolutionFailure):
            replay.verify(submission, original, {**worker._pages, "_index": changed_search}, worker._revisions)
        with self.assertRaises(ResolutionFailure):
            replay.verify(submission, original, {key: value for key, value in worker._pages.items() if key != "_index"},
                          worker._revisions)
        sent = replay.sent.pop("raw-proof")
        with self.assertRaises(ValueError):
            replay.verify(submission, original, worker._pages, worker._revisions)
        replay.sent["raw-proof"] = sent
        replacement = {**submission["proofs"][0], "coverage": []}
        with self.assertRaises(ValueError):
            replay.verify({**submission, "proofs": [replacement, submission["proofs"][1]]},
                          original, worker._pages, worker._revisions)
        with self.assertRaises(StaleRevision):
            execute_file(tools, second, lambda: None)
        self.assertEqual(worker._issues[original.id], current)


class ResolutionLoopTests(IsolatedAsyncioTestCase):
    async def test_early_finish_and_four_stalled_rounds_survive_context_rebuild(self) -> None:
        from backend.tests.test_knowledge_shared import SharedKnowledgeTest

        fixture = SharedKnowledgeTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        question = Issue("pending", "fixture", "f1", "d1", "b0001", "extractor", "登记附件在哪？", (), "附件")
        fixture.worker._issues[question.id] = question
        with patch.object(FileTools, "begin"):
            _, files = fixture.open("resolver", public_build=True)
        inputs: list[ModelRequest] = []

        class Offline:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                if not request.tools:
                    yield ModelReply(content="仍待查登记附件")
                    return
                inputs.append(request)
                index = len(inputs)
                if index > 5:
                    raise RuntimeFailure("CHANNEL_STOPPED")
                name = "finish" if index == 1 else "grep"
                arguments = ({"result": {"resolved": 0, "unresolvable": 0, "still_open": 1}} if index == 1
                             else {"pattern": "尚未取得的登记附件", "path": "wiki"})
                yield ModelReply(content="已查合成摘要" * 1800, calls=(
                    ToolCall(f"call-{index}", name, json.dumps(arguments, ensure_ascii=False)),
                ))

        with self.assertRaises(RuntimeFailure) as caught:
            await ToolLoop(Offline(), budget=Budget(window=Window(28000, 512, 1024, 1024))).run_tools(
                files, system="规则", task="本轮查证")
        self.assertEqual(caught.exception.code, "CHANNEL_STOPPED")
        self.assertEqual(len(inputs), 6)
        self.assertTrue(any("程序核实进度" in str(request.messages) for request in inputs))
        self.assertEqual(fixture.worker._issues[question.id], question)
