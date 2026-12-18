"""在隔离候选区验证定点编辑失败反馈和现行修订授权。"""

import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import Mock

from backend.wiki.application.build_ports import Progress
from backend.wiki.domain.materials import SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.runtime.build_files import _EditMatchError, current_edit_feedback_revision, execute_file
from backend.wiki.runtime.files import FileTools, Issue, LookupDenied, PageInfo, PageSnapshot, RuntimeContext, ToolOutcome
from backend.wiki.runtime.knowledge import KnowledgeWorker, _SharedAttempt
from backend.wiki.runtime.knowledge_editor import KnowledgeEditor, header
from backend.wiki.runtime.knowledge_pages import candidate_bytes, initial_pages
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.schema import BuildEdit, BuildRead, Strict


class BuildEditFeedbackTests(TestCase):
    path = "wiki/_index.md"
    body = (
        "- 登记核对码 ALPHA [[skill]]",
        "- 历史登记码 BETA [[skill]]",
        "- 独立未读标记 [[skill]]",
        "- 现行登记码 BETA [[skill]]",
    )

    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        root = Path(directory.name)
        source = prepare_document("d0001", SourceInput("合成材料.txt", "登记资料。\n".encode(), simulated=True))
        run = prepare_batches("fixture", (source,))

        async def emit(progress: Progress) -> None:
            pass

        model = Mock()
        self.worker = KnowledgeWorker(ToolLoop(model), run, root / "text", root / "wiki", emit)
        self.worker._files.initialize()
        pages = initial_pages()
        info = PageInfo("_index", "index", "知识索引")
        self.start = len(header(info)) + 1
        pages[info.id] = PageSnapshot(info, (*header(info), *self.body), ())
        self.worker._commit(pages, {}, "初始化合成候选")
        self.tools = self.open_tools()
        self.addCleanup(model.receive.assert_not_called)

    def test_question_spacing_only_points_to_delivered_unchanged_row(self) -> None:
        issue = Issue("q1", "fixture", "f0001", "d0001", "b1", "extractor", "登记在哪？", (), "登记材料")
        self.worker._issues[issue.id] = issue
        path = "wiki/open_questions/questions-d0001.md"
        old = "- " + json.dumps(issue.payload(), ensure_ascii=False)
        edit = BuildEdit(file_path=path, old_string=old, new_string="不应写入")
        with self.assertRaises(_EditMatchError) as unread:
            self.execute(self.tools, edit)
        self.assertNotIn("matches", unread.exception.match_feedback)
        self.execute(self.tools, BuildRead(file_path=path))
        self.tools.begin_response()
        with self.assertRaises(_EditMatchError) as miss:
            self.execute(self.tools, edit)
        original = "- " + json.dumps(issue.payload(), ensure_ascii=False, separators=(",", ":"))
        self.assertEqual(miss.exception.match_feedback["matches"], [{"start": 1, "end": 1, "lines": [original]}])
        self.assertEqual(self.worker._issues[issue.id], issue)
        self.assertEqual(miss.exception.match_revision, current_edit_feedback_revision(self.tools, path))
        self.worker._issues[issue.id] = replace(issue, question="已更新")
        self.assertNotEqual(miss.exception.match_revision, current_edit_feedback_revision(self.tools, path))
        with self.assertRaises(_EditMatchError) as stale:
            self.execute(self.tools, edit)
        self.assertNotIn("matches", stale.exception.match_feedback)

    def open_tools(self) -> FileTools:
        attempt = _SharedAttempt(self.worker)
        pages = attempt.pages()
        editor = KnowledgeEditor(tuple(page.info for page in pages), {}, {})
        files = FileTools(RuntimeContext("organizer", "fixture", True), wiki_root=self.worker._files.root,
                          pages=pages, editor=editor, shared=attempt, public_build=True)
        files.begin()
        return files

    @staticmethod
    def execute(files: FileTools, command: Strict) -> ToolOutcome:
        return execute_file(files, command, lambda: None)

    def read(self, start: int, end: int, *, files: FileTools | None = None) -> ToolOutcome:
        current = files or self.tools
        result = self.execute(current, BuildRead(file_path=self.path, view_range=[start, end]))
        current.begin_response()
        return result

    def edit(self, old: str, new: str, *, files: FileTools | None = None) -> ToolOutcome:
        return self.execute(files or self.tools, BuildEdit(file_path=self.path, old_string=old, new_string=new))

    def rejected(self, old: str) -> _EditMatchError:
        before = self.worker._pages["_index"]
        revision = self.worker._revisions["_index"]
        with self.assertRaises(_EditMatchError) as caught:
            self.edit(old, "校验后的登记码")
        self.assertEqual(self.worker._pages["_index"], before)
        self.assertEqual(self.worker._revisions["_index"], revision)
        self.worker._files.check(candidate_bytes(self.worker._pages))
        return caught.exception

    def test_unique_formatting_difference_returns_current_line_and_exact_retry_can_write(self) -> None:
        self.read(self.start, self.start)
        error = self.rejected("登记核对码  alpha")
        self.assertEqual(error.match_feedback["file_path"], self.path)
        self.assertEqual(error.match_feedback["matches"], [{"start": self.start, "end": self.start, "lines": [self.body[0]]}])
        self.assertEqual(error.match_revision, current_edit_feedback_revision(self.tools, self.path))
        self.assertNotIn(self.body[0], error.detail)
        result = self.edit("登记核对码 ALPHA", "核对码 GAMMA")
        self.assertTrue(result.progress)
        self.assertEqual(self.read(self.start, self.start).data["lines"], [f"{self.start}│- 核对码 GAMMA [[skill]]"])

    def test_duplicate_matches_return_only_delivered_context_and_positions(self) -> None:
        self.read(self.start, self.start + 1)
        visible = {"start": self.start, "end": self.start + 1, "lines": list(self.body[:2]),
                   "match_start": self.start + 1, "match_end": self.start + 1, "start_column": self.body[1].index("BETA") + 1}
        before = self.rejected("BETA")
        self.assertEqual(before.match_feedback["matches"], [visible])
        self.read(self.start + 3, self.start + 3)
        error = self.rejected("BETA")
        self.assertIn("多处精确匹配", error.detail)
        self.assertEqual(error.match_feedback["matches"], [
            visible,
            {"start": self.start + 3, "end": self.start + 3, "lines": [self.body[3]],
             "match_start": self.start + 3, "match_end": self.start + 3, "start_column": self.body[3].index("BETA") + 1},
        ])

    def test_unknown_unread_or_undelivered_positions_return_a_reread_instruction(self) -> None:
        self.tools.begin_response()
        self.execute(self.tools, BuildRead(file_path=self.path, view_range=[self.start, self.start]))
        error = self.rejected("alpha")
        self.assertEqual(set(error.match_feedback), {"instruction"})
        self.tools.begin_response()
        for old in ("未知值", "独立未读标记  [[skill]]", "beta"):
            with self.subTest(old=old):
                error = self.rejected(old)
                self.assertEqual(set(error.match_feedback), {"instruction"})
                self.assertIn("重新查看待改行", str(error.match_feedback["instruction"]))
                self.assertIsNone(error.match_revision)

    def test_concurrent_revision_prevents_reusing_previous_feedback_or_source_lines(self) -> None:
        self.read(self.start, self.start)
        feedback = self.rejected("alpha")
        other = self.open_tools()
        self.read(self.start, self.start, files=other)
        self.edit("ALPHA", "OMEGA", files=other)
        self.assertIsNotNone(feedback.match_revision)
        self.assertIsNone(current_edit_feedback_revision(self.tools, self.path))
        error = self.rejected("omega")
        self.assertEqual(set(error.match_feedback), {"instruction"})
        self.assertIn("尚未读取", error.detail)
        self.read(self.start, self.start)
        current = self.rejected("omega")
        self.assertNotEqual(current.match_revision, feedback.match_revision)
        self.assertEqual(current.match_feedback["matches"], [
            {"start": self.start, "end": self.start, "lines": [self.body[0].replace("ALPHA", "OMEGA")]},
        ])

    def test_reading_schema_does_not_authorize_edit_or_match_feedback(self) -> None:
        path = "wiki/_schema.md"
        self.execute(self.tools, BuildRead(file_path=path, view_range=[1, 3]))
        self.tools.begin_response()
        with self.assertRaises(LookupDenied) as denied:
            self.execute(self.tools, BuildEdit(file_path=path, old_string="Name:", new_string="其他"))
        self.assertFalse(hasattr(denied.exception, "match_feedback"))
