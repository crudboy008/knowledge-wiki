"""真实首轮档案仅作只读夹具，模拟后续核查不调用外部模型。"""

import asyncio
import json
import unittest
from collections.abc import AsyncIterator, Iterator
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from backend.tests.test_knowledge import Command, KnowledgeFixtureModel, LegacyKnowledgeWorker, Script
from backend.tests.test_public_build import _Model as PublicFixtureModel
from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.application.build_records import record, recording
from backend.wiki.domain.materials import PreparedRun, SourceInput, digest
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.material_files import SourceManifest, json_bytes, read_source, write_preparation, write_snapshots
from backend.wiki.runtime import restore_resolved
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.extraction_reuse import _rows
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import JsonObject, ModelReply, ModelRequest, RuntimeFailure, ToolCall, Usage, tool_content


_SOURCE = (Path(__file__).resolve().parents[2] / "artifacts/evaluations/银行制度14份81题/首轮/data/runs"
           / "r-585ac75f8a20431581d838f87af550dd")
_ORGANIZER_SOURCE = _SOURCE.parents[2] / "核查接续/data/runs" / _SOURCE.name
_CHANNEL_STOP_SOURCE = (_SOURCE.parents[4] / "银行制度50份305题/新版构建-第3次/data/runs"
                        / "r-7fbf49f4428e4f3e95a1a2178915bf50")


class _ReadOnlyContinuation(KnowledgeFixtureModel):
    def __init__(self) -> None:
        super().__init__()
        self.reads: list[Command] = []  # 本次核查必须重新取得的知识页查读回执。

    def _stage(self, role: str, task: dict[str, Any]) -> Script:
        if role == "organizer":
            yield from self._organizer()
            return
        self._require_fixture(role == "analyzer")
        answer, = yield (("read_lines", task["规范读取入口"]),)
        self._require_fixture(answer["ok"])
        for part in task["本批入口"]:
            for start in range(part["start"], part["end"] + 1, 30):
                args = {"scope": "raw", "target": part["doc_id"], "start": start, "end": min(start + 29, part["end"])}
                answer, = yield (("read_lines", args),)
                self._require_fixture(answer["ok"])
        for start in range(0, len(self.reads), 6):
            answers = yield tuple(self.reads[start:start + 6])
            self._require_fixture(all(answer["ok"] for answer in answers))
        yield (("finish", {"result": {}}),)

    def _organizer(self) -> Script:
        issues = yield from self._issues()
        pages = yield from self._pages()
        reads: list[Command] = []
        for page in pages:
            for start in range(1, page["line_count"] + 1, 30):
                reads.append(("read_lines", {"scope": "wiki", "target": page["page_id"], "start": start,
                                             "end": min(start + 29, page["line_count"])}))
        for start in range(0, len(reads), 3):
            answers = yield tuple(reads[start:start + 3])
            self._require_fixture(all(answer["ok"] for answer in answers))
        challenged = {issue["related_issue"] for issue in issues if issue["related_issue"] is not None}
        yield (("finish", {"result": {
            "pages": [page["page_id"] for page in pages],
            "issues": [q["issue_id"] for q in issues if q["outcome"] != "resolved" or q["issue_id"] in challenged],
        }}),)


