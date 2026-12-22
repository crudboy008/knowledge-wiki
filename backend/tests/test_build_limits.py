"""离线验证累计预算跨越规划、图节点和补跑。"""

import asyncio
import json
import tempfile
import unittest
from collections.abc import AsyncIterator, Awaitable, Callable
from pathlib import Path
from unittest.mock import patch

import httpx

from backend.tests.test_build_graph import _Events, _prepared, _raw, _steps
from backend.tests.test_runtime import FilesFixture, ScriptedModel
from backend.wiki.application.build_ports import StageTask
from backend.wiki.domain.build_usage import BuildUsage
from backend.wiki.domain.materials import PreparedRun
from backend.wiki.runtime.build_funds import BUILD_COST_LIMIT_MICRO_CNY, BuildFunds
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.files import FileTools, RuntimeContext
from backend.wiki.runtime.gateway import ApplicationModel
from backend.wiki.main import _build_worker_loop
from backend.wiki.runtime.limits import MAX_INPUT_TOKENS, BuildLimits, BuildMeter, current_meter
from backend.wiki.runtime.loop import Budget, ToolLoop
from backend.wiki.runtime.protocol import (
    EFFORT, MODEL, BatchQuota, ModelReply, ModelRequest, RuntimeFailure, ToolCall, Usage, request_bytes,
)

_USAGE = Usage(input_tokens=2, output_tokens=1)


class WorkerRequestTests(unittest.IsolatedAsyncioTestCase):
    async def test_resolution_history_can_pass_previous_byte_limit_but_never_overrun_allowance(self) -> None:
        first = ModelReply(reasoning_content="历史上下文" * 10_000, calls=(ToolCall("list", "list_docs", "{}"),))
        done = ModelReply(calls=(ToolCall("ok", "finish", json.dumps({"result": {
            "resolved": [], "unresolvable": [], "still_open": [],
        }})),))
        with tempfile.TemporaryDirectory() as temp:
            files = FilesFixture(temp)
            model = ScriptedModel(first, done)
            await _build_worker_loop(model).run_tools(files.tools("resolver"), system="角色", task="{}")
            enlarged = model.requests[1]
            self.assertGreater(request_bytes(enlarged), 128 * 1024)
            self.assertTrue(ToolLoop(model).fits_context(enlarged))
            self.assertTrue(_build_worker_loop(model).fits_context(enlarged))
            larger = ScriptedModel(ModelReply(reasoning_content="大" * 160_000, calls=first.calls), done)
            await _build_worker_loop(larger).run_tools(files.tools("resolver"), system="角色", task="{}")
            self.assertEqual(len(larger.requests), 2)
            self.assertEqual(larger.requests[-1].messages[-2]["reasoning_content"], "大" * 160_000)

    def test_unverified_tokenizer_reserves_for_fees_without_rejecting_by_size(self) -> None:
        model = ScriptedModel()
        for size in (1, 480_000, 1_200_000):
            request = ModelRequest("resolver", ({"role": "user", "content": "a" * size},))
            self.assertTrue(_build_worker_loop(model).fits_context(request))
            self.assertTrue(ToolLoop(model).fits_context(request))
            reservation = BuildMeter(BuildLimits()).reserve(request)
            self.assertEqual((reservation.input_tokens, reservation.output_tokens), (MAX_INPUT_TOKENS, 65_536))


class _Planner:
    def __init__(self, run: PreparedRun) -> None:
        ids = tuple(batch.batch_id for batch in run.batches)
        self.plan = _raw(_steps(ids))  # 仅按合成材料对应的批次返回规划。
        self.meters: list[BuildMeter] = []  # 实际发送时可见的构建计量。
        self.requests: list[ModelRequest] = []  # 仅保存合成模型收到的请求。

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        meter = current_meter()
        assert meter is not None
        self.meters.append(meter)
        self.requests.append(request)
        yield ModelReply(content=self.plan, usage=_USAGE)


def _charge(stage: StageTask, usage: Usage = _USAGE) -> BuildMeter:
    # 模拟节点内真实工具循环的预留和结算入口，无模型或工具外部调用。
    meter = current_meter()
    assert meter is not None
    reservation = meter.reserve(ModelRequest(stage.agent, ()))
    meter.record_send(reservation)
    meter.settle(reservation, usage)
    meter.checkpoint()
    return meter


