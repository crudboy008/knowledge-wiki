"""用隔离发布包验证工作空间的完整资料列表。"""

import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.tests.release_fixture import prepare_release
from backend.wiki.api.workspace_routes import workspace_router
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import (
    DEFAULT_LIBRARY_ID, BuildSelection, BuiltinSample, PreparedRun, SourceInput, doc_summary,
)
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.library_repository import LibraryRepository
from backend.wiki.infrastructure.workspace_reader import WorkspaceReader


class PublishedDocumentsTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        self.store = KnowledgeStore(Path(directory))
        self.addCleanup(self.store.close)
        self.libraries = LibraryRepository(self.store)
        self.selection = BuildSelection(True, sample_id="sample", library_id=DEFAULT_LIBRARY_ID)
        self.intake = MaterialIntake(self.store, {
            key: BuiltinSample(title, tuple(
                SourceInput(
                    f"{title}{index}.md",
                    f"{title}的合成主体{index}。\n".encode(),
                    source_date="2026-12-01",
                    simulated=index % 2 == 0,
                )
                for index in range(6)
            ))
            for key, title in (("sample", "合成资料"), ("other", "另一组资料"))
        })
        app = FastAPI()
        app.include_router(workspace_router(lambda: WorkspaceReader(self.store)))
        self.client = self.enterContext(TestClient(app))

    def _publish(self, name: str, selection: BuildSelection | None = None) -> PreparedRun:
        accepted = self.intake.accept(selection or self.selection, name)
        run = self.intake.start(accepted.run.run_id)
        proof = prepare_release(self.store.path(run.run_id), run)
        self.assertEqual(self.store.publish(run.run_id, proof).status, "ready")
        return run

    def test_returns_all_documents_in_order_without_opening_build_events(self) -> None:
        run = self._publish("完整列表")
        root = self.store.path(run.run_id)
        url = f"/api/v1/runs/{run.run_id}"

        with (
            patch.object(BuildRepository, "detail", side_effect=AssertionError("不得加载构建详情")),
            patch.object(Path, "open", autospec=True, side_effect=Path.open) as opened,
        ):
            response = self.client.get(f"{url}/documents")

        expected = [doc_summary(document.doc_id, document.source) for document in run.documents]
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.headers["Cache-Control"], "no-store")
        self.assertEqual(response.json(), {"run_id": run.run_id, "documents": expected})
        self.assertEqual(len(expected), 6)
        self.assertNotIn(root / "events.jsonl", [call.args[0] for call in opened.call_args_list])
        overview = self.client.get(f"{url}/overview")
        self.assertEqual(overview.status_code, 200)
        self.assertEqual(overview.json()["documents"], expected[:4])

    def test_rejects_unknown_unpublished_and_archived_runs(self) -> None:
        library_id = self.libraries.create("下架库", "").library_id
        archived_selection = BuildSelection(True, sample_id="sample", library_id=library_id)
        archived = self._publish("下架版本", archived_selection).run_id
        self.libraries.update(library_id, {"archived": True})
        unpublished = self.intake.accept(self.selection, "未发布").run.run_id

        for run_id, status, code in (
            ("unknown", 404, "NOT_FOUND"),
            (unpublished, 409, "RUN_NOT_READY"),
            (archived, 409, "STATE_CHANGED"),
        ):
            with self.subTest(run_id=run_id):
                response = self.client.get(f"/api/v1/runs/{run_id}/documents")
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.json()["code"], code)

    def test_validates_the_requested_published_version_and_rejects_swapped_sources(self) -> None:
        first = self._publish("在用版本")
        other = self._publish("同库其他发布版本", BuildSelection(True, sample_id="other"))
        root = self.store.path(other.run_id)
        url = f"/api/v1/runs/{other.run_id}/documents"

        response = self.client.get(url)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["run_id"], other.run_id)
        self.assertEqual(response.json()["documents"], [
            doc_summary(document.doc_id, document.source) for document in other.documents
        ])

        (root / "sources.json").write_bytes((self.store.path(first.run_id) / "sources.json").read_bytes())
        damaged = self.client.get(url)
        self.assertEqual(damaged.status_code, 500)
        self.assertEqual(damaged.json()["code"], "STORAGE_ERROR")
        self.assertEqual(self.client.get(f"/api/v1/runs/{first.run_id}/documents").status_code, 200)
