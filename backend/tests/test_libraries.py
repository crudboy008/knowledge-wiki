"""以隔离的合成发布包核对多库持久化、构建归属及访问边界。"""

import unittest
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.tests.test_one_entry import create_fixture_app
from backend.tests.release_fixture import prepare_release
from backend.wiki.api.library_routes import library_router
from backend.wiki.api.material_routes import material_router
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import DEFAULT_LIBRARY_ID, BuildSelection, BuiltinSample, SourceInput
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.library_repository import LibraryRepository


def _intake(store: KnowledgeStore) -> MaterialIntake:
    source = SourceInput("合成公告.txt", "合成主体每股价格为一元。\n".encode(), simulated=True)
    return MaterialIntake(store, {"fixture": BuiltinSample("合成公告", (source,))})


def _publish(store: KnowledgeStore, intake: MaterialIntake, run_id: str) -> None:
    run = intake.start(run_id)
    store.publish(run_id, prepare_release(store.path(run_id), run))


class LibraryTest(unittest.TestCase):
    def test_target_header_receipt_reuse_and_first_publication(self) -> None:
        with TemporaryDirectory() as directory, closing(KnowledgeStore(Path(directory))) as store:
            intake = _intake(store)
            repository = LibraryRepository(store)
            application = FastAPI()
            application.include_router(library_router(lambda: repository))
            application.include_router(material_router(intake, lambda _: None))
            with TestClient(application) as client:
                libraries = "/api/v1/libraries"
                create = client.post(libraries, json={"name": "  新库 Wiki  ", "description": " 本地资料 "})
                self.assertEqual(create.status_code, 201)
                self.assertEqual(create.json()["name"], "新库 Wiki")
                library = create.json()["library_id"]
                path = f"{libraries}/{library}"
                self.assertEqual(client.post(libraries, json={"name": "新库 wiki", "description": ""}).status_code, 409)
                self.assertEqual(client.patch(path, json={"archived": "true"}).status_code, 422)
                self.assertEqual(client.patch(path, json={"current_run_id": None}).status_code, 422)

                def submit(key: str, target: str | None = None, base: str | None = None) -> tuple[int, dict[str, Any]]:
                    headers = {"Idempotency-Key": key.encode().hex()}
                    if target is not None:
                        headers["X-Library-Id"] = target
                    fields = {"confirmed": (None, "true")}
                    if base is None:
                        fields["sample_id"] = (None, "fixture")
                    else:
                        fields.update({"base_run_id": (None, base), "keep_ids": (None, "d0001")})
                    result = client.post("/api/v1/runs", files=fields, headers=headers)
                    return result.status_code, result.json()

                code, receipt = submit("旧客户端")
                self.assertEqual(code, 202)
                first = receipt["run_id"]
                self.assertEqual(submit("无效目标", "")[0], 422)
                self.assertEqual(submit("其他库不能抢占", library)[1]["code"], "BUSY")
                _publish(store, intake, first)
                self.assertEqual(submit("跨库复用", library, first)[0], 409)
                self.assertEqual(submit("旧客户端", library)[1]["code"], "KEY_CONFLICT")

                code, receipt = submit("首次失败", library)
                self.assertEqual(code, 202)
                failed = receipt["run_id"]
                self.assertEqual(client.patch(path, json={"archived": True}).json()["code"], "BUSY")
                store.terminate_dispatch(failed)
                catalog = {row["library_id"]: row for row in client.get(libraries).json()}
                self.assertEqual(catalog[library]["run_ids"], [failed])
                self.assertIsNone(catalog[library]["current_run_id"])

                code, receipt = submit("本库初版", library)
                self.assertEqual(code, 202)
                initial = receipt["run_id"]
                _publish(store, intake, initial)
                code, receipt = submit("本库复用", library, initial)
                self.assertEqual(code, 202)
                next_run = receipt["run_id"]
                _publish(store, intake, next_run)
                catalog = {row["library_id"]: row for row in client.get(libraries).json()}
                self.assertEqual(catalog[library]["run_ids"], [next_run, initial, failed])
                self.assertEqual(catalog[library]["current_run_id"], initial)
                self.assertEqual(catalog[DEFAULT_LIBRARY_ID]["current_run_id"], first)
                self.assertEqual(client.patch(path, json={"current_run_id": first}).status_code, 409)
                self.assertEqual(client.patch(path, json={"current_run_id": failed}).json()["code"], "RUN_NOT_READY")
                current = client.patch(path, json={"current_run_id": next_run}).json()
                self.assertEqual(current["current_run_id"], next_run)
                self.assertFalse(current["evaluation"])
                with store.transaction() as connection:
                    connection.execute("INSERT INTO library_evaluation_runs VALUES (?,?)", (library, initial))
                    connection.execute("INSERT INTO library_evaluation_runs VALUES (?,?)", (DEFAULT_LIBRARY_ID, initial))
                catalog = {row["library_id"]: row for row in client.get(libraries).json()}
                self.assertTrue(catalog[library]["evaluation"])
                self.assertEqual(catalog[library]["evaluation_run_id"], initial)
                self.assertFalse(catalog[DEFAULT_LIBRARY_ID]["evaluation"])

    def test_existing_catalog_migration_archive_and_transient_chats(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            store = KnowledgeStore(root)
            try:
                intake = _intake(store)
                old_run = intake.accept(BuildSelection(True, sample_id="fixture"), "已有发布").run.run_id
                _publish(store, intake, old_run)
                with store.transaction() as connection:
                    connection.execute("DROP TABLE library_evaluation_runs")
                    connection.execute("DROP VIEW library_run_index")
                    connection.execute("DROP TABLE library_run_membership")
                    connection.execute("DROP TABLE libraries")
            finally:
                store.close()
            artifact = root / "runs" / old_run / "pages.json"
            old_pages = artifact.read_bytes()
            libraries = "/api/v1/libraries"
            default = f"{libraries}/{DEFAULT_LIBRARY_ID}"
            runs = "/api/v1/runs"
            chats = "/api/v1/chats"
            with patch("backend.wiki.main.project_key", return_value=None):
                app = create_fixture_app(data_dir=root, sample_root=root / "samples")
                with TestClient(app) as client:
                    prior, = client.get(libraries).json()
                    self.assertEqual(prior["run_ids"], [old_run])
                    self.assertEqual(prior["current_run_id"], old_run)
                    self.assertIsNone(prior["evaluation_run_id"])
                    headers = {"Idempotency-Key": "existing-chat", "X-Wiki-Instance": cast(FastAPI, client.app).state.wiki_instance}
                    payload = {"run_id": old_run}
                    response = client.post(chats, headers=headers, json=payload)
                    self.assertEqual(response.status_code, 201)
                    chat = response.json()["chat_id"]
                    self.assertEqual(client.patch(default, json={"archived": True}).status_code, 200)
                    self.assertEqual(client.get(runs).json()[0]["run_id"], old_run)
                    self.assertEqual(client.get(f"{runs}/{old_run}").status_code, 409)
                    self.assertEqual(client.get(f"{runs}/{old_run}/pages").status_code, 409)
                    self.assertEqual(client.get(f"{runs}/{old_run}/trace").status_code, 409)
                    self.assertEqual(client.get(f"{chats}/{chat}").status_code, 409)
                    self.assertEqual(client.post(chats, headers=headers, json=payload).status_code, 409)
                    self.assertEqual(client.delete(f"{chats}/{chat}").status_code, 409)
                    self.assertEqual(client.patch(default, json={"archived": False}).status_code, 200)
                    self.assertEqual(client.get(f"{chats}/{chat}").status_code, 200)
                    self.assertEqual(client.patch(default, json={"favorite": True, "name": "并购尽调"}).status_code, 200)
                    extra = client.post(libraries, json={"name": "默认知识库", "description": ""})
                    self.assertEqual(extra.status_code, 201)
                    extra_id = extra.json()["library_id"]
                with TestClient(app) as client:
                    catalog = {row["library_id"]: row for row in client.get(libraries).json()}
                    self.assertEqual(set(catalog), {DEFAULT_LIBRARY_ID, extra_id})
                    prior = catalog[DEFAULT_LIBRARY_ID]
                    self.assertEqual(prior["name"], "并购尽调")
                    self.assertEqual(catalog[extra_id]["name"], "默认知识库")
                    self.assertTrue(prior["favorite"])
                    self.assertEqual(prior["current_run_id"], old_run)
                    self.assertEqual(client.get(f"{chats}/{chat}").status_code, 404)
            self.assertEqual(artifact.read_bytes(), old_pages)
