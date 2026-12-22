"""使用公开格式的合成文本核对资料、持久登记和请求入口。"""

import json
import sqlite3
import unittest
from dataclasses import replace
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.tests.test_one_entry import create_fixture_app
from backend.wiki.api.material_routes import material_router
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BilingualMap, BuildError, BuildSelection, BuiltinSample, LineMapping, SourceInput, digest
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.candidate_journal import begin_group, finish_group
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore, now
from backend.wiki.infrastructure.material_files import read_source
from backend.wiki.runtime.files import PageInfo, PageSnapshot
from backend.wiki.runtime.knowledge_editor import path_for, references
from backend.wiki.runtime.operation_journal import _pack
from backend.tests.release_fixture import prepare_release


def _translation() -> SourceInput:
    original = b"<html>Example only</html>"
    chinese = "# 测试材料\r\n\r\n标的：模拟主体\r\n".encode("utf-8-sig")
    standard = "# 测试材料\n\n标的：模拟主体\n".encode()
    english = b"Heading\nTechnical description\nTarget: synthetic entity\nMerged onto the prior line in Chinese\n"
    return SourceInput(
        "公告.md", chinese, "2026-12-01", "https://example.org/filing", True, english, original,
        BilingualMap(digest(standard), digest(english), (LineMapping((3, 3), (3, 4)),), digest(original)),
    )


