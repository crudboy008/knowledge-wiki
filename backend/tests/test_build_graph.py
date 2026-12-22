"""借助合成模型响应验证真实图调度和内存检查点。"""

import asyncio
import json
import tempfile
import unittest
from collections.abc import AsyncGenerator, AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import replace
from pathlib import Path
from typing import TypedDict
from unittest.mock import patch

from langchain_core.runnables import RunnableConfig
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver

from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.domain.materials import PreparedRun, SourceInput
from backend.wiki.domain.plan import PlanViolation, validate_plan
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.runtime.batch_draft import ExistingFactError
from backend.wiki.runtime.build_funds import BUILD_COST_LIMIT_MICRO_CNY, BuildFunds
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.files import FileTools, RuntimeContext
from backend.wiki.runtime.limits import MAX_INPUT_TOKENS, BuildLimitReached, current_meter
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, RuntimeFailure, Usage

_BODY = "只在提取阶段使用的合成正文"


class _Step(TypedDict):
    id: str  # 计划步骤编号。
    agent: str  # 模型选择的角色。
    inputs: list[str]  # 有序批次输入。
    depends_on: list[str]  # 直接依赖步骤。
    task: str  # 合成计划任务。


def _prepared(batch_chars: int = 16) -> PreparedRun:
    source = SourceInput("合成材料.txt", "\n\n".join(f"{_BODY}{suffix}" for suffix in "甲乙丙").encode("utf-8"))
    return prepare_batches("v01", (prepare_document("d01", source),), fragment_chars=16, batch_chars=batch_chars)


def _steps(extract: tuple[str, ...], analyze: tuple[str, ...] | None = None) -> list[_Step]:
    return [
        {"id": "extractor", "agent": "extractor", "inputs": list(extract), "depends_on": [], "task": "逐批提取事实"},
        {"id": "resolver", "agent": "resolver", "inputs": [], "depends_on": ["extractor"], "task": "集中处理疑问"},
        {"id": "analyzer", "agent": "analyzer", "inputs": list(extract if analyze is None else analyze),
         "depends_on": ["resolver"], "task": "核查原文事实"},
        {"id": "organizer", "agent": "organizer", "inputs": [], "depends_on": ["analyzer"], "task": "整理索引"},
    ]


def _raw(steps: list[_Step]) -> str:
    return json.dumps({"steps": steps}, ensure_ascii=False)


class _Planner:
    def __init__(self, plan: str | Exception) -> None:
        self.plan = plan  # 合成计划或模拟上游故障。
        self.requests: list[ModelRequest] = []  # 实际由工具循环发送的请求。

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        self.requests.append(request)
        if isinstance(self.plan, Exception):
            raise self.plan
        yield ModelReply(content=self.plan, reasoning_content="私有合成推理")


_Attempt = tuple[str, str | None, int]  # 执行角色、批次编号和尝试序号。


class _Worker:
    def __init__(
        self, *, failures: tuple[_Attempt, ...] = (), late: _Attempt | None = None,
        conflict: _Attempt | None = None,
    ) -> None:
        self.failures = failures  # 指定失败的角色、批次和尝试号。
        self.late = late  # 模拟取消受理后才返回的成功操作。
        self.conflict = conflict  # 指定确认已有事实失实且不可恢复的尝试。
        self.calls: list[StageTask] = []  # 实际收到的完整阶段任务。
        self.active = 0  # 当前执行中的任务数。
        self.peak = 0  # 本轮观察到的最大任务并发数。

    @property
    def order(self) -> list[_Attempt]:
        return [(task.agent, task.batch, task.attempt) for task in self.calls]

    async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
        self.calls.append(stage)
        self.active += 1
        self.peak = max(self.active, self.peak)
        try:
            await asyncio.sleep(0)
            call = (stage.agent, stage.batch, stage.attempt)
            if call == self.late:
                stop.set()
            if call == self.conflict:
                raise ExistingFactError()
            if call in self.failures:
                raise RuntimeError("私有工具响应合成占位")
        finally:
            self.active -= 1


class _Events(list[Progress]):
    async def emit(self, progress: Progress) -> None:
        self.append(progress)