class _Worker:
    def __init__(
        self, behavior: Callable[[StageTask, asyncio.Event], Awaitable[None]] | None = None,
    ) -> None:
        self.behavior = behavior  # 模拟阶段的失败、额外用量或取消。
        self.calls: list[tuple[str, str | None, int]] = []  # 实际执行的角色、批次和尝试号。
        self.meters: list[BuildMeter] = []  # 节点实际继承的构建计量对象。

    async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
        self.calls.append((stage.agent, stage.batch, stage.attempt))
        self.meters.append(_charge(stage))
        if self.behavior is not None:
            await self.behavior(stage, stop)


class BuildLimitsTests(unittest.IsolatedAsyncioTestCase):
    async def test_graph_retry_charges_only_dispatched_requests_and_settles_truncation(self) -> None:
        run = _prepared(64)
        graph = BuildGraph(ToolLoop(_Planner(run)))
        for bank_eval, output_tokens, status in (
            (False, 2, "candidate"), (False, 65_536, "failed"),
            (True, 2, "candidate"), (True, 65_536, "failed"),
        ):
            with (self.subTest(bank_eval=bank_eval, output_tokens=output_tokens),
                  patch("backend.wiki.runtime.gateway.BANK_EVAL", bank_eval),
                  patch("backend.wiki.runtime.protocol.BANK_EVAL", bank_eval),
                  patch("backend.wiki.runtime.gateway._settings", return_value={"extractor": EFFORT})):
                efforts = 0
                sent = 0
                attempts: list[int] = []
                usage: list[BuildUsage] = []
                quota = BatchQuota(requests_left=1)

                async def check_effort() -> frozenset[str]:
                    nonlocal efforts
                    efforts += 1
                    return frozenset({"low"} if efforts == 1 else {"high"})

                async def handle(request: httpx.Request) -> httpx.Response:
                    nonlocal sent
                    sent += 1
                    body = json.loads(request.content)
                    self.assertNotIn("max_tokens", body)
                    if bank_eval:
                        self.assertEqual(body["reasoning_effort"], EFFORT)
                    else:
                        self.assertNotIn("reasoning_effort", body)
                    message = {"role": "assistant", "tool_calls": [{
                        "id": "done", "type": "function", "function": {
                            "name": "finish", "arguments": '{"result":{"fragments":[],"pages":[],"issues":[]}}',
                        },
                    }]}
                    return httpx.Response(200, json={"model": MODEL, "choices": [{"message": message,
                        "finish_reason": "length" if output_tokens == 65_536 else "tool_calls"}], "usage": {
                        "prompt_tokens": 5500, "completion_tokens": output_tokens,
                    }})

                loop = ToolLoop(ApplicationModel(stream=False, api_key="synthetic-offline",
                                                 transport=httpx.MockTransport(handle), efforts=check_effort))

                class Worker:
                    async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                        if stage.agent == "extractor":
                            attempts.append(stage.attempt)
                            files = FileTools(RuntimeContext(stage.agent, run.run_id, True, stage.batch))
                            await loop.run_tools(files, system="提取", task="合成资料", stop=stop, batch_quota=quota)

                events = _Events()
                result = await graph.run(run, Worker(), events.emit, asyncio.Event(), finish_usage=usage.append)
                self.assertEqual(result.status, status, result.failures)
                self.assertEqual(attempts, [1, 2] if bank_eval or status == "failed" else [1])
                self.assertEqual((efforts, sent, quota.requests_left), (2 if bank_eval else 0, 1, 0))
                self.assertEqual(sum(row.requests for row in usage[0].roles), 2)
                extractor = usage[0].roles[1]
                self.assertEqual((extractor.requests, extractor.input_tokens, extractor.output_tokens,
                                  extractor.estimated_tokens), (1, 5500, output_tokens, 0))
                self.assertEqual(usage[0].cost_reserved_micro_cny, 0)
                if status == "failed":
                    failures = [event.message for event in events if event.batch_state == "failed"]
                    self.assertEqual(len(failures), 2)
                    self.assertIn("模型达到长度限制，输出被截断", failures[1 if bank_eval else 0])
                    self.assertEqual(result.failures[-1], failures[-1])

    def test_usage_snapshot_counts_partial_reply_zero_and_pending_reservation(self) -> None:
        meter = BuildMeter(BuildLimits(requests=13, tokens=2_200_000, seconds=8.25))
        builder = meter.reserve(ModelRequest("builder", ()))
        meter.record_send(builder)
        meter.settle(builder, Usage(101, 19, 7))
        extractor = meter.reserve(ModelRequest("extractor", ()))
        meter.record_send(extractor)
        meter.settle(extractor, Usage(input_tokens=200))
        meter.record_wait(extractor, 0.025)
        snapshot = meter.snapshot()
        self.assertEqual((snapshot.request_limit, snapshot.token_limit, snapshot.time_limit_ms), (13, 2_200_000, 8250))
        self.assertEqual(meter.reported, 320)
        self.assertEqual(meter.estimated, 65_536)
        self.assertEqual(sum(role.reported_requests for role in snapshot.roles), 1)
        self.assertEqual(sum(role.requests for role in snapshot.roles), 2)
        self.assertEqual(sum(role.estimated_tokens for role in snapshot.roles), 65_536)
        self.assertEqual(snapshot.cost_limit_micro_cny, 20_000_000)
        self.assertEqual(snapshot.cost_used_micro_cny, (101 + 200) * 2 + 19 * 8)
        self.assertEqual(snapshot.cost_reserved_micro_cny, 65_536 * 8)
        self.assertEqual(snapshot.roles[0].reasoning_tokens, 7)
        self.assertEqual(snapshot.roles[1].elapsed_ms, 25)
        self.assertEqual(snapshot.roles[1].input_tokens, 200)
        self.assertIsNone(snapshot.roles[1].output_tokens)
        self.assertIsNone(snapshot.roles[1].reasoning_tokens)

        pending = meter.reserve(ModelRequest("extractor", ()))
        meter.record_send(pending)
        analyzer = meter.reserve(ModelRequest("analyzer", ()))
        meter.record_send(analyzer)
        meter.settle(analyzer, Usage(0, 0, 0))
        updated = meter.snapshot_after_request()
        assert updated is not None
        self.assertIsNone(meter.snapshot_after_request())
        self.assertEqual(updated.roles[1].requests, 2)
        self.assertEqual(updated.roles[1].estimated_tokens, 65_536 + pending.input_tokens + pending.output_tokens)
        self.assertEqual(updated.roles[3].reported_requests, 1)
        self.assertEqual((updated.roles[3].input_tokens, updated.roles[3].output_tokens,
                          updated.roles[3].reasoning_tokens), (0, 0, 0))
        self.assertIsNone(updated.roles[2].input_tokens)
        self.assertIsNone(updated.roles[2].output_tokens)
        self.assertIsNone(updated.roles[2].reasoning_tokens)
        self.assertEqual((updated.roles[2].requests, updated.roles[2].reported_requests,
                          updated.roles[2].estimated_tokens, updated.roles[2].elapsed_ms), (0, 0, 0, 0))

    async def test_retry_requires_previous_transport_to_exit(self) -> None:
        run = _prepared(64)
        for stalled in (False, True):
            with self.subTest(stalled=stalled), tempfile.TemporaryDirectory() as tmp:
                fixture = FilesFixture(tmp)
                closed, release = asyncio.Event(), asyncio.Event()

                class DelayedClose:
                    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                        try:
                            await asyncio.Event().wait()
                            yield ModelReply(content="不会发送")
                        finally:
                            if stalled:
                                await release.wait()
                            else:
                                await asyncio.sleep(0)
                            closed.set()

                async def attempt(stage: StageTask, stop: asyncio.Event) -> None:
                    if stage.agent == "extractor" and stage.attempt == 1:
                        await ToolLoop(DelayedClose(), budget=Budget(attempt_timeout=0.06)).run_tools(
                            fixture.tools("extractor"), system="提取", task="合成测试", stop=stop)
                    else:
                        self.assertTrue(closed.is_set())

                worker = _Worker(attempt)
                try:
                    with patch("backend.wiki.runtime.limits._CLOSE_SECONDS", 0.1):
                        result = await BuildGraph(ToolLoop(_Planner(run))).run(
                            run, worker, _Events().emit, asyncio.Event())
                    if stalled:
                        self.assertEqual(result.status, "failed")
                        self.assertIn("收尾时限", result.failures[-1])
                        self.assertEqual(len(worker.calls), 1)
                    else:
                        self.assertEqual(result.status, "candidate")
                        self.assertEqual([n for role, _, n in worker.calls if role == "extractor"], [1, 2])
                finally:
                    release.set()
                    await asyncio.wait_for(closed.wait(), timeout=1)

    async def test_request_budget_blocks_retry_and_later_batches_and_retains_errors(self) -> None:
        run = _prepared()
        first, second, _ = (batch.batch_id for batch in run.batches)

        async def behavior(stage: StageTask, stop: asyncio.Event) -> None:
            if stage.agent == "analyzer" and stage.batch == second:
                if stage.attempt == 1:
                    raise RuntimeFailure("BUDGET_EXHAUSTED")
                _charge(stage)

        for cap, last_attempt in ((7, 1), (8, 1), (9, 2)):
            with self.subTest(cap=cap):
                planner, worker, events = _Planner(run), _Worker(behavior), _Events()
                graph = BuildGraph(ToolLoop(planner), limits=BuildLimits(requests=cap))
                usage: list[BuildUsage] = []
                with self.assertLogs("backend.wiki.runtime.build_graph", level="INFO") as logs:
                    result = await graph.run(run, worker, events.emit, asyncio.Event(), finish_usage=usage.append)
                self.assertEqual(result.status, "incomplete")
                self.assertIn(first, result.analyzed)
                self.assertNotIn(second, result.analyzed)
                self.assertEqual(len(result.failures), 2 if last_attempt == 1 else 1)
                if last_attempt == 1:
                    self.assertIn("本次尝试已达到预算上限", result.failures[0])
                self.assertIn("整次构建的请求次数预算已耗尽", result.failures[-1])
                self.assertIn(result.failures[-1], [event.message for event in events])
                self.assertEqual([n for a, b, n in worker.calls if (a, b) == ("analyzer", second)],
                                 list(range(1, last_attempt + 1)))
                self.assertFalse(any(a == "organizer" for a, _, _ in worker.calls))
                self.assertEqual(planner.meters[0].requests, cap)
                self.assertTrue(all(meter is planner.meters[0] for meter in worker.meters))
                self.assertIn(f"构建累计请求 {cap}/{cap}", logs.output[-1])
                self.assertEqual(len(usage), 1)
                snapshot = usage[0]
                self.assertEqual(snapshot.roles[0].requests, 1)
                self.assertEqual(snapshot.roles[1].requests, 3)
                self.assertEqual(snapshot.roles[3].requests, cap - 5)
                self.assertEqual(sum(row.requests for row in snapshot.roles), planner.meters[0].requests)
                self.assertEqual(sum((row.input_tokens or 0) + (row.output_tokens or 0)
                                     for row in snapshot.roles), planner.meters[0].reported)

    async def test_partial_failures_charge_only_actual_attempts_including_organizer(self) -> None:
        run = _prepared()
        second = run.batches[1].batch_id
        for agent, batch, counts in (("resolver", None, (1, 3, 1, 0, 0)), ("analyzer", second, (1, 3, 1, 4, 1))):
            with self.subTest(agent=agent):
                async def behavior(stage: StageTask, stop: asyncio.Event) -> None:
                    if stage.agent == agent and stage.batch == batch:
                        raise RuntimeFailure("INVALID_RESULT")

                events = _Events()
                usage: list[BuildUsage] = []
                result = await BuildGraph(ToolLoop(_Planner(run))).run(
                    run, _Worker(behavior), events.emit, asyncio.Event(), finish_usage=usage.append,
                )
                failures = [e.message for e in events if (e.agent, e.batch) == (agent, batch) and "执行失败" in e.message]
                if agent == "resolver":
                    self.assertEqual(result.status, "failed")
                    self.assertTrue(result.failures)
                    self.assertFalse(any(e.agent in ("analyzer", "organizer") for e in events))
                else:
                    self.assertEqual(result.status, "candidate")
                    self.assertEqual(result.failures, ())
                    self.assertEqual(result.warnings, (failures[-1],))
                    self.assertEqual(events[-1].agent, "organizer")
                self.assertEqual(len(usage), 1)
                self.assertEqual(tuple(row.requests for row in usage[0].roles), counts)
                event_usage = events[-1].usage
                assert event_usage is not None
                self.assertEqual(event_usage.roles, usage[0].roles)

    async def test_role_limit_retry_preserves_global_usage_and_each_run_gets_a_fresh_meter(self) -> None:
        run = _prepared(64)
        planner = _Planner(run)

        async def behavior(stage: StageTask, stop: asyncio.Event) -> None:
            if stage.agent == "extractor" and stage.attempt == 1:
                raise RuntimeFailure("BUDGET_EXHAUSTED")

        graph = BuildGraph(ToolLoop(planner), limits=BuildLimits(requests=6))
        for _ in range(2):
            worker = _Worker(behavior)
            result = await graph.run(run, worker, _Events().emit, asyncio.Event())
            self.assertEqual(result.status, "candidate")
            self.assertEqual(result.failures, ())
            self.assertEqual([call[2] for call in worker.calls if call[0] == "extractor"], [1, 2])
            self.assertEqual(worker.meters[-1].requests, 6)
            self.assertEqual(worker.meters[-1].tokens, 18)
            self.assertIsNone(current_meter())
        self.assertIsNot(planner.meters[0], planner.meters[1])

    async def test_final_response_may_exhaust_but_may_not_exceed_token_budget(self) -> None:
        run = _prepared(64)
        for excess in (0, 1):
            with self.subTest(excess=excess):
                async def behavior(stage: StageTask, stop: asyncio.Event) -> None:
                    if stage.agent == "organizer":
                        _charge(stage, Usage(input_tokens=1_089_980, output_tokens=5 + excess, reasoning_tokens=4))

                planner, worker = _Planner(run), _Worker(behavior)
                graph = BuildGraph(ToolLoop(planner), limits=BuildLimits(requests=6, tokens=1_090_000))
                usage: list[BuildUsage] = []
                result = await graph.run(run, worker, _Events().emit, asyncio.Event(), finish_usage=usage.append)
                self.assertEqual(planner.meters[0].tokens, 1_090_000 + excess)
                self.assertEqual(usage[0].roles[-1].input_tokens, 1_089_982)
                self.assertEqual(usage[0].roles[-1].output_tokens, 6 + excess)
                self.assertIsNone(usage[0].roles[-1].reasoning_tokens)
                if excess:
                    self.assertEqual(result.status, "incomplete")
                    self.assertIn("整次构建的词元预算已耗尽", result.failures[0])
                else:
                    self.assertEqual(result.status, "candidate")
                    self.assertEqual(result.failures, ())

    async def test_total_deadline_cancels_awaiting_node_without_retry(self) -> None:
        run = _prepared(64)
        released = asyncio.Event()

        async def behavior(stage: StageTask, stop: asyncio.Event) -> None:
            try:
                await asyncio.Event().wait()
            finally:
                released.set()

        worker, events = _Worker(behavior), _Events()
        graph = BuildGraph(ToolLoop(_Planner(run)), limits=BuildLimits(seconds=1.0))
        result = await asyncio.wait_for(graph.run(run, worker, events.emit, asyncio.Event()), timeout=4.0)
        self.assertTrue(released.is_set())
        self.assertEqual(worker.calls, [("extractor", run.batches[0].batch_id, 1)])
        self.assertEqual(result.status, "failed")
        self.assertIn("整次构建的时间预算已耗尽", result.failures[0])
        self.assertEqual(events[-1].message, result.failures[0])

    async def test_stop_takes_priority_over_an_exhausted_budget(self) -> None:
        run = _prepared(64)

        async def behavior(stage: StageTask, stop: asyncio.Event) -> None:
            stop.set()
            _charge(stage)

        worker, events = _Worker(behavior), _Events()
        graph = BuildGraph(ToolLoop(_Planner(run)), limits=BuildLimits(requests=2))
        result = await graph.run(run, worker, events.emit, asyncio.Event())
        self.assertEqual(worker.calls, [("extractor", run.batches[0].batch_id, 1)])
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(result.failures, ())
        self.assertNotIn("预算已耗尽", repr(events))

    async def test_default_graph_passes_previous_request_and_token_limits(self) -> None:
        run = _prepared(64)

        async def behavior(stage: StageTask, stop: asyncio.Event) -> None:
            if stage.agent == "extractor":
                for _ in range(50):
                    _charge(stage, Usage(input_tokens=9_000, output_tokens=100))

        planner, worker, events = _Planner(run), _Worker(behavior), _Events()
        usage: list[BuildUsage] = []
        graph = BuildGraph(ToolLoop(planner))
        result = await graph.run(run, worker, events.emit, asyncio.Event(), finish_usage=usage.append)
        self.assertEqual(result.status, "candidate")
        self.assertGreater(planner.meters[0].requests, 48)
        self.assertGreater(planner.meters[0].tokens, 320_000)
        self.assertEqual((usage[0].request_limit, usage[0].token_limit), (None, None))
        self.assertEqual(usage[0].time_limit_ms, 210 * 60 * 1000)
        self.assertEqual(usage[0].cost_used_micro_cny, 50 * (9_000 * 2 + 100 * 8) + 5 * 12)
        self.assertEqual(usage[0].cost_reserved_micro_cny, 0)
        self.assertIsNone(planner.requests[0].max_tokens)

    async def test_historical_cost_insufficient_for_full_output_blocks_planning_without_send(self) -> None:
        run = _prepared(64)
        planner, worker, events = _Planner(run), _Worker(), _Events()
        usage: list[BuildUsage] = []
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "账本.sqlite"
            historical = BUILD_COST_LIMIT_MICRO_CNY - 500_000
            BuildFunds(path, initial_micro_cny=historical)
            graph = BuildGraph(ToolLoop(planner), funds=BuildFunds(path))
            result = await graph.run(run, worker, events.emit, asyncio.Event(), finish_usage=usage.append)
        self.assertEqual(result.status, "failed")
        self.assertIn("累计构建费用预算不足", result.failures[0])
        self.assertEqual(planner.requests, [])
        self.assertEqual(worker.calls, [])
        self.assertEqual(sum(role.requests for role in usage[0].roles), 0)
        self.assertEqual(usage[0].cost_used_micro_cny, historical)
        self.assertEqual(usage[0].cost_reserved_micro_cny, 0)

    async def test_cost_exhaustion_in_stage_does_not_retry_or_run_later_nodes(self) -> None:
        run = _prepared(64)
        planner = _Planner(run)
        events = _Events()
        usage: list[BuildUsage] = []

        class Unreported:
            def __init__(self) -> None:
                self.requests: list[ModelRequest] = []  # 只有实际发送才到达此模拟传输。

            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                self.requests.append(request)
                yield ModelReply(calls=(ToolCall("catalog", "list_pages", "{}"),))

        model = Unreported()
        worker_loop = ToolLoop(model)
        calls: list[tuple[str, int]] = []

        class Worker:
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                calls.append((stage.agent, stage.attempt))
                files = FileTools(RuntimeContext(stage.agent, run.run_id, True, stage.batch))
                await worker_loop.run_tools(files, system="提取", task="合成资料", stop=stop)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "账本.sqlite"
            historical = BUILD_COST_LIMIT_MICRO_CNY - 2_650_000
            graph = BuildGraph(ToolLoop(planner), funds=BuildFunds(path, initial_micro_cny=historical))
            result = await graph.run(run, Worker(), events.emit, asyncio.Event(), finish_usage=usage.append)
            balance = BuildFunds(path).balance()
        self.assertEqual(result.status, "failed")
        self.assertIn("累计构建费用预算不足", result.failures[-1])
        self.assertEqual(calls, [("extractor", 1)])
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(usage[0].roles[1].requests, 1)
        sent_request = model.requests[0]
        self.assertIsNone(sent_request.max_tokens)
        self.assertEqual(balance.reserved_micro_cny, MAX_INPUT_TOKENS * 2 + 65_536 * 8)
        self.assertEqual(balance.used_micro_cny, historical + 12)

    async def test_user_cancel_after_model_send_persists_hold_without_receipt(self) -> None:
        run = _prepared(64)
        stop = asyncio.Event()
        requests: list[ModelRequest] = []

        class CancelAfterSend:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                requests.append(request)
                stop.set()
                await asyncio.sleep(2)
                yield ModelReply(usage=Usage(1, 1))

        usage: list[BuildUsage] = []
        worker = _Worker()
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "账本.sqlite"
            graph = BuildGraph(ToolLoop(CancelAfterSend()), funds=BuildFunds(path))
            result = await graph.run(run, worker, _Events().emit, stop, finish_usage=usage.append)
            balance = BuildFunds(path).balance()
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(worker.calls, [])
        self.assertEqual(len(requests), 1)
        self.assertEqual(usage[0].roles[0].requests, 1)
        self.assertEqual(balance.used_micro_cny, 0)
        self.assertEqual(balance.reserved_micro_cny, MAX_INPUT_TOKENS * 2 + 65_536 * 8)

    def test_manifest_checks_request_lower_bound_after_planning_size(self) -> None:
        run = _prepared()
        model = _Planner(run)
        loop = ToolLoop(model)
        BuildGraph(loop, limits=BuildLimits(requests=8)).check_manifest(run)
        limits = BuildLimits(requests=7)
        with self.assertRaisesRegex(ValueError, "至少需要 8 次模型请求"):
            BuildGraph(loop, limits=limits).check_manifest(run)
        tiny_context = ToolLoop(model, budget=Budget(context_bytes=1))
        with self.assertRaisesRegex(ValueError, "完整规划清单超出模型请求字节上限"):
            BuildGraph(tiny_context, limits=limits).check_manifest(run)
        self.assertEqual(model.requests, [])
