"""离线验证十份已审短版与原有可选样例能够独立使用。"""

import json
import os
import unittest
from pathlib import Path
from shutil import copyfile
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.tests.test_one_entry import create_fixture_app
from backend.tests.release_fixture import prepare_release
from backend.wiki.application.build_service import BuildService
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, PreparedRun, SourceInput, digest
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.runtime.build_graph import BuildGraph


_SAMPLES = Path(__file__).resolve().parents[2] / "samples"
_REVIEW = Path("扩展案例/十份短版审阅")
_REFERENCES = Path("扩展案例/重点摘译")
_MANIFEST = _REVIEW / "中英定位.json"


class BuiltinReviewTest(unittest.TestCase):
    @unittest.skipUnless((_SAMPLES / _MANIFEST).is_file(), "独立环境未安装本机十份短版。")
    def test_approved_review_uses_official_catalog_and_build_intake(self) -> None:
        manifest = (_SAMPLES / _MANIFEST).read_bytes()
        self.assertEqual(digest(manifest), "7cc57a80f33ae948691f0eb244ee0221b1b3e69c91aa747f1d8e50ff38c37e72")
        rows = json.loads(manifest)["documents"]
        with (
            TemporaryDirectory() as directory,
            patch.dict(os.environ),
            patch("backend.wiki.main.project_key", return_value="synthetic-offline"),
            patch.object(BuildService, "_build", return_value=None),
            patch.object(BuildGraph, "check_manifest", autospec=True, side_effect=BuildGraph.check_manifest) as preflight,
        ):
            os.environ.pop("WIKI_BATCH_CHARS", None)
            with TestClient(create_fixture_app(data_dir=Path(directory), sample_root=_SAMPLES)) as client:
                sample = next(row for row in client.get("/api/v1/samples").json() if row["sample_id"] == "review10")
                self.assertEqual(sample["name"], "十份中文短版 · 并购与财务（含两份模拟资料）")
                self.assertEqual([item["sha256"] for item in sample["documents"]], [row["chinese"]["sha256"] for row in rows])
                response = client.post("/api/v1/runs", headers={"Idempotency-Key": "review"}, files={
                    "sample_id": (None, "review10"), "confirmed": (None, "true"),
                })
                self.assertEqual(response.status_code, 202, response.text)
                preflight.assert_called_once()
                prepared: PreparedRun = preflight.call_args.args[1]

        self.assertEqual([[fragment.doc_id for fragment in batch.fragments] for batch in prepared.batches], [
            ["d0001", "d0002", "d0003", "d0004"], ["d0005"], ["d0006"], ["d0007", "d0008", "d0009", "d0010"],
        ])
        self.assertEqual([sum(fragment.char_end - fragment.char_start for fragment in batch.fragments)
                          for batch in prepared.batches], [2_854, 812, 2_856, 2_547])
        fragments = [fragment for batch in prepared.batches for fragment in batch.fragments]
        self.assertEqual(len({fragment.fragment_id for fragment in fragments}), 10)
        self.assertEqual([key for fragment in fragments for key in fragment.citation_ids],
                         [item.cid for doc in prepared.documents for item in doc.citations])
        self.assertEqual(sum(len(doc.text) for doc in prepared.documents), 9069)
        self.assertEqual(sum(len(doc.citations) for doc in prepared.documents), 68)
        self.assertEqual([doc.source.simulated for doc in prepared.documents], [False] * 8 + [True] * 2)
        for row, doc, fragment in zip(rows, prepared.documents, fragments, strict=True):
            with self.subTest(source=row["id"]):
                self.assertEqual(doc.doc_id, f"d{int(row['id']):04d}")
                self.assertEqual(fragment.doc_id, doc.doc_id)
                self.assertEqual(doc.source.display_name, Path(row["chinese"]["path"]).name)
                self.assertEqual(doc.source.source_date, row["filed"])
                self.assertEqual(doc.source.source_url, row["source_url"])
                self.assertEqual(doc.source.zh_bytes, (_SAMPLES / _REVIEW / row["chinese"]["path"]).read_bytes())
                self.assertEqual(doc.source.en_bytes, (_SAMPLES / _REFERENCES / row["english"]["path"]).read_bytes())
                original = row["original"]
                self.assertEqual(doc.source.original_bytes, None if original is None else
                                 (_SAMPLES / _REFERENCES / original["path"]).read_bytes())
                self.assertEqual([(item.zh, item.en) for item in doc.citations],
                                 [(tuple(pair["zh_range"]), tuple(pair["en_range"])) for pair in row["maps"]])

    def test_app_applies_environment_batch_target_to_uploaded_text(self) -> None:
        files = [
            ("confirmed", (None, b"true")),
            ("files", ("材料甲.txt", "价格一\n".encode())), ("files", ("材料乙.txt", "价格二\n".encode())),
        ]
        for target, sizes in (("8", [2]), ("7", [1, 1])):
            with (
                self.subTest(target=target),
                TemporaryDirectory() as directory,
                patch.dict(os.environ, {"WIKI_BATCH_CHARS": target}),
                patch("backend.wiki.main.project_key", return_value="synthetic-offline"),
                patch.object(BuildService, "_build", return_value=None),
                patch.object(BuildGraph, "check_manifest", autospec=True, side_effect=BuildGraph.check_manifest) as preflight,
                TestClient(create_fixture_app(data_dir=Path(directory), sample_root=Path(directory) / "absent")) as client,
            ):
                response = client.post("/api/v1/runs", headers={"Idempotency-Key": "configuration"}, files=files)
                self.assertEqual(response.status_code, 202, response.text)
                preflight.assert_called_once()
                prepared: PreparedRun = preflight.call_args.args[1]
                self.assertEqual([len(batch.fragments) for batch in prepared.batches], sizes)
                self.assertEqual([doc.batch_chars for doc in prepared.documents], [int(target)] * 2)

    def test_app_rejects_invalid_environment_batch_target_with_diagnostic(self) -> None:
        with patch("backend.wiki.main.project_key", return_value=None):
            for invalid in ("", "0", "-1", "3.5", "不明"):
                with (
                    self.subTest(invalid=invalid),
                    TemporaryDirectory() as directory,
                    patch.dict(os.environ, {"WIKI_BATCH_CHARS": invalid}),
                    self.assertRaisesRegex(ValueError, "WIKI_BATCH_CHARS.*正整数"),
                    TestClient(create_fixture_app(data_dir=Path(directory), sample_root=Path(directory) / "absent")),
                ):
                    self.fail("错误的字符软目标应在启动时拒绝。")

    @unittest.skipUnless((_SAMPLES / "manifest.json").is_file(), "独立环境未安装本机三公告样例。")
    def test_unavailable_review_keeps_small_case_and_published_history_available(self) -> None:
        with TemporaryDirectory() as directory, patch("backend.wiki.main.project_key", return_value=None):
            root = Path(directory) / "samples"
            root.mkdir()
            copyfile(_SAMPLES / "manifest.json", root / "manifest.json")
            archive = "历史演示-三公告摘段.md"
            copyfile(_SAMPLES / archive, root / archive)
            for row in json.loads((root / "manifest.json").read_bytes())["documents"]:
                if row["id"] in {"05", "07", "08"}:
                    for key in ("chinese", "english", "mapping"):
                        relative = row[key]["path"]
                        (root / relative).parent.mkdir(parents=True, exist_ok=True)
                        copyfile(_SAMPLES / relative, root / relative)

            data = Path(directory) / "data"
            store = KnowledgeStore(data)
            try:
                sample = BuiltinSample("历史夹具", (SourceInput("资料.txt", "用于离线验证。".encode()),))
                intake = MaterialIntake(store, {"test": sample})
                run_id = intake.accept(BuildSelection(True, sample_id="test"), "fixture").run.run_id
                prepared = intake.start(run_id)
                proof = prepare_release(store.path(run_id), prepared)
                self.assertEqual(store.publish(run_id, proof).status, "ready")
            finally:
                store.close()

            for state in ("缺失", "清单摘要不符"):
                with self.subTest(state=state):
                    if state == "清单摘要不符":
                        (root / _MANIFEST).parent.mkdir(parents=True)
                        (root / _MANIFEST).write_bytes(b'{"documents":[]}')
                    with TestClient(create_fixture_app(data_dir=data, sample_root=root)) as client:
                        self.assertEqual([item["sample_id"] for item in client.get("/api/v1/samples").json()],
                                         ["demo", "excerpts"])
                        self.assertEqual(len(client.get("/api/v1/archives").json()), 1)
                        self.assertEqual(client.get(f"/api/v1/runs/{run_id}/pages/example").status_code, 200)
                        response = client.post("/api/v1/runs", headers={"Idempotency-Key": "missing-review"}, files={
                            "sample_id": (None, "review10"), "confirmed": (None, "true"),
                        })
                        self.assertEqual(response.status_code, 404)
                        self.assertEqual(response.json()["code"], "NOT_FOUND")
                        self.assertEqual([row["run_id"] for row in client.get("/api/v1/runs").json()], [run_id])
