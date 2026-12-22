"""在独立临时应用内演练失败、保留候选、隔离复测和发布。"""

import asyncio
import json
import os
import unittest
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.tests.test_knowledge import KnowledgeFixtureModel, Script, knowledge_fixture_run, LegacyKnowledgeWorker
from backend.tests.test_public_build import _Model as PublicFixtureModel
from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.application.build_records import record, recording
from backend.wiki.domain.materials import SourceInput, digest
from backend.wiki.infrastructure.material_files import json_bytes, write_preparation, write_snapshots
from backend.tests.test_one_entry import create_fixture_app
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.extraction_reuse import load_extraction
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import DeliveryStopped, ModelReply, ModelRequest, RuntimeFailure, tool_content


class _Script(KnowledgeFixtureModel):
    """首批和末批成功。中间批次可在正式写入后模拟连接失败。"""

    def __init__(self, fail: tuple[str, ...] = ()) -> None:
        super().__init__()
        self.fail = fail
        self.started: Counter[str] = Counter()
        self.checked: list[str] = []
        self.issues: list[str] = []
        self.restored: list[str] = []

    def _confirmed_disconnect(self) -> None:
        # 本组测提取复用，明确模拟已终止的上游。未明送达由专门的停发用例覆盖。
        from backend.wiki.runtime.archive import current_request, record_transport
        request = current_request.get()
        if request is not None:
            record_transport("渠道确认回执", state="上游终态已核实", channel_request=request.request_key,
                             receipt={"route_id": len(self.requests) + 1, "status": 503, "in": 0, "out": 0})

    def _stage(self, role: str, task: dict[str, Any]) -> Script:
        if role != "extractor":
            if role == "analyzer":
                self.checked.append(task["当前批次"])
            yield from super()._stage(role, task)
            return
        batch = task["当前批次"]
        self.started[batch] += 1
        if task["本次尝试"] > 1:
            self._confirmed_disconnect()
            raise ConnectionError("模拟补跑也发生断线")
        yield from self._read_spec(task["规范读取入口"])
        part, = task["本批入口"]
        raw, = yield (self._read_raw(part),)
        citations = raw["data"]["citations"]
        key = "source-" + part["doc_id"]
        if "复测指引" in task:
            self._require_fixture([p["page_id"] for p in task["前次已写入的相关页"]] == [key])
            self._require_fixture(task["前次已写入的相关页"][0]["line_count"] > 0)
            if batch == "b0003":
                denied, = yield (("finish", {"result": {
                    "fragments": [part["fragment_id"]],
                    "no_facts": [{"fragment_id": part["fragment_id"], "reason": "尚未检查原提交"}],
                }}),)
                self._require_fixture(not denied["ok"] and any(
                    r["target"] == key for r in denied["missing"]["待补读区间"]))
            self.restored.extend(task["前次本批已登记的疑问编号"])
            pages = yield from self._pages()
            page, = (p for p in pages if p["page_id"] == key)
            checked, = yield (self._read_page(page),)
            self._require_fixture(checked["ok"])
        else:
            created, = yield (self._write(key, "公告" + part["doc_id"], self._fact("收到公告。", citations)),)
            self._require_fixture(created["ok"])
            yield (self._read_changed(created["data"]),)
            if batch in ("b0001", "b0003"):
                registered, = yield (("register_issue", {"fragment_id": part["fragment_id"],
                                      "question": "公告还有附件吗？", "citations": citations, "needed": "附件"}),)
                self.issues.append(registered["data"]["issue_id"])
        if batch in self.fail:
            self._confirmed_disconnect()
            raise ConnectionError("模拟写入成功后断线")
        yield (("finish", {"result": {"fragments": [part["fragment_id"]]}}),)

    def _analyzer(self, parts: list[dict[str, Any]]) -> Script:
        pages = yield from self._pages()
        yield tuple(self._read_page(page) for page in pages)

    def _resolver(self) -> Script:
        issues = yield from self._issues()
        self.issues = [issue["issue_id"] for issue in issues]
        yield (("finish", {"result": {"resolved": [], "unresolvable": [], "still_open": self.issues}}),)

    def _organizer(self) -> Script:
        issues = yield from self._issues()
        pages = yield from self._pages()
        yield tuple(self._read_page(page) for page in pages)
        yield (("finish", {"result": {"pages": [p["page_id"] for p in pages],
                                      "issues": [q["issue_id"] for q in issues]}}),)


