"""仅用临时合成库验证页面历史、原件证据和整笔回滚。"""
import json
import os
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from threading import Barrier
from typing import Any
from unittest.mock import patch

from backend.tests.release_fixture import prepare_release
from backend.tests.test_page_maintenance import MaintenanceFixture
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildError, BuildSelection, PreparedRun, SourceInput, digest
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.library_repository import LibraryRepository
from backend.wiki.infrastructure.maintenance import require_chat_version
from backend.wiki.infrastructure.material_files import json_bytes
from backend.wiki.infrastructure.page_history import Pages, ancestry, heads, model_write, published
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.runtime.files import Evidence, PageInfo, PageSnapshot, Span


class PageHistoryTest(MaintenanceFixture):
    def test_organizer_history_uses_explicit_rename_only(self) -> None:
        from backend.wiki.infrastructure.page_history import read_revision, snapshot_entry

        initial = self.info(self.original)
        append = self.start_append(self.original)
        run = append.run_id
        page = PageSnapshot(PageInfo("example", "entities", "合成主体"),
                            ("# 合成主体", f"合成主体 [{self.cid}]"), (Evidence(self.cid, Span(2, 2)),))
        new = replace(page, info=replace(page.info, id="renamed", title="新名"),
                      lines=("# 新名", page.lines[1]), renamed_from="example")
        for _ in range(2):
            model_write(self.store, run, {"renamed": (page, new)}, "重命名与重定向", "rename")
        newer = replace(new, lines=("# 新名", f"修改后 [{self.cid}]"))
        model_write(self.store, run, {"renamed": (new, newer)}, "局部编辑", "edit")
        with self.assertRaises(BuildError):
            model_write(self.store, run, {"renamed": (new, newer)}, "局部编辑", "stale")
        with self.store.transaction() as db:
            active = heads(db, run)
            self.assertNotIn("example", active)
            chain = ancestry(db, active["renamed"])
            self.assertEqual([row["page_id"] for row in chain], ["renamed", "renamed", "example"])
            self.assertEqual(chain[-1]["revision_id"], initial["revision_id"])
            self.assertEqual(read_revision(self.store, chain[1])[1], "\n".join(new.lines) + "\n")
        pages = self.base_pages(self.original)
        pages.pop("example")
        pages["renamed"] = snapshot_entry(newer), "\n".join(newer.lines) + "\n"
        index, body = pages["_index"]
        pages["_index"] = index.model_copy(update={"links": ("renamed", "second")}), body.replace("[[example]]", "[[renamed]]")
        self.finish_append(append, pages, ("example", "renamed", "_index"))
        path = f"{self.pages}/renamed/revisions"
        history = self.get(path, run)
        self.assertEqual([revision["page_id"] for revision in history], ["renamed", "renamed", "example"])
        self.assertEqual(history[1]["parent_revision_id"], initial["revision_id"])
        detail = self.get(f"{path}/{initial['revision_id']}", run)
        self.assertEqual(detail, self.get(f"{self.pages}/example/revisions/{initial['revision_id']}", self.original))

    def start_append(self, base: str) -> PreparedRun:
        intake = MaterialIntake(self.store, {})
        accepted = intake.accept(BuildSelection(True, base_run_id=base, operation="append",
                                                 files=(SourceInput("补充.md", "合成补充。".encode()),)), "append")
        return intake.start(accepted.run.run_id)

    def base_pages(self, run: str) -> Pages:
        with self.store.transaction() as db:
            return published(self.store, db, run)[1]

    def finish_append(self, run: PreparedRun, pages: Pages, written: tuple[str, ...]) -> str:
        assert run.derived_base is not None
        root = self.store.path(run.run_id)
        proof = prepare_release(root, run)
        report = json.loads((root / "report.json").read_bytes())
        report["append"] = {
            "base_run_id": run.derived_base.run_id,
            "inherited_doc_ids": [doc.doc_id for doc in run.derived_base.documents],
            "new_doc_ids": [run.documents[-1].doc_id],
            "inherited_unchecked": [asdict(part) for part in run.derived_base.unchecked],
            "organizer_available_pages": [page.info.id for page in run.derived_base.pages],
            "organizer_read_pages": [], "organizer_written_pages": list(written),
        }
        files = {entry.path: body.encode() for entry, body in pages.values()}
        files["report.json"] = json_bytes(report)
        files["pages.json"] = json_bytes({"run_id": run.run_id, "stable_link_ids": True,
                                         "pages": [entry.model_dump(mode="json") for entry, _ in pages.values()]})
        for file in proof.digests.keys() - files.keys() - {"plan.json"}:
            (root / file).unlink()
            del proof.digests[file]
        for file, raw in files.items():
            (root / file).write_bytes(raw)
            proof.digests[file] = digest(raw)
        self.assertEqual(self.store.publish(run.run_id, proof).status, "ready")
        return run.run_id

    def snapshot(self, key: str, title: str, fact: str) -> PageSnapshot:
        return PageSnapshot(PageInfo(key, "entities", title), (f"# {title}", f"{fact} [{self.cid}]"),
                            (Evidence(self.cid, Span(2, 2)),))

    def test_three_model_revisions_restore_middle_after_other_page_changed(self) -> None:
        base = self.original
        run = self.start_append(base)
        before = self.snapshot("example", "合成主体", "合成主体")
        drafts = [replace(before, lines=(before.lines[0], f"{word} [{self.cid}]")) for word in ("甲稿", "乙稿", "丙稿")]
        path = f"{self.pages}/example/revisions"
        initial_count = len(self.get(path, base))
        for index, (previous, draft) in enumerate(zip([before, *drafts], drafts)):
            changes = {"example": (previous, draft)}
            model_write(self.store, run.run_id, changes, "局部编辑", f"edit-{index}")
            model_write(self.store, run.run_id, changes, "局部编辑", f"edit-{index}")
            if index:
                with self.assertRaises(BuildError):
                    model_write(self.store, run.run_id, {"example": (before, draft)}, "局部编辑", "expired")
            self.assertEqual(len(self.get(path, base)), initial_count)
        with self.store.transaction() as db, self.assertRaises(BuildError):
            require_chat_version(db, run.run_id)
        pages = self.base_pages(base)
        pages["example"] = pages["example"][0], "\n".join(drafts[-1].lines) + "\n"
        append = self.finish_append(run, pages, ("example",))
        history = self.get(path, append)
        self.assertEqual(len(history), 4)
        for revision, draft in zip(history, reversed(drafts)):
            self.assertEqual((revision["run_id"], revision["actor"], revision["action"]), (append, "model", "局部编辑"))
            self.assertTrue(revision["created_at"])
            detail = self.get(f"{path}/{revision['revision_id']}", append)
            self.assertEqual(detail["content"], "\n".join(draft.lines) + "\n")
            self.assertEqual(detail["evidence"], [{"cid": self.cid, "start": 2, "end": 2}])
        self.switch(base, append)
        other = self.submit(append, "edit", "second", key="other", content=f"# 另一页\n后来修改 [{self.cid}]\n")
        self.switch(append, other)
        middle = history[1]["revision_id"]
        result = self.submit(other, "restore", revision_id=middle)
        self.assertEqual(self.info(result, "second"), self.info(other, "second"))
        self.assertEqual(self.info(other)["revision_id"], history[0]["revision_id"])
        self.switch(other, result)
        self.store.close()
        self.store = KnowledgeStore(self.path)
        chain = self.get(path, result)
        self.assertEqual(chain[0]["restore_from"], middle)
        self.assertEqual(chain[1:], history)
        self.assertEqual(self.get(f"{path}/{chain[0]['revision_id']}", result)["content"], "\n".join(drafts[1].lines) + "\n")

    def test_model_conflicts_and_partial_failures_roll_back_entire_action(self) -> None:
        run = self.start_append(self.original).run_id
        first = self.snapshot("example", "合成主体", "合成主体")
        second = self.snapshot("second", "另一页", "另一个主体")
        new_first = self.snapshot("example", "合成主体", "甲的新稿")
        new_second = self.snapshot("second", "另一页", "乙的新稿")
        model_write(self.store, run, {"second": (second, new_second)}, "局部编辑", "winner")
        with self.store.transaction() as db:
            initial = {key: row["revision_id"] for key, row in heads(db, run).items()}
        with self.assertRaises(BuildError) as stale:
            model_write(self.store, run, {"example": (first, new_first), "second": (second, new_second)}, "局部编辑", "lost")
        self.assertEqual(stale.exception.code, "STATE_CHANGED")
        with self.assertRaises(BuildError) as duplicate:
            model_write(self.store, run, {"example": (None, new_first)}, "创建页面", "duplicate")
        self.assertEqual(duplicate.exception.code, "STATE_CHANGED")
        later_second = self.snapshot("second", "另一页", "乙的下一稿")
        changes = {"example": (first, new_first), "second": (new_second, later_second)}
        original_link = os.link

        def fail_second(*paths: Any) -> None:
            if link.call_count == 2:
                raise OSError("合成第二次落盘失败")
            original_link(*paths)

        with patch("backend.wiki.infrastructure.page_history.os.link", side_effect=fail_second) as link:
            with self.assertRaises(OSError):
                model_write(self.store, run, changes, "局部编辑", "retry")
            self.assertEqual(link.call_count, 2)
        self.assertFalse(list((self.path / "revisions").glob("*.tmp")))
        with self.store.transaction() as db:
            self.assertEqual({key: row["revision_id"] for key, row in heads(db, run).items()}, initial)
            actions = db.execute("SELECT action_key FROM revision_actions WHERE run_id=?", (run,)).fetchall()
            self.assertEqual([row[0] for row in actions], ["winner"])
            db.execute("CREATE TEMP TRIGGER fail_revision BEFORE INSERT ON page_revisions "
                       "WHEN NEW.page_id='second' BEGIN SELECT RAISE(ABORT, '合成登记失败'); END")
        with self.assertRaises(sqlite3.IntegrityError):
            model_write(self.store, run, changes, "局部编辑", "retry")
        with self.store.transaction() as db:
            db.execute("DROP TRIGGER fail_revision")
            self.assertEqual({key: row["revision_id"] for key, row in heads(db, run).items()}, initial)
            registered = db.execute("SELECT count(*) FROM page_revisions WHERE run_id=?", (run,)).fetchone()[0]
            self.assertEqual(registered, 1)
        model_write(self.store, run, changes, "局部编辑", "retry")
        with self.store.transaction() as db:
            result = heads(db, run)
            self.assertEqual(result["example"]["parent_revision_id"], initial["example"])
            self.assertEqual(result["second"]["parent_revision_id"], initial["second"])

    def test_only_one_writer_can_commit_against_the_same_page_revision(self) -> None:
        run = self.start_append(self.original).run_id
        origin = self.snapshot("example", "合成主体", "合成主体")
        together = Barrier(2, timeout=10)

        def write(fact: str) -> str:
            after = self.snapshot("example", "合成主体", fact)
            together.wait()
            try:
                model_write(self.store, run, {"example": (origin, after)}, "局部编辑", fact)
            except BuildError as error:
                return error.code
            return "saved"

        with ThreadPoolExecutor(max_workers=2) as workers:
            self.assertCountEqual(list(workers.map(write, ("甲窗口", "乙窗口"))), ["saved", "STATE_CHANGED"])
        with self.store.transaction() as db:
            chain = ancestry(db, heads(db, run)["example"])
            self.assertEqual(len(chain), 2)
            self.assertEqual(db.execute("SELECT count(*) FROM revision_actions WHERE run_id=?", (run,)).fetchone()[0], 1)

    def test_append_creates_new_identity_for_deleted_name_and_keeps_its_inbound_links(self) -> None:
        base = self.original
        old = self.info(base)
        deleted = self.submit(base, "delete", confirmed=True)
        self.switch(base, deleted)
        self.assertNotIn("example", {item.page.page_id for item in VersionReader(self.store).read_inquiry_pages(deleted)})
        self.assertIn("example", {item.page.page_id for item in VersionReader(self.store).read_inquiry_pages(base)})
        deletion = self.info(deleted)
        run = self.start_append(deleted)
        simulated_reuse = self.snapshot("example", "同名新知识页", "独立内容")
        with self.assertRaises(BuildError) as reuse:
            model_write(self.store, run.run_id, {"example": (None, simulated_reuse)}, "创建页面", "reuse-old-id")
        self.assertEqual(reuse.exception.code, "STATE_CHANGED")
        pages = self.base_pages(deleted)
        original, _ = self.base_pages(base)["example"]
        pages["replacement"] = original.model_copy(update={"page_id": "replacement", "title": "同名新知识页"}), f"# 同名新知识页\n独立内容 [{self.cid}]\n"
        index, _ = pages["_index"]
        pages["_index"] = index.model_copy(update={"links": ("second", "replacement")}), "# 索引\n[[second]]\n[[replacement]]\n"
        second, _ = pages["second"]
        pages["second"] = second.model_copy(update={"links": ("replacement",)}), f"# 另一页\n引用 [[replacement]] [{self.cid}]\n"
        added = self.finish_append(run, pages, ("replacement", "_index", "second"))
        self.switch(deleted, added)
        candidate = self.info(added, "replacement")
        self.assertIsNone(candidate["parent_revision_id"])
        self.assertEqual(self.info(added), deletion)
        old_revision = old["revision_id"]
        self.assertEqual(self.submit(added, "restore", revision_id=old_revision, status=409, key="default-name"), "PAGE_PATH_CONFLICT")
        self.assertEqual(self.submit(added, "restore", revision_id=old_revision, status=409, key="other-name", restore_name="second"), "PAGE_PATH_CONFLICT")
        self.assertEqual(len(self.store.list_runs()), 3)
        wrong_history = self.client.get(f"{self.pages}/replacement/revisions/{old_revision}", params={"run_id": added})
        self.assertEqual(wrong_history.status_code, 404)
        restored = self.submit(added, "restore", revision_id=old_revision, key="restore", restore_name="recovered")
        self.assertEqual(self.info(restored, "replacement"), candidate)
        self.assertEqual(self.info(restored, "second"), self.info(added, "second"))
        self.assertEqual(self.base_pages(restored)["second"], self.base_pages(added)["second"])
        history = self.get(f"{self.pages}/example/revisions", restored)
        self.assertEqual([row["revision_id"] for row in history[1:]], [deletion["revision_id"], old_revision])
        self.assertEqual(history[0]["path"], "wiki/entities/recovered.md")
        self.switch(added, restored)
        pages_by_id = {item.page.page_id: item for item in VersionReader(self.store).read_inquiry_pages(restored)}
        self.assertIn("example", pages_by_id)
        self.assertIn("replacement", pages_by_id)

    def test_restore_resolves_old_file_name_at_the_selected_revision(self) -> None:
        first = self.submit(self.original, "rename", name="foo", key="first-rename")
        self.switch(self.original, first)
        old_body = f"# 另一页\n参见 [[foo]] [{self.cid}]\n"
        linked = self.submit(first, "edit", "second", content=old_body, key="link")
        self.switch(first, linked)
        historical = self.info(linked, "second")["revision_id"]
        self.assertEqual(self.base_pages(linked)["second"][1], old_body)
        renamed = self.submit(linked, "rename", name="bar", key="second-rename")
        self.switch(linked, renamed)
        edited = self.submit(renamed, "edit", "second", content=f"# 另一页\n后来修改 [{self.cid}]\n", key="edit")
        self.switch(renamed, edited)
        append = self.start_append(edited)
        pages = self.base_pages(edited)
        replacement = pages["example"][0].model_copy(update={"page_id": "foo", "path": "wiki/entities/foo.md"})
        pages["foo"] = replacement, f"# 独立新页\n合成资料 [{self.cid}]\n"
        index, body = pages["_index"]
        pages["_index"] = index.model_copy(update={"links": (*index.links, "foo")}), body + "\n[[foo]]\n"
        occupied = self.finish_append(append, pages, ("foo", "_index"))
        self.switch(edited, occupied)

        restored = self.submit(occupied, "restore", "second", revision_id=historical, key="restore-old-link")
        pages = self.base_pages(restored)
        self.assertEqual(pages["second"][0].path, "wiki/entities/second.md")
        self.assertEqual(pages["second"][0].links, ("example",))
        self.assertEqual(pages["second"][1], old_body.replace("[[foo]]", "[[example]]"))
        self.assertEqual(self.info(restored), self.info(occupied))
        self.assertEqual(self.info(restored, "foo"), self.info(occupied, "foo"))
        self.switch(occupied, restored)
        history = self.get(f"{self.pages}/second/revisions/{historical}", restored)
        self.assertEqual(history["content"], old_body)

        deleted = self.submit(restored, "delete", confirmed=True, key="delete-target")
        self.switch(restored, deleted)
        count = len(self.store.list_runs())
        self.assertEqual(self.submit(deleted, "restore", "second", revision_id=historical,
                                     key="target-missing", status=409), "PAGE_LINK_UNAVAILABLE")
        self.assertEqual(len(self.store.list_runs()), count)

    def test_legacy_baseline_is_idempotent_and_missing_history_never_substitutes_text(self) -> None:
        base = self.original
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM page_revisions").fetchone()[0], 0)
        before = self.get(self.pages, base)
        self.store.close()
        self.store = KnowledgeStore(self.path)
        self.assertEqual(self.get(self.pages, base), before)
        with self.store.transaction() as db:
            self.assertEqual(db.execute("SELECT count(*) FROM page_revisions").fetchone()[0], len(before))
        original = self.info(base)["revision_id"]
        revised = self.submit(base, "edit", content=f"# 新正文\n合成内容 [{self.cid}]\n")
        self.switch(base, revised)
        original_body = self.path / "revisions" / f"{original}.md"
        stored_text = original_body.read_bytes()
        original_body.unlink()
        result = self.client.get(f"{self.pages}/example/revisions/{original}", params={"run_id": revised})
        self.assertEqual(result.status_code, 500)
        self.assertEqual(result.json()["code"], "STORAGE_ERROR")
        self.assertIn("历史修订的完整正文", result.json()["message"])
        self.assertEqual(self.submit(revised, "restore", revision_id=original, status=500, key="missing"), "STORAGE_ERROR")
        self.assertIn("example", {page.page_id for page in VersionReader(self.store).read_pages(base)})
        original_body.write_bytes(stored_text)
        current_revision = self.info(revised)["revision_id"]
        with self.store.transaction() as db:
            sources, _ = self.store.published_sources(db, revised)
        (self.store.path(revised) / sources.documents[0].snapshot.path).unlink()
        restore = self.client.post(f"{self.pages}/example/changes", headers={"Idempotency-Key": "missing-source"},
                                   json={"action": "restore", "base_run_id": revised,
                                         "expected_revision_id": current_revision, "revision_id": original})
        self.assertEqual(restore.status_code, 500)
        self.assertEqual(restore.json()["code"], "STORAGE_ERROR")
        self.assertEqual(len(self.store.list_runs()), 2)

    def test_history_and_restore_use_only_the_selected_library(self) -> None:
        library = LibraryRepository(self.store).create("另一合成库", "")
        intake = MaterialIntake(self.store, {})
        source = SourceInput("另一库.md", "另一来源。".encode())
        accepted = intake.accept(BuildSelection(True, files=(source,), library_id=library.library_id), "other-library")
        other = intake.start(accepted.run.run_id)
        self.store.publish(other.run_id, prepare_release(self.store.path(other.run_id), other))
        foreign_url = f"/api/v1/libraries/{library.library_id}/pages/example/revisions"
        foreign = self.get(foreign_url, other.run_id)[0]["revision_id"]
        self.assertNotEqual(foreign, self.info(self.original)["revision_id"])
        result = self.client.get(f"{self.pages}/example/revisions", params={"run_id": other.run_id})
        self.assertEqual(result.status_code, 404)
        self.assertEqual(self.submit(self.original, "restore", revision_id=foreign, status=409), "STATE_CHANGED")
        self.assertEqual(len(self.store.list_runs()), 2)

    def test_revision_chain_rejects_missing_or_wrong_page_and_broken_head_mapping(self) -> None:
        base = self.original
        revised = self.submit(base, "edit", content=f"# 新正文\n合成内容 [{self.cid}]\n")
        parent_of_other_page = self.info(base, "second")["revision_id"]
        head = self.info(revised)["revision_id"]
        path = f"{self.pages}/example/revisions"
        for invalid in ("missing", parent_of_other_page, head):
            with self.subTest(invalid=invalid):
                with self.store.transaction() as db:
                    db.execute("UPDATE page_revisions SET parent_revision_id=? WHERE revision_id=?", (invalid, head))
                result = self.client.get(path, params={"run_id": revised})
                self.assertEqual(result.status_code, 500)
                self.assertEqual(result.json()["code"], "STORAGE_ERROR")
        with self.store.transaction() as db:
            db.execute("UPDATE version_pages SET revision_id='missing' WHERE run_id=? AND page_id='example'", (revised,))
        result = self.client.get(path, params={"run_id": revised})
        self.assertEqual(result.status_code, 500)
        self.assertEqual(result.json()["code"], "STORAGE_ERROR")
