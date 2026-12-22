"""专用桌面原名显示使用真实读取入口和合成发布包验收。"""

import json
import unittest
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient
from starlette.datastructures import FormData, UploadFile
from starlette.responses import Response

from .wiki.api.material_routes import _selection
from .wiki.application.build_ports import ReleaseEvidence
from .wiki.application.material_intake import MaterialIntake
from .wiki.domain.materials import BuildError, BuildSelection, SourceInput, digest
from .wiki.infrastructure.build_repository import BuildRepository
from .wiki.infrastructure.knowledge_store import KnowledgeStore
from .wiki.infrastructure.library_repository import LibraryRepository
from .wiki.infrastructure.material_files import json_bytes
from .wiki.infrastructure.version_reader import VersionReader
from .wiki.main import PROJECT_DIR, create_app
from .wiki.private_web import PrivateWebRoot


_TITLE = "资料疑问 · d0001.md（d0001）"
_ORIGINAL = "合成原始文件（第一版）.md"
_RESTORED = f"资料疑问 · {_ORIGINAL}（d0001）"
_INPUT = "合成正文原样提及 d0001.md。\n链接 https://example.test/d0001.md\n".encode()


class OriginalNamesTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.private = PrivateWebRoot(Path(temp.name))
        self.table = self.private.audit / "original-names.json"

    def _release(self, store: KnowledgeStore, key: str, library_id: str = "default",
                 *, selection: BuildSelection | None = None, trace_selection: BuildSelection | None = None):
        intake = MaterialIntake(store, {})
        pick = selection or BuildSelection(True, files=(SourceInput("d0001.md", _INPUT),), library_id=library_id)
        run = intake.start(intake.accept(pick, key).run.run_id)
        traced = trace_selection or pick
        BuildRepository(store).records(run.run_id)(
            "构建请求", {"archive_version": 2, "confirmed": True, "sample_id": None,
                     "base_run_id": traced.base_run_id, "keep_ids": traced.keep_ids,
                     "version_name": None, "resume_run_id": None, "resume_stage": None,
                     "files": [source.display_name for source in traced.files], "selection": "selection.json"},
        )
        batches = tuple(batch.batch_id for batch in run.batches)
        fragments = frozenset(fragment.fragment_id for batch in run.batches for fragment in batch.fragments)
        agents = ("extractor", "resolver", "analyzer", "organizer")
        plan = {"steps": [
            {"id": role, "agent": role, "task": "合成计划", "inputs": batches if index in (0, 2) else (),
             "depends_on": agents[max(0, index - 1):index]}
            for index, role in enumerate(agents)
        ]}
        report = {"expected": len(fragments), "covered": len(fragments),
                  "issues": [], "failures": [], "checks": ["合成检查"]}
        files = {"plan.json": json_bytes(plan), "report.json": json_bytes(report)}
        cid = run.documents[0].citations[0].cid
        name = run.documents[0].source.display_name
        question_title = _TITLE.replace("d0001.md", name)
        fragment = next(part for batch in run.batches for part in batch.fragments if part.doc_id == "d0001")
        batch_id = next(batch.batch_id for batch in run.batches if fragment in batch.fragments)
        pages = []
        for page_id, path, title, category, source, links, evidence, body in (
            ("_schema", "wiki/_schema.md", "规范", "知识规范", None, [], [], "# 规范\n"),
            ("_index", "wiki/_index.md", "索引", "知识索引", None, ["questions-d0001"], [],
             f"# 索引\n- {question_title} [[questions-d0001]]\n"),
            ("skill", "wiki/SKILL.md", "指南", "阅读指南", None, [], [], "# 指南\n"),
            ("escalations", "wiki/escalations.md", "风险", "风险清单", None, [], [], "# 风险\n- d0001（资料编号，登记名称 d0001.md）\n- d0002（资料编号，登记名称 d0001.md）\n"),
            ("questions-d0001", "wiki/open_questions/questions-d0001.md", question_title, "构建疑问", "d0001", [],
             [{"cid": cid, "start": 6, "end": 10}],
             f'---\nname: questions-d0001\ndescription: "{question_title}"\n---\n'
             f"# {question_title}\n- 示例 [{cid}] [source: {name} | as-of: 2026-12-22]\n"
             f"## 合成疑问\n- 疑问编号：合成一\n- 发现于提取，资料 d0001，批次 {batch_id}，片段 {fragment.fragment_id}。\n"
             f"- 发现证据：[{cid}]\n- 待核事项或待补材料：合成材料\n- 未处理：待核实\n"
             "未加工文字 d0001.md。\n[查看](https://example.test/d0001.md)\n"
             + chr(96) * 3 + "\n[source: d0001.md]\n" + chr(96) * 3 + "\n"),
        ):
            pages.append({"page_id": page_id, "path": path, "title": title, "category": category,
                          "source_doc_id": source, "links": links, "evidence": evidence, "aliases": []})
            files[path] = body.encode()
        files["pages.json"] = json_bytes({"run_id": run.run_id, "pages": pages, "url_marker_version": 2})
        root = store.path(run.run_id)
        for name, content in files.items():
            item = root / name
            item.parent.mkdir(parents=True, exist_ok=True)
            item.write_bytes(content)
        proof = ReleaseEvidence(run.run_id, fragments, fragments, batches,
                                {name: digest(value) for name, value in files.items()})
        BuildRepository(store).publish(run.run_id, proof)
        return run.run_id, cid

    def _get(self, client: TestClient, path: str):
        response = client.get(path)
        self.assertEqual(response.status_code, 200, response.text)
        return response.json()

    def _write_table(self, *entries) -> None:
        self.table.write_bytes(json_bytes({"version": 1, "documents": entries}))

    def test_private_desktop_restores_labels_without_crossing_versions_or_mutating_publication(self) -> None:
        with self.private.hold(PROJECT_DIR):
            store = KnowledgeStore(self.private.data)
            try:
                first, cid = self._release(store, "first")
                other_library = LibraryRepository(store).create("另一合成资料库", "")
                second, other_cid = self._release(store, "second", other_library.library_id)
                BuildRepository(store).detail(first)
                version = store.path(first)
                originals = {path: path.read_bytes() for path in version.rglob("*") if path.is_file()}
            finally:
                store.close()
        entry = {"run_id": first, "doc_id": "d0001", "name": "d0001.md", "sha256": digest(_INPUT),
                 "original_name": _ORIGINAL}
        other_entry = {**entry, "run_id": second, "original_name": "另一份合成原始文件.md"}
        self._write_table(entry)
        with patch(f"{__package__}.wiki.main.application_connection", return_value=None):
            with TestClient(create_app(private_web=self.private), base_url="http://127.0.0.1") as client:
                prefix = f"/api/v1/runs/{first}"
                listing_path = prefix + "/documents"
                for suffix in ("/documents", "/overview", ""):
                    with self.subTest(route=suffix):
                        data = self._get(client, prefix + suffix)["documents"][0]
                        self.assertEqual((data["doc_id"], data["name"], data["sha256"]),
                                         ("d0001", _ORIGINAL, digest(_INPUT)))
                pages = self._get(client, prefix + "/pages")
                self.assertIn(("questions-d0001", _RESTORED), [(row["page_id"], row["title"]) for row in pages])
                search = client.get(prefix + "/pages", params={"q": "合成原始文件"})
                self.assertEqual(search.status_code, 200, search.text)
                self.assertEqual([(row["page_id"], row["title"]) for row in search.json()],
                                 [("questions-d0001", _RESTORED)])
                graph = self._get(client, prefix + "/graph")
                self.assertIn(("questions-d0001", _RESTORED), [(row["id"], row["title"]) for row in graph["nodes"]])
                self.assertIn("questions-d0001", [row["target"] for row in graph["edges"]])
                index = self._get(client, prefix + "/pages/_index")
                self.assertIn(f"{_RESTORED} [[questions-d0001]]", index["markdown"])
                page = self._get(client, prefix + "/pages/questions-d0001")
                self.assertIn(f"# {_RESTORED}", page["markdown"])
                self.assertIn(f'description: "{_RESTORED}"', page["markdown"])
                risk = self._get(client, prefix + "/pages/escalations")["markdown"]
                self.assertIn("d0001（资料编号，登记名称 合成原始文件（第一版）.md）", risk)
                self.assertIn("d0002（资料编号，登记名称 d0001.md）", risk)
                self.assertIn("[source: 合成原始文件（第一版）.md |", page["markdown"])
                self.assertIn("[source: d0001.md]", page["markdown"])
                self.assertIn("https://example.test/d0001.md", page["markdown"])
                self.assertIn("未加工文字 d0001.md。", page["markdown"])
                self.assertEqual(page["citations"], [cid])
                source_path = listing_path + "/d0001"
                evidence_path = prefix + f"/citations/{cid}"
                source_response, evidence_response = (client.get(path) for path in (source_path, evidence_path))
                self.assertEqual((source_response.status_code, evidence_response.status_code), (200, 200))
                source, evidence = source_response.json(), evidence_response.json()
                by_doc = {row["doc_id"]: row["name"] for row in self._get(client, listing_path)["documents"]}
                self.assertEqual(source["doc_id"], "d0001")
                self.assertEqual(evidence["doc_id"], "d0001")
                self.assertEqual((by_doc[source["doc_id"]], by_doc[evidence["doc_id"]]), (_ORIGINAL, _ORIGINAL))
                self.assertEqual(evidence["cid"], cid)
                self.assertNotIn("name", source)
                self.assertNotIn("name", evidence)
                self.assertIn("d0001.md", evidence["zh"]["excerpt"])
                self.assertTrue(any("https://example.test/d0001.md" in line for line in source["lines"]))

                # 合成兼容响应自带名称，核对详情与引证都经过准入并仅改展示名。
                for method, path, original in (("read_document", source_path, source),
                                               ("read_citation", evidence_path, evidence)):
                    with self.subTest(method=method), patch.object(
                        VersionReader, method, return_value={**original, "name": "d0001.md"},
                    ):
                        self.assertEqual(self._get(client, path), {**original, "name": _ORIGINAL})
                unregistered_cid = "d0001-c9999"
                unregistered = {**evidence, "cid": unregistered_cid, "name": "d0001.md"}
                other_evidence = {**evidence, "cid": other_cid, "name": "d0001.md"}
                for route, named in ((prefix + f"/citations/{unregistered_cid}", unregistered),
                                     (f"/api/v1/runs/{second}/citations/{other_cid}", other_evidence)):
                    with patch.object(VersionReader, "read_citation", return_value=named):
                        self.assertEqual(self._get(client, route), named)

                for raw in (b'{"invalid":', b'["unexpected structure"]'):
                    response = Response(raw, media_type="application/json", headers={"X-Original": "yes"})
                    with self.subTest(raw=raw), patch.object(VersionReader, "read_document", return_value=response):
                        received = client.get(source_path)
                        self.assertEqual((received.status_code, received.content), (200, raw))
                        self.assertEqual(dict(received.headers), dict(response.headers))

                other_listing = f"/api/v1/runs/{second}/documents"
                self.assertEqual(self._get(client, other_listing)["documents"][0]["name"], "d0001.md")
                self._write_table(entry, other_entry)
                for path in (listing_path, other_listing):
                    self.assertEqual(self._get(client, path)["documents"][0]["name"], "d0001.md")
                for mismatch in ({"sha256": "0" * 64}, {"name": "别的登记名.md"}):
                    self._write_table({**entry, **mismatch})
                    self.assertEqual(self._get(client, listing_path)["documents"][0]["name"], "d0001.md")
                self.table.unlink()
                self.assertEqual(self._get(client, listing_path)["documents"][0]["name"], "d0001.md")
                for path, projected in ((source_path, source_response), (evidence_path, evidence_response)):
                    baseline = client.get(path)
                    self.assertEqual(projected.content, baseline.content)
                    self.assertEqual(projected.headers, baseline.headers)
        for path, content in originals.items():
            self.assertEqual(path.read_bytes(), content, path.name)

    def test_legacy_rebuild_restores_ordered_sources_and_freezes_future_intake(self) -> None:
        other_name = "相同正文的另一原文件.md"
        new_name = "d0001.md"  # 与旧件的登记名和正文相同，仍按新上传件处理。
        with self.private.hold(PROJECT_DIR):
            store = KnowledgeStore(self.private.data)
            try:
                first, _ = self._release(store, "first", selection=BuildSelection(
                    True, files=(SourceInput("d0001.md", _INPUT), SourceInput("d0002.md", _INPUT)),
                ))
                rebuilt, cid = self._release(store, "historical-rebuild", selection=BuildSelection(
                    True, base_run_id=first, keep_ids=("d0002", "d0001"),
                    files=(SourceInput(new_name, _INPUT),),
                ))
                other_library = LibraryRepository(store).create("另一合成资料库", "")
                other_run, _ = self._release(store, "other-library", other_library.library_id, trace_selection=BuildSelection(
                    True, base_run_id=first, keep_ids=("d0001",),
                ))
                LibraryRepository(store).update("default", {"current_run_id": rebuilt})
                roots = (store.path(first), store.path(rebuilt))
                originals = {path: path.read_bytes() for root in roots for path in root.rglob("*") if path.is_file()}
            finally:
                store.close()
        self._write_table(
            {"run_id": first, "doc_id": "d0001", "name": "d0001.md", "sha256": digest(_INPUT),
             "original_name": _ORIGINAL},
            {"run_id": first, "doc_id": "d0002", "name": "d0002.md", "sha256": digest(_INPUT),
             "original_name": other_name},
        )

        expected = [("d0001", other_name), ("d0002", _ORIGINAL), ("d0003", new_name)]
        prefix = f"/api/v1/runs/{rebuilt}"
        title = _TITLE.replace("d0001.md", other_name)
        with patch(f"{__package__}.wiki.main.application_connection", return_value=None):
            with TestClient(create_app(private_web=self.private), base_url="http://127.0.0.1") as client:
                for suffix in ("/documents", "/overview", ""):
                    with self.subTest(route=suffix):
                        listing = self._get(client, prefix + suffix)["documents"]
                        self.assertEqual([(row["doc_id"], row["name"]) for row in listing], expected)
                with self.subTest(view="legacy-derived-pages"):
                    self.assertIn(title, self._get(client, prefix + "/pages/_index")["markdown"])
                    graph = self._get(client, prefix + "/graph")
                    self.assertIn(("questions-d0001", title), [(row["id"], row["title"]) for row in graph["nodes"]])
                    page = self._get(client, prefix + "/pages/questions-d0001")
                    self.assertIn(f"[source: {other_name} |", page["markdown"])
                    self.assertEqual(page["citations"], [cid])
                source = self._get(client, prefix + "/documents/d0001")
                evidence = self._get(client, prefix + f"/citations/{cid}")
                self.assertEqual((source["doc_id"], evidence["doc_id"], evidence["cid"]), ("d0001", "d0001", cid))
                other = self._get(client, f"/api/v1/runs/{other_run}/documents")["documents"]
                self.assertEqual(other[0]["name"], "d0001.md")

        with self.private.hold(PROJECT_DIR):
            store = KnowledgeStore(self.private.data, original_names_table=self.table)
            try:
                intake = MaterialIntake(store, {})
                with self.assertRaises(BuildError) as rejected:
                    intake.accept(BuildSelection(
                        True, base_run_id=rebuilt, keep_ids=("d0001",), library_id=other_library.library_id,
                    ), "cross-library")
                self.assertEqual(rejected.exception.code, "STATE_CHANGED")
                rebuild = intake.accept(BuildSelection(
                    True, base_run_id=rebuilt, keep_ids=("d0001", "d0002", "d0003"),
                ), "new-rebuild").run
                store.terminate_dispatch(rebuild.run_id)
                appended_name = "追加原文件.md"
                appended_body = "合成的独立追加正文。".encode()
                append = intake.accept(BuildSelection(
                    True, base_run_id=rebuilt, operation="append",
                    files=(SourceInput(appended_name, appended_body),),
                ), "new-append").run
                self.table.unlink()
                intake.start(append.run_id)
                with store.transaction() as connection:
                    _, saved = store._sources(connection, append.run_id)
                self.assertEqual(
                    [(source.display_name, source.zh_bytes) for source in saved],
                    [(name, _INPUT) for _, name in expected] + [(appended_name, appended_body)],
                )
                for candidate, rows in ((rebuild, expected), (append, [*expected, ("d0004", appended_name)])):
                    with self.subTest(run=candidate.run_id):
                        snapshot = json.loads((store.path(candidate.run_id) / "selection.json").read_bytes())
                        self.assertEqual([(doc["doc_id"], doc["name"]) for doc in snapshot], rows)
                        shas = [digest(_INPUT)] * len(expected)
                        if candidate == append:
                            shas.append(digest(appended_body))
                        self.assertEqual([doc["sha256"] for doc in snapshot], shas)
            finally:
                store.close()
        for path, content in originals.items():
            self.assertEqual(path.read_bytes(), content, path.name)

    async def test_normal_upload_keeps_original_chinese_name_and_bytes(self) -> None:
        name = "新的合成材料（中文）.md"
        upload = UploadFile(BytesIO(_INPUT), filename=name)
        selection = await _selection(FormData([("confirmed", "true"), ("files", upload)]))
        with self.private.hold(PROJECT_DIR):
            store = KnowledgeStore(self.private.data)
            try:
                intake = MaterialIntake(store, {})
                run = intake.accept(selection, "normal-upload").run
                intake.start(run.run_id)
                detail = BuildRepository(store).detail(run.run_id)
                document, = detail["documents"]
                with store.transaction() as connection:
                    _, sources = store._sources(connection, run.run_id)
                self.assertEqual((document["doc_id"], document["name"], document["sha256"]),
                                 ("d0001", name, digest(_INPUT)))
                self.assertEqual((sources[0].display_name, sources[0].zh_bytes), (name, _INPUT))
            finally:
                store.close()
