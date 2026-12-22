"""用合成发布包核对读取接口、跨版本隔离和重启后的保留范围。"""

import json
import sqlite3
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from backend.tests.test_one_entry import create_fixture_app
from backend.tests.release_fixture import prepare_release
from backend.wiki.api.reading_routes import reading_router
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.application.reader import ReadingService
from backend.wiki.domain.materials import BilingualMap, BuildSelection, BuiltinSample, LineMapping, SourceInput, digest
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.material_files import json_bytes
from backend.wiki.infrastructure.version_reader import VersionReader


class ReadingTest(unittest.TestCase):
    def setUp(self) -> None:
        self.data = TemporaryDirectory()
        self.addCleanup(self.data.cleanup)
        self.store = KnowledgeStore(Path(self.data.name))
        self.addCleanup(lambda: self.store.close())
        standard = "# 公告\n\n合成交易每股八十元\n"
        chinese = standard.replace("\n", "\r\n").encode("utf-8-sig")
        english = b"Heading\n\nTerms\nPrice eighty\nCash per share\n"
        staged = SourceInput(
            "双语公告.md", chinese, source_date="2026-12-01", source_url="https://example.org/filing",
            simulated=True, en_bytes=english, bilingual=BilingualMap(
                digest(standard.encode()), digest(english), (LineMapping((3, 3), (4, 5)),),
            ),
        )
        first = SourceInput("补充公告.txt", "合成补充材料".encode())
        other = SourceInput("较新公告.txt", "另一版本每股九十元".encode())
        self.intake = MaterialIntake(self.store, {
            "initial": BuiltinSample("旧版", (staged, first)),
            "revised": BuiltinSample("新版", (other,)),
        })
        app = FastAPI()
        app.include_router(reading_router(lambda: ReadingService(VersionReader(self.store))))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _publish(self, sample_id: str, page_id: str, *issues: str) -> tuple[str, str]:
        accepted = self.intake.accept(BuildSelection(True, sample_id=sample_id), sample_id)
        prepared = self.intake.start(accepted.run.run_id)
        root = self.store.path(prepared.run_id)
        proof = prepare_release(root, prepared)
        report = json.loads((root / "report.json").read_bytes())
        report["issues"] = issues
        pages = json.loads((root / "pages.json").read_bytes())
        for page in pages["pages"]:
            if page["page_id"] == "_index":
                page["links"] = [page_id]
            if page["page_id"] == "example":
                page["page_id"] = page_id
                page["aliases"] = ["星桥标的"]
        cid = prepared.documents[0].citations[0].cid
        for relative, content in {
            "report.json": json_bytes(report), "pages.json": json_bytes(pages),
            "wiki/_index.md": f"# 索引\n[[{page_id}]]\n".encode(),
            "wiki/entities/example.md": f"# 合成主体\n合成主体 [{cid}]\n唯一正文关键词\n".encode(),
        }.items():
            (root / relative).write_bytes(content)
            proof.digests[relative] = digest(content)
        self.assertEqual(self.store.publish(prepared.run_id, proof).status, "ready")
        return prepared.run_id, cid

    def _url(self, run_id: str, endpoint: str) -> str:
        return f"/api/v1/runs/{run_id}/{endpoint}"

    def _get(self, run_id: str, endpoint: str) -> object:
        response = self.client.get(self._url(run_id, endpoint))
        self.assertEqual(response.status_code, 200, response.text)
        body: object = response.json()
        return body

    def _problem(self, run_id: str, endpoint: str, status: int, code: str) -> None:
        response = self.client.get(self._url(run_id, endpoint))
        self.assertEqual(response.status_code, status, response.text)
        body = response.json()
        self.assertEqual(set(body), {"code", "message", "request_id", "retryable", "items"})
        self.assertEqual(body["code"], code)

    def test_directory_search_cross_links_and_bilingual_locations(self) -> None:
        run_id, cid = self._publish("initial", "former")
        entry = {"page_id": "former", "title": "合成主体", "category": "实体", "snippet": None}
        directory = self._get(run_id, "pages")
        assert isinstance(directory, list)
        self.assertIn(entry, directory)
        self.assertEqual(self._get(run_id, "pages?q=星桥标的"), [{**entry, "snippet": "星桥标的"}])
        results = self._get(run_id, "pages?q=唯一正文关键词")
        assert isinstance(results, list)
        self.assertEqual([item["page_id"] for item in results], ["former"])
        self.assertIn("唯一正文关键词", results[0]["snippet"])
        self.assertEqual(self._get(run_id, "pages?q=不存在"), [])
        index = self._get(run_id, "pages/_index")
        assert isinstance(index, dict)
        self.assertEqual(index["links"], [entry])
        entity = self._get(run_id, "pages/former")
        assert isinstance(entity, dict)
        self.assertEqual(entity["citations"], [cid])
        self.assertIn(f"[{cid}]", entity["markdown"])
        self.assertEqual(self._get(run_id, f"citations/{cid}"), {
            "cid": cid, "doc_id": "d0001", "zh": {"start": 3, "end": 3, "excerpt": "合成交易每股八十元"},
            "original": {"start": 4, "end": 5, "excerpt": "Price eighty\nCash per share"},
            "as_of": None, "basis": None,
        })
        self.assertEqual(self._get(run_id, "documents/d0001"), {
            "doc_id": "d0001", "lang": "zh", "lines": ["# 公告", "", "合成交易每股八十元"],
            "url": "https://example.org/filing",
        })
        self.assertEqual(self._get(run_id, "documents/d0001?lang=en"), {
            "doc_id": "d0001", "lang": "en", "lines": ["Heading", "", "Terms", "Price eighty", "Cash per share"],
            "url": "https://example.org/filing",
        })
        self._problem(run_id, "documents/d0002?lang=en", 404, "NOT_FOUND")
        self._problem(run_id, "documents/d0001?lang=fr", 422, "INVALID_INPUT")
        self._problem(run_id, "pages?q=%20", 422, "INVALID_INPUT")
        self._problem(run_id, "pages?q=", 422, "INVALID_INPUT")

    def test_unpublished_and_cross_version_ids_never_read_other_versions(self) -> None:
        first, cid = self._publish("initial", "former")
        second, second_cid = self._publish("revised", "newer")
        self.assertNotEqual(first, second)
        self.assertEqual(cid, second_cid)
        self._problem(first, "pages/newer", 404, "NOT_FOUND")
        self._problem(second, "pages/former", 404, "NOT_FOUND")
        self._problem(second, "documents/d0002", 404, "NOT_FOUND")
        self._problem(second, "citations/d0002-c0001", 404, "NOT_FOUND")
        self._problem(first, "pages/..%5Cwiki%5C_index.md", 404, "NOT_FOUND")
        evidence = self._get(second, f"citations/{second_cid}")
        assert isinstance(evidence, dict)
        self.assertEqual(evidence["zh"]["excerpt"], "另一版本每股九十元")
        self.assertIsNone(evidence["original"])
        pending = self.intake.accept(BuildSelection(True, sample_id="initial"), "等待发布").run.run_id
        run = self.intake.start(pending)
        prepare_release(self.store.path(pending), run)
        for endpoint in ("pages", "pages/example", f"citations/{cid}", "documents/d0001", "gaps"):
            with self.subTest(endpoint=endpoint):
                self._problem(pending, endpoint, 409, "RUN_NOT_READY")
        self._problem("unknown", "pages", 404, "NOT_FOUND")

    def _restart(self) -> None:
        self.store.close()
        self.store = KnowledgeStore(Path(self.data.name))

    def test_replaced_files_refused_and_other_version_survives_restart(self) -> None:
        first, cid = self._publish("initial", "former")
        second, _ = self._publish("revised", "newer")
        root = self.store.path(first)
        paths = ("source/d0001/en.txt", "text/d0001.txt", "wiki/entities/example.md", "report.json", "pages.json")
        for relative in paths:
            with self.subTest(relative=relative):
                path = root / relative
                original = path.read_bytes()
                try:
                    path.write_bytes(original + b"\n")
                    self._problem(first, "pages", 500, "STORAGE_ERROR")
                    self._problem(first, f"citations/{cid}", 500, "STORAGE_ERROR")
                    self._problem(first, "documents/d0001", 500, "STORAGE_ERROR")
                    self._problem(first, "gaps", 500, "STORAGE_ERROR")
                finally:
                    path.write_bytes(original)
        (root / "source/d0001/en.txt").unlink()
        self._restart()
        self._problem(first, "documents/d0001?lang=en", 500, "STORAGE_ERROR")
        self._get(second, "pages/newer")

    def test_gaps_use_unresolved_report_and_successful_wiki_turns(self) -> None:
        first, cid = self._publish("initial", "former", "未处理：缺交易时间表", "当前材料不足：缺少补充公告",
                                  "已解决：已找到交割条款")
        second, _ = self._publish("revised", "newer")
        build_gaps = [
            {"origin": "build", "message": issue, "chat_id": None, "turn_no": None}
            for issue in ("未处理：缺交易时间表", "当前材料不足：缺少补充公告")
        ]
        with self.store.transaction() as connection:
            self.assertEqual(connection.execute("PRAGMA foreign_keys").fetchone()[0], 1)
            connection.executemany("INSERT INTO chats VALUES (?,?,NULL,'2026-12-14T02:00:00+00:00')",
                                   [("first-chat", first), ("second-chat", second)])
            for chat_id, turn, message, evidence in (
                ("first-chat", 1, "需要补充合成价格资料", "missing"),
                ("first-chat", 2, "需要补充合成日期资料", "partial"),
                ("first-chat", 3, "无效缺口", "conflict"),
                ("second-chat", 1, "另一个版本的缺口", "missing"),
            ):
                connection.execute("INSERT INTO turns VALUES (?,?,?,'原问题','补全的完整问题')",
                                   (chat_id, turn, message))
                connection.execute(
                    "INSERT INTO answers(chat_id,turn_no,mode,status,answer,evidence,stream_id) "
                    "VALUES (?,?,'wiki','done','回答',?,?)", (chat_id, turn, evidence, f"{chat_id}-{turn}"),
                )
            connection.execute("INSERT INTO turns VALUES ('first-chat',4,'排队不显示','原问题',NULL)")
            connection.execute(
                "INSERT INTO answers (chat_id,turn_no,mode,status,stream_id) "
                "VALUES ('first-chat',4,'wiki','queued','queued')"
            )
            connection.execute(
                "INSERT INTO answers(chat_id,turn_no,mode,status,answer,evidence,stream_id) "
                "VALUES ('first-chat',1,'raw','done','有原文支持','supported','raw-1')"
            )
            with self.assertRaises(sqlite3.IntegrityError):
                connection.execute("INSERT INTO turn_sources VALUES ('first-chat',1,'raw',?,'d0001',1)", (second,))
            connection.execute("INSERT INTO turn_sources VALUES ('first-chat',1,'raw',?,'d0001',1)", (first,))
            connection.execute("INSERT INTO answer_citations VALUES ('first-chat',1,'raw',?,'d0001',?,1)", (first, cid))
        self.assertEqual(self._get(first, "gaps"), [*build_gaps,
            {"origin": "chat", "message": "需要补充合成价格资料", "chat_id": "first-chat", "turn_no": 1},
            {"origin": "chat", "message": "需要补充合成日期资料", "chat_id": "first-chat", "turn_no": 2},
        ])
        self.assertEqual(self._get(second, "gaps"), [
            {"origin": "chat", "message": "另一个版本的缺口", "chat_id": "second-chat", "turn_no": 1},
        ])
        with self.store.transaction() as connection:
            self.assertEqual(connection.execute(
                "SELECT gap FROM turns WHERE chat_id='first-chat' AND turn_no=1"
            ).fetchone()[0], "需要补充合成价格资料")
            connection.execute("DELETE FROM chats WHERE chat_id='first-chat'")
        self.assertEqual(self._get(first, "gaps"), build_gaps)
        self._restart()
        self.assertEqual(self._get(first, "gaps"), build_gaps)
        self.assertEqual(self._get(second, "gaps"), [])
        self._get(first, f"citations/{cid}")

    def test_main_reopens_published_data_and_preserves_response_contract(self) -> None:
        run_id, cid = self._publish("initial", "former", "未处理：缺交易时间表")
        contract = Path(__file__).resolve().parents[2] / "contracts" / "接口定义.yaml"
        components = yaml.safe_load(contract.read_text(encoding="utf-8"))["components"]
        data = Path(self.data.name)
        app = create_fixture_app(data_dir=data, sample_root=data / "未登记样例")
        with patch("backend.wiki.main.project_key", return_value=None), patch("backend.wiki.runtime.gateway.ApplicationModel.receive", side_effect=AssertionError("读取调用了模型")) as model:
            with TestClient(app) as client:
                for endpoint, schema, status in (
                    ("pages", "Pages", 200), ("pages/former", "Page", 200),
                    (f"citations/{cid}", "Evidence", 200), ("documents/d0001?lang=en", "Text", 200),
                    ("gaps", "Gaps", 200), ("pages/unknown", "Problem", 404),
                    ("documents/d0001?lang=fr", "Problem", 422),
                ):
                    with self.subTest(endpoint=endpoint):
                        response = client.get(self._url(run_id, endpoint))
                        self.assertEqual(response.status_code, status, response.text)
                        Draft202012Validator({
                            "components": components, "$ref": f"#/components/schemas/{schema}",
                        }).validate(response.json())
            model.assert_not_called()


if __name__ == "__main__":
    unittest.main()