class _PublicContinuationArchive(PublicFixtureModel):
    def __init__(self, organizing: bool) -> None:
        super().__init__("review")
        self.organizing = organizing  # 在核查或整理阶段模拟中断。

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        role = request.role
        if role in ("builder", "extractor"):
            async for reply in super().receive(request):
                yield reply
            return
        if role == "analyzer" and not self.organizing:
            raise ConnectionError("合成接续检查点")

        outputs = [json.loads(str(message["content"])) for message in request.messages if message["role"] == "tool"]
        assert all(reply["ok"] for reply in outputs), outputs
        commands: list[tuple[str, JsonObject]]
        if role == "organizer":
            if len(outputs) == 2:
                raise ConnectionError("合成整理分册后接续检查点")
            questions = "wiki/open_questions/questions-d0001.md"
            commands = [("read", {"file_path": questions})]
            if outputs:
                line = str(outputs[0]["data"]["lines"][0])
                commands.append(("edit", {"file_path": questions, "old_string": line,
                                          "new_string": line + "\n分至：d0001-registration"}))
        elif role == "analyzer":
            task = json.loads(str(request.messages[1]["content"]))
            commands = [
                ("read", {"file_path": "wiki/_schema.md"}),
                ("read", {"file_path": task["原文目录"] + "d0001.txt"}),
                ("read", {"file_path": "wiki/entities/star.md"}),
                ("finish", {"result": {}}),
            ]
        else:
            commands = [
                ("read", {"file_path": "wiki/open_questions/questions-d0001.md"}),
                ("read", {"file_path": "wiki/entities/star.md"}),
            ]
            if len(outputs) >= 2:
                # 现行公开工具通过原行编辑处置。每次重新读取，验证最新处置替代历史决定。
                lookup = outputs[1]["data"]["lookup_id"]
                path = "wiki/open_questions/questions-d0001.md"
                for pos, reason in enumerate(("第一次确认登记", "待核登记回执", "再次核对后确认登记")):
                    index = 0 if not pos else 2 * pos + 1
                    if len(outputs) <= index:
                        break
                    line = outputs[index]["data"]["lines"][0]
                    prefix = line.partition("状态：")[0]
                    status = (f"当前资料不足 | 说明：{reason} | 待补：登记回执" if pos == 1 else
                              f"已解决 | 说明：{reason} | 回链：[[star]] | 依据行：7 | 处置依据：[d0001-c0001]")
                    commands.append(("edit", {"file_path": path, "old_string": line,
                                              "new_string": f"{prefix}状态：{status} | 查读：{lookup}"}))
                    commands.append(("read", {"file_path": path}))
                commands.append(("finish", {"result": {"resolved": 1, "unresolvable": 0, "still_open": 0}}))
        name, args = commands[len(outputs)]
        self.calls += 1
        yield ModelReply(calls=(ToolCall(f"upstream-{self.calls}", name, json.dumps(args, ensure_ascii=False)),),
                         usage=Usage(100, 20, None))


class PublicResolvedRestoreTests(unittest.IsolatedAsyncioTestCase):
    async def test_restores_frozen_scope_and_latest_resolution_at_both_checkpoints(self) -> None:
        for organizing, terminal in ((False, "failed"), (True, "incomplete")):
            with self.subTest(organizing=organizing), TemporaryDirectory() as temporary:
                root = Path(temporary)
                run = prepare_batches("v-reprise", (prepare_document("d0001", SourceInput(
                    "合成材料.txt", "星桥已实施登记。".encode(), simulated=True,
                )),))
                source = root / run.run_id
                write_snapshots(source, run)
                write_preparation(source, run)
                events: list[dict[str, Any]] = []
                traces: list[dict[str, Any]] = []

                def trace(kind: str, data: dict[str, object]) -> None:
                    traces.append({"run_id": run.run_id, "seq": len(traces) + 1, "kind": kind, "data": data})

                async def emit(progress: Progress) -> None:
                    if progress.plan is not None:
                        (source / "plan.json").write_bytes(json_bytes(progress.plan))
                    events.append({"run_id": run.run_id, "seq": len(events) + 1, "agent": progress.agent,
                                   "batch": progress.batch, "attempt": progress.attempt,
                                   "batch_state": progress.batch_state, "message": progress.message})

                model = _PublicContinuationArchive(organizing)
                loop = ToolLoop(model)
                worker = KnowledgeWorker(loop, run, source / "text", source / "wiki", emit)
                with recording(trace):
                    result = await BuildGraph(loop).run(run, worker, emit, asyncio.Event())
                    self.assertEqual(result.status, terminal, result.failures)
                    audit = worker.audit()
                    report = {"issues": list(audit.issues), "failures": list(result.failures)}
                    record("程序核对", extracted=sorted(audit.extracted), checked=sorted(audit.checked),
                           analyzed=result.analyzed, failures=audit.failures, report=report, snapshot=audit.digests)
                    final_report = {**report, "failures": [*result.failures, *audit.failures]} if organizing else report
                    record("构建终态", status=terminal, report=final_report)
                events.append({"run_id": run.run_id, "seq": len(events) + 1, "status": terminal, "agent": None, "message": "终态"})
                (source / "records").mkdir()
                (source / "records/trace.jsonl").write_bytes("".join(tool_content(row) + "\n" for row in traces).encode())
                (source / "events.jsonl").write_bytes("".join(tool_content(row) + "\n" for row in events).encode())
                (source / "report.json").write_bytes(json_bytes(final_report))
                target = root / "continuation"
                write_snapshots(target, run)
                write_preparation(target, run)
                saved = restore_resolved.load_resolved(source, target, run, organizing=organizing)
                issue, = saved.issues.values()
                self.assertEqual((saved.selected, saved.counts, saved.issue_revisions[issue.id]),
                                 ({issue.id}, (1, 0, 0), 5 if organizing else 4))
                self.assertEqual((issue.outcome, issue.reason, issue.target), ("resolved", "再次核对后确认登记", "star"))
                self.assertEqual(bool(saved.organizer), organizing)
                if organizing:
                    assert saved.organizer is not None
                    self.assertEqual(issue.question_part, "d0001-registration")
                    baseline = saved.organizer.baseline["questions-d0001"].lines
                    current = saved.pages["questions-d0001"].lines
                    self.assertTrue(any("本次集中解疑未完成处置" in line for line in baseline))
                    self.assertTrue(any("再次核对后确认登记" in line for line in current))

                    def altered_partition(path: Path, name: str) -> Iterator[dict[str, Any]]:
                        for row in _rows(path, name):
                            if name == "records/trace.jsonl" and row["kind"] == "疑问分册":
                                row["data"]["target"] = "wiki/open_questions/questions-d0002.md"
                            yield row

                    with (patch.object(restore_resolved, "_rows", side_effect=altered_partition),
                          self.assertRaisesRegex(ValueError, "疑问分册未指向同资料的其他分册")):
                        restore_resolved.load_resolved(source, target, run, organizing=True)
                self.assertFalse((target / "wiki").exists())


