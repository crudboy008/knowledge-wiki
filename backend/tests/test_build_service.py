"""构建协调的离线验收，使用实际数据库和合成角色及知识产物。"""

import asyncio
import json
import unittest
from dataclasses import replace
from pathlib import Path
from shutil import copytree
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from starlette.types import Message, Receive, Scope, Send

from backend.tests.release_fixture import prepare_release
from backend.wiki.api.build_routes import build_router
from backend.wiki.api.material_routes import material_router
from backend.wiki.application.build_ports import (
    CandidateAudit, EventSink, GraphResult, Progress, ReleaseEvidence, StageTask, StageWorker, UsageSink,
)
from backend.wiki.application.build_service import BuildService
from backend.wiki.application.build_records import attempt_scope, record
from backend.wiki.domain.plan import validate_plan
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildError, BuildSelection, BuiltinSample, PreparedRun, RunRecord, SourceInput
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore

_FORM = {"confirmed": (None, "true"), "sample_id": (None, "demo")}
_TERMINAL = {"ready", "failed", "incomplete", "cancelled"}


class _Worker:
    def __init__(self, root: Path, prepared: PreparedRun) -> None:
        self.root = root  # 临时库本次构建目录。
        self.prepared = prepared  # 实际经资料入口准备的批次和来源。
        self.candidate = CandidateAudit(frozenset(), frozenset(), (), (), (), b"", {})

    async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
        raise AssertionError("此夹具直接合成已完成的执行结果。")

    def audit(self) -> CandidateAudit:
        return self.candidate

    def arrange(self) -> None:
        with TemporaryDirectory() as temporary:
            path = Path(temporary)
            proof = prepare_release(path, self.prepared)
            pages = (path / "pages.json").read_bytes()
            copytree(path / "wiki", self.root / "wiki")
        self.candidate = CandidateAudit(
            proof.extracted, proof.checked, ("未处理 Q-1：合成疑问，缺少补充证据。",), ("已核对索引和证据。",),
            (), pages, {path: sha for path, sha in proof.digests.items() if path.startswith("wiki/")},
        )


class _Graph:
    def __init__(self) -> None:
        self.started = asyncio.Event()  # 已产生可供订阅端恢复的进度。
        self.proceed = asyncio.Event()  # 允许模拟当前不可中断的操作返回。
        self.calls = 0  # 检验重放只调用一次。
        self.mode = "完成"  # 决定模拟终态或停止边界。
        self.plan: dict[str, object] | None = None  # 模拟真实步骤，供查询断言。

    async def run(
        self, run: PreparedRun, worker: StageWorker, emit: EventSink, stop: asyncio.Event,
        *, finish_usage: UsageSink | None = None,
    ) -> GraphResult:
        self.calls += 1
        batches = [batch.batch_id for batch in run.batches]
        reverse = batches[::-1]
        self.plan = {"steps": [
            {"id": "extractor", "agent": "extractor", "task": "逆序提取甲乙", "inputs": reverse, "depends_on": []},
            {"id": "resolver", "agent": "resolver", "task": "集中核对疑问", "inputs": [], "depends_on": ["extractor"]},
            {"id": "analyzer", "agent": "analyzer", "task": "顺序核查事实", "inputs": batches, "depends_on": ["resolver"]},
            {"id": "organizer", "agent": "organizer", "task": "整理证据索引", "inputs": [], "depends_on": ["analyzer"]},
        ]}
        record("规划通过", plan=self.plan)
        await emit(Progress("规划", "构建计划已通过校验。", "builder", elapsed_ms=7, plan=self.plan))
        await emit(Progress("提取", "正在提取合成正文。", "extractor", reverse[0], attempt=1, batch_state="started"))
        self.started.set()
        if self.mode == "关闭":
            await stop.wait()
            return GraphResult("cancelled")
        await self.proceed.wait()
        assert isinstance(worker, _Worker)
        worker.arrange()
        if self.mode == "部分核查":
            error = f"核查批次 {batches[-1]}执行失败（等待模型响应超时）。"
            await emit(Progress("核查", error, "analyzer", batches[-1]))
            worker.candidate = replace(worker.candidate, checked=worker.candidate.checked - {
                fragment.fragment_id for fragment in run.batches[-1].fragments
            })
            return GraphResult("incomplete", (error,), tuple(batches[:-1]))
        if self.mode == "漏阶段":
            return GraphResult("candidate", analyzed=tuple(batches))
        plan = validate_plan(json.dumps(self.plan), tuple(batches))
        for step, phase in zip(plan.steps, ("提取", "解疑", "核查", "整理"), strict=True):
            targets: tuple[str | None, ...] = step.inputs or (None,)
            for batch in targets:
                task = StageTask(step.agent, step.task, batch, 1)
                with attempt_scope(task):
                    if not (phase == "提取" and batch == reverse[0]):
                        await emit(Progress(phase, "开始工作。", step.agent, batch,
                                            attempt=1 if batch else None, batch_state="started" if batch else None))
                    record("实际派发", phase=phase)
                    record("尝试完成", phase=phase)
                    if not (self.mode == "漏回放" and batch == reverse[0]):
                        await emit(Progress(phase, "工作完成。", step.agent, batch, elapsed_ms=3,
                                            attempt=1 if batch else None, batch_state="succeeded" if batch else None))
            if not (self.mode == "提前整理" and phase == "核查"):
                record("阶段汇合", agent=step.agent, phase=phase, expected=step.inputs,
                       completed=list(step.inputs), status="candidate")
        return GraphResult("candidate", analyzed=tuple(batches))