def _hashes(root: Path) -> dict[Path, str]:
    return {p.relative_to(root): digest(p.read_bytes()) for p in root.rglob("*") if p.is_file()}


class ExtractionReuseTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("backend.wiki.main.KnowledgeWorker", LegacyKnowledgeWorker))
        self.enterContext(patch("backend.wiki.main.project_key", return_value=None))
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.old = _Script(("b0002", "b0003"))
        self.original = self._build(self.old, "failed")
        self.assertEqual(self.old.started, {"b0001": 1, "b0002": 2, "b0003": 2, "b0004": 1})
        self.assertEqual(len(self.old.issues), 2)
        self.assertFalse(self.old.checked)
        self.before = _hashes(self.original)

    def _build(self, model: _Script, expected: str, prior: Path | None = None, *,
               change: str = "", threshold: int = 70) -> Path:
        root = self.root / str(len(list(self.root.iterdir())))
        with patch.dict(os.environ, {"WIKI_BATCH_CHARS": str(threshold)}), patch(
            "backend.wiki.main.ApplicationModel", return_value=model,
        ), TestClient(create_fixture_app(data_dir=root, sample_root=root / "empty", retry_from=prior)) as client:
            files = [("files", (f"资料{index}.txt",
                      (f"第{index}份公告已提交。公布日期及其附件请查阅本批次公开记录。每份公告应有独立回执和资料编号。" +
                       (change if index == 2 else "")).encode())) for index in range(1, 5)]
            receipt = client.post("/api/v1/runs", headers={"Idempotency-Key": "reuse"},
                                  files=files, data={"confirmed": "true"})
            self.assertEqual(receipt.status_code, 202, receipt.text)
            run_id = str(receipt.json()["run_id"])
            url = "/api/v1/runs/" + run_id
            self.assertEqual(client.get(url + "/events").status_code, 200)
            result = client.get(url).json()
            self.assertEqual(result["run"]["status"], expected, result["report"])
            if expected == "ready":
                self.assertEqual(result["report"]["covered"], 4)
                self.assertTrue(any("本地核对并复用" in item for item in result["report"]["checks"]))
            elif prior is not None and not model.requests:
                self.assertIn("未自动重建", str(result["report"]))
            return root / "runs" / run_id

    def test_two_finished_two_failed_only_missing_extractors_and_all_checks(self) -> None:
        fresh = _Script()
        target = self._build(fresh, "ready", self.original)
        self.assertFalse(any(r.role == "builder" for r in fresh.requests))
        self.assertEqual(fresh.started, {"b0002": 1, "b0003": 1})
        self.assertEqual(sorted(fresh.checked), ["b0001", "b0002", "b0003", "b0004"])
        self.assertCountEqual(fresh.issues, self.old.issues)
        self.assertEqual(len(fresh.restored), 1)
        self.assertIn(fresh.restored[0], self.old.issues)
        rows = [json.loads(line) for line in (target / "records/trace.jsonl").read_bytes().splitlines()]
        self.assertEqual({r["data"]["batch"] for r in rows if r["kind"] == "复用核对"}, {"b0001", "b0004"})
        self.assertEqual({r["data"]["batch"] for r in rows if r["kind"] == "实际派发"
                          and r["data"]["agent"] == "extractor"}, {"b0002", "b0003"})
        self.assertEqual(self.before, _hashes(self.original))

    def test_another_failure_retains_prior_results_and_pending_questions(self) -> None:
        middle = _Script(("b0003",))
        prior = self._build(middle, "failed", self.original)
        self.assertEqual(middle.started, {"b0002": 1, "b0003": 2})
        fresh = _Script()
        self._build(fresh, "ready", prior)
        self.assertEqual(fresh.started, {"b0003": 1})
        self.assertCountEqual(fresh.issues, self.old.issues)
        self.assertEqual(self.before, _hashes(self.original))

    def test_input_change_or_incomplete_archive_never_falls_back_to_paid_planning(self) -> None:
        for change, threshold in (("更正原文。", 70), ("", 130)):
            with self.subTest(change=change, threshold=threshold):
                model = _Script()
                self._build(model, "failed", self.original, change=change, threshold=threshold)
                self.assertEqual(model.requests, [])
        for file in ("wiki/entities/source-d0001.md", "source/d0004/zh.input", "plan.json",
                     "records/trace.jsonl", "events.jsonl"):
            with self.subTest(damaged=file):
                path = self.original / file
                data = path.read_bytes()
                try:
                    path.write_bytes(data[:-4])
                    model = _Script()
                    self._build(model, "failed", self.original)
                    self.assertEqual(model.requests, [])
                finally:
                    path.write_bytes(data)
        self.assertEqual(self.before, _hashes(self.original))

        # 记录仍为合法 JSON，但失败批次的登记信息已损坏，必须与独立核对摘要对上。
        trace = self.original / "records" / "trace.jsonl"
        original = trace.read_bytes()
        records = [json.loads(line) for line in original.splitlines()]
        saved, = [r["data"] for r in records if r["kind"] == "工具回执" and
                  r["data"].get("tool") == "register_issue" and r["data"]["batch"] == "b0003"]
        saved["result"]["data"]["registered"] = False
        try:
            trace.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in records), encoding="utf-8")
            model = _Script()
            self._build(model, "failed", self.original)
            self.assertEqual(model.requests, [])
        finally:
            trace.write_bytes(original)
        self.assertEqual(self.before, _hashes(self.original))


