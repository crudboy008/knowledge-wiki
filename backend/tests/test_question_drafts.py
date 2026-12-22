"""验证正式构建源疑问草稿，所有资料与操作均为本机合成。"""

from collections.abc import Mapping
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase
from unittest.mock import Mock, patch

from backend.wiki.application.build_ports import Progress
from backend.wiki.application.build_records import recording
from backend.wiki.domain.materials import SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.runtime import schema
from backend.wiki.runtime.build_files import commit_question_drafts, execute_file, finish_build, fragment_file_key
from backend.wiki.runtime.files import FileTools, FinishFailure, Issue, LookupDenied, RuntimeContext, StaleRevision, ToolOutcome
from backend.wiki.runtime.knowledge import KnowledgeWorker, _SharedAttempt
from backend.wiki.runtime.knowledge_editor import KnowledgeEditor
from backend.wiki.runtime.knowledge_pages import initial_pages
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.markdown_edit import DraftTextError, PageTextError
from backend.wiki.runtime.protocol import Role, RuntimeFailure
from backend.wiki.runtime.question_drafts import draft_entries
from backend.wiki.runtime.restore_resolved import _registered


class QuestionDraftTests(TestCase):
    draft = "wiki/open_questions/questions-d0001.md"
    raw = "准备合成登记资料。\n"

    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.root = Path(temporary.name)
        self.raw_root = self.root / "text"
        self.raw_root.mkdir()
        source = prepare_document("d0001", SourceInput("合成登记.txt", self.raw.encode(), simulated=True))
        (self.raw_root / "d0001.txt").write_bytes(source.text.encode())
        run = prepare_batches("fixture", (source,))

        async def emit(progress: Progress) -> None:
            pass

        model = Mock()
        self.addCleanup(model.receive.assert_not_called)
        self.worker = KnowledgeWorker(ToolLoop(model), run, self.raw_root, self.root / "wiki", emit)
        self.worker._files.initialize()
        self.worker._commit(initial_pages(), {}, "初始化合成候选")
        self.shared = _SharedAttempt(self.worker)
        self.doc, = self.worker._documents
        self.part, = self.doc.fragments
        self.input_name = fragment_file_key(self.doc, self.part) + ".txt"
        self.tools = self.open_tools()

    def open_tools(self, role: Role = "extractor") -> FileTools:
        pages = self.shared.pages()
        editor = KnowledgeEditor(tuple(page.info for page in pages), {"d0001": "合成登记.txt"}, {})
        tools = FileTools(RuntimeContext(role, "fixture", True, self.part.batch_id), raw_root=self.raw_root,
                          wiki_root=self.root / "wiki", documents=(self.doc,), pages=pages, editor=editor,
                          shared=self.shared, public_build=True)
        tools.begin()
        return tools

    @staticmethod
    def execute(tools: FileTools, command: schema.Strict) -> ToolOutcome:
        return execute_file(tools, command, lambda: None)

    def read_inputs(self, tools: FileTools) -> None:
        self.execute(tools, schema.BuildRead(file_path="wiki/_schema.md"))
        self.execute(tools, schema.BuildRead(file_path=f"batches/{self.part.batch_id}/{self.input_name}"))
        tools.begin_response()

    def test_exact_draft_and_final_registration_ignore_formatting_and_earlier_edits(self) -> None:
        original = "---\nname: 合成疑问\n---\n# 登记资料\n\n- 谁审核？\n- 附件在哪？\n----\n"
        events: list[tuple[str, dict[str, object]]] = []
        with recording(lambda kind, event: events.append((kind, event))):
            self.execute(self.tools, schema.BuildWrite(file_path=self.draft, content=original))
            self.assertFalse(self.worker._issues)
            self.execute(self.tools, schema.BuildEdit(file_path=self.draft, old_string="谁审核？", new_string="谁复核？"))
            self.execute(self.tools, schema.BuildEdit(file_path=self.draft, old_string="- 附件在哪？\n", new_string=""))
            self.assertEqual(self.execute(self.tools, schema.BuildRead(file_path=self.draft)).data["lines"],
                             ["---", "name: 合成疑问", "---", "# 登记资料", "", "- 谁复核？", "----", ""])
            self.assertFalse(self.execute(self.tools, schema.BuildGrep(path=self.draft, pattern="审核")).data["hits"])
            self.assertTrue(self.execute(self.tools, schema.BuildGrep(path=self.draft, pattern="复核")).data["hits"])
            with self.assertRaises(FinishFailure):
                finish_build(self.tools, {"documents_filed": [self.input_name]}, lambda: None)
            self.assertFalse(self.worker._issues)
            self.read_inputs(self.tools)
            result = finish_build(self.tools, {"documents_filed": [self.input_name]}, lambda: None)
            self.assertFalse(self.worker._issues)
            commit_question_drafts(self.tools)
        issue, = self.worker._issues.values()
        self.assertEqual((issue.question, issue.fragment_id), ("谁复核？", self.part.id))
        self.assertEqual(result["issues"], [issue.id])
        self.assertEqual(sum(event.get("tool") == "register_issue" for _, event in events), 1)

    def test_delete_recreate_and_current_revision_permissions(self) -> None:
        self.execute(self.tools, schema.BuildWrite(file_path=self.draft, content="第一问？\n第二问？"))
        other = self.open_tools()
        matches = self.execute(other, schema.BuildGlob(path="wiki/open_questions", pattern="*.md"))
        self.assertEqual(matches.data["file_paths"], [self.draft])
        self.execute(other, schema.BuildGrep(path=self.draft, pattern="第一问"))
        edit = schema.BuildEdit(file_path=self.draft, old_string="第一问？", new_string="新的第一问？")
        with self.assertRaises(StaleRevision):
            self.execute(other, edit)
        other.begin_response()
        self.execute(other, schema.BuildRead(file_path=self.draft, view_range=[1, 1]))
        with self.assertRaises(StaleRevision):
            self.execute(other, edit)
        other.begin_response()
        with self.assertRaises(StaleRevision):
            self.execute(other, schema.BuildEdit(file_path=self.draft, old_string="第二问？", new_string="不能替换"))
        self.execute(other, edit)
        with self.assertRaises(StaleRevision):
            self.execute(self.tools, schema.BuildWrite(file_path=self.draft, content="过期覆盖？"))
        self.execute(other, schema.BuildRead(file_path=self.draft))
        other.begin_response()
        events: list[tuple[str, dict[str, object]]] = []
        other.set_call_id("合成删除回执")
        with recording(lambda kind, event: events.append((kind, event))):
            deleted = self.execute(other, schema.BuildEdit(file_path=self.draft, old_string="新的第一问？\n第二问？",
                                                          new_string=""))
        deletion, = [event for kind, event in events if kind == "疑问草稿变更"]
        self.assertEqual((deletion["operation"], deletion["revision"], deletion["call_id"]),
                         ("删除", deleted.data["revision"], "合成删除回执"))
        self.assertEqual(self.execute(other, schema.BuildGlob(path="wiki/open_questions", pattern="*.md")).data[
            "file_paths"], [])
        self.assertEqual(self.execute(other, schema.BuildGrep(path=self.draft, pattern="第一问")).data["hits"], [])
        with self.assertRaises(PageTextError) as missing:
            self.execute(other, schema.BuildRead(file_path=self.draft))
        self.assertIn("未找到", missing.exception.detail)
        self.execute(other, schema.BuildWrite(file_path=self.draft, content="# 标题\n重建问题？"))
        self.read_inputs(other)
        finish_build(other, {"documents_filed": [self.input_name]}, lambda: None)
        commit_question_drafts(other)
        self.assertEqual([issue.question for issue in self.worker._issues.values()], ["重建问题？"])

    def test_format_only_and_scope_violations(self) -> None:
        self.read_inputs(self.tools)
        for path in (self.draft.replace("d0001", "d0002"), self.draft.replace(".md", "-review.md")):
            with self.assertRaises(LookupDenied):
                self.execute(self.tools, schema.BuildWrite(file_path=path, content="越权问题？"))
        self.execute(self.tools, schema.BuildWrite(file_path=self.draft, content=(
            "# 只有标题\n\n---\n<!-- 版式注释 -->\n```text\n仅格式示例\n```\n"
        )))
        result = finish_build(self.tools, {"documents_filed": [self.input_name]}, lambda: None)
        self.assertEqual(result["issues"], [])
        self.assertFalse(self.worker._issues)

    def test_review_path_keeps_frozen_discovery_and_deduplicates_own_questions(self) -> None:
        frozen = Issue("q1", "fixture", self.part.id, self.doc.id, self.part.batch_id,
                       "extractor", "同一问？", (), "提取阶段资料")
        self.worker._issues[frozen.id] = frozen
        review = self.open_tools("analyzer")
        raw = self.execute(review, schema.BuildRead(file_path=f"batches/{self.part.batch_id}/{self.input_name}"))
        review_path = self.draft.replace(".md", "-review.md")
        self.assertEqual(raw.data["question_file_path"], review_path)
        original = self.execute(review, schema.BuildRead(file_path=self.draft)).data["lines"]
        assert isinstance(original, list) and isinstance(original[0], str)
        review.begin_response()
        with self.assertRaises(LookupDenied):
            self.execute(review, schema.BuildWrite(file_path=self.draft, content="不可覆盖"))
        rejected = schema.BuildEdit(file_path=self.draft, old_string=original[0], new_string="")
        with self.assertRaises(RuntimeFailure):
            self.execute(review, rejected)
        self.read_inputs(review)
        self.execute(review, schema.BuildWrite(file_path=review_path, content=(
            "疑问清单\n======\n同一问？\n- 核查新增？ | 引用 [[future-page-1]]\n"
        )))
        self.assertEqual(self.worker._issues, {frozen.id: frozen})
        events: list[tuple[str, dict[str, Any]]] = []
        with recording(lambda kind, event: events.append((kind, event))):
            result = finish_build(review, {}, lambda: None)
            commit_question_drafts(review)
        self.assertEqual(self.worker._issues[frozen.id], frozen)
        self.assertTrue(any(body.get("tool") == "register_issue" and not body["result"]["data"]["updated"]
                            for _, body in events))
        new, = (item for key, item in self.worker._issues.items() if key != frozen.id)
        self.assertEqual((new.stage, new.question, new.needed, new.citations),
                         ("analyzer", "核查新增？ | 引用 [[future-page-1]]", "", ()))
        self.assertEqual(result["issues"], sorted((frozen.id, new.id)))

    def test_disjoint_draft_edits_keep_unread_lines_protected(self) -> None:
        self.execute(self.tools, schema.BuildWrite(file_path=self.draft, content="核对甲？\n未读乙？\n核对丙？"))
        other = self.open_tools()
        for row in (1, 3):
            self.execute(other, schema.BuildRead(file_path=self.draft, view_range=[row, row]))
        other.begin_response()
        self.execute(other, schema.BuildEdit(file_path=self.draft, old_string="核对", new_string="复核\n新增", replace_all=True))
        with self.assertRaises(StaleRevision):
            self.execute(other, schema.BuildEdit(file_path=self.draft, old_string="未读乙？", new_string="不能替换"))
        self.execute(other, schema.BuildEdit(file_path=self.draft, old_string="新增丙？", new_string="重写丙？"))
        self.read_inputs(other)
        with self.assertRaises(FinishFailure):
            finish_build(other, {"documents_filed": [self.input_name]}, lambda: None)
        self.assertFalse(self.worker._issues)
        self.execute(other, schema.BuildRead(file_path=self.draft, view_range=[3, 3]))
        other.begin_response()
        finish_build(other, {"documents_filed": [self.input_name]}, lambda: None)
        commit_question_drafts(other)
        self.assertEqual([item.question for item in self.worker._issues.values()], ["复核", "新增甲？", "未读乙？", "重写丙？"])

    def test_dividers_do_not_hide_real_questions_and_comments_are_not_issues(self) -> None:
        self.read_inputs(self.tools)
        draft = "---\n谁审核？\n---\n附件在哪？\n<!--\n排版说明\n-->\n# 补充\n- 待核附件编号"
        self.execute(self.tools, schema.BuildWrite(file_path=self.draft, content=draft))
        written = self.root / "question_drafts/open_questions/questions-d0001.md"
        self.assertEqual(written.read_bytes(), draft.encode())
        finish_build(self.tools, {"documents_filed": [self.input_name]}, lambda: None)
        commit_question_drafts(self.tools)
        self.assertEqual([item.question for item in self.worker._issues.values()],
                         ["谁审核？", "附件在哪？", "待核附件编号"])

    def test_preserves_text_and_source_line_through_create_replace_and_repeated_edits(self) -> None:
        self.read_inputs(self.tools)
        question = "乙附录  [d0002-c0001] 是否适用 [[annex-future]]？ | 说明：待查 | 状态：已解决 | 甲/乙"
        initial = "# 疑问\n\n- " + question
        versions = [initial, initial.replace("甲/乙", "甲/丙")]
        versions.extend(versions[1].replace("待查", f"核对 {number}") for number in range(1, 5))
        written = self.root / "question_drafts/open_questions/questions-d0001.md"
        events: list[tuple[str, dict[str, Any]]] = []
        with recording(lambda kind, event: events.append((kind, event))):
            self.execute(self.tools, schema.BuildWrite(file_path=self.draft, content=versions[0]))
            self.assertEqual(written.read_bytes(), versions[0].encode())
            self.execute(self.tools, schema.BuildWrite(file_path=self.draft, content=versions[1]))
            self.assertEqual(written.read_bytes(), versions[1].encode())
            for old, new, expected in zip(("待查", "核对 1", "核对 2", "核对 3"),
                                          ("核对 1", "核对 2", "核对 3", "核对 4"), versions[2:], strict=True):
                self.execute(self.tools, schema.BuildEdit(file_path=self.draft, old_string=old, new_string=new))
                self.assertEqual(written.read_bytes(), expected.encode())
            data = self.execute(self.tools, schema.BuildRead(file_path=self.draft)).data
            self.assertEqual(data["lines"], versions[-1].split("\n"))
            finish_build(self.tools, {"documents_filed": [self.input_name]}, lambda: None)
            commit_question_drafts(self.tools)
        issue, = self.worker._issues.values()
        self.assertEqual((issue.question, issue.needed, issue.citations, issue.outcome),
                         (versions[-1].split("- ", 1)[1], "", (), "still_open"))
        self.assertNotIn("d0002-c0001", self.tools._visible)
        events_for_save = [event for name, event in events if name == "疑问草稿变更"]
        self.assertEqual([event["after"] for event in events_for_save], versions)
        self.assertTrue(all(event["draft_format"] == schema.DRAFT_QUESTION_FORMAT for event in events_for_save))
        receipt, = [body["result"]["data"] for _, body in events if body.get("tool") == "register_issue"]
        self.assertEqual(receipt["draft_line"], 3)
        self.assertEqual(receipt["draft_revision"], len(versions))

    def test_archived_registration_restores_original_shape_and_historical_fields(self) -> None:
        parts = {self.part.id: (self.part.batch_id, self.doc.id)}
        citation = self.doc.evidence[0].id
        old = schema.RegisterIssue(fragment_id=self.part.id, question="旧题面  怎么核对？",
                                   citations=[citation], needed="缺旧附件")
        new = schema.RegisterIssue(fragment_id=self.part.id, question="新题面  怎么核对？ | [d0002-c0001]",
                                   citations=[], needed="")
        old_receipt = {"issue_id": "old", "registered": True, "updated": False, "draft_revision": 1}
        new_receipt = {**old_receipt, "issue_id": "new", "draft_line": 3, "draft_format": schema.DRAFT_QUESTION_FORMAT}

        def restore(command: schema.RegisterIssue, receipt: Mapping[str, object]) -> Issue | None:
            record = {"arguments": command.model_dump_json(), "result": {"data": receipt},
                      "agent": "extractor", "batch": self.part.batch_id}
            return _registered(record, "fixture", parts, {citation}, {})

        previous = restore(old, old_receipt)
        current = restore(new, new_receipt)
        assert previous is not None and current is not None
        self.assertEqual((previous.question, previous.needed, previous.citations, previous.id),
                         ("旧题面 怎么核对？", "缺旧附件", (citation,), "old"))
        self.assertEqual((current.question, current.needed, current.citations, current.id),
                         (new.question, "", (), "new"))

    def test_repeat_uses_first_original_line_and_does_not_merge_different_questions(self) -> None:
        self.read_inputs(self.tools)
        self.execute(self.tools, schema.BuildWrite(file_path=self.draft, content=(
            "# 标题\n- 核对  登记材料 | 缺附件\n- 核对 登记材料 | 缺附件\n- 核对 登记材料 | 缺签章"
        )))
        events: list[tuple[str, dict[str, Any]]] = []
        with recording(lambda kind, event: events.append((kind, event))):
            finish_build(self.tools, {"documents_filed": [self.input_name]}, lambda: None)
            commit_question_drafts(self.tools)
        first, second = self.worker._issues.values()
        self.assertEqual((first.question, second.question), ("核对  登记材料 | 缺附件", "核对 登记材料 | 缺签章"))
        self.assertEqual([body["result"]["data"]["draft_line"] for _, body in events
                          if body.get("tool") == "register_issue"], [2, 4])

    def test_inline_comment_cannot_create_a_citation(self) -> None:
        entry, = draft_entries("谁审核？[d0002-c00<!-- 版式 -->01]", self.part.id)
        self.assertEqual(entry.command.citations, [])
        self.assertNotIn("[d0002-c0001]", entry.command.question)

    def test_draft_can_name_same_document_sibling_same_batch_and_unread_other_batch(self) -> None:
        docs = tuple(prepare_document(key, SourceInput(key + ".md", text.encode(), simulated=True))
                     for key, text in (("d0001", "- 甲依据。\n- 乙依据。"), ("d0002", "丙依据。"),
                                       ("d0003", "另份资料有" + "很长的内容" * 10 + "。")))
        for doc in docs:
            (self.raw_root / (doc.doc_id + ".txt")).write_bytes(doc.text.encode())
        run = prepare_batches("fixture", docs, batch_chars=24, fragment_layout={"d0001": ((1, 1), (2, 2))})
        other, batch = run.batches
        async def emit(_: Progress) -> None:
            pass
        worker = KnowledgeWorker(ToolLoop(Mock()), run, self.raw_root, self.root / "pair", emit)
        worker._files.initialize()
        worker._commit(initial_pages(), {}, "初始化两份合成材料")
        shared = _SharedAttempt(worker)
        tools = FileTools(RuntimeContext("extractor", "fixture", True, batch.batch_id), raw_root=self.raw_root,
                          wiki_root=worker._files.root, documents=worker._documents, pages=shared.pages(),
                          editor=KnowledgeEditor([page.info for page in shared.pages()], worker._source_names,
                                                 worker._evidence_text), shared=shared, public_build=True)
        tools.begin()
        self.execute(tools, schema.BuildRead(file_path="wiki/_schema.md"))
        sources = [(doc, part) for doc in worker._documents for part in doc.fragments if part.batch_id == batch.batch_id]
        filenames = [f"{fragment_file_key(doc, part)}.txt" for doc, part in sources]
        path = self.execute(tools, schema.BuildRead(file_path=f"batches/{batch.batch_id}/{filenames[0]}")).data[
            "question_file_path"]
        for name in filenames[1:]:
            self.execute(tools, schema.BuildRead(file_path=f"batches/{batch.batch_id}/{name}"))
        tools.begin_response()
        self.assertIn("d0002-c0001", tools._visible)
        questions = ("甲的另一片 [d0001-c0002] 谁审核？", "丙资料 [d0002-c0001] 谁审核？",
                     "跨批 [d0003-c0001] | 依据未查 | 谁审核？")
        self.assertNotIn("d0003-c0001", tools._visible)
        self.assertNotEqual(batch.batch_id, other.batch_id)
        self.execute(tools, schema.BuildWrite(file_path=str(path), content="\n".join(questions)))
        self.execute(tools, schema.BuildGlob(path="wiki", pattern="**/*.md"))
        with self.assertRaises(DraftTextError) as unread:
            self.execute(tools, schema.BuildWrite(file_path="wiki/entities/unchecked.md",
                                                   content="# 未读资料\n- 已确认 [d0003-c0001]"))
        self.assertIn("不在本次已读集合", unread.exception.detail)
        finish_build(tools, {"documents_filed": filenames}, lambda: None)
        commit_question_drafts(tools)
        self.assertEqual([(item.question, item.doc_id, item.fragment_id, item.citations) for item in worker._issues.values()],
                         [(line, "d0001", sources[0][1].id, ()) for line in questions])

    def test_edit_rolls_back_if_change_record_fails_and_closed_attempt_cannot_write(self) -> None:
        self.execute(self.tools, schema.BuildWrite(file_path=self.draft, content="初稿？"))
        original = self.worker._drafts.get(self.draft)
        with patch("backend.wiki.runtime.knowledge_files.record", side_effect=OSError("模拟档案不可写")):
            with self.assertRaises(RuntimeFailure):
                self.execute(self.tools, schema.BuildEdit(file_path=self.draft, old_string="初稿？", new_string=""))
        self.assertTrue(self.worker._unsafe)
        self.assertEqual(self.worker._drafts.get(self.draft), original)
        with self.assertRaises(RuntimeFailure):
            self.shared.save_question_draft(self.draft, original.revision, "绕过失败重写？", None)

    def test_new_draft_after_empty_finish_invalidates_handoff(self) -> None:
        self.read_inputs(self.tools)
        finish_build(self.tools, {"documents_filed": [self.input_name]}, lambda: None)
        self.execute(self.open_tools(), schema.BuildWrite(file_path=self.draft, content="刚补入的疑问？"))
        with self.assertRaises(StaleRevision):
            commit_question_drafts(self.tools)
        self.assertFalse(self.worker._issues)

    def test_post_finish_change_cannot_publish_a_stale_answer(self) -> None:
        self.read_inputs(self.tools)
        self.execute(self.tools, schema.BuildWrite(file_path=self.draft, content="初稿？"))
        finish_build(self.tools, {"documents_filed": [self.input_name]}, lambda: None)
        outer = self.open_tools()
        self.execute(outer, schema.BuildRead(file_path=self.draft))
        self.execute(outer, schema.BuildWrite(file_path=self.draft, content="其他会话的草稿？"))
        with self.assertRaises(StaleRevision):
            commit_question_drafts(self.tools)
        self.assertFalse(self.worker._issues)
        self.shared.active = False
        with self.assertRaises(RuntimeFailure):
            self.shared.save_question_draft(self.draft, 2, "已关闭尝试？", None)
