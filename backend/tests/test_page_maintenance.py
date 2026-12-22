"""只在临时库用合成材料验证候选、历史、回滚与切换。"""
import json
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import TestCase
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.tests.release_fixture import prepare_release
from backend.wiki.api.library_routes import library_router
from backend.wiki.api.maintenance_routes import maintenance_router
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildError, BuildSelection, BuiltinSample, SourceInput, digest
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.library_repository import LibraryRepository
from backend.wiki.infrastructure.maintenance import require_chat_version
from backend.wiki.infrastructure.material_files import json_bytes


class MaintenanceFixture(TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name)
        self.store = KnowledgeStore(self.path)
        self.addCleanup(lambda: self.store.close())
        app = FastAPI()
        app.include_router(maintenance_router(lambda: self.store))
        app.include_router(library_router(lambda: LibraryRepository(self.store)))
        self.client = self.enterContext(TestClient(app))
        sample = BuiltinSample("公告", (SourceInput("公告.md", "合成内容。".encode()),))
        intake = MaterialIntake(self.store, {"demo": sample})
        run = intake.accept(BuildSelection(True, sample_id="demo"), "original").run.run_id
        prepared = intake.start(run)
        root = self.store.path(run)
        proof = prepare_release(root, prepared)
        manifest = json.loads((root / "pages.json").read_bytes())
        categories = {"_schema": "知识规范", "_index": "知识索引", "SKILL": "阅读指南", "escalations": "风险清单"}
        for entry in manifest["pages"]:
            entry["category"] = categories.get(entry["page_id"], entry["category"])
            if entry["page_id"] == "SKILL":
                entry["page_id"] = "skill"
        page = {**manifest["pages"][-1], "page_id": "second", "path": "wiki/entities/second.md", "title": "另一页"}
        manifest["pages"].append(page)
        manifest["pages"][1]["links"].append("second")
        self.cid = prepared.documents[0].citations[0].cid
        for file, raw in {
            "pages.json": json_bytes(manifest), page["path"]: f"# 另一页\n另一个主体 [{self.cid}]\n".encode(),
            "wiki/_index.md": b"# Index\n[[example]]\n[[second]]\n",
        }.items():
            (root / file).write_bytes(raw)
            proof.digests[file] = digest(raw)
        self.store.publish(run, proof)
        self.original = run
        self.library = "/api/v1/libraries/default"
        self.pages = self.library + "/pages"

    def get(self, path: str, run: str) -> Any:
        result = self.client.get(path, params={"run_id": run, "include_deleted": "true"})
        self.assertEqual(result.status_code, 200, result.text)
        return result.json()

    def info(self, run: str, page: str = "example") -> dict[str, Any]:
        return next(p for p in self.get(self.pages, run) if p["page_id"] == page)

    def submit(self, run: str, action: str, page: str = "example", *, status: int = 202,
               key: str = "request", **values: Any) -> str:
        data = {"action": action, "base_run_id": run, "expected_revision_id": self.info(run,page)["revision_id"], **values}
        result = self.client.post(f"{self.pages}/{page}/changes", json=data, headers={"Idempotency-Key": key})
        self.assertEqual(result.status_code, status, result.text)
        return str(result.json().get("run_id") or result.json()["code"])

    def switch(self, old: str, new: str, status: int = 200) -> None:
        result = self.client.patch(self.library, json={"current_run_id":new, "expected_current_run_id":old})
        self.assertEqual(result.status_code, status, result.text)
        if status == 200:
            self.assertEqual(result.json()["current_run_id"], new)