class PlanTests(unittest.TestCase):
    def test_rejects_extra_duplicate_and_unsafe_inputs(self) -> None:
        batches = ("b0001", "b0002")
        good = _raw(_steps(batches))
        bad_inputs: list[tuple[str, list[str]]] = [
            ("漏批", [batches[0]]), ("重复批次", [batches[0], batches[0]]),
            ("相对路径", [batches[0], "../../配置"]), ("绝对路径", [batches[0], "C:\\配置"]),
        ]
        for description, inputs in bad_inputs:
            steps = _steps(batches)
            steps[0]["inputs"] = inputs
            with self.subTest(description=description), self.assertRaises(PlanViolation):
                validate_plan(_raw(steps), batches)
        malformed = {
            "顶层重复键": '{"steps": [], ' + good[1:],
            "步骤重复键": good.replace('"id": "extractor"', '"id": "extractor", "id": "extractor"'),
            "额外字段": good.replace('"id": "extractor"', '"path": "秘密路径", "id": "extractor"'),
            "额外角色": _raw([*_steps(batches), _steps(batches)[-1]]),
            "依赖错误": good.replace('"depends_on": ["resolver"]', '"depends_on": ["organizer"]'),
            "阶段错序": _raw(list(reversed(_steps(batches)))),
            "重复角色": good.replace('"agent": "resolver"', '"agent": "extractor"'),
            "少字段": good.replace(', "task": "整理索引"', ''),
            "全局阶段带批次": good.replace('"agent": "resolver", "inputs": []', '"agent": "resolver", "inputs": ["b0001"]'),
            "非空中文任务": good.replace('"task": "整理索引"', '"task": " "'),
            "输入必须为数组": good.replace('"inputs": ["b0001", "b0002"]', '"inputs": {"b0001": "b0002"}'),
            "禁止代码栏": f"```json\n{good}\n```",
        }
        for description, raw in malformed.items():
            with self.subTest(description=description), self.assertRaises(PlanViolation):
                validate_plan(raw, batches)


