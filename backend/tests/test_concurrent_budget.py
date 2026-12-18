"""用合成传输与独立账本核对并发构建的发送、收尾和结算。"""

import asyncio
import json
import tempfile
import unittest
from collections.abc import AsyncIterator, Callable
from pathlib import Path
from unittest.mock import patch

import httpx

from backend.tests.test_build_graph import _Events, _prepared, _raw, _steps
from backend.tests.test_runtime import FilesFixture
from backend.tests.test_runtime_gateway import _Frames, _TEST_KEY, _end, _frame, _high, _usage_frame
from backend.wiki.application.build_ports import StageTask
from backend.wiki.application.build_records import recording
from backend.wiki.domain.build_usage import BuildUsage
from backend.wiki.model_route import OFFICIAL_MODEL
from backend.wiki.runtime.build_funds import BUILD_COST_LIMIT_MICRO_CNY, BuildFunds
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.files import FileTools, RuntimeContext
from backend.wiki.runtime.gateway import ApplicationModel
from backend.wiki.runtime.limits import MAX_INPUT_TOKENS, BuildLimitReached, BuildLimits, BuildMeter, Reservation, build_scope
from backend.wiki.runtime.loop import Budget, ToolLoop
from backend.wiki.runtime.protocol import ROLES, ModelReply, ModelRequest, RuntimeFailure, ToolCall, Usage


_WAIT = 5  # 等待合成信号的测试保护，单位秒。
_HOLD = MAX_INPUT_TOKENS * 2 + 65_536 * 8  # 单次完整输入和默认输出的预留，微元。
_USAGE = Usage(3, 5, 2)  # 合成回执的输入、输出及其中推理的词元数。
_COST = 3 * 2 + 5 * 8  # 按回执计算的请求费用，微元。
_TOOL_REPLY = ModelReply(calls=(ToolCall("合成工具编号", "list_pages", "{}"),), usage=_USAGE)


