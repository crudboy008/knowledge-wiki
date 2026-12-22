"""以合成候选和真实事务验证多处文件编辑的跨轮防重。"""

from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest import TestCase
from unittest.mock import Mock

from backend.wiki.application.build_records import attempt_scope, recording
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildSelection, SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure import candidate_journal, retry_ledger
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.runtime.archive import ArchiveFailure, SelectedReply, current_selected
from backend.wiki.runtime.build_files import execute_file
from backend.wiki.runtime.files import FileTools, PageInfo, PageSnapshot, RuntimeContext
from backend.wiki.runtime.knowledge import KnowledgeWorker, _SharedAttempt
from backend.wiki.runtime.knowledge_editor import KnowledgeEditor, header
from backend.wiki.runtime.knowledge_pages import initial_pages, snapshot_bytes
from backend.wiki.runtime.loop import ToolLoop, _ToolResult
from backend.wiki.runtime.operation_journal import unpack
from backend.wiki.runtime.protocol import ModelReply, ToolCall
from backend.wiki.runtime.schema import BuildEdit, BuildRead

_PATH = "wiki/_index.md"
_OLD = "- 合成检查点"
_ADDED = "- 合成新增说明"
_KEEP = "- 独立保留说明"


def _checkpoint() -> None:
    pass