class MaintenanceTest(MaintenanceFixture):
    def test_switch_replays_receipt_without_switching_again(self) -> None:
        old = self.original
        candidate = self.submit(old, "rename", name="notice")
        body = {"expected_current_run_id": old, "current_run_id": candidate}
        headers = {"Idempotency-Key": "switch-once"}
        first = self.client.patch(self.library, json=body, headers=headers)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.client.patch(self.library, json=body, headers=headers).json(), first.json())
        other = {"expected_current_run_id": candidate, "current_run_id": old}
        self.assertEqual(self.client.patch(self.library, json=other, headers=headers).status_code, 409)
        self.switch(candidate, old)
        self.assertEqual(self.client.patch(self.library, json=body, headers=headers).json(), first.json())
        self.assertEqual(self.client.get("/api/v1/libraries").json()[0]["current_run_id"], old)

    def test_edit_switch_restart(self) -> None:
        old = self.original
        initial = self.info(old)
        content = f"# 新主体\n修订 [{self.cid}]\n"
        new = self.submit(old, "edit", content=content)
        self.assertEqual(new, self.submit(old, "edit", content=content))
        self.submit(old,"edit",content="不同",status=409)
        changes = self.get(f"/api/v1/runs/{new}/changes",new)
        self.assertEqual(changes["status"], "candidate")
        self.assertIn("example", changes["changed_page_ids"])
        with self.store.transaction() as db:
            with self.assertRaises(BuildError):
                require_chat_version(db, new)
        self.switch(old, new)
        self.switch(old, old, 409)
        self.submit(old, "edit", key="stale", content=content, status=409)
        self.store.close()
        self.store = KnowledgeStore(self.path)
        self.assertEqual(initial, self.info(old))
        path = self.pages + "/example/revisions"
        history = self.get(path, new)
        self.assertEqual([r["action"] for r in history], ["edit", "baseline"])
        self.assertEqual(self.get(path + "/" + history[0]["revision_id"], new)["content"], content)
        self.switch(new, old)
        with self.store.transaction() as db:
            require_chat_version(db, new)

    def test_delete_rename_restore(self) -> None:
        old = self.original
        first = self.info(old)
        deleted = self.submit(old, "delete", confirmed=True)
        self.assertTrue(self.info(deleted)["deleted"])
        self.switch(old, deleted)
        renamed = self.submit(deleted,"rename","second",key="second",name="example")
        self.switch(deleted, renamed)
        target = first["revision_id"]
        self.assertEqual(self.submit(renamed,"restore",revision_id=target,key="conflict",status=409),"PAGE_PATH_CONFLICT")
        found = self.submit(renamed,"restore",revision_id=target,key="again",restore_name="back")
        self.assertEqual(self.info(found)["path"], "wiki/entities/back.md")
        self.assertEqual(self.info(found,"second"), self.info(renamed,"second"))
        self.assertEqual(self.info(found)["restore_from"],target)
        self.switch(renamed, found)

    def test_failed_write_and_discard(self) -> None:
        old = self.original
        first = self.info(old)
        with patch("backend.wiki.infrastructure.page_history.os.link", side_effect=OSError("合成故障")):
            self.submit(old,"rename",name="newname",status=500)
        self.assertEqual(self.info(old), first)
        new = self.submit(old,"rename",name="newname")
        for _ in range(2):
            res = self.client.post(f"/api/v1/runs/{new}/discard",headers={"Idempotency-Key":"discard"})
            self.assertEqual(res.status_code,200,res.text)
        self.switch(old,new,409)

    def test_failed_pointer_update_rolls_back_activation(self) -> None:
        old = self.original
        new = self.submit(old, "rename", name="notice")
        self.assertEqual(self.client.post("/api/v1/libraries", json={"name": "占用", "description": ""}).status_code, 201)
        # 候选登记启用后，库名校验失败，当前指针尚未更新。
        response = self.client.patch(self.library, json={"current_run_id": new, "expected_current_run_id": old, "name": "占用"})
        self.assertEqual(response.status_code, 409)
        self.assertIn("同名知识库", response.json()["message"])
        self.assertEqual(self.get(f"/api/v1/runs/{new}/changes", new)["status"], "candidate")
        library = next(r for r in self.client.get("/api/v1/libraries").json() if r["library_id"] == "default")
        self.assertEqual(library["current_run_id"], old)
        self.switch(old, new)
