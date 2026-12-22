"""使用合成发布包核对知识图谱接口与逐行证据边界。"""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory

import yaml
from fastapi import FastAPI
from fastapi.testclient import TestClient
from jsonschema import Draft202012Validator

from backend.tests.release_fixture import prepare_release
from backend.wiki.api.reading_routes import reading_router
from backend.wiki.application.knowledge_graph import build_graph
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.application.reader import PublishedPage, ReadingService
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, SourceInput, digest
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.material_files import json_bytes
from backend.wiki.infrastructure.version_reader import VersionReader


class KnowledgeGraphTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = KnowledgeStore(Path(directory.name))
        self.addCleanup(self.store.close)
        sources = (
            SourceInput("甲方合成资料.md", "星桥任命银湾为服务商，费率为 3.50%".encode(), simulated=True),
            SourceInput("乙方合成资料.md", "星桥委托澄湾提供服务，完成时长三天".encode(), simulated=True),
        )
        self.intake = MaterialIntake(self.store, {"graph": BuiltinSample("图谱合成材料", sources)})
        app = FastAPI()
        app.include_router(reading_router(lambda: ReadingService(VersionReader(self.store))))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _prepare(self, name: str) -> tuple[str, str, str]:
        run_id = self.intake.accept(BuildSelection(True, sample_id="graph"), name).run.run_id
        prepared = self.intake.start(run_id)
        root = self.store.path(run_id)
        proof = prepare_release(root, prepared)
        first, second = (document.citations[0].cid for document in prepared.documents)
        if name == "图谱版":
            pages_path = root / "pages.json"
            pages = json.loads(pages_path.read_bytes())

            def save(relative: str, content: bytes) -> None:
                path = root / relative
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_bytes(content)
                proof.digests[relative] = digest(content)

            def add_page(page_id: str, category: str, folder: str, links: list[str], lines: list[str]) -> None:
                path = f"wiki/{folder}/{page_id}.md"
                evidence = [
                    {"cid": cid, "start": row, "end": row}
                    for row, line in enumerate(lines, 1) for cid in (first, second) if f"[{cid}]" in line
                ]
                pages["pages"].append({
                    "page_id": page_id, "title": lines[0].removeprefix("# "), "category": category, "aliases": [],
                    "path": path, "source_doc_id": prepared.documents[0].doc_id if folder != "entities" else None,
                    "links": links, "evidence": evidence,
                })
                save(path, ("\n".join(lines) + "\n").encode())

            add_page("provider", "实体", "entities", [], ["# 银湾服务商", f"合成服务商 [{first}]"])
            add_page("document", "文档", "entities", [], ["# 合成委托文件", f"合成委托事项 [{second}]"])
            add_page("relations", "关系", "relations", ["example", "provider", "document"], [
                "# 关系记录",
                f"- 主体：[[example]]；关系：任命；客体：[[provider]]；生效：当期。 限定：限技术服务。 [{first}]",
                f"| [[example]] | 委托 | [[document]] | valid_from=2025 | valid_to=open | [{second}] [source: 合成材料] |",
                "- 主体：[[provider]]；关系：收购；客体：[[example]]；生效：当期。",
                f"- 同段提到 [[example]] 和 [[provider]]。 [{second}]",
                "~~~",
                f"[[provider]] | 控制 | [[example]] | [{second}]",
                "~~~",
                f"<!-- [[provider]] | 收购 | [[example]] | [{second}] -->",
                "- ~~~markdown",
                f"  [[provider]] | 仅在无序列表围栏示例 | [[example]] | [{second}]",
                "  ~~~",
                "12. ~~~~",
                f"     [[provider]] | 仅在有序列表围栏示例 | [[example]] | [{second}]",
                "    ~~~~",
                f"> [[provider]] | 仅在引用块示例 | [[example]] | [{second}]",
                f"[[provider]] | 仅在引用块续行示例 | [[example]] | [{second}]",
                "",
                "- ~~~",
                f"  [[provider]] | 在未闭合的列表围栏内 | [[example]] | [{second}]",
                f"[[provider]] | 协助 | [[example]] | [{second}]",
            ])
            add_page("metrics", "指标", "metrics", ["example", "provider"], [
                "# 指标记录",
                f"- 费率：3.50%；币种：不适用；单位：%；期间：首季；口径：披露费率；性质：披露；主体：[[example]]。 [{first}]",
                f"时长 | 3 天 | 起止工作日 | 全期 | [{second}] [source: 合成材料 | as-of: 未知]",
                f"[[provider]]的处理量 | 2 项 | 每周 | 首季 | [{second}]",
                f"交付量：4 项；币种：不适用；单位：项；期间：首季；口径：已验收；性质：披露；主体：[[example]]、[[provider]]。 [{second}]",
                f"处理率：5%；币种：不适用；单位：%；期间：首季；口径：已验收；性质：披露；主体：[[example]]、[[missing-owner]]、参见 [[provider]]。 [{second}]",
                f"交付：合格件数：4 项；币种：不适用；单位：项；期间：首季；口径：已验收；性质：披露；主体：[[example]]。 [{second}]",
                f"无主体量 | 15 项 | 文中参见 [[provider]] | 首季 | [{second}]",
                "缺引证 | 8 月 | 原口径 | 当年",
            ])
            index = next(page for page in pages["pages"] if page["page_id"] == "_index")
            index["links"] = ["example", "provider", "document", "relations", "metrics"]
            save("wiki/_index.md", ("# 索引\n" + "\n".join(f"[[{key}]]" for key in index["links"])).encode())
            save("pages.json", json_bytes(pages))
        if name != "待发布":
            self.store.publish(run_id, proof)
        return run_id, first, second

    def test_projection_preserves_explicit_facts_and_does_not_promote_navigation(self) -> None:
        run_id, first, second = self._prepare("图谱版")
        response = self.client.get(f"/api/v1/runs/{run_id}/graph")
        self.assertEqual(response.status_code, 200, response.text)
        graph = response.json()
        contract = Path(__file__).resolve().parents[2] / "contracts" / "接口定义.yaml"
        spec = yaml.safe_load(contract.read_text(encoding="utf-8"))
        schema = spec["paths"]["/runs/{run_id}/graph"]["get"]["responses"]["200"]["content"]["application/json"]["schema"]
        Draft202012Validator({"components": spec["components"], **schema}).validate(graph)

        nodes = {node["id"]: node for node in graph["nodes"]}
        self.assertEqual(len(nodes), len(graph["nodes"]))
        self.assertEqual(nodes["document"]["kind"], "document")
        self.assertEqual(nodes["example"]["kind"], "entity")
        self.assertEqual(nodes["metrics"]["kind"], "page")
        metrics = {node["title"]: node for node in nodes.values() if node["kind"] == "metric"}
        self.assertEqual(set(metrics), {"费率", "时长", "处理量", "交付量", "处理率", "无主体量"})
        self.assertEqual(metrics["费率"]["metric"], {
            "value": "3.50%", "currency": "不适用", "unit": "%", "period": "首季", "definition": "披露费率", "nature": "披露",
        })
        self.assertEqual(metrics["时长"]["metric"], {"value": "3 天", "period": "全期", "definition": "起止工作日"})
        self.assertEqual(metrics["时长"]["citation_ids"], [second])

        edges = graph["edges"]
        self.assertEqual(len({edge["id"] for edge in edges}), len(edges))
        self.assertTrue(all(edge["source"] in nodes and edge["target"] in nodes for edge in edges))
        relations = [(edge["source"], edge["label"], edge["target"], edge["citation_ids"])
                     for edge in edges if edge["kind"] == "relation"]
        self.assertEqual(relations, [("example", "任命", "provider", [first]), ("example", "委托", "document", [second]),
                                     ("provider", "协助", "example", [second])])
        appointment, assignment, _ = (edge for edge in edges if edge["kind"] == "relation")
        self.assertEqual((appointment["effective"], appointment["qualifier"]), ("当期", "限技术服务"))
        self.assertEqual((assignment["valid_from"], assignment["valid_to"]), ("2025", "open"))
        owners = [(edge["source"], nodes[edge["target"]]["title"], edge["citation_ids"])
                  for edge in edges if edge["kind"] == "metric"]
        self.assertEqual(owners, [("example", "费率", [first]), ("provider", "处理量", [second]),
                                  ("example", "交付量", [second]), ("provider", "交付量", [second]),
                                  ("example", "处理率", [second])])
        links = [edge for edge in edges if edge["kind"] == "link"]
        self.assertIn(("relations", "provider"), [(edge["source"], edge["target"]) for edge in links])
        self.assertTrue(all("citation_ids" not in edge for edge in links))
        for cid in {first, second}:
            self.assertEqual(self.client.get(f"/api/v1/runs/{run_id}/citations/{cid}").status_code, 200)

    def test_legacy_url_citation_text_keeps_the_version_reading_semantics(self) -> None:
        cid = "d0001-c0001"
        pages = (
            PublishedPage("alpha", "合成甲", "实体", (), "# 合成甲", (), ()),
            PublishedPage("beta", "合成乙", "实体", (), "# 合成乙", (), ()),
            PublishedPage(
                "relations", "合成关系", "关系", (),
                "---\nurl_markers: legacy\n---\n"
                f"- 主体：[[alpha]]；关系：任命；客体：[[beta]]；生效：当期。 [{cid}]\n"
                f"- 主体：[[alpha]]；关系：收购；客体：[[beta]]；生效：当期。 限定：参见 www.example.com。[{cid}]\n",
                ("alpha", "beta"), (cid,),
            ),
        )
        self.assertEqual([edge.get("label") for edge in build_graph(pages)["edges"] if edge["kind"] == "relation"],
                         ["任命"])

    def test_pending_other_version_and_integrity_errors_use_reading_boundary(self) -> None:
        first_run, _, _ = self._prepare("图谱版")
        second_run, _, _ = self._prepare("另一个已发布版")
        pending, _, _ = self._prepare("待发布")
        other = self.client.get(f"/api/v1/runs/{second_run}/graph")
        self.assertEqual(other.status_code, 200, other.text)
        self.assertNotIn("provider", {node["id"] for node in other.json()["nodes"]})
        self.assertTrue(all(edge["kind"] == "link" for edge in other.json()["edges"]))
        page = self.store.path(first_run) / "wiki" / "relations" / "relations.md"
        page.write_bytes(page.read_bytes() + b"\n")
        for run, status, code in ((first_run, 500, "STORAGE_ERROR"), (pending, 409, "RUN_NOT_READY"),
                                  ("unknown", 404, "NOT_FOUND")):
            with self.subTest(run=run):
                response = self.client.get(f"/api/v1/runs/{run}/graph")
                self.assertEqual(response.status_code, status, response.text)
                self.assertEqual(response.json()["code"], code)


if __name__ == "__main__":
    unittest.main()
