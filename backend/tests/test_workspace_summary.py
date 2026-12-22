"""用隔离发布包验证工作空间概览、会话归属与读取边界。"""

import unittest
from contextlib import ExitStack
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.tests.test_one_entry import create_fixture_app
from backend.tests.release_fixture import prepare_release
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import DEFAULT_LIBRARY_ID, BuildSelection, BuiltinSample, SourceInput
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.chat_repository import Chat
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.library_repository import LibraryRepository


class WorkspaceSummaryTest(unittest.TestCase):
    def setUp(self) -> None:
        stack = ExitStack()
        self.addCleanup(stack.close)
        self.root = Path(stack.enter_context(TemporaryDirectory()))
        self.store = KnowledgeStore(self.root)
        stack.callback(self.store.close)
        self.libraries = LibraryRepository(self.store)
        self.builtins = {
            "sample": BuiltinSample("合成资料", tuple(
                SourceInput(f"合成资料{index}.md", f"合成主体{index}。\n".encode(), simulated=index % 2 == 0)
                for index in range(6)
            )),
        }
        self.intake = MaterialIntake(self.store, self.builtins)

    def _publish(self, name: str, library_id: str = DEFAULT_LIBRARY_ID) -> str:
        selection = BuildSelection(True, sample_id="sample", library_id=library_id)
        run = self.intake.start(self.intake.accept(selection, name).run.run_id)
        proof = prepare_release(self.store.path(run.run_id), run)
        self.assertEqual(self.store.publish(run.run_id, proof).status, "ready")
        return run.run_id

    def _client(self) -> TestClient:
        stack = ExitStack()
        self.addCleanup(stack.close)
        stack.enter_context(patch("backend.wiki.main.project_key", return_value=None))
        return stack.enter_context(TestClient(create_fixture_app(data_dir=self.root, sample_root=self.root / "samples")))

    def test_overview_matches_original_readers_without_reading_events_or_opening_pages_twice(self) -> None:
        run_id = self._publish("概览")
        client = self._client()
        root = self.store.path(run_id)
        detail = client.get(f"/api/v1/runs/{run_id}").json()
        catalog = client.get(f"/api/v1/runs/{run_id}/pages").json()
        files = [root / "pages.json", *root.glob("wiki/**/*.md")]
        with (
            patch.object(BuildRepository, "detail", side_effect=AssertionError("不得加载构建详情")),
            patch.object(Path, "read_bytes", autospec=True, side_effect=Path.read_bytes) as read,
        ):
            response = client.get(f"/api/v1/runs/{run_id}/overview")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {
            "run_id": run_id, "document_count": len(detail["documents"]),
            "page_count": len(catalog), "documents": detail["documents"][:4],
        })
        self.assertEqual(response.json()["document_count"], 6)
        self.assertEqual(len(response.json()["documents"]), 4)
        self.assertCountEqual([call.args[0] for call in read.call_args_list if call.args[0] in files], files)
        self.assertNotIn(root / "events.jsonl", [call.args[0] for call in read.call_args_list])

        (root / "wiki" / "_schema.md").write_text("发布后被替换", encoding="utf-8")
        failed = client.get(f"/api/v1/runs/{run_id}/overview")
        self.assertEqual(failed.status_code, 500)
        self.assertEqual(failed.json()["code"], "STORAGE_ERROR")

    def test_library_chats_checks_only_versions_with_chats_and_omits_corrupt_version(self) -> None:
        other = self.libraries.create("隔离库", "").library_id
        valid = self._publish("同库正常版")
        damaged = self._publish("同库损坏版")
        self._publish("同库空会话版")
        foreign = self._publish("其他知识库版", other)
        client = self._client()

        def chat(version: str, key: str) -> Chat:
            reply = client.post("/api/v1/chats", json={"run_id": version}, headers={
                "Idempotency-Key": key, "X-Wiki-Instance": cast(FastAPI, client.app).state.wiki_instance,
            })
            self.assertEqual(reply.status_code, 201)
            return cast(Chat, reply.json())

        first = chat(valid, "first")
        chat(damaged, "damaged")
        last = chat(valid, "last")
        outside = chat(foreign, "foreign")
        expected = sorted([first, last], key=lambda item: (item["updated_at"], item["chat_id"]), reverse=True)
        (self.store.path(damaged) / "wiki" / "_index.md").write_text("发布后被替换", encoding="utf-8")

        with patch.object(KnowledgeStore, "published_sources", autospec=True,
                          side_effect=KnowledgeStore.published_sources) as verify:
            response = client.get(f"/api/v1/libraries/{DEFAULT_LIBRARY_ID}/chats")
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json(), {"library_id": DEFAULT_LIBRARY_ID, "chats": expected,
                                           "failed_run_ids": [damaged]})
        self.assertCountEqual([call.args[2] for call in verify.call_args_list], [valid, damaged])

        self.assertEqual(client.get(f"/api/v1/libraries/{other}/chats").json(),
                         {"library_id": other, "chats": [outside], "failed_run_ids": []})
        self.assertEqual(client.get("/api/v1/chats", params={"run_id": valid}).json(), expected)

    def test_access_rejects_unknown_and_archived_and_overview_rejects_unpublished(self) -> None:
        library_id = self.libraries.create("下架库", "").library_id
        archived = self._publish("下架版本", library_id)
        selection = BuildSelection(True, sample_id="sample")
        failed = self.intake.accept(selection, "未发布").run.run_id
        self.store.terminate_dispatch(failed)
        self.libraries.update(library_id, {"archived": True})
        client = self._client()

        for route, status, code in (
            ("/runs/unknown/overview", 404, "NOT_FOUND"),
            (f"/runs/{archived}/overview", 409, "STATE_CHANGED"),
            (f"/runs/{failed}/overview", 409, "RUN_NOT_READY"),
            ("/libraries/unknown/chats", 404, "NOT_FOUND"),
            (f"/libraries/{library_id}/chats", 409, "STATE_CHANGED"),
        ):
            with self.subTest(route=route):
                response = client.get(f"/api/v1{route}")
                self.assertEqual(response.status_code, status)
                self.assertEqual(response.json()["code"], code)

        with patch.object(KnowledgeStore, "published_sources") as verify:
            response = client.get(f"/api/v1/libraries/{DEFAULT_LIBRARY_ID}/chats")
        self.assertEqual(response.json(), {"library_id": DEFAULT_LIBRARY_ID, "chats": [], "failed_run_ids": []})
        verify.assert_not_called()
