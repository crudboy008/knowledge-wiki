"""以合成版本核对读取复用、证据顺序以及文件替换拒绝。"""

import os
import re
import sys
import unittest
from pathlib import Path
from sqlite3 import Connection
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.tests.release_fixture import prepare_release
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.application.reader import ReadingService
from backend.wiki.domain.materials import BuildError, BuildSelection, BuiltinSample, SourceInput
from backend.wiki.domain.preparation import text_lines
from backend.wiki.infrastructure.chat_repository import ChatRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.material_files import SourceManifest
from backend.wiki.infrastructure.page_manifest import PageEntry, PageEvidence, _verify_citation_marks, delivery_text
from backend.wiki.infrastructure.version_reader import VersionReader


class ReadPerformanceTest(unittest.TestCase):
    def setUp(self) -> None:
        data = TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.store = KnowledgeStore(Path(data.name))
        self.addCleanup(self.store.close)
        intake = MaterialIntake(self.store, {
            "sample": BuiltinSample("合成", (SourceInput("合成.md", "# 标题\n\n正文\n".encode()),)),
        })
        self.run_id = intake.accept(BuildSelection(True, sample_id="sample"), "合成读取").run.run_id
        run = intake.start(self.run_id)
        self.root = self.store.path(self.run_id)
        self.cid = run.documents[0].citations[0].cid
        proof = prepare_release(self.root, run)
        self.artifacts = {self.root / relative for relative in proof.digests}
        self.assertEqual(self.store.publish(self.run_id, proof).status, "ready")
        self.reader = ReadingService(VersionReader(self.store))

    def test_catalog_and_page_open_each_published_file_once(self) -> None:
        with patch("backend.wiki.infrastructure.version_reader.delivery_text", wraps=delivery_text) as render:
            with patch.object(Path, "read_bytes", autospec=True, side_effect=Path.read_bytes) as read:
                directory = self.reader.pages(self.run_id, None)
            self.assertEqual(len(directory), 5)
            render.assert_not_called()
            self.assertCountEqual([call.args[0] for call in read.call_args_list if call.args[0] in self.artifacts],
                                  self.artifacts)

            with patch.object(Path, "read_bytes", autospec=True, side_effect=Path.read_bytes) as read:
                page = self.reader.page(self.run_id, "example")
            render.assert_called_once()
            self.assertEqual(render.call_args.args[1].page_id, "example")
            self.assertCountEqual([call.args[0] for call in read.call_args_list if call.args[0] in self.artifacts],
                                  self.artifacts)
            self.assertEqual([link["page_id"] for link in page["backlinks"]], ["_index"])
            self.assertIn(self.cid, page["markdown"])

    def test_search_preserves_order_and_display_snippets(self) -> None:
        self.assertEqual(self.reader.pages(self.run_id, " 仅用于事务验证 "), [
            {"page_id": "_schema", "title": "规范", "category": "说明", "snippet": "# 规范 仅用于事务验证"},
            {"page_id": "SKILL", "title": "阅读指南", "category": "说明", "snippet": "# 阅读指南 仅用于事务验证"},
            {"page_id": "escalations", "title": "风险清单", "category": "说明", "snippet": "# 风险清单 仅用于事务验证"},
        ])
        self.assertEqual(self.reader.pages(self.run_id, "#  索引\t[[EXAMPLE]]"), [
            {"page_id": "_index", "title": "索引", "category": "说明", "snippet": "# 索引 [[example]]"},
        ])
        self.assertEqual(self.reader.pages(self.run_id, "合成主体"), [
            {"page_id": "example", "title": "合成主体", "category": "实体", "snippet": "合成主体"},
        ])
        self.assertEqual(self.reader.pages(self.run_id, "不存在的关键词"), [])

    def test_unrelated_replaced_file_with_same_size_and_mtime_is_refused(self) -> None:
        self.reader.page(self.run_id, "example")
        path = self.root / "wiki" / "_schema.md"
        before = path.stat()
        content = path.read_bytes()
        path.write_bytes(b"!" + content[1:])
        os.utime(path, ns=(before.st_atime_ns, before.st_mtime_ns))
        with self.assertRaises(BuildError) as error:
            self.reader.page(self.run_id, "example")
        self.assertEqual(error.exception.code, "STORAGE_ERROR")

    def test_version_root_redirect_after_source_checks_is_refused(self) -> None:
        previous = self.root.with_name("moved-version")
        original = self.store._sources

        def read_sources_then_redirect(
            connection: Connection, run_id: str,
        ) -> tuple[SourceManifest, tuple[SourceInput, ...]]:
            result = original(connection, run_id)
            self.root.rename(previous)
            if sys.platform == "win32":
                from _winapi import CreateJunction

                CreateJunction(str(previous), str(self.root))
                self.addCleanup(self.root.rmdir)
            else:
                self.root.symlink_to(previous, target_is_directory=True)
                self.addCleanup(self.root.unlink)
            return result

        with patch.object(self.store, "_sources", side_effect=read_sources_then_redirect):
            with self.assertRaises(BuildError) as error:
                self.reader.page(self.run_id, "example")
        self.assertEqual(error.exception.code, "STORAGE_ERROR")

    def test_each_evidence_range_and_each_actual_marker_must_match(self) -> None:
        page = PageEntry(
            page_id="example", title="合成主体", category="实体", aliases=(), path="wiki/entities/example.md",
            source_doc_id=None, links=(),
            evidence=(PageEvidence(cid=self.cid, start=1, end=2), PageEvidence(cid=self.cid, start=2, end=4)),
        )
        marks = {(1, self.cid), (2, self.cid), (4, self.cid)}
        _verify_citation_marks(page, marks)
        with self.assertRaisesRegex(ValueError, "指定行段中缺少"):
            _verify_citation_marks(page, {(4, self.cid)})
        for additional in ((5, self.cid), (3, "d999-c001")):
            with self.subTest(additional=additional), self.assertRaisesRegex(ValueError, "未登记的引用"):
                _verify_citation_marks(page, {*marks, additional})

    def test_chat_evidence_reuses_lines_only_within_transaction(self) -> None:
        metadata_reads: list[str] = []
        metadata_query = re.compile(r"\bSELECT\s+doc_id\s*,\s*as_of\s+FROM\s+(?:main\.)?citations\b", re.IGNORECASE)

        def record_query(sql: str) -> None:
            if metadata_query.search(sql):
                metadata_reads.append(sql)

        # 使用正式事务所用的连接观察查询，保留发布后不可写的约束。
        with self.store.transaction() as connection:
            connection.set_trace_callback(record_query)
        self.addCleanup(connection.set_trace_callback, None)

        repository = ChatRepository(self.store)
        with (
            patch("backend.wiki.infrastructure.chat_repository.text_lines", wraps=text_lines) as split,
            patch.object(self.store, "published_sources", wraps=self.store.published_sources) as verify,
        ):
            with repository.transaction() as transaction:
                first, second = transaction.evidence(self.run_id, [self.cid, self.cid])
                third, = transaction.evidence(self.run_id, [self.cid])
            split.assert_called_once()
            verify.assert_called_once()
            self.assertEqual(first, second)
            self.assertEqual(first, third)
            self.assertIsNot(first["zh"], third["zh"])
            self.assertEqual(len(metadata_reads), 1)

            with repository.transaction() as transaction:
                refreshed, = transaction.evidence(self.run_id, [self.cid])
            self.assertEqual(split.call_count, 2)
            self.assertEqual(verify.call_count, 2)
            self.assertEqual(len(metadata_reads), 2)
            self.assertEqual(refreshed, first)