class BuildServiceTest(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self) -> None:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.store = KnowledgeStore(Path(temporary.name))
        self.addCleanup(self.store.close)
        self.repository = BuildRepository(self.store)
        source = SourceInput("合成资料.md", "合成标题\n\n模拟主体价格一元\n\n模拟主体价格二元\n".encode(), simulated=True)
        self.intake = MaterialIntake(
            self.store, {"demo": BuiltinSample("合成案例", (source,))}, fragment_chars=12, batch_chars=12,
        )
        self.graph = _Graph()
        self.service = BuildService(self.intake, self.repository, self.graph, self._worker)
        self.app = FastAPI()
        self.app.include_router(build_router(lambda: self.service))
        self.client = AsyncClient(transport=ASGITransport(app=self.app), base_url="http://testserver")
        self.addAsyncCleanup(self.client.aclose)

    async def asyncTearDown(self) -> None:
        self.graph.proceed.set()
        await self.service.close()

    def _worker(self, prepared: PreparedRun, emit: EventSink) -> _Worker:
        return _Worker(self.store.path(prepared.run_id), prepared)

    async def _detail(self, run_id: str) -> dict[str, object]:
        return await self.service.detail(run_id)

    async def _terminal(self, run_id: str) -> RunRecord:
        async def wait() -> RunRecord:
            while True:
                run = await asyncio.to_thread(self.store.get_run, run_id)
                if run.status in _TERMINAL:
                    return run
                await asyncio.sleep(0.01)
        return await asyncio.wait_for(wait(), 45)

    async def _disconnect_stream(self, url: str) -> list[bytes]:
        """建立真实 ASGI 订阅并在首条正文送出后断开连接。"""
        scope: Scope = {
            "type": "http", "asgi": {"version": "3.0", "spec_version": "2.3"}, "http_version": "1.1",
            "method": "GET", "scheme": "http", "path": url, "raw_path": url.encode(),
            "query_string": b"", "root_path": "", "headers": [],
            "client": ("127.0.0.1", 1), "server": ("127.0.0.1", 80),
        }
        lost = asyncio.Event()
        initial = True
        chunks: list[bytes] = []

        async def receive() -> Message:
            nonlocal initial
            if initial:
                initial = False
                return {"type": "http.request", "body": b"", "more_body": False}
            await lost.wait()
            return {"type": "http.disconnect"}

        async def send(message: Message) -> None:
            if message["type"] == "http.response.body" and message.get("body"):
                if not chunks:
                    chunks.append(message["body"])
                    lost.set()
                await asyncio.sleep(0)

        await asyncio.wait_for(self.app(scope, receive, send), 30)
        return chunks

    async def test_lost_acceptance_receipt_and_stream_disconnect_resume_one_build(self) -> None:
        async def drop_receipt(scope: Scope, receive: Receive, send: Send) -> None:
            async def drop(message: Message) -> None:
                if message["type"] == "http.response.start" and message["status"] == 202:
                    raise OSError("客户端回执丢失")
                await send(message)
            await self.app(scope, receive, drop)

        headers = {"Idempotency-Key": "相同动作".encode("utf-8").hex()}
        async with AsyncClient(transport=ASGITransport(app=drop_receipt), base_url="http://testserver") as lost:
            with self.assertRaises(OSError):
                await lost.post("/api/v1/runs", files=_FORM, headers=headers)
        await asyncio.wait_for(self.graph.started.wait(), 30)
        accepted = await self.client.post("/api/v1/runs", files=_FORM, headers=headers)
        self.assertEqual(accepted.status_code, 202)
        self.assertEqual(accepted.json()["status"], "queued")
        run_id = accepted.json()["run_id"]
        self.assertEqual(len(self.store.list_runs()), 1)
        self.assertEqual(self.graph.calls, 1)
        url = f"/api/v1/runs/{run_id}"
        (first,) = await self._disconnect_stream(f"{url}/events")
        self.assertIn(b"id: 1", first)
        snapshot = (await self.client.get(url)).json()
        self.assertEqual(snapshot["run"]["status"], "running")
        self.assertIsNone(snapshot["usage"])
        self.assertTrue(all("usage" not in event for event in snapshot["events"]))
        self.assertEqual(snapshot["plan"], self.graph.plan)
        self.assertEqual(snapshot["documents"][0]["name"], "合成资料.md")
        self.assertEqual(snapshot["events"][-1]["doc_ids"], ["d0001"])
        end_seq = snapshot["last_seq"]
        self.graph.proceed.set()
        self.assertEqual((await self._terminal(run_id)).status, "ready")

        replay = await self.client.get(f"{url}/events?after=0", headers={"Last-Event-ID": str(end_seq)})
        rows = [json.loads(line[6:]) for line in replay.text.splitlines() if line.startswith("data: ")]
        self.assertEqual([row["seq"] for row in rows], list(range(end_seq + 1, rows[-1]["seq"] + 1)))
        self.assertEqual(rows[-1]["status"], "ready")
        self.assertEqual(rows[-1]["phase"], None)
        self.assertIn(f"id: {rows[-1]['seq']}", replay.text)
        self.assertEqual((await self.client.get(f"{url}/events?after=999")).status_code, 409)
        self.assertEqual((await self.client.get(f"{url}/events?after=-1")).status_code, 422)
        final = (await self.client.get(url)).json()
        self.assertEqual(final["report"]["expected"], final["report"]["covered"])
        self.assertEqual(final["report"]["failures"], [])
        self.assertIn("未处理 Q-1", final["report"]["issues"][0])
        renamed = await self.client.patch(url, json={"name": "  合成知识库  "})
        self.assertEqual(renamed.json()["version_name"], "合成知识库")
        self.assertEqual((await self.client.post(f"{url}/cancel", headers={"Idempotency-Key": "late"})).status_code, 409)

    async def test_running_cancel_is_idempotent_after_rejected_late_result(self) -> None:
        accepted = await self.service.accept(BuildSelection(True, sample_id="demo"), "建立")
        await asyncio.wait_for(self.graph.started.wait(), 30)
        run_id = accepted.run_id
        url = f"/api/v1/runs/{run_id}"
        first = await self.client.post(f"{url}/cancel", headers={"Idempotency-Key": "stop"})
        self.assertEqual(first.status_code, 202)
        self.assertEqual(first.json()["status"], "running")
        self.assertTrue(first.json()["cancel_requested"])
        conflict = await self.client.post(f"{url}/cancel", headers={"Idempotency-Key": "other"})
        self.assertEqual((conflict.status_code, conflict.json()["code"]), (409, "STATE_CHANGED"))
        self.graph.proceed.set()
        terminal = await self._terminal(run_id)
        self.assertEqual(terminal.status, "cancelled")
        self.assertTrue(terminal.cancel_requested)
        replay = await self.client.post(f"{url}/cancel", headers={"Idempotency-Key": "stop"})
        self.assertEqual(replay.json(), first.json())
        self.assertEqual((await self.client.patch(url, json={"name": "取消任务"})).status_code, 409)
        with self.store.transaction() as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM published_keys WHERE run_id=?", (run_id,)).fetchone())

    async def test_queued_details_and_cancel_never_start_worker(self) -> None:
        waiting = Event()
        release = Event()
        original = self.repository.current

        def paused(run_id: str) -> RunRecord:
            waiting.set()
            if not release.wait(30):
                raise RuntimeError("测试屏障超时")
            return original(run_id)

        try:
            with patch.object(self.repository, "current", paused):
                accepted = await self.service.accept(BuildSelection(True, sample_id="demo"), "等待调度")
                self.assertTrue(await asyncio.to_thread(waiting.wait, 45))
                run_id = accepted.run_id
                snapshot = (await self.client.get(f"/api/v1/runs/{run_id}")).json()
                self.assertEqual(snapshot["run"]["status"], "queued")
                self.assertEqual(snapshot["documents"][0]["name"], "合成资料.md")
                self.assertTrue(snapshot["documents"][0]["synthetic"])
                self.assertIsNone(snapshot["plan"])
                canceled = await self.service.cancel(run_id, "取消排队")
                self.assertEqual(canceled.status, "queued")
                release.set()
                self.assertEqual((await self._terminal(run_id)).status, "cancelled")
        finally:
            release.set()
        self.assertEqual(self.graph.calls, 0)
        self.assertFalse((self.store.path(run_id) / "sources.json").exists())
        final = (await self.client.get(f"/api/v1/runs/{run_id}")).json()
        self.assertGreater(final["report"]["expected"], 0)
        self.assertEqual(final["report"]["covered"], 0)
        self.assertEqual([item["status"] for item in final["events"]], ["queued", "queued", "cancelled"])

    async def test_complete_artifacts_do_not_replace_dispatch_barriers_and_replay(self) -> None:
        self.graph.proceed.set()
        for mode in ("漏阶段", "提前整理", "漏回放"):
            with self.subTest(mode=mode):
                self.graph.mode = mode
                accepted = await self.service.accept(BuildSelection(True, sample_id="demo"), mode)
                self.assertEqual((await self._terminal(accepted.run_id)).status, "incomplete")
                report = (await self.client.get(f"/api/v1/runs/{accepted.run_id}")).json()["report"]
                self.assertEqual(report["expected"], report["covered"])
                self.assertIn("轨迹不一致", report["failures"][0])

    async def test_incomplete_report_keeps_actual_coverage_and_batch_error(self) -> None:
        self.graph.mode = "部分核查"
        self.graph.proceed.set()
        accepted = await self.service.accept(BuildSelection(True, sample_id="demo"), "部分核查")
        run_id = accepted.run_id
        self.assertEqual((await self._terminal(run_id)).status, "incomplete")
        snapshot = (await self.client.get(f"/api/v1/runs/{run_id}")).json()
        report = snapshot["report"]
        self.assertGreater(report["expected"], report["covered"])
        self.assertRegex(report["failures"][0], r"核查批次 b\d+.*等待模型响应超时")
        with self.assertRaises(BuildError) as error, self.store.transaction() as connection:
            self.store.published_sources(connection, run_id)
        self.assertEqual(error.exception.code, "RUN_NOT_READY")

    async def test_publish_error_rechecks_database_and_preserves_committed_ready(self) -> None:
        original = self.store.publish

        def lose_confirmation(run_id: str, proof: ReleaseEvidence) -> RunRecord:
            original(run_id, proof)
            raise BuildError(409, "STATE_CHANGED", "模拟发布事务回执丢失")

        self.graph.proceed.set()
        with patch.object(self.store, "publish", lose_confirmation):
            accepted = await self.service.accept(BuildSelection(True, sample_id="demo"), "发布回执")
            self.assertEqual((await self._terminal(accepted.run_id)).status, "ready")
            await self.service.close()
        root = self.store.path(accepted.run_id)
        original_events = self.repository.events(accepted.run_id, 0)
        path = root / "events.jsonl"
        lines = path.read_bytes().splitlines(keepends=True)
        path.write_bytes(b"".join(lines[:-1]) + b'{"seq":')
        reopened = KnowledgeStore(self.store.data_dir)
        try:
            self.assertEqual(reopened.recovery_event_errors, ())
            repaired = BuildRepository(reopened).events(accepted.run_id, 0)
            self.assertEqual(original_events, repaired)
            self.assertEqual([item["status"] for item in repaired.events].count("ready"), 1)
            self.assertEqual(BuildRepository(reopened).events(accepted.run_id, repaired.last_seq).events, ())
        finally:
            reopened.close()

    async def test_tampered_candidate_becomes_incomplete_and_old_version_survives(self) -> None:
        self.graph.proceed.set()
        old = await self.service.accept(BuildSelection(True, sample_id="demo"), "旧版本")
        self.assertEqual((await self._terminal(old.run_id)).status, "ready")
        old_index = self.store.path(old.run_id) / "wiki" / "_index.md"
        old_content = old_index.read_bytes()
        original = self.repository.publish

        def tamper(run_id: str, proof: ReleaseEvidence) -> RunRecord:
            (self.store.path(run_id) / "wiki" / "_index.md").write_bytes(b"changed")
            return original(run_id, proof)

        with patch.object(self.repository, "publish", tamper):
            new = await self.service.accept(BuildSelection(True, sample_id="demo"), "损坏候选")
            self.assertEqual((await self._terminal(new.run_id)).status, "incomplete")
        self.assertEqual(old_index.read_bytes(), old_content)
        final = (await self.client.get(f"/api/v1/runs/{new.run_id}")).json()
        self.assertIn("构建产物未通过发布复验。", final["report"]["failures"])

    async def test_cancel_after_candidate_files_but_before_publish_transaction_wins(self) -> None:
        waiting = Event()
        release = Event()
        original = self.repository.publish

        def paused(run_id: str, proof: ReleaseEvidence) -> RunRecord:
            waiting.set()
            if not release.wait(30):
                raise RuntimeError("测试屏障超时")
            return original(run_id, proof)

        self.graph.proceed.set()
        try:
            with patch.object(self.repository, "publish", paused):
                accepted = await self.service.accept(BuildSelection(True, sample_id="demo"), "等待发布事务")
                self.assertTrue(await asyncio.to_thread(waiting.wait, 45))
                run_id = accepted.run_id
                self.assertTrue((self.store.path(run_id) / "pages.json").is_file())
                self.assertTrue((await self.service.cancel(run_id, "先取消")).cancel_requested)
                release.set()
                self.assertEqual((await self._terminal(run_id)).status, "cancelled")
        finally:
            release.set()
        final = (await self.client.get(f"/api/v1/runs/{run_id}")).json()
        self.assertEqual(final["report"]["failures"], [])
        with self.store.transaction() as connection:
            self.assertIsNone(connection.execute("SELECT 1 FROM published_files WHERE run_id=?", (run_id,)).fetchone())

    async def test_dispatch_callback_error_closes_run_without_echoing_failure(self) -> None:
        dispatched: list[str] = []

        def crash(run_id: str) -> None:
            dispatched.append(run_id)
            raise RuntimeError("不得进入公开事件的回调原始内容")

        legacy_app = FastAPI()
        legacy_app.include_router(material_router(self.intake, crash))
        async with AsyncClient(transport=ASGITransport(app=legacy_app), base_url="http://testserver") as client:
            first = await client.post("/api/v1/runs", headers={"Idempotency-Key": "crash"}, files=_FORM)
            self.assertEqual((first.status_code, first.json()["code"]), (500, "STORAGE_ERROR"))
            (run_id,) = dispatched
            self.assertEqual((await self._terminal(run_id)).status, "failed")
            self.assertNotIn("不得进入", repr(await self._detail(run_id)))
            replay = await client.post("/api/v1/runs", headers={"Idempotency-Key": "crash"}, files=_FORM)
            self.assertEqual(replay.json()["run_id"], run_id)
            self.assertEqual(dispatched, [run_id])
        self.graph.proceed.set()
        next_run = await self.service.accept(BuildSelection(True, sample_id="demo"), "后续构建")
        self.assertEqual((await self._terminal(next_run.run_id)).status, "ready")

    async def test_service_close_waits_for_stopped_run_to_commit_failure(self) -> None:
        self.graph.mode = "关闭"
        accepted = await self.service.accept(BuildSelection(True, sample_id="demo"), "关闭服务")
        await asyncio.wait_for(self.graph.started.wait(), 30)
        await asyncio.wait_for(self.service.close(), 30)
        saved = self.store.get_run(accepted.run_id)
        self.assertEqual(saved.status, "failed")
        self.assertFalse(saved.cancel_requested)
        final = (await self.client.get(f"/api/v1/runs/{accepted.run_id}")).json()
        self.assertEqual(final["report"]["failures"], ["服务停止，构建未完成。"])
