"""隔离验证候选提交在尝试关闭后保留，以及单次文件写入的完整性。"""

import unittest
from asyncio import Event
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.tests.test_knowledge import KnowledgeFixtureModel, LegacyKnowledgeWorker, knowledge_fixture_run
from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.runtime.files import Issue, PageInfo, PageSnapshot, Span
from backend.wiki.runtime.knowledge import _SharedAttempt
from backend.wiki.runtime.knowledge_editor import header, references
from backend.wiki.runtime.knowledge_pages import candidate_bytes, initial_pages, render_pages
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import RuntimeFailure


class CandidateCommitTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        folder = TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        root = Path(folder.name)
        raw = root / "text"
        raw.mkdir()
        prepared = knowledge_fixture_run()
        for document in prepared.documents:
            raw.joinpath(f"{document.doc_id}.txt").write_bytes(document.text.encode("utf-8"))

        async def emit(_: Progress) -> None:
            pass

        model = KnowledgeFixtureModel()
        self.worker = LegacyKnowledgeWorker(ToolLoop(model), prepared, raw, root / "wiki", emit)
        self.addCleanup(lambda: self.assertEqual(model.requests, []))
        self.worker._files.initialize()
        self.info = PageInfo("shared", "entities", "共享主体")
        self.retained = "- 始终存在的事实 [d0001-c0001]"
        self.committed = "- 失败前已提交的事实 [d0001-c0001]"
        roots = render_pages(initial_pages(), {}, frozenset(), self.worker._source_names)
        self.worker._commit({**roots, "shared": self.page(self.retained)}, {}, "隔离夹具初始化")

    def page(self, *body: str) -> PageSnapshot:
        lines = (*header(self.info), *body)
        return PageSnapshot(self.info, lines, references(lines))

    async def test_attempt_failure_closes_writer_and_preserves_shared_page_and_issue(self) -> None:
        dependent = _SharedAttempt(self.worker)
        saved = self.page(self.retained, self.committed)
        issue = Issue("kept-issue", "fixture", "f0001", "d0001", "b0001", "extractor", "交割待核？", (), "回单")
        closed: list[_SharedAttempt] = []

        async def interrupt(_: StageTask, __: Event, attempt: _SharedAttempt) -> None:
            closed.append(attempt)
            attempt.commit((saved,), (), (issue,), "合成提交", None)
            page = next(page for page in dependent.pages() if page.info.id == "shared")
            row = len(saved.lines)
            dependent.observe(page, Span(row, row), (self.committed,), None)
            self.assertIn(issue, dependent.issues())
            dependent.observe_issue(issue, None)
            raise RuntimeFailure("UPSTREAM_ERROR")

        stage = StageTask("extractor", "合成提交后中断", "b0001", 1)
        with patch.object(self.worker, "_execute", side_effect=interrupt), self.assertRaises(RuntimeFailure) as failed:
            await self.worker.execute(stage, Event())
        self.assertEqual(failed.exception.code, "UPSTREAM_ERROR")
        self.assertEqual(self.worker.audit().extracted, frozenset())
        self.assertEqual(self.worker._pages["shared"], saved)
        self.assertIn(issue, dependent.issues())
        self.worker._files.check(candidate_bytes(self.worker._pages))
        with self.assertRaises(RuntimeFailure) as denied:
            closed[0].commit((self.page(self.retained),), (), (), "迟到写入", None)
        self.assertEqual(denied.exception.code, "FORBIDDEN")
        derived = self.page(self.retained, self.committed, "- 另一批补充的事实 [d0002-c0001]")
        dependent.commit((derived,), (), (), "另一批继续修改", None)
        self.assertEqual(self.worker._pages["shared"], derived)

    def test_partial_file_write_restores_only_that_operation(self) -> None:
        attempt = _SharedAttempt(self.worker)
        saved = self.page(self.retained, self.committed)
        attempt.commit((saved,), (), (), "已提交候选", None)
        other = PageInfo("other", "entities", "另一主体")
        lines = (*header(other), self.retained)
        addition = PageSnapshot(other, lines, references(lines))
        revision = self.worker._revisions["shared"]
        replace_path = Path.replace

        def reject_second_file(source: Path, target: Path) -> Path:
            if target.name == "other.md":
                raise OSError("模拟第二个文件写入中断")
            return replace_path(source, target)

        with patch.object(Path, "replace", autospec=True, side_effect=reject_second_file), self.assertRaises(OSError):
            attempt.commit((self.page(self.retained), addition), (), (), "合成单次提交失败", None)

        self.assertEqual(self.worker._pages["shared"], saved)
        self.assertEqual(self.worker._revisions["shared"], revision)
        self.assertNotIn("other", self.worker._pages)
        self.assertFalse(self.worker._unsafe)
        self.worker._files.check(candidate_bytes(self.worker._pages))
        attempt.commit((addition,), (), (), "修复后重新提交", None)
        self.assertEqual(self.worker._pages["other"], addition)

    def test_archive_write_failure_preserves_confirmed_bytes_and_blocks_publication(self) -> None:
        attempt = _SharedAttempt(self.worker)
        saved = self.page(self.retained, self.committed)
        with patch("backend.wiki.runtime.archive.record_change", side_effect=OSError), self.assertRaises(RuntimeFailure):
            attempt.commit((saved,), (), (), "模拟档案写失败", None)

        self.assertEqual(self.worker._pages["shared"], saved)
        self.worker._files.check(candidate_bytes(self.worker._pages))
        self.assertIn("候选提交的文件或变更档案无法核验，已隔离", self.worker.audit().failures)
        with self.assertRaises(RuntimeFailure) as denied:
            _SharedAttempt(self.worker).commit((self.page(self.retained),), (), (), "随后写入", None)
        self.assertEqual(denied.exception.code, "FORBIDDEN")