class ConcurrentBudgetTests(unittest.IsolatedAsyncioTestCase):
    async def test_second_request_waits_for_first_settlement_then_sends(self) -> None:
        first_sent = asyncio.Event()
        first_replied = asyncio.Event()
        second_reached_budget_check = asyncio.Event()
        requests: list[str] = []
        context = RuntimeContext("builder", "v01", True)
        history = BUILD_COST_LIMIT_MICRO_CNY - _HOLD - _COST

        class Meter(BuildMeter):
            async def wait_for_funds(self, reservation: Reservation, stop: asyncio.Event | None) -> None:
                if reservation.request.messages[-1]["content"] == "第二批":
                    second_reached_budget_check.set()
                await super().wait_for_funds(reservation, stop)

        class Transport:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                batch = str(request.messages[-1]["content"])
                requests.append(batch)
                if batch == "第一批":
                    first_sent.set()
                    await first_replied.wait()
                yield ModelReply(content=batch, usage=_USAGE)

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "合成费用.sqlite"
            funds = BuildFunds(path, initial_micro_cny=history)
            meter = Meter(BuildLimits(), funds=funds)
            loop = ToolLoop(Transport())

            # 两次持久预留和结算均须同步落盘。保护测试免于死锁，不以磁盘快慢判定并发顺序。
            async with asyncio.timeout(30), asyncio.TaskGroup() as group:
                with build_scope(meter):
                    first = group.create_task(loop.generate(context, system="规划", task="第一批"))
                    await first_sent.wait()
                    second = group.create_task(loop.generate(context, system="规划", task="第二批"))
                    await second_reached_budget_check.wait()
                    self.assertEqual(requests, ["第一批"])
                    self.assertFalse(second.done())
                    self.assertEqual(funds.balance().reserved_micro_cny, _HOLD)
                    first_replied.set()

            self.assertEqual((first.result().text, second.result().text), ("第一批", "第二批"))
            self.assertEqual(requests, ["第一批", "第二批"])
            balance = BuildFunds(path).balance()
            self.assertEqual((balance.used_micro_cny, balance.reserved_micro_cny), (history + 2 * _COST, 0))
            self.assertEqual((meter.requests, meter.reported, meter.estimated), (2, 16, 0))

    async def test_cancelled_send_without_receipt_keeps_hold_after_reopen(self) -> None:
        stop = asyncio.Event()
        requests: list[ModelRequest] = []

        class Transport:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                requests.append(request)
                stop.set()
                await asyncio.Event().wait()
                yield _TOOL_REPLY

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "合成费用.sqlite"
            meter = BuildMeter(BuildLimits(), funds=BuildFunds(path))
            files = FilesFixture(directory).tools("extractor")
            with build_scope(meter), patch.object(FileTools, "execute") as execute:
                with self.assertRaises(RuntimeFailure) as cancelled:
                    await asyncio.wait_for(ToolLoop(Transport()).run_tools(
                        files, system="提取", task="取消合成请求", stop=stop,
                    ), timeout=_WAIT)
                await meter.drain()
                execute.assert_not_called()

            self.assertEqual(cancelled.exception.code, "CANCELLED")
            self.assertEqual(len(requests), 1)
            balance = BuildFunds(path).balance()
            self.assertEqual((balance.used_micro_cny, balance.reserved_micro_cny), (0, _HOLD))
            self.assertEqual((meter.requests, meter.reported, meter.estimated), (1, 0, MAX_INPUT_TOKENS + 65_536))

    async def test_complete_reply_after_cancellation_settles_once_without_running_tools(self) -> None:
        stop = asyncio.Event()
        release_reply = asyncio.Event()
        records: list[str] = []
        requests: list[ModelRequest] = []

        class Transport:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                requests.append(request)
                stop.set()
                try:
                    await asyncio.Event().wait()
                except asyncio.CancelledError:
                    await release_reply.wait()
                yield _TOOL_REPLY

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "合成费用.sqlite"
            funds = BuildFunds(path)
            meter = BuildMeter(BuildLimits(), funds=funds)
            files = FilesFixture(directory).tools("extractor")
            with (build_scope(meter), recording(lambda kind, details: records.append(kind)),
                  patch.object(FileTools, "execute") as execute):
                try:
                    with self.assertRaises(RuntimeFailure) as cancelled:
                        await asyncio.wait_for(ToolLoop(Transport()).run_tools(
                            files, system="提取", task="迟到回执合成测试", stop=stop,
                        ), timeout=_WAIT)
                    self.assertEqual(cancelled.exception.code, "CANCELLED")
                    self.assertEqual(funds.balance().reserved_micro_cny, _HOLD)
                finally:
                    release_reply.set()
                    await meter.drain()
                execute.assert_not_called()

            self.assertEqual(len(requests), 1)
            self.assertEqual(records.count("回执计量"), 1)
            balance = BuildFunds(path).balance()
            self.assertEqual((balance.used_micro_cny, balance.reserved_micro_cny), (_COST, 0))
            self.assertEqual((meter.requests, meter.reported, meter.estimated), (1, 8, 0))

    async def test_cancel_while_closing_model_iterator_keeps_complete_receipt(self) -> None:
        stop = asyncio.Event()

        class Transport:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                try:
                    yield _TOOL_REPLY
                finally:
                    stop.set()
                    await asyncio.Event().wait()

        meter = BuildMeter(BuildLimits())
        files = FileTools(RuntimeContext("extractor", "v01", True, "b01"))
        with build_scope(meter), patch.object(FileTools, "execute") as execute:
            with self.assertRaises(RuntimeFailure) as cancelled:
                await asyncio.wait_for(ToolLoop(Transport()).run_tools(
                    files, system="提取", task="关闭迭代器时取消", stop=stop,
                ), timeout=_WAIT)
            await meter.drain()
            execute.assert_not_called()

        self.assertEqual(cancelled.exception.code, "CANCELLED")
        self.assertEqual((meter.requests, meter.reported, meter.estimated), (1, 8, 0))

    async def test_cancel_while_closing_http_response_keeps_validated_receipt(self) -> None:
        stop = asyncio.Event()

        class ClosingStream(_Frames):
            async def aclose(self) -> None:
                self.closed.set()
                stop.set()
                await asyncio.Event().wait()

        call = {"index": 0, "id": "late", "type": "function", "function": {"name": "list_pages", "arguments": "{}"}}
        stream = ClosingStream((
            _frame(role="assistant", tool_calls=[call]), _usage_frame(prompt_tokens=3, completion_tokens=5),
            _end("tool_calls"),
        ))

        async def handle(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=stream)

        with tempfile.TemporaryDirectory() as directory, patch(
            "backend.wiki.runtime.gateway.MODEL", OFFICIAL_MODEL,
        ), patch("backend.wiki.runtime.protocol.MODEL", OFFICIAL_MODEL):
            config = Path(directory) / "合成路由.yaml"
            config.write_text(json.dumps({
                "model": OFFICIAL_MODEL, "roles": {role: {"reasoning_effort": "high"} for role in ROLES},
            }), encoding="utf-8")
            model = ApplicationModel(api_key=_TEST_KEY, config_path=config, transport=httpx.MockTransport(handle),
                                     stream=True, efforts=_high)
            meter = BuildMeter(BuildLimits())
            files = FileTools(RuntimeContext("extractor", "v01", True, "b01"))
            with build_scope(meter), patch.object(FileTools, "execute") as execute:
                with self.assertRaises(RuntimeFailure) as cancelled:
                    await asyncio.wait_for(ToolLoop(model).run_tools(
                        files, system="提取", task="关闭响应时取消", stop=stop,
                    ), timeout=_WAIT)
                await meter.drain()
                execute.assert_not_called()

        self.assertEqual(cancelled.exception.code, "CANCELLED")
        self.assertTrue(stream.closed.is_set())
        self.assertEqual((meter.requests, meter.reported, meter.estimated), (1, 8, 0))

    async def test_late_settlement_survives_archive_failure_and_releases_waiter(self) -> None:
        context = RuntimeContext("builder", "v01", True)
        history = BUILD_COST_LIMIT_MICRO_CNY - _HOLD
        loop = asyncio.get_running_loop()
        previous_handler = loop.get_exception_handler()
        errors: list[object] = []

        def archive(kind: str, details: dict[str, object]) -> None:
            if kind == "回执计量":
                raise OSError("合成档案不可写")

        async def reply() -> ModelReply:
            return ModelReply(content="在途请求完成", usage=_USAGE)

        class NoTransport:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                raise AssertionError("结算后余额不足，禁止发送")
                yield ModelReply()

        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "合成费用.sqlite"
            meter = BuildMeter(BuildLimits(), funds=BuildFunds(path, initial_micro_cny=history))
            loop.set_exception_handler(lambda event_loop, info: errors.append(info.get("exception")))
            try:
                with recording(archive), build_scope(meter):
                    reservation = meter.reserve(ModelRequest("builder", ()))
                    await meter.wait_for_funds(reservation, None)
                    meter.record_send(reservation)
                    meter.track_closing(asyncio.create_task(reply()), reservation)
                    await meter.drain()
                    with self.assertRaises(BuildLimitReached) as exhausted:
                        await asyncio.wait_for(ToolLoop(NoTransport()).generate(
                            context, system="规划", task="等待结算后重新核对余额",
                        ), timeout=_WAIT)
            finally:
                loop.set_exception_handler(previous_handler)

            self.assertEqual(exhausted.exception.reason, "费用")
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], OSError)
            balance = BuildFunds(path).balance()
            self.assertEqual((balance.used_micro_cny, balance.reserved_micro_cny), (history + _COST, 0))

    async def test_close_timeout_stops_batch_retry_and_next_phase(self) -> None:
        run = _prepared()
        first_batch, *_ = (batch.batch_id for batch in run.batches)
        plan = _raw(_steps(tuple(batch.batch_id for batch in run.batches)))
        requests: list[str] = []
        resolver_or_retry: list[StageTask] = []
        cleanup_started = asyncio.Event()
        unblock_cleanup = asyncio.Event()
        transport_closed = asyncio.Event()

        class Planner:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                requests.append("规划")
                yield ModelReply(content=plan, usage=_USAGE)

        class Transport:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                requests.append("提取")
                try:
                    await asyncio.Event().wait()
                    yield _TOOL_REPLY
                finally:
                    cleanup_started.set()
                    await unblock_cleanup.wait()
                    transport_closed.set()

        files = FileTools(RuntimeContext("extractor", run.run_id, True, first_batch))
        worker_loop = ToolLoop(Transport(), budget=Budget(attempt_timeout=0.15))

        class Worker:
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                if stage.agent != "extractor" or stage.attempt != 1:
                    resolver_or_retry.append(stage)
                if stage.batch == first_batch:
                    await worker_loop.run_tools(files, system="提取", task="收尾阻塞", stop=stop)

        try:
            with patch("backend.wiki.runtime.limits._CLOSE_SECONDS", 0.05):
                result = await asyncio.wait_for(
                    BuildGraph(ToolLoop(Planner())).run(run, Worker(), _Events().emit, asyncio.Event()), timeout=_WAIT,
                )
            self.assertTrue(cleanup_started.is_set())
            self.assertFalse(transport_closed.is_set())
            self.assertEqual(result.status, "failed")
            self.assertIn("收尾时限", result.failures[-1])
            self.assertEqual(resolver_or_retry, [])
            self.assertEqual(requests, ["规划", "提取"])
        finally:
            unblock_cleanup.set()
            if cleanup_started.is_set():
                await asyncio.wait_for(transport_closed.wait(), timeout=_WAIT)

    async def test_parallel_request_waits_for_prompt_transport_close(self) -> None:
        release = asyncio.Event()
        older_closed = asyncio.Event()
        requests: list[str] = []
        meter = BuildMeter(BuildLimits())

        async def finish_first() -> ModelReply:
            await release.wait()
            older_closed.set()
            return ModelReply(content="前一笔退出", usage=_USAGE)

        class Transport:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                requests.append("前一笔已退出" if older_closed.is_set() else "前一笔仍在收尾")
                yield ModelReply(content="后一笔完成", usage=_USAGE)

        async with asyncio.timeout(_WAIT), asyncio.TaskGroup() as group:
            with build_scope(meter):
                first = meter.reserve(ModelRequest("builder", ()))
                meter.record_send(first)
                older = group.create_task(finish_first())
                meter.track_closing(older, first)
                later = group.create_task(ToolLoop(Transport()).generate(
                    RuntimeContext("builder", "v01", True), system="规划", task="等待并行请求退出",
                ))
                await asyncio.sleep(0)
                self.assertEqual(requests, [])
                release.set()

        self.assertEqual(later.result().text, "后一笔完成")
        self.assertEqual(requests, ["前一笔已退出"])
        self.assertEqual((meter.requests, meter.reported, meter.estimated), (2, 16, 0))

    async def test_preflight_rechecks_transport_close_at_send(self) -> None:
        preflight_started = asyncio.Event()
        release_preflight = asyncio.Event()
        release_older = asyncio.Event()
        sent: list[ModelRequest] = []
        meter = BuildMeter(BuildLimits())

        async def finish_first() -> ModelReply:
            await release_older.wait()
            return ModelReply(content="前一笔退出", usage=_USAGE)

        class Transport:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                async for frame in self.receive_with_send(request, lambda: None):
                    yield frame

            async def receive_with_send(
                self, request: ModelRequest, on_send: Callable[[], None],
            ) -> AsyncIterator[ModelReply]:
                preflight_started.set()
                await release_preflight.wait()
                on_send()
                sent.append(request)
                yield ModelReply(content="在旧请求收尾时不得发送", usage=_USAGE)

        with build_scope(meter):
            older = asyncio.create_task(finish_first())
            first = meter.reserve(ModelRequest("builder", ()))
            meter.record_send(first)
            later = asyncio.create_task(ToolLoop(Transport()).generate(
                RuntimeContext("builder", "v01", True), system="规划", task="发送前遇到传输收尾",
            ))
            try:
                await asyncio.wait_for(preflight_started.wait(), timeout=_WAIT)
                meter.track_closing(older, first)
                release_preflight.set()
                with self.assertRaises(BuildLimitReached) as blocked:
                    await asyncio.wait_for(later, timeout=_WAIT)
                self.assertEqual(blocked.exception.reason, "传输收尾")
            finally:
                release_preflight.set()
                release_older.set()
                await asyncio.gather(older, later, return_exceptions=True)

        self.assertEqual(sent, [])
        self.assertEqual(meter.requests, 1)

    async def test_fatal_close_prevents_preflight_that_is_about_to_send(self) -> None:
        run = _prepared()
        failed_batch, waiting_batch, *_ = (batch.batch_id for batch in run.batches)
        plan = _raw(_steps(tuple(batch.batch_id for batch in run.batches)))
        preflight_started = asyncio.Event()
        finish_preflight = asyncio.Event()
        requests: list[str] = []
        plan_meter: list[BuildUsage] = []
        trace: list[str] = []

        class Planner:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                requests.append("规划")
                yield ModelReply(content=plan, usage=_USAGE)

        class Transport:
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                async for frame in self.receive_with_send(request, lambda: None):
                    yield frame

            async def receive_with_send(
                self, request: ModelRequest, on_send: Callable[[], None],
            ) -> AsyncIterator[ModelReply]:
                preflight_started.set()
                await finish_preflight.wait()
                on_send()
                requests.append("关闭后的批次")
                trace.append("实际发送")
                yield _TOOL_REPLY

        files = FileTools(RuntimeContext("extractor", run.run_id, True, waiting_batch))
        loop = ToolLoop(Transport())

        class Worker:
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                if stage.agent != "extractor":
                    trace.append("越过汇合")
                if stage.batch == failed_batch:
                    await preflight_started.wait()
                    # 预检恢复与失败传播同轮排队，实际发送回调在调度关闭后才运行。
                    asyncio.get_running_loop().call_soon(finish_preflight.set)
                    raise RuntimeFailure("FORBIDDEN")
                if stage.batch == waiting_batch:
                    await loop.run_tools(files, system="提取", task="预检晚于关闭", stop=stop)

        with (recording(lambda kind, details: trace.append(kind)),
              patch.object(FileTools, "execute") as execute):
            result = await asyncio.wait_for(
                BuildGraph(ToolLoop(Planner())).run(run, Worker(), _Events().emit, asyncio.Event(),
                                                   finish_usage=plan_meter.append), timeout=_WAIT,
            )
            execute.assert_not_called()

        self.assertEqual(result.status, "failed")
        self.assertEqual(result.analyzed, ())
        self.assertNotIn("越过汇合", trace)
        self.assertEqual(requests, ["规划"], trace)
        self.assertEqual(sum(role.requests for role in plan_meter[0].roles), 1)