@unittest.skipUnless((_SOURCE / "records/trace.jsonl").is_file(), "本机没有真实评测首轮失败档案")
class ResolvedRestoreTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        sources = SourceManifest.model_validate_json((_SOURCE / "sources.json").read_bytes())
        documents = tuple(prepare_document(doc.doc_id, SourceInput(doc.name, (_SOURCE / doc.snapshot.path).read_bytes()),
                                           batch_chars=doc.batch_chars) for doc in sources.documents)
        self.run_input: PreparedRun = prepare_batches(_SOURCE.name, documents, batch_chars=6000)
        self.target = Path(self.enterContext(TemporaryDirectory()))
        write_snapshots(self.target, self.run_input)
        write_preparation(self.target, self.run_input)
        self.model = _ReadOnlyContinuation()

        async def emit(_: Progress) -> None:
            pass

        self.worker = LegacyKnowledgeWorker(ToolLoop(self.model), self.run_input, self.target / "text", self.target / "wiki", emit)

    async def test_restores_and_executes_only_pending_analyzer(self) -> None:
        before = {_SOURCE / name: digest((_SOURCE / name).read_bytes())
                  for name in ("report.json", "events.jsonl", "records/trace.jsonl")}
        records: list[tuple[str, dict[str, object]]] = []
        with recording(lambda kind, data: records.append((kind, data))):
            self.worker.restore_resolved(_SOURCE)
        self.assertEqual([k for k, _ in records[:2]], ["暂存候选操作", "提交候选操作"])
        self.assertEqual(records[0][1]["group_id"], records[1][1]["group_id"])
        kind, restored = records[2]
        self.assertEqual(kind, "接续恢复已解疑候选")
        self.assertEqual(restored["checkpoint_seq"], 1136)
        self.assertEqual(restored["carried_sequences"], [1665, 1667, 1673, 1675, 1723, 1758, 1768, 1769, 1770])
        self.assertEqual(len(records), 3)
        self.assertEqual(self.model.requests, [])

        audit = self.worker.audit()
        self.assertEqual(audit.digests, restored["snapshot"])
        self.assertEqual(list(audit.issues), json.loads((_SOURCE / "report.json").read_bytes())["issues"])
        self.assertEqual(len(audit.issues), 12)
        self.assertFalse(audit.checked)
        self.assertTrue(all(digest(path.read_bytes()) == expected for path, expected in before.items()))
        with self.assertRaises(RuntimeFailure):
            await self.worker.execute(StageTask("resolver", "已完成的解疑", None, 1), asyncio.Event())
        with self.assertRaises(RuntimeFailure):
            await self.worker.execute(StageTask("extractor", "已完成的提取", "b0001", 1), asyncio.Event())
        self.assertEqual(self.model.requests, [])

        batch = self.run_input.batches[0]
        evidence = {cid for part in batch.fragments for cid in part.citation_ids}
        for page in json.loads(audit.pages)["pages"]:
            if page["page_id"].startswith("questions-"):
                continue
            rows = [item["start"] for item in page["evidence"] if item["cid"] in evidence]
            if rows:
                for start in range(min(rows), max(rows) + 1, 30):
                    self.model.reads.append(("read_lines", {"scope": "wiki", "target": page["page_id"],
                                                           "start": start, "end": min(start + 29, max(rows))}))
        await self.worker.execute(StageTask("analyzer", "按已恢复候选核查本批", batch.batch_id, 1), asyncio.Event())
        self.assertEqual(self.worker.audit().checked, {part.fragment_id for part in batch.fragments})
        self.assertEqual({request.role for request in self.model.requests}, {"analyzer"})
        self.assertEqual(self.worker.audit().digests, restored["snapshot"])
        await self.worker.execute(StageTask("organizer", "汇总实际通过的一批核查", None, 1, (batch.batch_id,)), asyncio.Event())
        self.assertFalse(self.worker.audit().failures)
        self.assertEqual({request.role for request in self.model.requests}, {"analyzer", "organizer"})
        self.assertTrue(any("处置依据定位" in page.read_text("utf-8")
                            for page in (self.target / "wiki/open_questions").glob("*.md")))

    def test_mismatched_input_rejected_before_writing_wiki(self) -> None:
        path = self.target / "source/d0001/zh.input"
        path.write_bytes(path.read_bytes() + b"\n")
        with self.assertRaisesRegex(ValueError, "实际资料字节不同"):
            self.worker.restore_resolved(_SOURCE)
        self.assertFalse((self.target / "wiki").exists())
        self.assertEqual(self.model.requests, [])

    @unittest.skipUnless((_ORGANIZER_SOURCE / "records/trace.jsonl").is_file(), "本机没有整理中断档案")
    async def test_continues_existing_organizer_after_all_checks(self) -> None:
        before = {_ORGANIZER_SOURCE / name: digest((_ORGANIZER_SOURCE / name).read_bytes())
                  for name in ("report.json", "events.jsonl", "records/trace.jsonl")}
        records: list[tuple[str, dict[str, object]]] = []
        with recording(lambda kind, data: records.append((kind, data))):
            self.worker.restore_organizing(_ORGANIZER_SOURCE)
        self.assertEqual([k for k, _ in records[:2]], ["暂存候选操作", "提交候选操作"])
        self.assertEqual(records[0][1]["group_id"], records[1][1]["group_id"])
        kind, restored = records[2]
        self.assertEqual(kind, "接续恢复整理候选")
        self.assertEqual(restored["checkpoint_seq"], 3123)
        self.assertEqual(len(records), 3)
        audit = self.worker.audit()
        self.assertEqual(audit.digests, restored["snapshot"])
        self.assertEqual(len(audit.digests), 61)
        self.assertEqual(audit.extracted, audit.checked)
        self.assertEqual(len(audit.checked), 14)
        self.assertEqual(list(audit.issues), json.loads((_ORGANIZER_SOURCE / "report.json").read_bytes())["issues"])
        self.assertEqual(audit.failures, ("全局整理尚未通过候选校验",))

        stop = asyncio.Event()
        with self.assertRaises(RuntimeFailure):
            await self.worker.execute(StageTask("analyzer", "已完成的核查", "b0001", 1), stop)
        with self.assertRaises(RuntimeFailure):
            await self.worker.execute(StageTask("organizer", "未经校验的整理尝试", None, 2), stop)
        self.assertEqual(self.model.requests, [])
        organizer = StageTask("organizer", "继续同一次整理", None, 1, tuple(batch.batch_id for batch in self.run_input.batches))
        with recording(lambda kind, data: records.append((kind, data))):
            await self.worker.execute(organizer, stop)
        self.assertFalse(self.worker.audit().failures)
        self.assertEqual({request.role for request in self.model.requests}, {"organizer"})
        prompt = json.loads(str(self.model.requests[0].messages[1]["content"]))["同一整理尝试接续"]
        self.assertEqual(prompt["已提交编辑的页面"], ["metrics-d0007", "escalations"])
        self.assertEqual(sorted(prompt["已成功工具次数（不含重放）"].values()), [1, 2, 4, 63])
        self.assertIn("追加时省略起止行", prompt["上次编辑拒绝"])
        self.assertTrue(all(digest(path.read_bytes()) == expected for path, expected in before.items()))
        self.assertTrue(all(data.get("operation") != "初始化候选" for _, data in records))
        with self.assertRaises(RuntimeFailure):
            await self.worker.execute(organizer, stop)

    def test_organizer_restore_requires_completed_analyzers(self) -> None:
        with self.assertRaisesRegex(ValueError, "核查仍有中断批次"):
            self.worker.restore_organizing(_SOURCE)
        self.assertFalse((self.target / "wiki").exists())
        self.assertEqual(self.model.requests, [])