class MaterialIntakeTest(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("backend.wiki.main.project_key", return_value=None))
        self.data = TemporaryDirectory()
        self.addCleanup(self.data.cleanup)
        self.store = KnowledgeStore(Path(self.data.name))
        self.addCleanup(lambda: self.store.close())
        self.intake = MaterialIntake(self.store, {"demo": BuiltinSample("测试小样", (_translation(),))})

    def _publish(self, label: str, selection: BuildSelection | None = None) -> str:
        request = selection or BuildSelection(True, sample_id="demo")
        run = self.intake.accept(request, label).run
        prepared = self.intake.start(run.run_id)
        root = self.store.path(run.run_id)
        proof = prepare_release(root, prepared)
        self.assertEqual(self.store.publish(run.run_id, proof).status, "ready")
        return run.run_id

    def test_publish_rejects_unchecked_fragments_empty_files_and_stale_digests(self) -> None:
        run_id = self.intake.accept(BuildSelection(True, sample_id="demo"), "门禁").run.run_id
        prepared = self.intake.start(run_id)
        root = self.store.path(run_id)
        proof = prepare_release(root, prepared)
        for candidate in (replace(proof, checked=frozenset({"其他片段"})), replace(proof, analyzed=()),
                          replace(proof, run_id="r-another")):
            with self.assertRaises(BuildError):
                self.store.publish(run_id, candidate)
        for name in ("plan.json", "report.json", "pages.json", "wiki/_index.md", "wiki/entities/example.md"):
            with self.subTest(name=name):
                target = root / name
                original = target.read_bytes()
                target.write_bytes(b"{}")
                with self.assertRaises(BuildError):
                    self.store.publish(run_id, proof)
                with self.assertRaises(BuildError):
                    self.store.publish(run_id, replace(proof, digests={**proof.digests, name: digest(b"{}")}))
                target.write_bytes(original)
        # 给原有实体及其引证登记真实候选提交，随后模拟通过改清单和重算摘要静默丢掉该实体。
        committed = {}
        for page in (PageInfo("_schema", "schema", "规范"), PageInfo("_index", "index", "索引"),
                     PageInfo("skill", "guide", "阅读指南"), PageInfo("escalations", "risks", "风险清单"),
                     PageInfo("example", "entities", "合成主体")):
            lines = tuple((root / "wiki" / path_for(page, None)).read_text(encoding="utf-8").splitlines())
            committed[f"page:{page.id}"] = _pack(PageSnapshot(page, lines, references(lines)), 1)
        with self.store.transaction() as db:
            begin_group(db, run_id, {"group_id": "original-candidate", "operation": "初始化候选",
                                     "before": {}, "after": committed})
            finish_group(db, run_id, "original-candidate")
        original_pages = (root / "pages.json").read_bytes()
        empty = json.loads(original_pages)
        empty["pages"] = [p for p in empty["pages"] if p["page_id"] != "example"]
        for page in empty["pages"]:
            page["links"] = []
        index_text = (root / "wiki/_index.md").read_bytes()
        empty_files = {"pages.json": json.dumps(empty).encode(), "wiki/_index.md": "# 无知识\n".encode()}
        hashes = proof.digests.copy()
        hashes.pop("wiki/entities/example.md")
        for name, payload in empty_files.items():
            (root / name).write_bytes(payload)
            hashes[name] = digest(payload)
        with self.assertRaises(BuildError):
            self.store.publish(run_id, replace(proof, digests=hashes))
        original_fact = root / "wiki/entities/example.md"
        fact_bytes = original_fact.read_bytes()
        original_fact.unlink()
        with self.assertRaises(BuildError):
            self.store.publish(run_id, replace(proof, digests=hashes))
        original_fact.write_bytes(fact_bytes)
        (root / "pages.json").write_bytes(original_pages)
        (root / "wiki/_index.md").write_bytes(index_text)
        self.assertEqual(self.store.get_run(run_id).status, "running")
        self.assertEqual(self.store.publish(run_id, proof).status, "ready")

    def _reload(self) -> None:
        home = self.store.data_dir
        self.store.close()
        self.store = KnowledgeStore(home)
        self.intake = MaterialIntake(self.store, {})

    def test_form_confirmation_error_replay_and_serial_occupation(self) -> None:
        dispatched: list[str] = []
        app = FastAPI()
        app.include_router(material_router(self.intake, dispatched.append))
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/v1/samples").json()[0]["sample_id"], "demo")
            refused = client.post("/api/v1/runs", files={"confirmed": (None, "false")})
            self.assertEqual((refused.status_code, refused.json()["code"]), (403, "ACCESS_DENIED"))
            self.assertEqual(self.store.list_runs(), ())
            uploads: list[tuple[str, tuple[str | None, str | bytes]]] = [
                ("confirmed", (None, "true")), ("files", ("同名.txt", "价格一\n".encode())),
                ("files", ("同名.txt", "价格二\n".encode())),
            ]
            headers = {"Idempotency-Key": "upload"}
            accepted = client.post("/api/v1/runs", files=uploads, headers=headers)
            self.assertEqual(accepted.status_code, 202)
            run_id = accepted.json()["run_id"]
            self.assertEqual(accepted.json()["status"], "queued")
            replay = client.post("/api/v1/runs", files=uploads, headers=headers)
            self.assertEqual(replay.json(), accepted.json())
            self.assertEqual(dispatched, [run_id])
            changed = client.post("/api/v1/runs", files=uploads[:-1], headers=headers)
            self.assertEqual((changed.status_code, changed.json()["code"]), (409, "KEY_CONFLICT"))
            busy = client.post("/api/v1/runs", files=uploads, headers={"Idempotency-Key": "other"})
            self.assertEqual((busy.status_code, busy.json()["code"]), (409, "BUSY"))
            prepared = self.intake.start(run_id)
            self.assertEqual([item.doc_id for item in prepared.documents], ["d0001", "d0002"])
            self.assertEqual([item.text for item in prepared.documents], ["价格一\n", "价格二\n"])
            self.assertEqual([item.citations[0].en for item in prepared.documents], [None, None])

    def test_invalid_multi_file_selection_leaves_no_rows(self) -> None:
        request = BuildSelection(True, files=(SourceInput("空文件.txt", b"\r\n"), SourceInput("坏文件.txt", b"\xff")))
        with self.assertRaises(BuildError) as error:
            self.intake.accept(request, "invalid")
        self.assertEqual(error.exception.code, "INVALID_INPUT")
        self.assertEqual(len(error.exception.items), 2)
        mixed = BuildSelection(True, sample_id="demo", files=(SourceInput("合法.txt", "中文".encode()),))
        with self.assertRaises(BuildError):
            self.intake.accept(mixed, "mixed")
        self.assertEqual(self.store.list_runs(), ())
        self.assertFalse((self.store.data_dir / "runs").exists())

    def test_curated_archive_is_separate_and_rejects_unregistered_edits(self) -> None:
        from unittest.mock import patch
        from backend.wiki.domain.materials import digest
        from backend.wiki.infrastructure.builtin_materials import load_archives

        root = self.store.data_dir / "archive-test"
        root.mkdir()
        path = root / "历史演示-三公告摘段.md"
        path.write_text("历史演示材料 · 本机合成", encoding="utf8")
        with patch("backend.wiki.infrastructure.builtin_materials._ARCHIVE_DIGEST", digest(path.read_bytes())):
            registered = load_archives(root)
            self.assertEqual(len(registered), 1)
            self.assertIn("历史演示材料", registered[0]["markdown"])
            with TestClient(create_fixture_app(data_dir=self.store.data_dir, sample_root=root)) as client:
                self.assertEqual(client.get("/api/v1/archives").json(), list(registered))
                self.assertEqual(client.get("/api/v1/runs").json(), [])
            path.write_text("未经登记", encoding="utf8")
            self.assertEqual(load_archives(root), ())

    def test_production_catalog_uses_real_database_and_rejects_empty_selection(self) -> None:
        run_id = self._publish("registered")
        store_path = self.store.data_dir
        app = create_fixture_app(data_dir=store_path, sample_root=store_path / "absent-samples")
        with TestClient(app) as client:
            self.assertEqual(client.get("/api/v1/samples").json(), [])
            self.assertEqual(client.get("/api/v1/archives").json(), [])
            self.assertEqual([row["run_id"] for row in client.get("/api/v1/runs").json()], [run_id])
            proposed = client.post("/api/v1/runs", files={"confirmed": (None, "true")},
                                   headers={"Idempotency-Key": "no-dispatch"})
            self.assertEqual(proposed.status_code, 422)
            self.assertEqual(proposed.json()["code"], "INVALID_INPUT")
            self.assertEqual(len(self.store.list_runs()), 1)

    def test_parallel_acceptance_only_reserves_one_run(self) -> None:
        def accept(key: str) -> str:
            try:
                return self.intake.accept(BuildSelection(True, sample_id="demo"), key).run.status
            except BuildError as error:
                return error.code

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertCountEqual(pool.map(accept, ("first", "second")), ["queued", "BUSY"])
        self.assertEqual(len(self.store.list_runs()), 1)

    def test_csv_record_and_grouped_fragments_preserve_order(self) -> None:
        source = SourceInput("报表.csv", '公司,备注\r\n甲,"第一行\r\n第二行"\r\n乙,旧值\r\n丙,新值\r\n'.encode())
        document = prepare_document("d0001", source)
        self.assertEqual([item.zh for item in document.citations], [(1, 1), (2, 3), (4, 4), (5, 5)])
        run = prepare_batches("r-test", (document,), batch_chars=10)
        self.assertEqual(run, prepare_batches("r-test", (document,), batch_chars=10))
        fragments = [fragment for batch in run.batches for fragment in batch.fragments]
        self.assertEqual([(item.start, item.end) for item in fragments], [(1, 3), (4, 5)])
        self.assertEqual(fragments[1].context, ((1, 1),))
        self.assertEqual([key for item in fragments for key in item.citation_ids], [item.cid for item in document.citations])
        self.assertEqual([item["fragment_count"] for item in run.planning_batches()], [1, 1])

    def test_reuse_preserves_input_bytes_and_bilingual_id_but_creates_new_version(self) -> None:
        first = self._publish("before")
        self._reload()
        reused = self.intake.accept(BuildSelection(
            True, base_run_id=first, keep_ids=("d0001",),
            files=(SourceInput("同名.txt", "附加资料。".encode()),),
        ), "after")
        run = self.intake.start(reused.run.run_id)
        self.assertNotEqual(run.run_id, first)
        self.assertEqual([doc.doc_id for doc in run.documents], ["d0001", "d0002"])
        self.assertEqual(run.documents[0].source.zh_bytes, _translation().zh_bytes)
        self.assertEqual([(citation.zh, citation.en) for citation in run.documents[0].citations], [((3, 3), (3, 4))])

    def test_restart_and_reuse_verify_source_at_the_archived_target(self) -> None:
        source = SourceInput("长段落.txt", ("\n" + ("汉" * 1_500 + "。") * 3).encode())
        self.intake = MaterialIntake(self.store, {}, batch_chars=1_500)
        first = self._publish("小批", BuildSelection(True, files=(source,)))
        self._reload()
        with self.store.transaction() as connection:
            manifest, old_sources = self.store.published_sources(connection, first)
        old_doc, = manifest.documents
        self.assertEqual(old_doc.batch_chars, 1_500)
        self.assertEqual([item.zh for item in old_doc.citations], [(2, 2), (3, 3), (4, 4)])
        self.assertEqual(old_sources, (source,))

        receipt = self.intake.accept(BuildSelection(True, base_run_id=first, keep_ids=("d0001",)), "重新装批")
        run = self.intake.start(receipt.run.run_id)
        self.assertEqual(len(run.batches), 1)
        self.assertEqual(run.documents[0].source, source)
        self.assertEqual([citation.zh for citation in run.documents[0].citations], [(2, 2)])

    def test_restart_keeps_historical_grouped_evidence_with_pagination(self) -> None:
        source = SourceInput("合成协议.txt", ("第一条正文。\n\n但须核对" + "汉" * 8_200).encode())
        prepared = prepare_document("d0001", source, batch_chars=12)
        first, last = prepared.citations
        self.assertEqual((first.zh, last.zh), ((1, 1), (3, 4)))
        historical = replace(prepared, citations=(replace(first, zh=(1, 4)),))
        archived = prepare_batches("r-historical", (historical,), batch_chars=12)
        self.store.reserve(archived.run_id, "旧版合并证据", lambda _: archived)
        self.store.begin(archived)
        root = self.store.path(archived.run_id)
        proof = prepare_release(root, archived)
        self.assertEqual(self.store.publish(archived.run_id, proof).status, "ready")

        self._reload()
        with self.store.transaction() as connection:
            manifest, sources = self.store.published_sources(connection, archived.run_id)
        document, = manifest.documents
        self.assertEqual(sources, (source,))
        self.assertEqual([item.zh for item in document.citations], [(1, 4)])
        with self.assertRaisesRegex(ValueError, "缺少可回溯的原文行映射"):
            read_source(root, document.model_copy(update={"line_origins": ()}))
        damaged = (*document.line_origins[:-1], (3, 8_193, 8_204))
        with self.assertRaisesRegex(ValueError, "原文行映射"):
            read_source(root, document.model_copy(update={"line_origins": damaged}))
        receipt = self.intake.accept(BuildSelection(True, base_run_id=archived.run_id, keep_ids=("d0001",)), "复用旧料")
        rebuilt = self.intake.start(receipt.run.run_id)
        self.assertEqual(rebuilt.documents[0].source, source)
        self.assertEqual([item.zh for item in rebuilt.documents[0].citations], [(1, 1), (3, 4)])

    def test_restart_detects_each_independent_artifact_replacement(self) -> None:
        for index, relative in enumerate((
            "source/d0001/zh.input", "source/d0001/en.txt", "source/d0001/original.bin", "text/d0001.txt",
            "sources.json", "batches.json", "wiki/_index.md",
        )):
            with self.subTest(relative=relative):
                if index:
                    self.intake = MaterialIntake(self.store, {"demo": BuiltinSample("测试", (_translation(),))})
                run_id = self._publish(f"corrupt-{index}")
                (self.store.path(run_id) / relative).write_bytes(b"Changed artifact\n")
                self._reload()
                self.assertEqual(self.store.get_run(run_id).status, "ready")
                with self.store.transaction() as connection:
                    self.assertIsNone(connection.execute(
                        "SELECT 1 FROM published_keys WHERE run_id=?", (run_id,),
                    ).fetchone())
                    with self.assertRaises(BuildError) as error:
                        self.store.published_sources(connection, run_id)
                    self.assertEqual(error.exception.code, "STORAGE_ERROR")

    def test_foreign_keys_version_scope_cascade_and_restart(self) -> None:
        old = self._publish("old")
        new = self._publish("new")
        with self.store.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(connection.execute("PRAGMA temp_store").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT count(*) FROM published_keys").fetchone()[0], 2)
            connection.execute("INSERT INTO chats (chat_id,run_id,updated_at) VALUES ('chat',?,?)", (old, now()))
            connection.execute("INSERT INTO turns (chat_id,turn_no,question) VALUES ('chat',1,'问题')")
            connection.execute("INSERT INTO answers (chat_id,turn_no,mode,status,stream_id) VALUES ('chat',1,'wiki','queued','s1')")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO turn_sources VALUES ('chat',1,'wiki',?,'d0001',1)", (new,))
            connection.execute("INSERT INTO turn_sources VALUES ('chat',1,'wiki',?,'d0001',1)", (old,))
            connection.execute("UPDATE answers SET status='running' WHERE stream_id='s1'")
            connection.execute("UPDATE answers SET status='done',answer='结果',evidence='supported' WHERE stream_id='s1'")
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO answer_citations VALUES ('chat',1,'wiki',?,'d0001','d0001-c0001',1)", (new,))
            connection.execute("INSERT INTO answer_citations VALUES ('chat',1,'wiki',?,'d0001','d0001-c0001',1)", (old,))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("DELETE FROM documents WHERE run_id=?", (old,))
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO citation_keys VALUES (?,'d0001','missing')", (old,))
            connection.execute("DELETE FROM chats WHERE chat_id='chat'")
            for table in ("turns", "answers", "turn_sources", "answer_citations"):
                self.assertEqual(connection.execute(f"SELECT count(*) FROM {table}").fetchone()[0], 0)
            connection.execute("INSERT INTO chats (chat_id,run_id,updated_at) VALUES ('test-restart',?,?)", (new, now()))
            self.assertEqual(connection.execute("PRAGMA foreign_key_check").fetchall(), [])
            self.assertEqual(connection.execute("PRAGMA temp.foreign_key_check").fetchall(), [])
        self._reload()
        with self.store.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            self.assertEqual(connection.execute("SELECT count(*) FROM published_keys").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT count(*) FROM citation_keys").fetchone()[0], 2)
            self.assertEqual(connection.execute("SELECT count(*) FROM chats").fetchone()[0], 0)
            self.assertIsNone(connection.execute("SELECT name FROM main.sqlite_schema WHERE name='chats'").fetchone())
        self.assertTrue((self.store.path(old) / "wiki/_index.md").is_file())

    def test_queued_or_cancel_pending_tasks_get_terminal_status_after_reload(self) -> None:
        for should_cancel in (True, False):
            self.intake = MaterialIntake(self.store, {"demo": BuiltinSample("测试", (_translation(),))})
            accepted = self.intake.accept(BuildSelection(True, sample_id="demo"), str(should_cancel))
            run_id = accepted.run.run_id
            if should_cancel:
                with self.store.transaction() as connection:
                    connection.execute("UPDATE runs SET cancel_requested=1 WHERE run_id=?", (run_id,))
                with self.assertRaises(BuildError) as error:
                    self.intake.start(run_id)
                self.assertEqual(error.exception.code, "STATE_CHANGED")
            self._reload()
            row = self.store.get_run(run_id)
            self.assertEqual(row.status, "cancelled" if should_cancel else "failed")
            self.assertIsNotNone(row.finished_at)
            manifest = self.store.path(run_id) / "sources.json"
            self.assertFalse(manifest.exists())
            path = self.store.path(run_id) / "events.jsonl"
            events = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]
            self.assertEqual([(event["seq"], event["status"]) for event in events], [(1, "queued"), (2, row.status)])
            previous = path.read_bytes()
            self._reload()
            self.assertEqual(path.read_bytes(), previous)


if __name__ == "__main__":
    unittest.main()