class InterruptedCoverageTests(unittest.IsolatedAsyncioTestCase):
    async def test_stop_between_worker_return_and_graph_confirmation_preserves_writes_only(self) -> None:
        await self._stop_after_return(public=True)

    async def test_stop_after_legacy_fixture_return(self) -> None:
        await self._stop_after_return(public=False)

    async def test_failed_archive_excludes_unconfirmed_drafts_and_checks_receipt(self) -> None:
        class FailOnReturn(KnowledgeWorker):
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                await super().execute(stage, stop)
                raise RuntimeFailure("FORBIDDEN")  # 模拟工具交接后、图确认前的失败。

        run = knowledge_fixture_run((SourceInput(
            "合成材料.txt", "星桥又称星桥科技，已实施登记，登记期限为三年。".encode(), simulated=True,
        ),))
        root = Path(self.enterContext(TemporaryDirectory()))
        source = root / run.run_id
        write_snapshots(source, run)
        write_preparation(source, run)
        traces: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []

        def capture(kind: str, row: dict[str, object]) -> None:
            traces.append({"kind": kind, "data": row})

        async def emit(event: Progress) -> None:
            if event.plan is not None:
                (source / "plan.json").write_bytes(json_bytes(event.plan))
            events.append({"agent": event.agent, "batch": event.batch, "attempt": event.attempt,
                           "batch_state": event.batch_state})

        def archive(path: Path, rows: list[dict[str, Any]]) -> None:
            path.write_bytes("".join(tool_content({"run_id": run.run_id, "seq": seq, **row}) + "\n"
                                     for seq, row in enumerate(rows, 1)).encode())

        loop = ToolLoop(PublicFixtureModel("review"))
        worker = FailOnReturn(loop, run, source / "text", source / "wiki", emit)
        with recording(capture):
            result = await BuildGraph(loop).run(run, worker, emit, asyncio.Event())
            self.assertEqual(result.status, "failed")
            audit = worker.audit()
            record("程序核对", extracted=sorted(audit.extracted), checked=sorted(audit.checked),
                   report={"issues": list(audit.issues)}, snapshot=audit.digests)
            record("构建终态", status=result.status)
        (source / "records").mkdir()
        trace = source / "records/trace.jsonl"
        archive(trace, traces)
        archive(source / "events.jsonl", events)
        following = replace(run, run_id="fixture-following")
        target = root / following.run_id
        write_preparation(target, following)
        before = _hashes(source)
        saved, _, issues = load_extraction(source, target, following)
        self.assertEqual((saved.completed, issues), ({}, {}))
        self.assertEqual(_hashes(source), before)
        excluded, = [row for row in traces if row["kind"] == "排除未确认批次的新增疑问"]
        self.assertTrue(excluded["data"]["issue_ids"])
        excluded["data"]["issue_ids"] = ["forged"]
        for variant in (traces, [row for row in traces if row is not excluded]):
            archive(trace, variant)
            with self.assertRaises(ValueError):
                load_extraction(source, target, following)

    async def test_zero_success_needs_verified_local_tools_and_candidate(self) -> None:
        class FailBeforeTools(PublicFixtureModel):
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                if request.role == "extractor":
                    raise DeliveryStopped("合成断流耗尽", uncertain=False)
                async for reply in super().receive(request):
                    yield reply

        run = knowledge_fixture_run((SourceInput(
            "合成材料.txt", "星桥登记期限为三年。".encode(), simulated=True,
        ),))
        source = Path(self.enterContext(TemporaryDirectory())) / run.run_id
        write_snapshots(source, run)
        write_preparation(source, run)
        traces: list[dict[str, Any]] = []
        events: list[dict[str, Any]] = []
        candidate: dict[str, str] = {}

        def capture(kind: str, row: dict[str, Any]) -> None:
            traces.append({"kind": kind, "data": row})
            if kind == "暂存候选操作":
                for key in row["before"]:
                    candidate.pop(key, None)
                candidate.update(row["after"])

        async def emit(event: Progress) -> None:
            if event.plan is not None:
                (source / "plan.json").write_bytes(json_bytes(event.plan))
            events.append({"agent": event.agent, "batch": event.batch, "attempt": event.attempt,
                           "message": event.message, "batch_state": event.batch_state})

        def archive(path: Path, rows: list[dict[str, Any]]) -> None:
            path.write_bytes("".join(tool_content({"run_id": run.run_id, "seq": seq, **row}) + "\n"
                                     for seq, row in enumerate(rows, 1)).encode())

        loop = ToolLoop(FailBeforeTools("review"), general_materials=True)
        worker = KnowledgeWorker(loop, run, source / "text", source / "wiki", emit)
        with recording(capture):
            record("构建请求", confirmed=True)
            result = await BuildGraph(loop).run(run, worker, emit, asyncio.Event())
            self.assertEqual(result.status, "failed")
            audit = worker.audit()
            record("程序核对", extracted=sorted(audit.extracted), checked=sorted(audit.checked),
                   report={"issues": list(audit.issues)}, snapshot=audit.digests)
            record("构建终态", status=result.status)
        (source / "records").mkdir()
        archive(source / "records/trace.jsonl", traces)
        events.append({"agent": None, "message": "失败", "status": result.status})
        archive(source / "events.jsonl", events)
        preview = replace(run, run_id="fixture-preview", resume_run_id=run.run_id, resume_stage="extractor")
        self.assertTrue(candidate)
        saved, _, _ = load_extraction(source, None, preview, general_materials=True,
                                      local_tools={}, local_candidate=candidate)
        self.assertEqual(saved.completed, {})
        for tools, snapshot in ((None, None), ({}, None), (None, candidate), ({}, {})):
            with self.subTest(tools=tools is not None, candidate=bool(snapshot)), self.assertRaises(ValueError):
                load_extraction(source, None, preview, general_materials=True,
                                local_tools=tools, local_candidate=snapshot)
        events[-1]["status"] = "cancelled"
        archive(source / "events.jsonl", events)
        with self.assertRaises(ValueError):
            load_extraction(source, None, preview, general_materials=True,
                            local_tools={}, local_candidate=candidate)

    async def _stop_after_return(self, *, public: bool) -> None:
        run = knowledge_fixture_run((SourceInput(
            "合成材料.txt", "星桥又称星桥科技，已实施登记，登记期限为三年。".encode(), simulated=True,
        ),)) if public else knowledge_fixture_run()
        root = Path(self.enterContext(TemporaryDirectory()))
        write_preparation(root, run)
        stop = asyncio.Event()
        interrupted: set[str] = set()
        excluded: list[object] = []

        class StopOnReturn(KnowledgeWorker):
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                await super().execute(stage, stop)
                stop.set()  # 执行器已处理完工具回执，但图节点尚未记成功。

        class LegacyStopOnReturn(LegacyKnowledgeWorker):
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                await super().execute(stage, stop)
                stop.set()

        def capture(kind: str, row: dict[str, object]) -> None:
            if kind == "尝试中断":
                interrupted.add(str(row["batch"]))
            if kind == "排除未确认批次的新增疑问":
                excluded.append(row["issue_ids"])

        async def emit(event: Progress) -> None:
            pass

        loop = ToolLoop(PublicFixtureModel("review") if public else _Script())
        worker_type = StopOnReturn if public else LegacyStopOnReturn
        worker = worker_type(loop, run, root / "text", root / "wiki", emit)
        with recording(capture):
            result = await BuildGraph(loop).run(run, worker, emit, stop)
        self.assertEqual(result.status, "cancelled")
        self.assertTrue(interrupted)
        self.assertTrue(list((root / "wiki" / "entities").glob("*.md")))
        self.assertFalse(worker.audit().extracted)
        if public:
            self.assertTrue((root / "question_drafts/open_questions/questions-d0001.md").exists())
            self.assertEqual(len(excluded), 1)
            self.assertFalse(worker.audit().issues)
