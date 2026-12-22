"""使用隔离的合成发布物核对疑问轮次、答案回链与图谱实体类型。"""

import json
import re
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Literal, cast

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.tests.release_fixture import prepare_release
from backend.wiki.api.reading_routes import reading_router
from backend.wiki.application.build_service import BuildReport
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.application.reader import ReadingService
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, PreparedRun, SourceInput, digest
from backend.wiki.infrastructure.build_records import LocalRecords
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.library_repository import LibraryRepository
from backend.wiki.infrastructure.material_files import json_bytes
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.runtime.files import Issue
from backend.wiki.runtime.knowledge_pages import issue_summaries


_ANCHOR = "fact-1234567890abcdef1234567890abcdef"
_TARGET = f"example#{_ANCHOR}"
_CITATION = re.compile(r"\[(d[0-9]+-c[0-9]+)\]")
_LINK = re.compile(r"\[\[([^]]+)\]\]")
_ITEM_FIELDS = {
    "issue_id", "doc_id", "question", "status", "selected", "reason", "needed",
    "page_id", "anchor", "citations",
}
_ROUND_FIELDS = {"run_id", "label", "candidate_count", "selected_count", "checked_count", "items"}


class IssueReaderTests(unittest.TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.store = KnowledgeStore(Path(directory.name))
        self.addCleanup(self.store.close)
        document = SourceInput("合成办理说明.md", "星桥在北厅办理交割。".encode())
        self.intake = MaterialIntake(self.store, {"case": BuiltinSample("合成办理材料", (document,))})
        app = FastAPI()
        app.include_router(reading_router(lambda: ReadingService(VersionReader(self.store))))
        self.client = TestClient(app)
        self.addCleanup(self.client.close)

    def _start(self, name: str, *, base: str | None = None, library: str = "default") -> PreparedRun:
        if base is None:
            selection = BuildSelection(True, sample_id="case", version_name=name, library_id=library)
        else:
            extra = SourceInput("合成交割补充.md", "书面通知的时间另行确认。".encode())
            selection = BuildSelection(True, operation="append", base_run_id=base, files=(extra,), version_name=name)
        return self.intake.start(self.intake.accept(selection, name).run.run_id)

    @staticmethod
    def _issue(run: PreparedRun, key: str, question: str, *, doc: int = 0,
               stage: Literal["extractor", "analyzer"] = "extractor", **updates: Any) -> Issue:
        document = run.documents[doc]
        batch, part = next((batch, part) for batch in (*run.inherited_batches, *run.batches)
                           for part in batch.fragments if part.doc_id == document.doc_id)
        citation = document.citations[0].cid
        return replace(Issue(key, run.run_id, part.fragment_id, document.doc_id, batch.batch_id,
                             stage, question, (citation,), "补充合成凭单"), **updates)

    @staticmethod
    def _resolved(item: Issue) -> Issue:
        return replace(item, outcome="resolved", target=_TARGET, reason="合成办理说明已确认",
                       resolution_citations=item.citations)

    @staticmethod
    def _insufficient(item: Issue) -> Issue:
        return replace(item, outcome="unresolvable", reason="现有资料没有通知日期",
                       resolution_needed="带日期的合成通知", resolution_citations=item.citations)

    def _trace(self, run: PreparedRun, *, frozen: tuple[Issue, ...],
               dispositions: tuple[Issue, ...]) -> None:
        records = LocalRecords(self.store.path(run.run_id))
        records("解疑冻结清单", {"issue_ids": sorted(item.id for item in frozen),
                             "target": min(10, len(frozen)), "started_issue_ids": []})
        groups: dict[str, list[str]] = {"resolved": [], "unresolvable": [], "still_open": []}
        by_id = {item.id: item for item in frozen}
        for sequence, item in enumerate(dispositions, 1):
            records("解疑逐问提交", {
                "issue_id": item.id, "sequence": sequence, "before": by_id[item.id].payload(), "result": item.payload(),
                "rows": [], "facts": [], "trace": "已读合成原件", "proofs": [], "changes": [],
            })
            groups[item.outcome].append(item.id)
        handled = {item.id for item in dispositions}
        groups["still_open"] = sorted(by_id.keys() - handled)
        if frozen:
            records("解疑完成实核", {"groups": groups})

    def _publish(self, run: PreparedRun, *issues: Issue, selected: tuple[str, ...] = ()) -> None:
        root = self.store.path(run.run_id)
        proof = prepare_release(root, run)
        catalog = json.loads((root / "pages.json").read_bytes())
        pages = catalog["pages"]
        system_categories = {
            "_schema": ("_schema", "知识规范"), "_index": ("_index", "知识索引"),
            "SKILL": ("skill", "阅读指南"), "escalations": ("escalations", "风险清单"),
        }
        for entry in pages:
            if entry["page_id"] in system_categories:
                entry["page_id"], entry["category"] = system_categories[entry["page_id"]]

        def save(path: str, content: bytes) -> None:
            target = root / path
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(content)
            proof.digests[path] = digest(content)

        def set_page(key: str, title: str, kind: str, path: str, lines: list[str], doc: str | None = None) -> None:
            data = {
                "page_id": key, "title": title, "category": kind, "aliases": [], "path": path, "source_doc_id": doc,
                "links": list(dict.fromkeys(link for line in lines for link in _LINK.findall(line))),
                "evidence": [{"cid": cid, "start": row, "end": row}
                             for row, line in enumerate(lines, 1) for cid in _CITATION.findall(line)],
            }
            for index, entry in enumerate(pages):
                if entry["page_id"] == key:
                    pages[index] = data
                    break
            else:
                pages.append(data)
            save(path, ("\n".join(lines) + "\n").encode())

        citation = run.documents[0].citations[0].cid
        set_page("example", "合成主体", "实体", "wiki/entities/example.md", [
            "---", "name: example", "metadata:", '  type: "办理机构"', "---", "# 合成主体",
            f'<a id="{_ANCHOR}"></a>', f"- 合成办理地点为北厅。 [{citation}]",
            "- 实体类型：伪正文类型",
        ])
        set_page("untyped", "合成公司", "实体", "wiki/entities/untyped.md", [
            "# 合成公司", 'metadata: {"type": "伪页首"}', "- 实体类型：伪正文类型",
        ])
        set_page("top-level", "合成地点", "实体", "wiki/entities/top-level.md", [
            "---", "name: top-level", "type: 伪顶层类型", "---", "# 合成地点",
        ])
        for doc_id in sorted({item.doc_id for item in issues}):
            key = f"questions-{doc_id}"
            lines = [f"# 构建疑问 · {doc_id}"]
            for item in (item for item in issues if item.doc_id == doc_id):
                lines.extend(self._issue_section(item, item.id in selected))
            set_page(key, f"构建疑问 · {doc_id}", "构建疑问", f"wiki/open_questions/{key}.md", lines, doc_id)
        set_page("_index", "索引", "知识索引", "wiki/_index.md", [
            "# 索引", *(f"[[{entry['page_id']}]]" for entry in pages if entry["path"].count("/") > 1),
        ])
        report = json.loads((root / "report.json").read_bytes())
        report["issues"] = issue_summaries({item.id: item for item in issues}, frozenset(selected))
        if run.derived_base is not None:
            inherited = [doc.doc_id for doc in run.derived_base.documents]
            report["append"] = {
                "base_run_id": run.derived_base.run_id, "inherited_doc_ids": inherited,
                "new_doc_ids": [doc.doc_id for doc in run.documents if doc.doc_id not in inherited],
                "inherited_unchecked": [], "organizer_available_pages": [],
                "organizer_read_pages": [], "organizer_written_pages": [],
            }
        save("report.json", json_bytes(report))
        save("pages.json", json_bytes(catalog))
        self.assertEqual(self.store.publish(run.run_id, proof).status, "ready")

    @staticmethod
    def _issue_section(item: Issue, selected: bool) -> list[str]:
        discovery = "核查" if item.stage == "analyzer" else "提取"
        lines = [
            "", f"## {item.question}", f"- 疑问编号：{item.id}",
            f"- 发现于{discovery}，资料 {item.doc_id}，批次 {item.batch_id}，片段 {item.fragment_id}。",
            f"- 待核事项或待补材料：{item.needed}", f"- 发现证据：[{item.citations[0]}]",
        ]
        if item.review_required:
            return [*lines, "- 待复核：知识页回链失效，保留原处置、原文依据和实际查读记录。",
                    f"- 原处置（历史）：{item.reason}", f"- 原知识页回链（失效）：{item.target}",
                    f"- 原处置证据（历史）：[{item.resolution_citations[0]}]"]
        if item.outcome == "resolved":
            return [*lines, f"- 已解决：{item.reason}",
                    f"- 处置依据定位：[[example]] [定位事实](../entities/example.md#{_ANCHOR}) "
                    f"[{item.resolution_citations[0]}]"]
        if item.outcome == "unresolvable":
            return [*lines, f"- 当前材料不足：{item.reason}", f"- 查证依据：[{item.resolution_citations[0]}]",
                    f"- 处置后仍待补齐：{item.resolution_needed}"]
        reason = ("核查新增，留待后续构建" if item.stage == "analyzer" else
                  "本次集中解疑未完成处置" if selected else "未进入集中解疑的处理范围")
        return [*lines, f"- 未处理：{reason}"]

    def _get(self, run_id: str, route: str) -> dict[str, Any]:
        response = self.client.get(f"/api/v1/runs/{run_id}/{route}")
        self.assertEqual(response.status_code, 200, response.text)
        return cast(dict[str, Any], response.json())

    def _issues(self, run: PreparedRun) -> dict[str, Any]:
        result = self._get(run.run_id, "issues")
        self.assertEqual(set(result), {"run_id", "rounds", "items", "warnings"})
        self.assertEqual(result["run_id"], run.run_id)
        self.assertIsInstance(result["warnings"], list)
        for round_ in result["rounds"]:
            self.assertEqual(set(round_), _ROUND_FIELDS)
            self.assertTrue(round_["label"])
            for item in round_["items"]:
                self.assertTrue(item["selected"])
        for item in result["items"] + [item for row in result["rounds"] for item in row["items"]]:
            self.assertEqual(set(item), _ITEM_FIELDS)
        return result

    def test_current_report_and_freeze_include_each_issue_and_navigable_evidence(self) -> None:
        run = self._start("首版")
        found = self._issue(run, "q-solved", "在哪办理？")
        missing = self._issue(run, "q-missing", "哪天通知？")
        wait = self._issue(run, "q-wait", "到哪里领收据？")
        added = self._issue(run, "q-added", "附件何时补齐？", stage="analyzer")
        solved = self._resolved(found)
        insufficient = self._insufficient(missing)
        filler = tuple(self._issue(run, f"q-other-{index}", f"第 {index} 份凭单何时送达？") for index in range(8))
        dispositions = (solved, insufficient, *(self._insufficient(item) for item in filler))
        selected = tuple(item.id for item in dispositions)
        self._trace(run, frozen=(found, missing, wait, *filler), dispositions=dispositions)
        self._publish(run, *dispositions, wait, added, selected=selected)

        result = self._issues(run)
        round_, = result["rounds"]
        self.assertEqual(round_["run_id"], run.run_id)
        self.assertEqual((round_["candidate_count"], round_["selected_count"], round_["checked_count"]), (11, 10, 10))
        self.assertEqual({item["issue_id"] for item in round_["items"]}, set(selected))
        items = {item["issue_id"]: item for item in result["items"]}
        self.assertEqual(len(result["items"]), 12)
        compared = (solved.id, missing.id, wait.id, added.id)
        self.assertEqual({key: (items[key]["status"], items[key]["selected"]) for key in compared}, {
            solved.id: ("resolved", True), missing.id: ("unresolvable", True),
            wait.id: ("unselected", False), added.id: ("added", False),
        })
        answer = items[solved.id]
        self.assertEqual((answer["page_id"], answer["anchor"], answer["citations"]),
                         ("example", _ANCHOR, list(solved.resolution_citations)))
        self.assertIn(f'id="{answer["anchor"]}"', self._get(run.run_id, f"pages/{answer['page_id']}")["markdown"])
        self.assertEqual(self._get(run.run_id, f"citations/{answer['citations'][0]}")["doc_id"], answer["doc_id"])
        self.assertEqual(items[missing.id]["reason"], insufficient.reason)
        self.assertEqual(items[missing.id]["needed"], insufficient.resolution_needed)

    def test_inherited_snapshots_stay_in_their_round_and_latest_items_deduplicate_by_id(self) -> None:
        base = self._start("基础版")
        fresh = self._issue(base, "q-repeat", "在哪办理？")
        kept = self._issue(base, "q-inherited", "北厅如何办理？")
        obsolete = self._issue(base, "q-obsolete", "旧证明放在哪？")
        old_missing, old_kept, old_obsolete = self._insufficient(fresh), self._resolved(kept), self._resolved(obsolete)
        self._trace(base, frozen=(fresh, kept, obsolete), dispositions=(old_missing, old_kept, old_obsolete))
        self._publish(base, old_missing, old_kept, old_obsolete, selected=(fresh.id, kept.id, obsolete.id))

        failed = self._start("同库失败但未续接")
        stray = self._issue(failed, "q-unrelated-failed", "无关失败任务疑问")
        self._trace(failed, frozen=(stray,), dispositions=(self._insufficient(stray),))
        BuildRepository(self.store).finish(failed.run_id, "failed", BuildReport())
        other_library = LibraryRepository(self.store).create("另一合成库", "").library_id
        foreign = self._start("另一库的发布版", library=other_library)
        outside = self._issue(foreign, "q-foreign", "其他库的疑问")
        self._publish(foreign, outside)

        current = self._start("追加版", base=base.run_id)
        retested = replace(fresh, version_id=current.run_id)
        found = self._resolved(retested)
        inherited = replace(old_kept, version_id=current.run_id)
        invalid = replace(old_obsolete, version_id=current.run_id, target="retired#fact-nonexistent",
                          review_required=True)
        twin = self._issue(current, "q-twin", fresh.question, doc=1, stage="analyzer")
        self._trace(current, frozen=(retested,), dispositions=(found,))
        self._publish(current, found, inherited, invalid, twin, selected=(found.id,))

        result = self._issues(current)
        self.assertEqual([row["run_id"] for row in result["rounds"]], [base.run_id, current.run_id])
        snapshots = [{item["issue_id"]: item for item in row["items"]} for row in result["rounds"]]
        self.assertEqual(set(snapshots[0]), {fresh.id, kept.id, obsolete.id})
        self.assertEqual(set(snapshots[1]), {fresh.id})
        self.assertEqual(snapshots[0][fresh.id]["status"], "unresolvable")
        self.assertEqual(snapshots[1][fresh.id]["status"], "resolved")
        latest = {item["issue_id"]: item for item in result["items"]}
        self.assertEqual(len(result["items"]), 4)
        self.assertEqual(set(latest), {fresh.id, kept.id, obsolete.id, twin.id})
        self.assertEqual(latest[kept.id]["status"], "resolved")
        self.assertFalse(latest[kept.id]["selected"])
        self.assertEqual(latest[fresh.id]["question"], latest[twin.id]["question"])
        self.assertNotEqual(latest[fresh.id]["doc_id"], latest[twin.id]["doc_id"])
        self.assertNotEqual(latest[obsolete.id]["status"], "resolved")
        self.assertIsNone(latest[obsolete.id]["page_id"])
        self.assertIsNone(latest[obsolete.id]["anchor"])

    def test_resumed_publication_reads_recorded_predecessor_without_creating_extra_round(self) -> None:
        failed = self._start("原任务")
        found = self._issue(failed, "q-continued", "合成凭单在哪？")
        resolved = self._resolved(found)
        self._trace(failed, frozen=(found,), dispositions=(resolved,))
        BuildRepository(self.store).finish(failed.run_id, "failed", BuildReport())

        current = self._start("续接发布版")
        # 正式续接受理还会复核模型请求回执。这里建立同库已授权的前驱记录，测试只读投影。
        with self.store.transaction() as connection:
            connection.execute(
                "INSERT INTO resolver_resumes(run_id,library_id,source_id,predecessor,preview_digest,"
                "baseline,summary,send_state) VALUES (?,?,?,?,?,?,?,?)",
                (current.run_id, "default", failed.run_id, failed.run_id, "合成预览", "合成基线", "{}", "entered"),
            )
        self._publish(current, replace(resolved, version_id=current.run_id), selected=(resolved.id,))

        result = self._issues(current)
        self.assertEqual([row["run_id"] for row in result["rounds"]], [current.run_id])
        round_, = result["rounds"]
        self.assertEqual((round_["candidate_count"], round_["selected_count"], round_["checked_count"]), (1, 1, 1))
        self.assertEqual([(item["issue_id"], item["status"]) for item in round_["items"]], [(found.id, "resolved")])

    def test_missing_archive_keeps_final_report_and_reports_unknown_counts(self) -> None:
        run = self._start("无档案的历史发布版")
        initial = self._issue(run, "q-open", "营业时间？")
        self._publish(run, initial)
        result = self._issues(run)
        round_, = result["rounds"]
        self.assertIsNone(round_["candidate_count"])
        self.assertIsNone(round_["selected_count"])
        self.assertIsNone(round_["checked_count"])
        self.assertEqual(round_["items"], [])
        self.assertTrue(result["warnings"])
        self.assertEqual([(item["issue_id"], item["question"]) for item in result["items"]],
                         [(initial.id, initial.question)])

    def test_verified_empty_freeze_proves_zero_without_resolution_submission(self) -> None:
        run = self._start("无疑问的发布版")
        self._trace(run, frozen=(), dispositions=())
        self._publish(run)

        result = self._issues(run)
        round_, = result["rounds"]
        self.assertEqual((round_["candidate_count"], round_["selected_count"], round_["checked_count"]), (0, 0, 0))
        self.assertEqual(round_["items"], [])
        self.assertEqual(result["items"], [])
        self.assertEqual(result["warnings"], [])

    def test_graph_entity_type_uses_published_metadata_and_ignores_body_and_top_level_types(self) -> None:
        run = self._start("实体类型版")
        self._publish(run)
        graph = self._get(run.run_id, "graph")
        nodes = {item["id"]: item for item in graph["nodes"]}
        self.assertEqual(nodes["example"]["entity_type"], "办理机构")
        self.assertIsNone(nodes["untyped"].get("entity_type"))
        self.assertIsNone(nodes["top-level"].get("entity_type"))
