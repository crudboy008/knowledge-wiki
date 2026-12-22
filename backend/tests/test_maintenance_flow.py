"""使用合成发布物独立核对人工切版、放弃和候选问答边界。"""

from dataclasses import asdict
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from backend.tests.release_fixture import prepare_release
from backend.wiki.application.build_ports import AppendEvidence
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildError, BuildSelection, SourceInput, digest
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.library_repository import LibraryRepository
from backend.wiki.infrastructure.maintenance import discard, preview, require_chat_version
from backend.wiki.infrastructure.material_files import json_bytes


class MaintenanceFlowTests(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = KnowledgeStore(self.root)
        self.addCleanup(self.store.close)
        self.intake = MaterialIntake(self.store, {})
        self.library = LibraryRepository(self.store)

    def ready(self, key: str, name: str, base: str | None = None, library_id: str = "default") -> str:
        selection = BuildSelection(True, files=(SourceInput(name, "仅用于合成测试。".encode()),),
                                   operation="append" if base else None, base_run_id=base, library_id=library_id)
        run = self.intake.start(self.intake.accept(selection, key).run.run_id)
        root = self.store.path(run.run_id)
        proof = prepare_release(root, run)
        # 事务夹具使用说明类页。增量继承需要实际稳定系统页号和分类。
        pages_path = root / "pages.json"
        pages = json.loads(pages_path.read_bytes())
        categories = {"_schema": "知识规范", "_index": "知识索引", "SKILL": "阅读指南", "escalations": "风险清单"}
        for entry in pages["pages"]:
            if entry["page_id"] in categories:
                entry["category"] = categories[entry["page_id"]]
                if entry["page_id"] == "SKILL":
                    entry["page_id"] = "skill"
        content = json_bytes(pages)
        pages_path.write_bytes(content)
        proof.digests["pages.json"] = digest(content)
        if base:
            report = json.loads((root / "report.json").read_bytes())
            report["append"] = asdict(AppendEvidence(base, (run.documents[0].doc_id,),
                                                     (run.documents[-1].doc_id,), ()))
            content = json_bytes(report)
            (root / "report.json").write_bytes(content)
            proof.digests["report.json"] = digest(content)
        return self.store.publish(run.run_id, proof).run_id

    def test_discard_and_stale_activation_leave_current_and_history_intact(self) -> None:
        base = self.ready("seed", "初始材料.md")
        left = self.ready("first", "先完成.md", base)
        right = self.ready("second", "后完成.md", base)
        self.assertEqual(preview(self.store, left)["status"], "candidate")
        with self.store.transaction() as db:
            with self.assertRaises(BuildError) as blocked:
                require_chat_version(db, left)
            self.assertEqual(blocked.exception.code, "RUN_NOT_READY")
        with self.assertRaises(BuildError):
            self.library.update("default", {"current_run_id": left})
        activated = self.library.update("default", {"current_run_id": left, "expected_current_run_id": base})
        self.assertEqual(activated.current_run_id, left)
        with self.assertRaises(BuildError):
            self.library.update("default", {"current_run_id": right, "expected_current_run_id": left})
        other = self.library.create("其他知识库", "")
        with self.assertRaises(BuildError):
            self.library.update(other.library_id, {"current_run_id": right, "expected_current_run_id": None})
        discard(self.store, right, "discard")
        discard(self.store, right, "discard")
        self.assertEqual(preview(self.store, right)["status"], "discarded")
        with self.assertRaises(BuildError):
            discard(self.store, left, "discard-enabled")
        self.library.update("default", {"current_run_id": base, "expected_current_run_id": left})
        self.assertEqual(self.library.update("default", {"current_run_id": left, "expected_current_run_id": base})
                         .current_run_id, left)
