"""追溯接口的磁盘、分页、发布和隐私边界回归，全部使用合成资料。"""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.tests.release_fixture import prepare_release
from backend.wiki.api.trace_routes import trace_router
from backend.wiki.application.build_service import BuildReport
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, PreparedRun, SourceInput
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.trace_archive import TraceIndex, load_index
from backend.wiki.infrastructure.trace_reader import TraceObject, TraceQuery, TraceReader, _batch_items

_PAGE = "wiki/entities/example.md"
_ORIGIN = "wiki/entities/old.md"
_MIDDLE = "wiki/entities/intermediate.md"


class TraceRouteTest(unittest.TestCase):
    def setUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = KnowledgeStore(Path(temporary.name))
        self.addCleanup(self.store.close)
        document = SourceInput("A02_合成制度.md",
                               "合成监管范围\n<analysis>\n<analysis>内部模拟内容</analysis>\n私有分析尾句\n</analysis>\n发布依据\n".encode())
        other = SourceInput("A43_另一制度.md", "另一合成制度\n".encode())
        self.intake = MaterialIntake(self.store, {"case": BuiltinSample("测试", (document, other))})
        self.reader = TraceReader(self.store)
        app = FastAPI()
        app.include_router(trace_router(lambda: self.reader))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _start(self) -> PreparedRun:
        accepted = self.intake.accept(BuildSelection(True, sample_id="case"), "fixture")
        return self.intake.start(accepted.run.run_id)

    def _get(self, run: PreparedRun, **params: object) -> TraceObject:
        response = self.client.get(f"/api/v1/runs/{run.run_id}/trace", params={k: str(v) for k, v in params.items()})
        self.assertEqual(response.status_code, 200, response.text)
        result: TraceObject = response.json()
        return result

    def _write_trace(self, run: PreparedRun, *, include_other: bool = False) -> Path:
        cid = run.documents[0].citations[0].cid
        foreign = run.documents[1].citations[0].cid
        batch = run.batches[0].batch_id
        extracted = (f"# 旧页面\n<analysis>\n<analysis>内部模拟内容</analysis>\n私有分析尾句 [{foreign}]\n"
                     f"</analysis>\n- 已提取 [{cid}]\n")
        if include_other:
            extracted += f"另一份合成制度 [{foreign}]\n"
        records = [
            ("模型请求", {"request": {"messages": [{"role": "system", "content": "原始系统提示唯一词"}]}}),
            ("文件变更", {"agent": "extractor", "batch": batch, "path": _ORIGIN, "operation": "局部编辑",
                      "after": extracted, "task": "原始派发唯一词", "private_reasoning": "隐藏段"}),
            ("文件变更", {"agent": "extractor", "batch": batch, "path": "../source/private.txt",
                      "after": "越权文件唯一词"}),
            ("文件变更", {"agent": "organizer", "path": _MIDDLE, "operation": "合并身份", "call_id": "call-first",
                      "after": f"# 中间页面\n合成主体 [{cid}]\n"}),
            ("工具回执", {"agent": "organizer", "tool": "merge_entity", "call_id": "call-first",
                      "arguments": {"duplicate": "old", "survivor": "intermediate"}, "result": {"ok": True, "data": {}}}),
            ("文件变更", {"agent": "organizer", "path": _PAGE, "operation": "合并身份", "call_id": "call-last",
                      "after": f"# 正式页面\n合成主体 [{cid}]\n"}),
            ("工具回执", {"agent": "organizer", "tool": "merge_entity", "call_id": "call-last",
                      "arguments": {"duplicate": "intermediate", "survivor": "example"}, "result": {"ok": True, "data": {}}}),
            ("尝试失败", {"agent": "analyzer", "batch": batch, "retry": True, "reason": "需隐藏的异常原文"}),
            ("尝试完成", {"agent": "analyzer", "batch": batch}),
            ("文件变更", {"agent": "extractor", "batch": batch, "path": "wiki/_schema.md", "operation": "初始化候选",
                      "after": "历史版本的私有指令原稿"}),
        ]
        path = self.store.path(run.run_id) / "records" / "trace.jsonl"
        path.parent.mkdir()
        path.write_text("".join(json.dumps({"run_id": run.run_id, "seq": seq, "kind": kind, "data": data},
                                            ensure_ascii=False) + "\n" for seq, (kind, data) in enumerate(records, 1)),
                        encoding="utf-8")
        return path

    def test_trace_uses_final_page_and_redacts_before_selecting_fields(self) -> None:
        run = self._start()
        path = self._write_trace(run)
        original = path.read_bytes()
        self.store.publish(run.run_id, prepare_release(self.store.path(run.run_id), run))
        doc_id, other = (entry.doc_id for entry in run.documents)
        cid = run.documents[0].citations[0].cid
        batch = int(run.batches[0].batch_id[1:])
        with patch("backend.wiki.infrastructure.trace_reader.load_index", wraps=load_index) as scans:
            result = self._get(run, view="compare", doc=doc_id)
            merged = next(item for item in result["items"] if item["type"] == "merged")
            self.assertEqual(merged["extract_seq"], 2)
            self.assertEqual((merged["receipt"], merged["seq"], merged["via"], merged["after"]["path"]), (5, 6, [_MIDDLE], _PAGE))
            self.assertEqual(merged["evidence"][0]["origin"], "published")
            self.assertEqual(merged["evidence"][0]["ranges"][cid], list(run.documents[0].citations[0].zh))
            archive = self._get(run, view="facts", doc=doc_id)["items"][0]["evidence"][0]
            self.assertEqual((archive["line"], archive["origin"]), (2, "archive"))

            item = self._get(run, view="history", path=_ORIGIN, focus=2)["items"][0]
            self.assertEqual(item["seq"], 2)
            self.assertNotIn("before", item)
            self.assertEqual(set(item["codes"]), {cid})
            for secret in ("私有分析尾句", "原始系统提示唯一词", "原始派发唯一词", "隐藏段", "越权文件唯一词"):
                self.assertNotIn(secret, json.dumps(item, ensure_ascii=False))
            self.assertEqual(self._get(run, view="source", doc=doc_id, q="私有分析尾句")["total"], 0)
            source = self._get(run, view="source", doc=doc_id, q="发布依据")["items"]
            self.assertEqual([(line["line"], line["text"]) for line in source], [(6, "发布依据")])
            span = self._get(run, view="source", doc=doc_id, focus=cid, size=1)
            self.assertEqual(span["summary"]["range"], list(run.documents[0].citations[0].zh))
            self.assertTrue(span["items"][0]["hit"])
            wrong_citation = self.client.get(f"/api/v1/runs/{run.run_id}/trace",
                                             params={"view": "source", "doc": other, "focus": cid})
            self.assertEqual(wrong_citation.status_code, 404)
            bad_path = self.client.get(f"/api/v1/runs/{run.run_id}/trace",
                                       params={"view": "history", "path": "wiki/../text/d0001.txt"})
            self.assertEqual(bad_path.status_code, 404)
            self.assertEqual(scans.call_count, 1)

        checks = self._get(run, view="stage", stage=3, batch=batch)
        self.assertEqual(checks["items"], [])
        self.assertEqual(checks["summary"], {"counts": {"核查异常": 1}, "checked_batches": [batch]})
        failure = self._get(run, view="stage", stage=3, batch=batch, filter="核查异常")["items"][0]
        self.assertIn("后续核查完成", failure["detail"])
        schema = self._get(run, view="page", path="wiki/_schema.md")
        self.assertTrue(schema["available"])
        schema_history = self._get(run, view="history", path="wiki/_schema.md", focus=10)["items"][0]
        self.assertEqual(schema_history["diff"], [])
        self.assertNotIn("after", schema_history)
        self.assertEqual(path.read_bytes(), original)

    def test_unpublished_and_missing_archive_are_distinct_from_empty_data(self) -> None:
        run = self._start()
        doc_id = run.documents[0].doc_id
        self.assertFalse(self._get(run)["available"])
        path = self._write_trace(run)
        BuildRepository(self.store).finish(run.run_id, "failed", BuildReport())
        self.assertNotIn("published", self._get(run, view="documents")["items"][0])
        self.assertTrue(self._get(run, view="history", path=_ORIGIN)["available"])
        for query in ({"view": "compare", "doc": doc_id}, {"view": "facts", "doc": doc_id, "filter": "发布"},
                      {"view": "published"}):
            response = self._get(run, **query)
            self.assertFalse(response["available"])
            self.assertIn("发布清单", response["reason"])
        path.unlink()
        self.assertFalse(self._get(run)["available"])
        path.write_bytes(b"{invalid json}\n")
        self.assertFalse(self._get(run)["available"])

    def test_merge_destination_requires_the_current_documents_published_evidence(self) -> None:
        run = self._start()
        self._write_trace(run, include_other=True)
        self.store.publish(run.run_id, prepare_release(self.store.path(run.run_id), run))
        other = run.documents[1].doc_id
        result = self._get(run, view="compare", doc=other)
        self.assertEqual((result["summary"]["extracted"], result["summary"]["published"]), (1, 0))
        merge = result["items"][0]
        self.assertEqual((merge["before"]["path"], merge["type"], merge["after"], merge["receipt"]),
                         (_ORIGIN, "merged", None, 5))
        self.assertNotIn("seq", merge)
        self.assertNotIn("destination", self._get(run, view="history", path=_ORIGIN, doc=other)["summary"])

    def test_large_batch_focus_and_exact_document_search(self) -> None:
        run = self._start()
        self._write_trace(run)
        _, files = self.store.trace_package(run.run_id)
        self.assertEqual(files, {})
        BuildRepository(self.store).finish(run.run_id, "failed", BuildReport())
        _, files = self.store.trace_package(run.run_id)
        index: TraceIndex = load_index(self.store.path(run.run_id), run.run_id, files)
        source = index.sources.documents[0]
        docs = [source.model_copy(update={"doc_id": f"d{n:04d}", "name": f"A{n:02d}_合成提及A07.md"}) for n in range(1, 19)]
        index.sources = index.sources.model_copy(update={"documents": tuple(docs)})
        index.batches = {1: [{"doc_id": item.doc_id} for item in docs[:3]],
                         2: [{"doc_id": item.doc_id} for item in docs[3:]],
                         3: [{"doc_id": docs[6].doc_id}]}
        query = TraceQuery("batches", 3, 1, "", "", "", "", 1, 1, "d0007")
        selected = _batch_items(index, query)
        self.assertEqual((selected["page"], selected["items"][0]["docs"][0]["batch"]), (3, 3))
        search = _batch_items(index, TraceQuery("batches", 0, 1, "", "", "", "A07", 1, 1, "d0007"))
        first = search["items"][0]
        self.assertEqual((search["total"], first["batch"], len(first["docs"]), first["docs"][0]["id"]), (2, 2, 3, "d0007"))


if __name__ == "__main__":
    unittest.main()