class MultiAppendReceiptsTests(TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = KnowledgeStore(root)
        self.addCleanup(self.store.close)
        source = SourceInput("合成.md", "合成材料".encode())
        intake = MaterialIntake(self.store, {})
        queued = intake.accept(BuildSelection(True, files=(source,)), "合成任务").run
        self.run_id = intake.start(queued.run_id).run_id
        with self.store.transaction() as db:
            db.execute("INSERT INTO build_recovery_protocols(task_id,chain_id,destination,version) VALUES(?,?,?,1)",
                       (self.run_id, self.run_id, "1" * 64))
        self.records = BuildRepository(self.store).records(self.run_id)
        self.lost_ack = False

        def record(event: str, data: dict[str, object]) -> None:
            self.records(event, data)
            if self.lost_ack and event == "提交选定工具" and data["tool"] == "edit":
                self.lost_ack = False
                raise ArchiveFailure()

        self.enterContext(attempt_scope(None))
        self.enterContext(recording(record))
        model = Mock()
        self.addCleanup(model.receive.assert_not_called)
        run = prepare_batches(self.run_id, (prepare_document("d0001", source),))
        location = self.store.path(self.run_id)
        self.worker = KnowledgeWorker(ToolLoop(model), run, location / "text", location / "wiki", Mock())
        self.worker._files.initialize()
        self.round = 0

    def seed(self, *body: str) -> None:
        pages = initial_pages()
        info = PageInfo("_index", "index", "知识索引")
        self.heading = header(info)
        pages[info.id] = PageSnapshot(info, (*self.heading, "# 知识索引", *body), ())
        self.worker._commit(pages, {}, "初始化合成候选")

    def tools(self) -> FileTools:
        shared = _SharedAttempt(self.worker)
        pages = shared.pages()
        editor = KnowledgeEditor(tuple(page.info for page in pages), {}, {})
        tools = FileTools(RuntimeContext("organizer", self.run_id, True), wiki_root=self.worker._files.root,
                          pages=pages, editor=editor, shared=shared, public_build=True)
        tools.begin()
        return tools

    def selected_round(self, *calls: ToolCall) -> SelectedReply:
        self.round += 1
        round_id, request = f"round-{self.round}", f"selected-{self.round}"
        with self.store.transaction() as db:
            db.execute(
                "INSERT INTO model_rounds(round_id,chain_id,step,round_no,input_digest,input_snapshot,destination,"
                "active_task,active_request) VALUES(?,?,?,?,?,?,?,?,?)",
                (round_id, self.run_id, "合成", self.round, "", "{}", "1" * 64, self.run_id, request),
            )
            db.execute(
                "INSERT INTO model_attempts(request_key,round_id,task_id,ordinal,state,sent_at) VALUES(?,?,?,?,?,?)",
                (request, round_id, self.run_id, 1, "sent", 1),
            )
            retry_ledger.select(db, self.run_id, request, ModelReply(calls=calls))
        return SelectedReply(round_id, request, self.run_id)

    def execute(self, tools: FileTools, choice: SelectedReply, position: int, call: ToolCall) -> _ToolResult:
        token = current_selected.set(choice)
        try:
            tools.set_call_id(call.id)
            with tools.operation(position, call.name, call.arguments) as action:
                prior = _ToolResult(**cast(dict[str, Any], action.result)) if action.result is not None else None
                if prior is not None and (action.has_writes or action.replay_verified_read or not prior.data.get("ok")):
                    return prior
                outcome = ToolLoop._execute(tools, call, _checkpoint, describe=True)
                if action.reused_result is not None:
                    outcome = replace(_ToolResult(**cast(dict[str, Any], action.reused_result)), progress=False)
                if action.result is None:
                    action.complete(asdict(outcome))
                else:
                    self.assertEqual(action.result, asdict(outcome))
                return outcome
        finally:
            current_selected.reset(token)

    def edit(self, old: str, new: str, *, all_matches: bool = False,
             later_position: bool = False) -> tuple[_ToolResult, SelectedReply, ToolCall]:
        build_read = BuildRead(file_path=_PATH)
        tools = self.tools()
        command = BuildEdit(file_path=_PATH, old_string=old, new_string=new, replace_all=all_matches)
        call = ToolCall(f"合成编辑-{self.round + 1}", "edit", command.model_dump_json(exclude_none=True))
        if later_position:
            read = ToolCall(f"合成读取-{self.round + 1}", "read", build_read.model_dump_json(exclude_none=True))
            choice = self.selected_round(read, call)
            self.assertTrue(self.execute(tools, choice, 1, read).data["ok"])
        else:
            choice = self.selected_round(call)
            execute_file(tools, build_read, _checkpoint)
        tools.begin_response()
        return self.execute(tools, choice, 2 if later_position else 1, call), choice, call

    def assert_page(self, *body: str) -> None:
        page = self.worker._pages["_index"]
        self.assertEqual(page.lines, (*self.heading, "# 知识索引", *body))
        self.assertEqual((self.worker._files.root / "_index.md").read_bytes(), snapshot_bytes(page))
        with self.store.transaction() as db:
            entries = candidate_journal.replay(db, self.run_id).entries
        pages, _, revisions, _ = unpack(entries)
        self.assertEqual(pages["_index"], page)
        self.assertEqual(revisions["_index"], self.worker._revisions["_index"])

    def business_state(self) -> tuple[int, list[tuple[object, ...]]]:
        with self.store.transaction() as db:
            groups = db.execute("SELECT count(*) FROM candidate_groups").fetchone()[0]
            keys = [tuple(row) for row in db.execute("SELECT * FROM build_operation_keys ORDER BY identity")]
        return groups, keys

    def test_replace_all_receipt_loss_and_cross_round_position_change(self) -> None:
        body = ("## 甲", _OLD, _KEEP, "## 乙", _OLD, _KEEP)
        self.seed(*body)
        self.lost_ack = True
        first, choice, call = self.edit(_OLD, f"{_OLD}\n{_ADDED}", all_matches=True)
        self.assertTrue(first.progress, first.data)
        self.assertFalse(self.lost_ack)
        expected = ("## 甲", _OLD, _ADDED, _KEEP, "## 乙", _OLD, _ADDED, _KEEP)
        self.assert_page(*expected)
        before = self.business_state()

        self.assertEqual(self.execute(self.tools(), choice, 1, call), first)
        repeated, _, _ = self.edit(_OLD, f"{_OLD}\n{_ADDED}", all_matches=True, later_position=True)
        self.assertEqual(repeated, replace(first, progress=False))
        self.assert_page(*expected)
        self.assertEqual(self.business_state(), before)
        self.assertEqual(len(before[1]), 2)

    def test_partial_duplicate_still_commits_new_section_and_its_own_result(self) -> None:
        self.seed("## 甲", _OLD, _KEEP, "## 乙", _OLD, _KEEP)
        first, _, _ = self.edit(f"## 甲\n{_OLD}", f"## 甲\n{_OLD}\n{_ADDED}")
        self.assertTrue(first.progress, first.data)
        partial, _, _ = self.edit(_OLD, f"{_OLD}\n{_ADDED}", all_matches=True)
        self.assertTrue(partial.progress, partial.data)
        self.assertNotEqual(partial.data, first.data)
        expected = ("## 甲", _OLD, _ADDED, _KEEP, "## 乙", _OLD, _ADDED, _KEEP)
        self.assert_page(*expected)
        before = self.business_state()

        repeated, _, _ = self.edit(_OLD, f"{_OLD}\n{_ADDED}", all_matches=True)
        self.assertFalse(repeated.progress, repeated.data)
        self.assertEqual(repeated.data, {"ok": True, "data": {"file_path": _PATH, "changed": False}})
        self.assertEqual(self.business_state(), before)
        self.assert_page(*expected)

    def test_initial_replace_all_preserves_multiple_intended_positions_in_one_section(self) -> None:
        self.seed("## 甲", _OLD, _KEEP, _OLD, "- 小节尾")
        first, _, _ = self.edit(_OLD, f"{_OLD}\n{_ADDED}", all_matches=True)
        self.assertTrue(first.progress, first.data)
        expected = ("## 甲", _OLD, _ADDED, _KEEP, _OLD, _ADDED, "- 小节尾")
        self.assert_page(*expected)
        before = self.business_state()
        self.assertEqual(len(before[1]), 1)
        repeated, _, _ = self.edit(f"{_KEEP}\n{_OLD}", f"{_KEEP}\n{_OLD}\n{_ADDED}", later_position=True)
        self.assertEqual(repeated, replace(first, progress=False))
        self.assert_page(*expected)
        self.assertEqual(self.business_state(), before)

    def test_page_tail_and_local_edit_share_the_same_append_receipt(self) -> None:
        self.seed("## 甲", _KEEP, _OLD)
        tail, _, _ = self.edit(_OLD, f"{_OLD}\n{_ADDED}")
        self.assertTrue(tail.progress, tail.data)
        before = self.business_state()

        local, _, _ = self.edit(_KEEP, f"{_KEEP}\n{_ADDED}", later_position=True)
        self.assertEqual(local, replace(tail, progress=False))
        self.assert_page("## 甲", _KEEP, _OLD, _ADDED)
        self.assertEqual(self.business_state(), before)

    def test_conflict_rejects_all_replacements_without_staging_any_key(self) -> None:
        body = ("## 甲", _OLD, _KEEP, "## 乙", _OLD, _KEEP)
        self.seed(*body)
        added, _, _ = self.edit(f"## 甲\n{_OLD}", f"## 甲\n{_OLD}\n{_ADDED}")
        self.assertTrue(added.progress, added.data)
        removed, _, _ = self.edit(_ADDED, "")
        self.assertTrue(removed.progress, removed.data)
        self.assert_page(*body)
        before = self.business_state()

        conflict, choice, call = self.edit(_OLD, f"{_OLD}\n{_ADDED}", all_matches=True)
        self.assertFalse(conflict.data["ok"], conflict.data)
        self.assertIn("须按当前版本明确修订", str(conflict.data))
        self.assertEqual(self.execute(self.tools(), choice, 1, call), conflict)
        self.assertEqual(self.business_state(), before)
        self.assert_page(*body)

    def test_same_section_partial_deletion_rejects_entire_replace_all_replay(self) -> None:
        self.seed("## 甲", _OLD, _KEEP, _OLD, "- 小节尾")
        first, _, _ = self.edit(_OLD, f"{_OLD}\n{_ADDED}", all_matches=True)
        self.assertTrue(first.progress, first.data)
        self.assert_page("## 甲", _OLD, _ADDED, _KEEP, _OLD, _ADDED, "- 小节尾")

        removed, _, _ = self.edit(f"{_KEEP}\n{_OLD}\n{_ADDED}", f"{_KEEP}\n{_OLD}")
        self.assertTrue(removed.progress, removed.data)
        expected = ("## 甲", _OLD, _ADDED, _KEEP, _OLD, "- 小节尾")
        self.assert_page(*expected)
        before = self.business_state()

        conflict, choice, call = self.edit(_OLD, f"{_OLD}\n{_ADDED}", all_matches=True, later_position=True)
        self.assertFalse(conflict.data["ok"], conflict.data)
        self.assertIn("须按当前版本明确修订", str(conflict.data))
        self.assertEqual(self.execute(self.tools(), choice, 2, call), conflict)
        self.assertEqual(self.business_state(), before)
        self.assert_page(*expected)
