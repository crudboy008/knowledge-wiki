"""选定结果落库、工具位置重放和候选提交的合成故障检查。"""

from __future__ import annotations

import sqlite3
from contextvars import ContextVar
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase
from unittest.mock import Mock, patch

from backend.wiki.application.build_records import attempt_scope, recording
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildError, BuildSelection, SourceInput
from backend.wiki.infrastructure import candidate_journal, operation_receipts, retry_ledger
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.runtime.archive import ArchiveFailure, SelectedReply
from backend.wiki.runtime.files import FileTools, Page, PageChange, PageInfo, PageSnapshot, RuntimeContext
from backend.wiki.runtime.knowledge_pages import snapshot_bytes
from backend.wiki.runtime.knowledge_files import CandidateFiles
from backend.wiki.runtime.markdown_edit import PageTextError, append_identity
from backend.wiki.runtime.operation_journal import operation, stage
from backend.wiki.runtime.protocol import JsonObject, ModelReply, ToolCall
from backend.wiki.runtime.schema import ReadLines

RESULT: JsonObject = {"data": {"ok": True, "data": {"page_id": "example"}}, "progress": True}


class OperationReceiptTests(TestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        self.store = KnowledgeStore(root)
        self.addCleanup(self.store.close)
        intake = MaterialIntake(self.store, {})
        inputs = BuildSelection(True, files=(SourceInput("合成.md", "合成资料".encode()),))
        self.run_id = intake.start(intake.accept(inputs, "fixture").run.run_id).run_id
        with self.store.transaction() as db:
            db.execute("INSERT INTO build_recovery_protocols(task_id,chain_id,destination,version) VALUES(?,?,?,1)",
                       (self.run_id, self.run_id, "1" * 64))
            self.archive_choice(db, "a", [("edit", '{"z":1,"a":2}'), ("read", "{}")])
            self.archive_choice(db, "b", [("read", "{}"), ("edit", "{}"), ("edit", "{}"), ("edit", "{}")])
        self.selected: ContextVar[SelectedReply | None] = ContextVar("selected")
        self.choose("a")
        self.enterContext(patch("backend.wiki.runtime.operation_journal.current_selected", self.selected))
        self.enterContext(attempt_scope(None))
        self.enterContext(recording(self.record))
        self.fail_commit = False
        self.drop_ack = False

    def archive_choice(self, db: sqlite3.Connection, suffix: str, tools: list[tuple[str, str]]) -> None:
        round_id, request = f"round-{suffix}", f"selected-{suffix}"
        db.execute(
            "INSERT INTO model_rounds(round_id,chain_id,step,round_no,input_digest,input_snapshot,destination,"
            "active_task,active_request) VALUES(?,?,?,?,?,?,?,?,?)",
            (round_id, self.run_id, "合成", ord(suffix), "", "{}", "1" * 64, self.run_id, request),
        )
        db.execute(
            "INSERT INTO model_attempts(request_key,round_id,task_id,ordinal,state,sent_at) VALUES(?,?,?,?,?,?)",
            (request, round_id, self.run_id, 1, "sent", 1),
        )
        retry_ledger.select(db, self.run_id, request, ModelReply(calls=tuple(
            ToolCall(f"call-{i}", name, arguments) for i, (name, arguments) in enumerate(tools, 1)
        )))

    def choose(self, suffix: str) -> None:
        self.selected.set(SelectedReply(f"round-{suffix}", f"selected-{suffix}", self.run_id))

    def record(self, event: str, data: dict[str, Any]) -> None:
        handler = {
            "读取选定工具": operation_receipts.load,
            "提交选定工具": operation_receipts.commit,
            "读取业务动作": operation_receipts.load_key,
        }.get(event)
        if handler is None:
            return
        try:
            with self.store.transaction() as db:
                handler(db, self.run_id, data)
                if event == "提交选定工具" and self.fail_commit:
                    raise sqlite3.OperationalError("合成事务提交失败")
        except (sqlite3.Error, BuildError):
            raise ArchiveFailure() from None
        if event == "提交选定工具" and self.drop_ack:
            raise ArchiveFailure()

    def page(self, content: str) -> PageSnapshot:
        return PageSnapshot(PageInfo("example", "entities", "示例"), (content,), ())

    def test_atomic_group_and_cursor_survive_lost_reply(self) -> None:
        self.drop_ack = True
        with operation(1, "edit", '{"z":1,"a":2}') as action:
            stage({}, {}, {"example": self.page("一")}, {}, {}, {}, "合成写", "supplier-first")
            action.complete(RESULT)
        self.assertTrue(action.committed)
        with operation(1, "edit", '{"a":2,"z":1}') as duplicate:
            self.assertEqual(duplicate.result, RESULT)
            self.assertTrue(duplicate.has_writes)
            duplicate.complete(RESULT)
        with self.assertRaises(ArchiveFailure), operation(1, "edit", '{"a":2,"z":3}'):
            self.fail("参数改变仍允许使用原位置")
        with operation(2, "read", "{}") as next_tool:
            next_tool.complete({"data": {"ok": True}})
        with self.assertRaises(ArchiveFailure), operation(4, "read", "{}"):
            self.fail("缺少上一位置仍允许推进")
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM build_tool_receipts").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM candidate_groups").fetchone()[0], 1)
            self.assertEqual(set(candidate_journal.replay(db, self.run_id).entries), {"page:example"})
            db.execute("DELETE FROM candidate_groups")
        with self.assertRaises(ArchiveFailure), operation(1, "edit", '{"z":1,"a":2}'):
            self.fail("候选凭据缺失时仍返回旧结果")

    def test_first_tool_must_match_selected_reply_position_and_arguments(self) -> None:
        for position, tool, args in ((1, "read", "{}"), (1, "edit", '{"a":2,"z":9}'),
                                     (0, "edit", '{"a":2,"z":1}')):
            with self.subTest(position=position, tool=tool, args=args):
                with self.assertRaises(ArchiveFailure), operation(position, tool, args) as action:
                    stage({}, {}, {"example": self.page("错位")}, {}, {}, {}, "错位写入", None)
                    action.complete(RESULT)
        with self.store.transaction() as db:
            self.assertEqual(candidate_journal.replay(db, self.run_id).entries, {})
        with operation(1, "edit", '{"a":2,"z":1}') as action:
            action.complete(RESULT)
        with operation(2, "read", "{}") as action:
            action.complete({"data": {"ok": True}})

    def test_historical_read_replays_original_lines_without_edit_authority(self) -> None:
        raw = '{"scope":"wiki","target":"example","start":1,"end":1}'
        with self.store.transaction() as db:
            self.archive_choice(db, "c", [("read_lines", raw)])
            self.archive_choice(db, "d", [("edit", "{}")])
        original, revised = self.page("旧正文"), self.page("新正文")
        root = self.store.path(self.run_id)
        relative = Path("example.md")
        context = RuntimeContext("extractor", self.run_id, True, "b0001")
        shared = Mock()
        shared.issues.return_value = ()

        def project(snapshot: PageSnapshot, revision: int) -> None:
            contents = snapshot_bytes(snapshot)
            (root / relative).write_bytes(contents)
            shared.pages.return_value = (Page(snapshot.info, self.run_id, "candidate", relative,
                                              content_digest=sha256(contents).hexdigest(), revision=revision),)

        with operation(1, "edit", '{"a":2,"z":1}') as create:
            stage({}, {}, {"example": original}, {}, {}, {}, "创建候选", None)
            create.complete(RESULT)
        project(original, 1)
        self.choose("c")
        first = FileTools(context, wiki_root=root, shared=shared)
        first.set_call_id("call-1")
        with first.operation(1, "read_lines", raw) as read:
            outcome = first.execute(ReadLines(scope="wiki", target="example", start=1, end=1), lambda: None)
            read.complete({"data": {"ok": True, "data": outcome.data}, "progress": outcome.progress})
        self.assertEqual(outcome.data["lines"], ["1│旧正文"])
        self.choose("d")
        with operation(1, "edit", "{}") as edit:
            stage({"example": original}, {}, {"example": revised}, {}, {"example": 1}, {}, "修订候选", None)
            edit.complete(RESULT)
        project(revised, 2)

        self.choose("c")
        following = FileTools(context, wiki_root=root, shared=shared)
        following.set_call_id("call-1")
        with following.operation(1, "read_lines", raw) as replayed:
            self.assertTrue(replayed.replay_verified_read)
            self.assertEqual(replayed.result, {"data": {"ok": True, "data": outcome.data}, "progress": outcome.progress})
            self.assertEqual(following._lookups["call-1"].lines, ("旧正文",))
            self.assertEqual(following._page("example").lines, ("新正文",))
            following.begin_response()
            self.assertEqual(following._editable_read("example"), ())

        with self.store.transaction() as db:
            db.execute("UPDATE candidate_groups SET receipt='tampered' WHERE ordinal=1")
        with self.assertRaises(ArchiveFailure), following.operation(1, "read_lines", raw):
            self.fail("历史快照凭据损坏时仍使用原读取结果")

    def test_transaction_rollback_does_not_install_staged_files(self) -> None:
        files = CandidateFiles(self.store.path(self.run_id) / "test-candidate")
        files.initialize()
        relative = Path("entities/example.md")
        self.fail_commit = True
        with self.assertRaises(ArchiveFailure), operation(1, "edit", '{"a":2,"z":1}') as action:
            stage({}, {}, {"example": self.page("一")}, {}, {}, {}, "合成写", None)
            action.enlist(files, lambda: None, lambda stack: stack.enter_context(files.prepare({}, {relative: b"new"})))
            action.complete(RESULT)
        self.assertFalse((files.root / relative).exists())
        with self.store.transaction() as db:
            self.assertEqual(candidate_journal.replay(db, self.run_id).entries, {})
            self.assertEqual(db.execute("SELECT count(*) FROM build_tool_receipts").fetchone()[0], 0)
        self.fail_commit = False
        with operation(1, "edit", '{"a":2,"z":1}') as action:
            stage({}, {}, {"example": self.page("一")}, {}, {}, {}, "合成写", None)
            action.enlist(files, lambda: None, lambda stack: stack.enter_context(files.prepare({}, {relative: b"new"})))
            action.complete(RESULT)
        self.assertEqual((files.root / relative).read_bytes(), b"new")

    def test_business_key_deduplicates_across_rounds_and_checks_revision(self) -> None:
        key = ("疑问回链", "q01")
        with operation(1, "edit", '{"a":2,"z":1}') as first:
            self.assertTrue(first.remember(key, "旧结论"))
            first.complete(RESULT)
        self.choose("b")
        with operation(1, "read", "{}") as read:
            read.complete({"data": {"ok": True}})
        with operation(2, "edit", "{}") as duplicate:
            self.assertFalse(duplicate.remember(key, "旧结论"))
            self.assertEqual(duplicate.reused_result, RESULT)
            duplicate.complete(RESULT)
        with operation(3, "edit", "{}") as revision:
            self.assertTrue(revision.remember(key, "新结论", current="旧结论"))
            revision.complete(RESULT)
        with operation(4, "edit", "{}") as stale:
            with self.assertRaises(PageTextError) as failure:
                stale.remember(key, "覆盖结论", current="旧结论")
            self.assertIn("须按当前版本明确修订", failure.exception.detail)
        with self.store.transaction() as db:
            row = db.execute("SELECT revision,position FROM build_operation_keys").fetchone()
            self.assertEqual(tuple(row), (2, 3))

    def test_stale_natural_key_and_cursor_conflicts_rollback_candidate(self) -> None:
        key = ("疑问回链", "q01")
        new_key = ("疑问回链", "q02")
        old, new = self.page("旧正文"), self.page("新正文")
        relative = Path("entities/example.md")
        files = CandidateFiles(self.store.path(self.run_id) / "test-candidate")
        files.initialize()
        before, after = {relative: snapshot_bytes(old)}, {relative: snapshot_bytes(new)}

        with operation(1, "edit", '{"a":2,"z":1}') as first:
            first.remember(key, "初始结论")
            stage({}, {}, {"example": old}, {}, {}, {}, "创建候选", None)
            first.enlist(files, lambda: None, lambda stack: stack.enter_context(files.prepare({}, before)))
            first.complete(RESULT)
        self.choose("b")
        with operation(1, "read", "{}") as read:
            read.complete({"data": {"ok": True}})
        with operation(2, "edit", "{}") as revision:
            revision.remember(key, "当前结论", current="初始结论")
            revision.complete(RESULT)

        def persisted() -> tuple[object, ...]:
            with self.store.transaction() as db:
                return (
                    candidate_journal.replay(db, self.run_id),
                    [tuple(row) for row in db.execute("SELECT * FROM candidate_groups ORDER BY ordinal")],
                    [tuple(row) for row in db.execute("SELECT * FROM candidate_heads ORDER BY run_id")],
                    [tuple(row) for row in db.execute("SELECT * FROM build_tool_receipts ORDER BY round_id,position")],
                    [tuple(row) for row in db.execute("SELECT * FROM build_tool_heads ORDER BY round_id")],
                    [tuple(row) for row in db.execute("SELECT * FROM build_operation_keys ORDER BY identity")],
                )

        baseline = persisted()

        def submit(expected: int) -> None:
            with operation(3, "edit", "{}") as action:
                self.assertIsNone(action.result)
                action.bind_key(new_key, "新增结论")
                action.bind_key(key, "更新结论", expected=expected)
                stage({"example": old}, {}, {"example": new}, {}, {"example": 1}, {}, "修订候选", None)
                action.enlist(files, lambda: None, lambda stack: stack.enter_context(files.prepare(before, after)))
                action.complete(RESULT)

        # 旧版号到事务内才失败。候选、回执和前一个自然键此时已经写入事务。
        with self.assertRaises(ArchiveFailure):
            submit(expected=1)
        self.assertEqual(persisted(), baseline)
        files.check(before)

        # SQLite 忽略游标更新，使最终条件更新返回零行。两条自然键此时均已写入事务。
        with self.store.transaction() as db:
            db.execute(
                "CREATE TEMP TRIGGER block_test_cursor BEFORE UPDATE ON build_tool_heads "
                "WHEN OLD.round_id='round-b' AND OLD.next_position=3 BEGIN SELECT RAISE(IGNORE); END"
            )
        with self.assertRaises(ArchiveFailure):
            submit(expected=2)
        self.assertEqual(persisted(), baseline)
        files.check(before)

        with self.store.transaction() as db:
            db.execute("DROP TRIGGER block_test_cursor")
        submit(expected=2)
        files.check(after)
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM candidate_groups").fetchone()[0], 2)
            self.assertEqual(db.execute("SELECT count(*) FROM build_tool_receipts").fetchone()[0], 4)
            self.assertEqual(db.execute(
                "SELECT next_position FROM build_tool_heads WHERE round_id='round-b'"
            ).fetchone()[0], 4)
            self.assertEqual(
                [tuple(row) for row in db.execute(
                    "SELECT revision,round_id,position FROM build_operation_keys ORDER BY revision"
                )],
                [(1, "round-b", 3), (3, "round-b", 3)],
            )
        with operation(3, "edit", "{}") as replayed:
            self.assertEqual(replayed.result, RESULT)
            self.assertTrue(replayed.has_writes)


    def test_revoked_writer_cannot_advance_cursor(self) -> None:
        with self.assertRaises(ArchiveFailure), operation(1, "edit", '{"a":2,"z":1}') as action:
            with self.store.transaction() as db:
                db.execute("UPDATE model_rounds SET selected_request='another' WHERE round_id='round-a'")
            action.complete(RESULT)
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM build_tool_receipts").fetchone()[0], 0)


class AppendIdentityTests(TestCase):
    def test_prior_position_not_part_of_same_section_business_key(self) -> None:
        info = PageInfo("example", "entities", "示例")
        fact = "- 合成段落 [d0001-c0001]"
        first = PageSnapshot(info, ("# 示例", "## 甲", "- 其他内容"), ())
        later = PageSnapshot(info, (*first.lines, fact, "- 下一条"), ())
        old_key, _, old_present = append_identity(first, PageChange(info.id, 4, 4, (fact,)))
        new_key, _, new_present = append_identity(later, PageChange(info.id, 6, 6, (fact,)))
        self.assertEqual(old_key, new_key)
        self.assertFalse(old_present)
        self.assertTrue(new_present)
        other = PageSnapshot(info, (*later.lines, "## 乙"), ())
        other_key, _, other_present = append_identity(other, PageChange(info.id, 7, 7, (fact,)))
        self.assertNotEqual(old_key, other_key)
        self.assertFalse(other_present)
