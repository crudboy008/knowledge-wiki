"""跨页提交遇到断电，只恢复已完整生效的组。"""

import sqlite3
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase
from unittest.mock import patch

from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildError, BuildSelection, SourceInput
from backend.wiki.infrastructure.candidate_journal import begin_group, finish_group, replay
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore


class OperationTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = KnowledgeStore(self.root)
        self.addCleanup(lambda: self.store.close())
        intake = MaterialIntake(self.store, {})
        selected = BuildSelection(True, files=(SourceInput("合成.md", "合成材料。".encode()),))
        self.task = intake.start(intake.accept(selected, "fixture").run.run_id).run_id
        self.base = {"page:a": "旧页", "page:b": "目标", "issue:c": "待查"}
        self.after = {"page:a": "迁移", "page:b": "新页", "issue:c": "新回链"}
        self.start("one", {}, self.base)
        self.finish("one")

    def start(self, key: str, before: dict[str, str], after: dict[str, str]) -> None:
        with self.store.transaction() as db:
            begin_group(db, self.task, {"group_id": key, "operation": "合成", "agent": "organizer",
                                        "before": before, "after": after, "reads": [["a", 1, 1, 2]]})

    def finish(self, key: str) -> None:
        with self.store.transaction() as db:
            finish_group(db, self.task, key)

    def recover(self) -> dict[str, str]:
        with self.store.transaction() as db:
            return replay(db, self.task).entries

    def test_partial_files_do_not_override_committed_baseline(self) -> None:
        self.start("two", self.base, self.after)
        self.store.close()
        self.store = KnowledgeStore(self.root)
        self.assertEqual(self.recover(), self.base)
        with self.assertRaises(BuildError):
            self.finish("two")

    def test_commit_before_response_is_reused_once(self) -> None:
        self.start("two", self.base, self.after)
        self.finish("two")
        self.store.close()
        self.store = KnowledgeStore(self.root)
        self.assertEqual(self.recover(), self.after)
        self.assertEqual(self.recover(), self.after)

    def test_conflicting_writer_and_corrupt_evidence(self) -> None:
        self.start("two", {"page:a": "旧页"}, {"page:a": "新页"})
        with self.assertRaises((BuildError, sqlite3.IntegrityError)):
            self.start("three", self.base, self.after)
        self.finish("two")
        with self.assertRaises(BuildError):
            self.start("three", self.base, self.after)
        with self.store.transaction() as db:
            db.execute("UPDATE candidate_groups SET payload='{}' WHERE group_id='one'")
        with self.assertRaises(BuildError):
            self.recover()

    def test_receipt_deletion_cannot_turn_last_commit_into_a_clean_rollback(self) -> None:
        self.start("two", self.base, self.after)
        self.finish("two")
        with self.store.transaction() as db:
            db.execute("DELETE FROM candidate_groups WHERE group_id='two'")
        with self.assertRaises(BuildError):
            self.recover()


class AcceptanceTests(TestCase):
    def test_rolled_back_registration_leaves_no_resumable_run(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory()))
        store = KnowledgeStore(root)
        self.addCleanup(store.close)
        intake = MaterialIntake(store, {}, allow_resume=True)
        selected = BuildSelection(True, files=(SourceInput("合成.md", "合成材料。".encode()),))
        with patch("backend.wiki.infrastructure.knowledge_store.write_snapshots", side_effect=OSError):
            with self.assertRaises(BuildError):
                intake.accept(selected, "first")
        orphan, = (root / "runs").iterdir()
        self.assertEqual(store.list_runs(), ())
        with self.assertRaises(BuildError):
            intake.accept(BuildSelection(True, resume_run_id=orphan.name), "continue")
        accepted = intake.accept(selected, "second")
        self.assertNotEqual(accepted.run.run_id, orphan.name)
        self.assertTrue(orphan.is_dir())
        self.assertEqual(len(store.list_runs()), 1)