@unittest.skipUnless((_CHANNEL_STOP_SOURCE / "records/trace.jsonl").is_file(), "本机没有渠道停机原档")
class ChannelStoppedRestoreTests(unittest.TestCase):
    def setUp(self) -> None:
        manifest = SourceManifest.model_validate_json((_CHANNEL_STOP_SOURCE / "sources.json").read_bytes())
        documents = tuple(prepare_document(entry.doc_id, read_source(_CHANNEL_STOP_SOURCE, entry),
                                           batch_chars=entry.batch_chars) for entry in manifest.documents)
        self.run_input = prepare_batches(manifest.run_id, documents, batch_chars=documents[0].batch_chars)
        self.target = Path(self.enterContext(TemporaryDirectory()))
        copytree(_CHANNEL_STOP_SOURCE / "source", self.target / "source")
        write_preparation(self.target, self.run_input)

    def test_organizer_channel_stop_keeps_completed_candidate(self) -> None:
        restored = restore_resolved.load_resolved(_CHANNEL_STOP_SOURCE, self.target, self.run_input, organizing=True)
        self.assertEqual(restored.sequence, 11079)
        self.assertEqual((len(restored.pages), len(restored.extraction), len(restored.analysis)), (219, 25, 25))
        handoff = restored.organizer
        assert handoff is not None
        self.assertEqual(
            (handoff.sequence, handoff.writes, handoff.tools, handoff.last_edit_rejection, handoff.migrations),
            (26032, (), {"glob": 11, "read": 6, "grep": 11}, None, ()),
        )
        self.assertTrue(handoff.baseline)
        resolutions = [issue for issue in restored.issues.values() if issue.target == "d0029"]
        self.assertTrue(any(issue.resolution_calls and issue.resolution_trace and issue.resolution_facts
                            for issue in resolutions))
        self.assertFalse((self.target / "wiki").exists())

    def test_organizer_restore_rejects_changed_file_receipt_or_stop_reason(self) -> None:
        def alter_rows(root: Path, name: str) -> Iterator[dict[str, Any]]:
            for row in _rows(root, name):
                if name == "records/trace.jsonl" and row["seq"] == sequence:
                    if field == "arguments":
                        args = json.loads(row["data"][field])
                        row["data"][field] = json.dumps(dict(args, target="wiki/entities/d0028.md"))
                    else:
                        row["data"][field] = "整理执行失败（其他错误）。"
                yield row

        cases = (
            (11023, "arguments", "解疑原始回执文件路径与核验的目标不同"),
            (26033, "reason", "整理中断未保持未完成状态"),
        )
        for sequence, field, expected in cases:
            with self.subTest(sequence=sequence), patch.object(restore_resolved, "_rows", side_effect=alter_rows):
                with self.assertRaisesRegex(ValueError, expected):
                    restore_resolved.load_resolved(_CHANNEL_STOP_SOURCE, self.target, self.run_input, organizing=True)
        self.assertFalse((self.target / "wiki").exists())
