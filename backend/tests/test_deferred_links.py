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
        for target in ("../other-version", "future-log.md", "https://example.test", "com1", "_schema-missing"):
            with self.subTest(target=target):
                payload = original.replace("[[future-log]]", f"[[{target}]]").encode()
                path.write_bytes(payload)
                bad = replace(self.proof, digests={**self.proof.digests, name: digest(payload)})
                with self.assertRaises(BuildError):
                    self.store.publish(self.run_id, bad)
