"""追溯的名称证据、显示一致性与资料归属只用合成档案核对。"""

import json

from backend.tests import test_trace_routes as fixture
from backend.tests.release_fixture import prepare_release
from backend.wiki.application.build_service import BuildReport
from backend.wiki.domain.materials import PreparedRun
from backend.wiki.infrastructure.build_repository import BuildRepository


class TraceNamesTests(fixture.TraceRouteTest):
    def add_pages(self, run: PreparedRun, pages: dict[str, str]) -> None:
        path = self._write_trace(run)
        seq = len(path.read_bytes().splitlines())
        with path.open("a", encoding="utf-8") as stream:
            for offset, (name, body) in enumerate(pages.items(), 1):
                record = {"run_id": run.run_id, "seq": seq + offset, "kind": "文件变更", "data": {
                    "agent": "extractor", "batch": run.batches[0].batch_id, "path": name, "after": body,
                }}
                stream.write(json.dumps(record, ensure_ascii=False) + "\n")
        BuildRepository(self.store).finish(run.run_id, "failed", BuildReport())

    def test_draft_titles_match_history_and_preserve_stable_paths_and_citations(self) -> None:
        run = self._start()
        cid = run.documents[0].citations[0].cid
        doc = "wiki/entities/d0001.md"
        company = "wiki/entities/comet.md"
        metric = "wiki/metrics/metrics-d0001.md"
        relation = "wiki/relations/relations-d0001.md"
        self.add_pages(run, {
            doc: f"---\nname: d0001\nmetadata:\n  type: 文档\n---\n# d0001\n已经公开 [{cid}]\n",
            company: f"---\nname: comet\nmetadata:\n  type: company\n---\n# 星河咨询\n登记业务 [{cid}]\n",
            metric: f"# 指标：d0001\n- 办理上限 | 200 | 单件 | [{cid}]\n",
            relation: f"# relations-d0001\n[[comet]] | 起草 | [[d0001]] | [{cid}]\n",
        })
        expected = {doc: "文档 · A02_合成制度.md", company: "企业 · 星河咨询", metric: "指标 · 办理上限",
                    relation: "星河咨询 · 起草 · A02_合成制度.md"}
        for path, title in expected.items():
            with self.subTest(path=path):
                hits = self._get(run, view="stage", stage=1, q=title)["items"]
                self.assertEqual([(row["path"], row["title"]) for row in hits], [(path, title)])
                result = self._get(run, view="history", path=path)
                self.assertEqual(result["summary"]["title"], title)
                self.assertIn(cid, result["items"][0]["codes"])

    def test_no_title_from_mixed_or_private_material(self) -> None:
        run = self._start()
        first, second = (doc.citations[0].cid for doc in run.documents)
        mixed = "wiki/metrics/mixed.md"
        unverified = "wiki/entities/could-be-document.md"
        other = "wiki/entities/d0002.md"
        self.add_pages(run, {
            mixed: f"# mixed\n已查 [{first}] [{second}]\n",
            unverified: f"<analysis>\n# 模拟私有名\n</analysis>\n# 机密目录 E:/Secret/hidden.md\n已查 [{first}]\n",
            other: f"---\nname: d0002\nmetadata:\n  type: 文档\n---\n# d0002\n已查 [{first}]\n",
        })
        for path, kind in ((mixed, "指标"), (unverified, "实体"), (other, "实体")):
            with self.subTest(path=path):
                result = self._get(run, view="history", path=path)
                self.assertEqual(result["summary"]["title"], f"{kind} · 名称待确认")
        for private in ("模拟私有名", "hidden.md"):
            self.assertEqual(self._get(run, view="stage", stage=1, q=private)["items"], [])

    def test_published_name_takes_precedence_in_lists_and_details(self) -> None:
        run = self._start()
        self._write_trace(run)
        self.store.publish(run.run_id, prepare_release(self.store.path(run.run_id), run))
        path = "wiki/entities/example.md"
        hits = self._get(run, view="published", q="合成主体")["items"]
        self.assertEqual([(item["path"], item["title"]) for item in hits], [(path, "合成主体")])
        for view in ("page", "history"):
            result = self._get(run, view=view, path=path)
            self.assertEqual(result["summary"]["title"], "合成主体")
        self.assertEqual(self._get(run, view="published", q="正式页面")["items"], [])
