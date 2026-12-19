"""用独立临时版本验证待补裸名的发布和只读交付。"""

from __future__ import annotations

import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from backend.tests.release_fixture import prepare_release
from backend.tests.test_page_rendering import snapshot
from backend.wiki.application.build_ports import ReleaseEvidence
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.application.reader import ReadingService
from backend.wiki.domain.materials import BuildError, BuildSelection, BuiltinSample, SourceInput, digest
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.material_files import SourceManifest
from backend.wiki.infrastructure.page_manifest import PageManifest, delivery_text, validate_pages
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.runtime.files import PageInfo
from backend.wiki.runtime.knowledge_pages import candidate_bytes, initial_pages, manifest, render_pages


class DeferredLinkReleaseTests(TestCase):
    def setUp(self) -> None:
        folder = self.enterContext(TemporaryDirectory())
        self.store = KnowledgeStore(Path(folder))
        self.addCleanup(self.store.close)
        source = SourceInput("合成登记.txt", "展品甲已登记，需补查分册。\n展品乙提供对照。\n".encode(), simulated=True)
        intake = MaterialIntake(self.store, {"fixture": BuiltinSample("合成登记", (source,))})
        request = BuildSelection(True, sample_id="fixture")
        self.run_id = intake.accept(request, "待补链接隔离验证").run.run_id
        prepared = intake.start(self.run_id)
        self.root = self.store.path(self.run_id)
        self.doc = prepared.documents[0]
        self.citation = self.doc.citations[0].cid
        self.fact = f"- 展品甲已登记，参见 [[reed-pool]]；分册 [[future-log]] 尚需补查。[{self.citation}]"
        fixture = prepare_release(self.root, prepared)
        self.proof = self._write_candidate(fixture)

    def _write_candidate(self, fixture: ReleaseEvidence) -> ReleaseEvidence:
        pages = initial_pages()
        pages["example"] = snapshot(PageInfo("example", "entities", "展品甲"), self.fact)
        pages["reed-pool"] = snapshot(
            PageInfo("reed-pool", "entities", "展品乙", ("future-log",)),
            f"- 展品乙提供对照。[{self.doc.citations[-1].cid}]",
        )
        pages["_index"] = snapshot(pages["_index"].info, "## 实体", "- [[example]]", "- [[reed-pool]]",
                                   "## 规范与风险", "- [[_schema]]", "- [[escalations]]")
        pages = render_pages(pages, {}, frozenset(), {}, organized=True)
        files = {f"wiki/{path.as_posix()}": value for path, value in candidate_bytes(pages).items()}
        files["pages.json"] = manifest(pages, self.run_id, {item.cid: self.doc.doc_id for item in self.doc.citations})
        digests = fixture.digests.copy()
        for path, payload in files.items():
            (self.root / path).write_bytes(payload)
            digests[path] = digest(payload)
        return replace(fixture, digests=digests)

    def test_publish_displays_pending_name_as_text_and_keeps_raw_link_and_evidence(self) -> None:
        self.assertEqual(self.store.publish(self.run_id, self.proof).status, "ready")
        reader = VersionReader(self.store)
        reading = ReadingService(reader)
        delivered = reading.page(self.run_id, "example")
        self.assertEqual([item["page_id"] for item in delivered["links"]], ["reed-pool"])
        self.assertIn("[[reed-pool]]", delivered["markdown"])
        self.assertIn("future-log（待补知识页）", delivered["markdown"])
        self.assertNotIn("[[future-log]]", delivered["markdown"])
        self.assertNotIn("future-log", {item["page_id"] for item in reading.pages(self.run_id, None)})
        self.assertEqual(delivered["citations"], [self.citation])
        self.assertIn("展品甲已登记", reading.citation(self.run_id, self.citation)["zh"]["excerpt"])
        inquiry = next(item for item in reader.read_inquiry_pages(self.run_id) if item.page.page_id == "example")
        self.assertIn(self.fact, inquiry.page.markdown.splitlines())
        self.assertIn(self.fact, (self.root / "wiki/entities/example.md").read_text(encoding="utf-8").splitlines())

    def test_publish_rejects_genuine_targets_omitted_from_links_even_with_pending_name(self) -> None:
        path = self.root / "pages.json"
        data = json.loads(path.read_bytes())
        example = next(item for item in data["pages"] if item["page_id"] == "example")
        self.assertEqual(example["links"], ["reed-pool"])
        example["links"] = []
        payload = json.dumps(data, ensure_ascii=False).encode()
        path.write_bytes(payload)
        bad = replace(self.proof, digests={**self.proof.digests, "pages.json": digest(payload)})
        with self.assertRaises(BuildError):
            self.store.publish(self.run_id, bad)
        self.assertEqual(self.store.get_run(self.run_id).status, "running")

    def test_publish_rejects_path_or_device_links_even_with_matching_file_digest(self) -> None:
        name = "wiki/entities/example.md"
        path = self.root / name
        original = path.read_text(encoding="utf-8")
        for target in ("../other-version", "future-log.md", "com1", "_schema-missing"):
            with self.subTest(target=target):
                payload = original.replace("[[future-log]]", f"[[{target}]]").encode()
                path.write_bytes(payload)
                bad = replace(self.proof, digests={**self.proof.digests, name: digest(payload)})
                with self.assertRaises(BuildError):
                    self.store.publish(self.run_id, bad)
                self.assertEqual(self.store.get_run(self.run_id).status, "running")

    def _replace_fact(self, revised: str) -> ReleaseEvidence:
        name = "wiki/entities/example.md"
        path = self.root / name
        payload = path.read_text(encoding="utf-8").replace(self.fact, revised).encode()
        path.write_bytes(payload)
        return replace(self.proof, digests={**self.proof.digests, name: digest(payload)})

    def _validate_archive(self, proof: ReleaseEvidence) -> PageManifest:
        sources = SourceManifest.model_validate_json((self.root / "sources.json").read_bytes())
        manifest = (self.root / "pages.json").read_bytes()
        digests = {name: value for name, value in proof.digests.items() if name.startswith("wiki/")}
        return validate_pages(self.root, sources, manifest, digests)

    def _omit_marker_version(self, proof: ReleaseEvidence) -> ReleaseEvidence:
        path = self.root / "pages.json"
        data = json.loads(path.read_bytes())
        self.assertEqual(data.pop("url_marker_version"), 2)
        payload = json.dumps(data, ensure_ascii=False).encode()
        path.write_bytes(payload)
        return replace(proof, digests={**proof.digests, "pages.json": digest(payload)})

    def test_publish_rejects_a_bracketed_url_even_with_the_correct_digest(self) -> None:
        bad = self._replace_fact(self.fact.replace("[[future-log]]", "[[https://example.test]]"))
        with self.assertRaises(BuildError):
            self.store.publish(self.run_id, bad)
        self.assertEqual(self.store.get_run(self.run_id).status, "running")

    def test_publish_rejects_registered_citations_that_are_only_inside_literal_text(self) -> None:
        replacement = rf"查 \https://example.test/a?[{self.citation}] 转义文字 \[[[[{self.citation}]"
        bad = self._replace_fact(self.fact.replace(f"[{self.citation}]", replacement))
        with self.assertRaises(BuildError):
            self.store.publish(self.run_id, bad)
        self.assertEqual(self.store.get_run(self.run_id).status, "running")
        pages = self._validate_archive(self._omit_marker_version(bad))
        page = next(item for item in pages.pages if item.page_id == "example")
        body = (self.root / page.path).read_text(encoding="utf-8")
        self.assertTrue(delivery_text(body, page, pages).startswith("---\nurl_markers: legacy\nname: example\n"))

    def test_publish_and_read_distinguish_url_text_from_citations(self) -> None:
        literal = "https://example.test/?q=样例。[d9999-c9999]&page=[[url-entry]]"
        url = "https://example.test"
        self.fact = self.fact.replace(f"[{self.citation}]", f"查询地址 {literal}。 公开出处 {url}。[{self.citation}]")
        proof = self._write_candidate(self.proof)
        self.assertEqual(self.store.publish(self.run_id, proof).status, "ready")
        page = ReadingService(VersionReader(self.store)).page(self.run_id, "example")
        self.assertEqual(page["citations"], [self.citation])
        self.assertIn(literal, page["markdown"])
        self.assertIn(f"{url}。[{self.citation}]", page["markdown"])
        self.assertNotIn("url_markers: legacy", page["markdown"])

    def test_old_archive_can_read_literal_brackets_without_allowing_new_unregistered_citations(self) -> None:
        literal = f"https://example.test。[{self.citation}][[later-entry]]"
        written = self.fact + f"\n- 历史网址 {literal}"
        old = self._omit_marker_version(self._replace_fact(written))
        with self.assertRaises(BuildError):
            self.store.publish(self.run_id, old)

        pages = self._validate_archive(old)
        page = next(item for item in pages.pages if item.page_id == "example")
        delivered = delivery_text(written, page, pages)
        self.assertTrue(delivered.startswith("---\nurl_markers: legacy\n---\n"))
        self.assertIn(literal, delivered)
        self.assertNotIn("later-entry（待补知识页）", delivered)
        wrapped = "[[https://example.test]]"
        self.assertIn(wrapped, delivery_text(written + " " + wrapped, page, pages))

    def test_archive_validation_still_rejects_an_ordinary_unregistered_citation(self) -> None:
        bad = self._replace_fact(self.fact + " 历史网址 https://example.test。[d9999-c9999] 未登记 [d9998-c9998]")
        with self.assertRaisesRegex(ValueError, "未登记的引用"):
            self._validate_archive(self._omit_marker_version(bad))

    def test_version_distinguishes_two_occurrences_of_the_same_citation_on_one_line(self) -> None:
        literal = f"https://example.test。[{self.citation}]"
        revised = self.fact + f" 登记网址 {literal}"
        legacy = self._omit_marker_version(self._replace_fact(revised))
        with self.assertRaises(BuildError):
            self.store.publish(self.run_id, legacy)
        pages = self._validate_archive(legacy)
        page = next(item for item in pages.pages if item.page_id == "example")
        archived = delivery_text(revised, page, pages)
        self.assertTrue(archived.startswith("---\nurl_markers: legacy\n---\n"))
        self.assertIn(literal, archived)

        self.fact = revised
        current = self._write_candidate(self.proof)
        self.assertEqual(self.store.publish(self.run_id, current).status, "ready")
        displayed = ReadingService(VersionReader(self.store)).page(self.run_id, "example")
        self.assertIn(literal, displayed["markdown"])
        self.assertNotIn("url_markers: legacy", displayed["markdown"])

    def test_version_distinguishes_a_pending_link_immediately_after_a_url(self) -> None:
        literal = "https://example.test。[[later-entry]]"
        revised = self.fact + f" 登记网址 {literal}"
        legacy = self._omit_marker_version(self._replace_fact(revised))
        with self.assertRaises(BuildError):
            self.store.publish(self.run_id, legacy)
        pages = self._validate_archive(legacy)
        page = next(item for item in pages.pages if item.page_id == "example")
        archived = delivery_text(revised, page, pages)
        self.assertTrue(archived.startswith("---\nurl_markers: legacy\n---\n"))
        self.assertIn(literal, archived)

        self.fact = revised
        current = self._write_candidate(self.proof)
        self.assertEqual(self.store.publish(self.run_id, current).status, "ready")
        displayed = ReadingService(VersionReader(self.store)).page(self.run_id, "example")
        self.assertIn("https://example.test。later-entry（待补知识页）", displayed["markdown"])
        self.assertNotIn("url_markers: legacy", displayed["markdown"])

    def test_unversioned_page_with_the_same_marker_positions_needs_no_display_header(self) -> None:
        proof = self._omit_marker_version(self.proof)
        self.assertEqual(self.store.publish(self.run_id, proof).status, "ready")
        displayed = ReadingService(VersionReader(self.store)).page(self.run_id, "example")
        self.assertIn("future-log（待补知识页）", displayed["markdown"])
        self.assertNotIn("url_markers: legacy", displayed["markdown"])