class BuildGraphTests(unittest.IsolatedAsyncioTestCase):
    async def test_private_graph_caps_106_active_batch_nodes_at_five(self) -> None:
        prepared = _prepared()
        batch_ids = tuple(f"b{number:04d}" for number in range(1, 107))
        run = replace(prepared, batches=tuple(replace(prepared.batches[0], batch_id=batch) for batch in batch_ids))
        worker = _Worker(failures=(("extractor", batch_ids[48], 1),))
        graph = BuildGraph(ToolLoop(_Planner(_raw(_steps(batch_ids)))), batch_parallelism=5,
                           subscription_metered=True)
        result = await graph.run(run, worker, _Events().emit, asyncio.Event())
        self.assertEqual(result.status, "candidate")
        self.assertEqual(worker.peak, 5)
        self.assertEqual(len(result.analyzed), 106)
        self.assertIn(("extractor", batch_ids[48], 2), worker.order)
        self.assertEqual(len(worker.order), 215)

    async def test_real_graph_follows_exact_model_order_and_count(self) -> None:
        for size, extract_indexes, analyze_indexes in (
            (16, (0, 1, 2), (2, 0, 1)), (16, (2, 1, 0), (1, 2, 0)), (64, (0,), (0,)),
        ):
            with self.subTest(size=size, extract_indexes=extract_indexes, analyze_indexes=analyze_indexes):
                run = _prepared(size)
                self.assertEqual(len(run.batches), len(extract_indexes))
                batch_ids = tuple(batch.batch_id for batch in run.batches)
                extract = tuple(batch_ids[index] for index in extract_indexes)
                analyze = tuple(batch_ids[index] for index in analyze_indexes)
                steps = _steps(extract, analyze)
                model = _Planner(_raw(steps))
                worker = _Worker()
                events = _Events()
                result = await BuildGraph(ToolLoop(model)).run(run, worker, events.emit, asyncio.Event())

                self.assertEqual(result.status, "candidate")
                self.assertEqual(result.analyzed, analyze)
                self.assertEqual(worker.order, [
                    *(("extractor", batch, 1) for batch in extract), ("resolver", None, 1),
                    *(("analyzer", batch, 1) for batch in analyze), ("organizer", None, 1),
                ])
                self.assertEqual(worker.calls[-1].task, steps[-1]["task"])
                self.assertEqual(worker.peak, len(extract))
                self.assertEqual(len(model.requests), 1)
                request = model.requests[0]
                self.assertEqual(request.role, "builder")
                self.assertEqual(request.tools, ())
                self.assertIsNone(request.max_tokens)
                task = request.messages[-1]["content"]
                assert isinstance(task, str)
                task_payload = json.loads(task)
                self.assertEqual(task_payload["batches"], [
                    {"batch_id": b.batch_id, "path": f"batches/{b.batch_id}/"} for b in run.batches
                ])
                self.assertIn("四个预定义智能体", task_payload["任务"])
                self.assertEqual(set(task_payload), {"任务", "batches"})
                self.assertNotIn(_BODY, repr(request.messages))
                self.assertEqual([event.plan for event in events if event.plan], [{"steps": steps}])
                self.assertNotIn("私有合成推理", repr(events))

    def test_catalog_confirmation_is_not_counted_as_individual_page_reporting(self) -> None:
        from backend.wiki.application.build_trail import BuildTrail
        for confirm in (False, True):
            trail = BuildTrail(lambda kind, data: None)
            result = {"pages": ["a", "b"], "issues": []}
            args = {"result": {"confirm_catalog": True} if confirm else result}
            item: dict[str, object] = {"agent": "organizer", "batch": None, "attempt": 1}
            trail("工具回执", {**item, "tool": "finish", "arguments": json.dumps(args),
                            "result": {"ok": True, "data": result}})
            self.assertFalse(trail.summaries())
            trail("尝试完成", item)
            message, = trail.summaries()
            self.assertIn("2 个有效页面", message)
            self.assertEqual("整理者自报" in message, not confirm)
            self.assertEqual("程序汇总" in message, confirm)

    async def test_later_batch_can_finish_first_but_no_stage_crosses_the_barrier(self) -> None:
        from backend.wiki.application.build_records import recording
        from backend.wiki.application.build_trail import BuildTrail
        run = _prepared()
        batches = tuple(b.batch_id for b in run.batches)
        gates = {role: asyncio.Event() for role in ("extractor", "analyzer")}
        done: dict[str, list[str]] = {role: [] for role in gates}
        events = _Events()
        trail = BuildTrail(lambda kind, data: None)

        class Overlap:
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                if stage.batch is None:
                    prior = "extractor" if stage.agent == "resolver" else "analyzer"
                    if set(done[prior]) != set(batches):
                        raise AssertionError("未等到全部批次完成。")
                else:
                    if stage.batch == batches[-1]:
                        gates[stage.agent].set()
                    else:
                        await asyncio.wait_for(gates[stage.agent].wait(), 2)
                    done[stage.agent].append(stage.batch)

        with recording(trail):
            result = await BuildGraph(ToolLoop(_Planner(_raw(_steps(batches))))).run(
                run, Overlap(), events.emit, asyncio.Event())
        self.assertEqual(result.status, "candidate")
        self.assertTrue(trail.matches(run, events, result.analyzed))
        for role in gates:
            self.assertEqual(done[role][0], batches[-1])
        self.assertEqual(tuple(done["analyzer"]), result.analyzed)
        self.assertFalse(trail.matches(run, events[:-2], result.analyzed))
        self.assertFalse(trail.matches(run, events, tuple(reversed(result.analyzed))))

    async def test_accepts_plan_with_more_batches_than_previous_request_limit_allowed(self) -> None:
        source = SourceInput("合成材料.txt", "\n\n".join(f"{_BODY}{index}" for index in range(25)).encode("utf-8"))
        run = prepare_batches("v01", (prepare_document("d01", source),), fragment_chars=16, batch_chars=16)
        batches = tuple(batch.batch_id for batch in run.batches)
        self.assertGreater(len(batches) * 2 + 2, 48)
        model, worker, events = _Planner(_raw(_steps(batches))), _Worker(), _Events()
        graph = BuildGraph(ToolLoop(model))
        graph.check_manifest(run)
        self.assertEqual(model.requests, [])
        result = await graph.run(run, worker, events.emit, asyncio.Event())
        self.assertEqual(result.status, "candidate")
        self.assertEqual(result.analyzed, batches)
        self.assertEqual(len(worker.calls), len(batches) * 2 + 2)

    async def test_sqlite_checkpoints_contain_intermediate_progress_and_are_ephemeral(self) -> None:
        run = _prepared()
        batches = tuple(batch.batch_id for batch in run.batches)
        config: RunnableConfig = {"configurable": {"thread_id": run.run_id}}
        original = AsyncSqliteSaver.from_conn_string
        filenames: list[str] = []  # SQL 返回的数据库位置，内存主库应为空。
        recorded: list[list[str]] = []  # 检查点中的各次核查批次进度。

        @asynccontextmanager
        async def observe(database: str) -> AsyncGenerator[AsyncSqliteSaver, None]:
            self.assertEqual(database, ":memory:")
            async with original(database) as saver:
                yield saver
                async with saver.conn.execute("PRAGMA database_list") as cursor:
                    filenames.extend(row[2] for row in await cursor.fetchall() if row[1] == "main")
                async for snapshot in saver.alist(config):
                    checkpoint_state = snapshot.checkpoint["channel_values"]
                    if "analyzed" in checkpoint_state:
                        recorded.append(checkpoint_state["analyzed"])

        with patch.object(AsyncSqliteSaver, "from_conn_string", side_effect=observe):
            result = await BuildGraph(ToolLoop(_Planner(_raw(_steps(batches))))).run(
                run, _Worker(), _Events().emit, asyncio.Event(),
            )
        self.assertEqual(result.status, "candidate")
        self.assertEqual(filenames, [""])
        # 并行超级步只在汇合后发布完整成功集合，不能观察到半阶段检查点。
        self.assertIn([], recorded)
        self.assertTrue(all(value in ([], list(batches)) for value in recorded))
        self.assertIn(list(batches), recorded)
        async with original(":memory:") as fresh:
            self.assertIsNone(await fresh.aget_tuple(config))

    async def test_bad_plan_or_model_failure_stops_without_fallback(self) -> None:
        run = _prepared()
        for response in ('{"steps": []}', RuntimeFailure("UPSTREAM_TIMEOUT")):
            with self.subTest(response=response):
                model = _Planner(response)
                worker = _Worker()
                events = _Events()
                result = await BuildGraph(ToolLoop(model)).run(run, worker, events.emit, asyncio.Event())
                self.assertEqual(result.status, "failed")
                self.assertEqual(len(model.requests), 1)
                self.assertEqual(worker.calls, [])
                self.assertTrue(all(event.plan is None for event in events))

    async def test_extractor_retry_is_local_and_exhaustion_stops(self) -> None:
        run = _prepared()
        batches = tuple(batch.batch_id for batch in run.batches)
        raw = _raw(_steps(batches))
        first = ("extractor", batches[1], 1)
        second = ("extractor", batches[1], 2)
        for failures in ((first,), (first, second)):
            with self.subTest(failures=failures):
                worker = _Worker(failures=failures)
                events = _Events()
                result = await BuildGraph(ToolLoop(_Planner(raw))).run(run, worker, events.emit, asyncio.Event())
                self.assertEqual(worker.order[:4], [("extractor", batches[0], 1), first, ("extractor", batches[2], 1), second])
                if len(failures) == 1:
                    self.assertEqual(result.status, "candidate")
                    self.assertEqual(result.failures, ())
                    self.assertEqual(worker.calls[-1].failures, ())
                else:
                    self.assertEqual(result.status, "failed")
                    self.assertEqual(len(worker.calls), 4)
                    self.assertEqual(len(result.failures), 1)
                self.assertNotIn("私有工具响应合成占位", repr(result) + repr(events))

    async def test_exhausted_extractor_waits_for_running_and_undispatched_peers(self) -> None:
        from backend.wiki.application.build_records import recording

        run = _prepared()
        failed, running, pending = batches = tuple(batch.batch_id for batch in run.batches)
        peer_running = asyncio.Event()
        exhausted = asyncio.Event()
        model_calls: list[str] = []
        joins: list[dict[str, object]] = []
        events = _Events()

        class InvalidReply:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                model_calls.append(str(request.messages[-1]["content"]))
                yield ModelReply(content="缺少结束工具的合成应答", usage=Usage(3, 5, 2))

        loop = ToolLoop(InvalidReply())

        class Worker(_Worker):
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                await super().execute(stage, stop)
                if stage.batch == failed:
                    await peer_running.wait()
                    files = FileTools(RuntimeContext("extractor", run.run_id, True, failed))
                    await loop.run_tools(files, system="提取", task=stage.task, stop=stop)
                elif stage.batch == running:
                    peer_running.set()
                    await exhausted.wait()

        async def emit(event: Progress) -> None:
            await events.emit(event)
            if event.batch == pending and event.batch_state == "started":
                await exhausted.wait()
            if event.batch == failed and event.attempt == 2 and event.batch_state == "failed":
                exhausted.set()

        worker = Worker()
        with recording(lambda kind, data: joins.append(data) if kind == "阶段汇合" else None):
            async with asyncio.timeout(10):
                result = await BuildGraph(ToolLoop(_Planner(_raw(_steps(batches))))).run(
                    run, worker, emit, asyncio.Event(),
                )

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.analyzed, ())
        self.assertEqual(model_calls, ["逐批提取事实", "逐批提取事实"])
        self.assertCountEqual(worker.order, [("extractor", batch, 1) for batch in batches]
                              + [("extractor", failed, 2)])
        self.assertLess(worker.order.index(("extractor", failed, 2)), worker.order.index(("extractor", pending, 1)))
        self.assertCountEqual([event.batch for event in events if event.batch_state == "succeeded"], [running, pending])
        errors = [event.message for event in events if event.batch_state == "failed"]
        self.assertEqual(len(errors), 2)
        self.assertIn("本轮未返回工具调用或有效的结束回执", errors[-1])
        self.assertEqual(result.failures, (errors[-1],))
        self.assertEqual([row["agent"] for row in joins], ["extractor"])
        self.assertIn(joins[0]["completed"], ([running, pending], [pending, running]))
        self.assertEqual(joins[0]["status"], "failed")

    async def test_exhausted_extractor_preserves_peer_waiting_for_funds(self) -> None:
        run = _prepared()
        failed, holding, waiting = batches = tuple(batch.batch_id for batch in run.batches)
        funds_reserved = asyncio.Event()
        waiting_for_funds = asyncio.Event()
        exhausted = asyncio.Event()
        sent: list[str] = []
        # 余额可容纳一笔完整预留及合成小额回执。首批仅注入运行时错误，两个同阶段任务争用真实账本。
        hold = MAX_INPUT_TOKENS * 2 + 65_536 * 8
        initial = BUILD_COST_LIMIT_MICRO_CNY - hold - 100

        class Planner:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                yield ModelReply(content=_raw(_steps(batches)), usage=Usage(3, 5, 2))

        class Worker:
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                if stage.batch == failed:
                    await waiting_for_funds.wait()
                    raise RuntimeFailure("INVALID_RESULT")
                meter = current_meter()
                assert meter is not None and stage.batch is not None
                reservation = meter.reserve(ModelRequest("extractor", ()))
                if stage.batch == waiting:
                    await funds_reserved.wait()
                    assert funds.balance().reserved_micro_cny == hold
                    waiting_for_funds.set()
                await meter.wait_for_funds(reservation, stop)
                try:
                    meter.record_send(reservation)
                    sent.append(stage.batch)
                    if stage.batch == holding:
                        funds_reserved.set()
                        await exhausted.wait()
                    else:
                        assert exhausted.is_set()
                    meter.settle(reservation, Usage(3, 5, 2))
                finally:
                    meter.release(reservation)

        events = _Events()

        async def emit(event: Progress) -> None:
            await events.emit(event)
            if event.batch == failed and event.attempt == 2 and event.batch_state == "failed":
                exhausted.set()

        with tempfile.TemporaryDirectory() as directory:
            funds = BuildFunds(Path(directory) / "合成账本.sqlite", initial_micro_cny=initial)
            async with asyncio.timeout(20):
                result = await BuildGraph(ToolLoop(Planner()), funds=funds).run(run, Worker(), emit, asyncio.Event())
            balance = funds.balance()
            self.assertEqual(balance.reserved_micro_cny, 0)
            self.assertEqual(balance.used_micro_cny, initial + 3 * (3 * 2 + 5 * 8))

        self.assertEqual(result.status, "failed")
        self.assertEqual(sent, [holding, waiting])
        self.assertCountEqual([event.batch for event in events if event.batch_state == "succeeded"], sent)
        self.assertTrue(all(event.agent in ("builder", "extractor") for event in events))

    async def test_exhausted_extractor_retains_failure_when_stage_is_interrupted(self) -> None:
        run = _prepared()
        failed, trigger, peer = batches = tuple(batch.batch_id for batch in run.batches)
        raw = _raw(_steps(batches))
        for halt in (BuildLimitReached("费用"), RuntimeFailure("FORBIDDEN"), None):
            with self.subTest(halt=halt):
                peer_started = asyncio.Event()
                exhausted = asyncio.Event()
                events = _Events()
                stop = asyncio.Event()

                class Worker(_Worker):
                    async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                        await super().execute(stage, stop)
                        if stage.batch == failed:
                            await peer_started.wait()
                            raise RuntimeFailure("INVALID_RESULT")
                        if stage.batch == trigger:
                            await exhausted.wait()
                            if halt is not None:
                                raise halt
                            stop.set()
                        if stage.batch == peer:
                            peer_started.set()
                            await stop.wait()

                async def emit(event: Progress) -> None:
                    await events.emit(event)
                    if event.batch == failed and event.attempt == 2 and event.batch_state == "failed":
                        exhausted.set()

                worker = Worker()
                async with asyncio.timeout(10):
                    result = await BuildGraph(ToolLoop(_Planner(raw))).run(run, worker, emit, stop)
                self.assertEqual(result.status, "cancelled" if halt is None else "failed")
                self.assertEqual([event.batch for event in events if event.batch_state == "succeeded"], [])
                self.assertIn(peer, [event.batch for event in events if event.batch_state == "interrupted"])
                self.assertCountEqual(worker.order, [("extractor", batch, 1) for batch in batches]
                                      + [("extractor", failed, 2)])
                failed_attempts = [event.message for event in events if event.batch_state == "failed"]
                self.assertEqual(result.failures, tuple(failed_attempts[1:]))
                if halt is not None:
                    self.assertIn(str(halt), result.failures[-1])

    async def test_analyzer_retry_success_allows_later_batches_and_organizer(self) -> None:
        run = _prepared()
        batches = tuple(batch.batch_id for batch in run.batches)
        first, middle, last = batches
        worker = _Worker(failures=(("analyzer", middle, 1),))
        events = _Events()
        result = await BuildGraph(ToolLoop(_Planner(_raw(_steps(batches))))).run(
            run, worker, events.emit, asyncio.Event(),
        )

        self.assertEqual(result.status, "candidate")
        self.assertEqual(result.analyzed, (first, last, middle))
        self.assertEqual(result.failures, ())
        self.assertEqual(worker.order, [
            *(("extractor", batch, 1) for batch in batches), ("resolver", None, 1),
            ("analyzer", first, 1), ("analyzer", middle, 1), ("analyzer", last, 1),
            ("analyzer", middle, 2), ("organizer", None, 1),
        ])
        self.assertEqual(worker.calls[-1].analyzed, result.analyzed)
        self.assertEqual(worker.calls[-1].failures, ())
        self.assertEqual([event.batch for event in events if "执行失败" in event.message], [middle])

    async def test_only_exhausted_reviews_are_omitted_and_reported_to_organizer(self) -> None:
        run = _prepared()
        batches = tuple(batch.batch_id for batch in run.batches)
        raw = _raw(_steps(batches))
        for batch in batches:
            with self.subTest(batch=batch):
                failures = (("analyzer", batch, 1), ("analyzer", batch, 2))
                worker = _Worker(failures=failures)
                events = _Events()
                result = await BuildGraph(ToolLoop(_Planner(raw))).run(run, worker, events.emit, asyncio.Event())
                self.assertEqual(result.status, "candidate")
                self.assertEqual(result.analyzed, tuple(item for item in batches if item != batch))
                self.assertEqual(worker.order, [
                    *(("extractor", prior, 1) for prior in batches), ("resolver", None, 1),
                    *(("analyzer", prior, 1) for prior in batches), failures[1], ("organizer", None, 1),
                ])
                self.assertEqual(result.failures, ())
                self.assertEqual(worker.calls[-1].analyzed, result.analyzed)
                self.assertEqual(worker.calls[-1].failures, result.warnings)
                self.assertEqual(len(result.warnings), 1)
                self.assertIn(f"核查批次 {batch}执行失败", result.warnings[0])
                self.assertEqual([event.batch for event in events if "执行失败" in event.message], [batch, batch])

    async def test_no_successful_analyzer_skips_organizer_after_all_retries(self) -> None:
        run = _prepared()
        batches = tuple(batch.batch_id for batch in run.batches)
        failures = tuple(("analyzer", batch, number) for number in (1, 2) for batch in batches)
        worker = _Worker(failures=failures)
        result = await BuildGraph(ToolLoop(_Planner(_raw(_steps(batches))))).run(
            run, worker, _Events().emit, asyncio.Event(),
        )
        self.assertEqual(result.status, "failed")
        self.assertEqual(result.analyzed, ())
        self.assertEqual(result.warnings, ())
        self.assertEqual(len(result.failures), len(batches) + 1)
        for batch in batches:
            self.assertEqual(sum(f"核查批次 {batch}执行失败" in item for item in result.failures), 1)
        self.assertCountEqual([task for task in worker.order if task[0] == "analyzer"], failures)
        self.assertNotIn("organizer", [task[0] for task in worker.order])

    async def test_exhausted_review_does_not_cancel_another_review_still_running(self) -> None:
        run = _prepared()
        batches = tuple(batch.batch_id for batch in run.batches)
        barrier = asyncio.Event()

        class SlowSibling(_Worker):
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                if stage.agent == "analyzer" and stage.batch != batches[0]:
                    await asyncio.wait_for(barrier.wait(), timeout=3)
                try:
                    await super().execute(stage, stop)
                finally:
                    if stage.attempt == 2:
                        barrier.set()

        worker = SlowSibling(failures=(("analyzer", batches[0], 1), ("analyzer", batches[0], 2)))
        result = await BuildGraph(ToolLoop(_Planner(_raw(_steps(batches))))).run(
            run, worker, _Events().emit, asyncio.Event(),
        )
        self.assertEqual(result.status, "candidate")
        self.assertCountEqual(result.analyzed, batches[1:])
        self.assertEqual(worker.calls[-1].agent, "organizer")

    async def test_permission_denial_never_retries_the_same_batch(self) -> None:
        class DeniedWorker(_Worker):
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                await super().execute(stage, stop)
                if stage.agent == denied:
                    raise RuntimeFailure("FORBIDDEN")

        run = _prepared()
        batches = tuple(batch.batch_id for batch in run.batches)
        for denied in ("extractor", "analyzer"):
            with self.subTest(role=denied):
                worker = DeniedWorker()
                result = await BuildGraph(ToolLoop(_Planner(_raw(_steps(batches))))).run(
                    run, worker, _Events().emit, asyncio.Event(),
                )
                self.assertEqual(result.status, "failed")
                self.assertEqual([call for call in worker.order if call[0] == denied],
                                 [(denied, batch, 1) for batch in batches])
                self.assertNotIn("organizer", [call[0] for call in worker.order])
                self.assertIn("授权范围", result.failures[0])

    async def test_legacy_fact_signal_follows_ordinary_analyzer_retry(self) -> None:
        run = _prepared()
        batches = tuple(batch.batch_id for batch in run.batches)
        first, middle, _ = batches
        worker = _Worker(conflict=("analyzer", middle, 1))
        events = _Events()
        result = await BuildGraph(ToolLoop(_Planner(_raw(_steps(batches))))).run(
            run, worker, events.emit, asyncio.Event(),
        )

        self.assertEqual(set(result.analyzed), set(batches))
        self.assertIn(("analyzer", middle, 2), worker.order)
        self.assertIn(("organizer", None, 1), worker.order)
        self.assertFalse(any(e.batch_state == "interrupted" for e in events))

    async def test_global_stage_failures_do_not_retry(self) -> None:
        run = _prepared()
        batches = tuple(batch.batch_id for batch in run.batches)
        raw = _raw(_steps(batches))
        extract_and_resolve = [*(("extractor", batch, 1) for batch in batches), ("resolver", None, 1)]
        for agent in ("resolver", "organizer"):
            with self.subTest(agent=agent):
                worker = _Worker(failures=((agent, None, 1),))
                events = _Events()
                result = await BuildGraph(ToolLoop(_Planner(raw))).run(run, worker, events.emit, asyncio.Event())
                self.assertEqual(result.status, "failed" if agent == "resolver" else "incomplete")
                errors = tuple(e.message for e in events if e.agent == agent and "执行失败" in e.message)
                self.assertEqual(len(errors), 1)
                self.assertEqual(result.failures, errors)
                self.assertEqual(result.warnings, ())
                if agent == "resolver":
                    self.assertEqual(result.analyzed, ())
                    self.assertEqual(worker.order, extract_and_resolve)
                    continue
                self.assertEqual(worker.calls[-1].failures, result.warnings)
                self.assertEqual(result.analyzed, batches)
                self.assertEqual(worker.order, [
                    *extract_and_resolve, *(("analyzer", batch, 1) for batch in batches), ("organizer", None, 1),
                ])

    async def test_cancel_before_dispatch_or_while_result_is_late(self) -> None:
        run = _prepared()
        batches = tuple(batch.batch_id for batch in run.batches)
        for before in (True, False):
            with self.subTest(before=before):
                model = _Planner(_raw(_steps(batches)))
                worker = _Worker(late=("analyzer", batches[0], 1))
                stop = asyncio.Event()
                events = _Events()
                if before:
                    stop.set()
                result = await BuildGraph(ToolLoop(model)).run(run, worker, events.emit, stop)
                self.assertEqual(result.status, "cancelled")
                self.assertEqual(result.analyzed, ())
                self.assertEqual(result.failures, ())
                if before:
                    self.assertEqual(model.requests, [])
                    self.assertEqual(events, [])
                    self.assertEqual(worker.calls, [])
                else:
                    self.assertEqual([e.batch for e in events if e.batch_state == "interrupted"], list(batches))
                    self.assertNotIn("已完成", events[-1].message)

    async def test_cancel_during_start_receipt_records_unstarted_without_dispatch(self) -> None:
        from backend.wiki.application.build_records import recording
        run = _prepared(64)
        model = _Planner(_raw(_steps(tuple(batch.batch_id for batch in run.batches))))
        worker, stop = _Worker(), asyncio.Event()
        kinds: list[str] = []

        async def emit(progress: Progress) -> None:
            if progress.batch_state == "started":
                stop.set()

        with recording(lambda kind, data: kinds.append(kind)):
            result = await BuildGraph(ToolLoop(model)).run(run, worker, emit, stop)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(worker.calls, [])
        self.assertNotIn("实际派发", kinds)
        self.assertIn("派发前中断", kinds)
        self.assertEqual(kinds.count("未启动"), 4)

    async def test_cancel_during_plan_persistence_does_not_dispatch(self) -> None:
        run = _prepared()
        raw = _raw(_steps(tuple(batch.batch_id for batch in run.batches)))
        worker = _Worker()
        stop = asyncio.Event()

        async def emit(progress: Progress) -> None:
            if progress.plan is not None:
                stop.set()

        result = await BuildGraph(ToolLoop(_Planner(raw))).run(run, worker, emit, stop)
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(worker.calls, [])

    async def test_event_sink_failure_propagates_without_rescheduling(self) -> None:
        run = _prepared()
        raw = _raw(_steps(tuple(batch.batch_id for batch in run.batches)))
        for store_plan in (True, False):
            with self.subTest(store_plan=store_plan):
                async def emit(progress: Progress) -> None:
                    if (store_plan and progress.plan is not None) or (not store_plan and "已完成" in progress.message):
                        raise OSError("合成持久化失败")

                worker = _Worker()
                with self.assertRaisesRegex(OSError, "合成持久化失败"):
                    await BuildGraph(ToolLoop(_Planner(raw))).run(run, worker, emit, asyncio.Event())
                self.assertEqual(len(worker.calls), 0 if store_plan else len(run.batches))
