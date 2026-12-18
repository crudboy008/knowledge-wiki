"""按模型给出的有效计划动态编译阶段内并行、阶段间汇合的构建图。"""

import asyncio
import json
import logging
from asyncio import Event
from collections.abc import Awaitable
from dataclasses import dataclass, field, replace
from pathlib import Path
from time import monotonic
from typing import Literal, Protocol, TypedDict, cast

from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph

from ..application.build_ports import EventSink, GraphResult, Progress, StageTask, StageWorker, UsageSink
from ..domain.materials import PreparedRun
from ..application.build_records import attempt_scope, record
from ..domain.plan import Plan, PlanViolation, validate_plan
from .build_funds import BuildFunds, MemoryBuildFunds
from .files import RuntimeContext
from .knowledge import KnowledgeWorker
from .limits import BuildLimitReached, BuildLimits, BuildMeter, build_scope
from .batch_draft import ExistingFactError
from .loop import ToolLoop, initial_messages
from .protocol import ModelRequest, RuntimeFailure

_LOG = logging.getLogger(__name__)
_PHASES = {"extractor": "提取", "resolver": "解疑", "analyzer": "核查", "organizer": "整理"}

_PLANNER_SYSTEM = """你是构建规划员，只根据批次清单直接生成严格 JSON，不要代码围栏或解释。
格式为 {"steps":[{"id":"角色标识","agent":"同一角色标识","inputs":["批次编号"],"depends_on":[],"task":"简短中文任务"}]}。
固定四步按 extractor、resolver、analyzer、organizer 排列，分别提取、解疑、核查、整理。不要加字段。
首步无依赖，其余步骤只依赖前一步编号。提取和核查各自决定全部批次的次序，编号不重不漏。
解疑和整理的 inputs 均为空数组。无需工具，不读取正文，不比较方案。每个任务用一句话。"""


class _GraphState(TypedDict):
    status: Literal["candidate", "failed", "cancelled", "incomplete"]  # 调度裁决，候选允许继续执行或交给应用核验。
    failures: list[str]  # 已耗尽重试或无需重试的脱敏执行错误。
    analyzed: list[str]  # 实际成功核查的批次，按完成顺序。
    warnings: list[str]  # 仅记录允许后续阶段继续的失败。


def _initial_state() -> _GraphState:
    return {"status": "candidate", "failures": [], "analyzed": [], "warnings": []}


@dataclass
class _GraphProgress:
    """保留计时器中断图节点时仍可用于收尾的最近进度。"""

    meter: BuildMeter  # 关闭派发时同步封禁后续模型请求和工具写入。
    state: _GraphState = field(default_factory=_initial_state)  # 最近一次决定的调度状态。
    stage: StageTask | None = None  # 当前节点任务，规划尚未展开图时为空。
    retry_errors: dict[tuple[str, str | None], str] = field(default_factory=dict)  # 各批待恢复的错误。
    running: set[asyncio.Task[None]] = field(default_factory=set)  # 在途角色，关闭派发时一并取消。
    started: set[tuple[str, str | None]] = field(default_factory=set)  # 实际启动过的任务，用于核对未派发项。
    completed: dict[str, list[str]] = field(default_factory=dict)  # 按角色记录成功批次，冻结后不接纳迟回。
    resume_attempts: dict[tuple[str, str | None], int] = field(default_factory=dict)  # 仅离线核准的同次接续，值为继续执行的尝试号。
    exhausted: dict[str, dict[str, str]] = field(default_factory=dict)  # 按角色与批次留存补跑耗尽后的最终原因。

    def close(self, message: str, *, fatal: bool, stage: StageTask) -> None:
        if self.state["status"] != "candidate":
            return
        self.meter.close_dispatch()
        self.stage = stage
        self.state["failures"].extend(self.retry_errors.values())
        self.retry_errors.clear()
        self.state["status"] = "failed" if fatal else "incomplete"
        self.state["failures"].append(message)
        for task in self.running:
            if not task.done():
                task.cancel()


class _StageNode(Protocol):
    def __call__(self, state: _GraphState) -> Awaitable[dict[str, object]]: ...


def _next_node(state: _GraphState) -> Literal["continue", "end"]:
    return "continue" if state["status"] == "candidate" else "end"


def _stage_label(stage: StageTask) -> str:
    phase = _PHASES[stage.agent]
    return phase if stage.batch is None else f"{phase}批次 {stage.batch}"


def _stage_node(
    stage: StageTask, worker: StageWorker, emit: EventSink, stop: Event,
    meter: BuildMeter, progress: _GraphProgress,
) -> _StageNode:
    """每个批次是独立图节点。并发节点只登记各自结果，唯一汇合节点写检查点。"""
    phase, label = _PHASES[stage.agent], _stage_label(stage)
    key = (stage.agent, stage.batch)
    saved = worker.saved if isinstance(worker, KnowledgeWorker) and stage.agent == "extractor" else None
    reused = saved.completed.get(stage.batch) if saved is not None and stage.batch else None

    def closed() -> bool:
        return stop.is_set() or progress.state["status"] != "candidate"

    async def execute(state: _GraphState) -> dict[str, object]:
        resumed = progress.resume_attempts.pop(key, None)
        for number in range(resumed or 1, 3 if stage.batch else 2):
            if closed():
                break
            task = replace(stage, attempt=number, analyzed=tuple(state["analyzed"]), failures=tuple(state["warnings"]))
            progress.stage = task
            try:
                if reused is None:
                    await meter.before_attempt()
            except BuildLimitReached as limit:
                if not closed():
                    reason = f"{label}未能派发（{limit}）。"
                    fatal_limit = stage.agent == "extractor" or (
                        stage.agent == "analyzer" and not progress.state["analyzed"])
                    progress.close(reason, fatal=fatal_limit, stage=task)
                    record("派发被阻止", agent=stage.agent, batch=stage.batch, reason=reason)
                    await emit(Progress(phase, reason, stage.agent, stage.batch))
                break
            if closed():
                break
            started = monotonic()
            attempt = number if stage.batch else None
            with attempt_scope(task):
                message = (f"{label}本地核对已完成的提取，不请求模型。" if reused is not None
                           else f"{label}开始第 {number} 次尝试。")
                continuing = resumed == number == 1
                if continuing:
                    message = f"{label}接续已派发的第 {number} 次尝试，保留中断前提交。"
                await emit(Progress(phase, message, stage.agent, stage.batch,
                                    attempt=attempt, batch_state="started" if attempt and not continuing else None))
                # 等待事件提交期间可能已取消，预备启动不算一次实际角色派发。
                if closed():
                    record("派发前中断", phase=phase)
                    if attempt:
                        await emit(Progress(phase, f"{label}派发前已中断。", stage.agent, stage.batch,
                                            attempt=attempt, batch_state="interrupted"))
                    break
                error: str | None = None
                fatal = False
                recoverable = True
                retry = reused is None and stage.batch is not None and number == 1
                try:
                    if not closed():
                        meter.checkpoint()
                        if reused is not None and saved is not None:
                            record("复用核对", phase=phase, source=saved.source, result=reused.model_dump(mode="json"))
                        else:
                            record("接续派发" if continuing else "实际派发", phase=phase)
                        progress.started.add(key)
                        work = asyncio.create_task(worker.execute(task, stop))
                        progress.running.add(work)
                        try:
                            await work
                        finally:
                            progress.running.discard(work)
                        meter.checkpoint()
                except asyncio.CancelledError:
                    if not closed():
                        record("尝试中断", phase=phase)
                        if attempt:
                            await emit(Progress(phase, f"{label}已中断。", stage.agent, stage.batch,
                                                attempt=attempt, batch_state="interrupted"))
                        raise
                except BuildLimitReached as failure:
                    error, retry, recoverable = str(failure), False, False
                except ExistingFactError as failure:
                    error, fatal, retry, recoverable = str(failure), True, False, False
                except RuntimeFailure as failure:
                    error = str(failure)
                    # 普通工具拒绝已由角色循环反馈给模型。传到调度层的权限故障涉及运行边界。
                    recoverable = failure.code not in ("FORBIDDEN", "CANCELLED")
                    retry = retry and recoverable
                except Exception:
                    error = "阶段执行异常"
                elapsed = round((monotonic() - started) * 1000)
                if closed():
                    record("尝试中断", phase=phase)
                    if attempt:
                        await emit(Progress(phase, f"{label}已中断。", stage.agent, stage.batch, elapsed,
                                            attempt=attempt, batch_state="interrupted"))
                    break
                if error is None:
                    progress.retry_errors.pop(key, None)
                    if stage.batch is not None:
                        progress.completed.setdefault(stage.agent, []).append(stage.batch)
                        if stage.agent == "analyzer":
                            progress.state["analyzed"].append(stage.batch)
                    record("尝试完成", phase=phase)
                    await emit(Progress(phase, f"{label}已完成。", stage.agent, stage.batch, elapsed,
                                        attempt=attempt, batch_state="succeeded" if attempt else None))
                    break

                reason = f"{label}执行失败（{error}）。"
                if retry:
                    progress.retry_errors[key] = reason
                else:
                    progress.retry_errors.pop(key, None)
                    if recoverable and stage.agent in ("extractor", "resolver", "analyzer"):
                        if stage.batch is not None:
                            progress.exhausted.setdefault(stage.agent, {})[stage.batch] = reason
                        if stage.agent == "extractor":
                            progress.state["failures"].append(reason)
                        else:
                            progress.state["warnings"].append(reason)
                    else:
                        fatal |= stage.agent == "extractor" or (
                            stage.agent == "analyzer" and not progress.state["analyzed"])
                        progress.close(reason, fatal=fatal, stage=task)
                record("尝试失败", phase=phase, reason=reason, retry=retry)
                await emit(Progress(phase, reason, stage.agent, stage.batch, elapsed,
                                    attempt=attempt, batch_state="failed" if attempt else None))
                if not retry:
                    break
        return {}

    return execute


def _barrier(agent: str, inputs: tuple[str, ...], progress: _GraphProgress, stop: Event) -> _StageNode:
    async def join(state: _GraphState) -> dict[str, object]:
        completed = progress.completed.get(agent, [])
        exhausted = progress.exhausted.get(agent, {})
        if stop.is_set():
            progress.state["status"] = "cancelled"
        if progress.state["status"] == "candidate":
            if sorted(inputs) != sorted([*completed, *exhausted]):
                raise RuntimeError("实际汇合批次与计划不符。")
            if agent == "extractor" and exhausted:
                progress.state["status"] = "failed"
            if agent == "analyzer" and not completed:
                progress.state["status"] = "failed"
                progress.state["failures"].extend(exhausted.values())
                progress.state["warnings"] = [w for w in progress.state["warnings"] if w not in exhausted.values()]
                progress.state["failures"].append("没有成功核查的批次，跳过整理。")
        record("阶段汇合", agent=agent, phase=_PHASES[agent], expected=inputs, completed=completed,
               status=progress.state["status"])
        return {**progress.state, "analyzed": list(progress.state["analyzed"]),
                "warnings": list(progress.state["warnings"])}

    return join


class BuildGraph:
    def __init__(
        self, loop: ToolLoop, *, limits: BuildLimits = BuildLimits(), funds: BuildFunds | None = None,
        retry_from: Path | None = None,
    ) -> None:
        self._loop = loop  # 由服务注入指定模型的工具循环，规划只使用无工具生成。
        self._limits = limits  # 单次运行的安全时限和显式附加上限。
        self._retry_from = retry_from  # 只由启动隔离复测的本机进程指定，模型和网页都不能传入路径。
        self._funds = funds if funds is not None else MemoryBuildFunds()  # 构建工作共享的累计费用账本。

    @staticmethod
    def _planning_task(run: PreparedRun) -> str:
        return json.dumps({"batches": run.planning_batches()}, ensure_ascii=False, separators=(",", ":"))

    def check_manifest(self, run: PreparedRun) -> None:
        """受理前在本地检查规划报文和批次数对应的最少请求。"""
        if self._retry_from is not None:
            return  # 复测不发送规划请求，实际请求逐次受同一计量器限制。
        messages = initial_messages(_PLANNER_SYSTEM, self._planning_task(run))
        if not self._loop.fits_context(ModelRequest("builder", tuple(messages))):
            raise ValueError("正文片段过多，完整规划清单超出模型请求字节上限。请减少本次选入的资料或行段。")
        # 每批至少各需一次提取和核查，规划和整理各需一次。空疑问队列可由程序直接完成。
        minimum = 2 * len(run.batches) + 2
        if self._limits.requests is not None and minimum > self._limits.requests:
            raise ValueError(f"当前批次至少需要 {minimum} 次模型请求，超过构建总请求预算。请减少本次选入的资料或行段。")

    async def run(
        self, run: PreparedRun, worker: StageWorker, emit: EventSink, stop: Event,
        *, finish_usage: UsageSink | None = None,
    ) -> GraphResult:
        meter = BuildMeter(self._limits, funds=self._funds)
        progress = _GraphProgress(meter)

        async def sampled_emit(event: Progress) -> None:
            await emit(replace(event, usage=meter.snapshot()))

        with build_scope(meter):
            try:
                deadline = asyncio.timeout(meter.remaining())
                try:
                    async with deadline:
                        return await self._run(run, worker, sampled_emit, stop, meter, progress)
                except TimeoutError:
                    if not deadline.expired():
                        raise
                    failure = BuildLimitReached("时间")
                except BuildLimitReached as limit:
                    failure = limit
                meter.close_dispatch()
                return await self._limit_result(failure, progress, sampled_emit, stop)
            finally:
                if isinstance(worker, KnowledgeWorker):
                    worker.reconcile_coverage(progress.completed)
                await meter.drain()
                if finish_usage is not None:
                    finish_usage(meter.snapshot())
                _LOG.info("%s", meter.summary())

    @staticmethod
    async def _limit_result(
        failure: BuildLimitReached, progress: _GraphProgress, emit: EventSink, stop: Event,
    ) -> GraphResult:
        failures = tuple(progress.state["failures"])
        analyzed = tuple(progress.state["analyzed"])
        if stop.is_set():
            return GraphResult("cancelled", failures, analyzed)
        if progress.state["status"] != "candidate":
            return GraphResult(progress.state["status"], failures, analyzed)
        stage = progress.stage
        if stage is None:
            reason = f"规划失败（{failure}）。"
            event = Progress("规划", reason, "builder")
        else:
            reason = f"{_stage_label(stage)}执行失败（{failure}）。"
            event = Progress(_PHASES[stage.agent], reason, stage.agent, stage.batch)
        # 总时限到达后只持久化终止原因，后续阶段不得再运行。
        await emit(event)
        if stop.is_set():
            return GraphResult("cancelled", failures, analyzed)
        failures = (*failures, *progress.retry_errors.values())
        partial = stage is not None and (stage.agent in ("resolver", "organizer")
                                         or (stage.agent == "analyzer" and bool(analyzed)))
        return GraphResult("incomplete" if partial else "failed", (*failures, reason), analyzed)

    async def _run(
        self, run: PreparedRun, worker: StageWorker, emit: EventSink, stop: Event,
        meter: BuildMeter, progress: _GraphProgress,
    ) -> GraphResult:
        if stop.is_set():
            return GraphResult("cancelled")
        message = "正在核对原计划和提取档案。" if self._retry_from is not None else "正在按本轮批次生成构建计划。"
        await emit(Progress("规划", message, "builder"))
        if stop.is_set():
            return GraphResult("cancelled")
        try:
            if self._retry_from is not None:
                if not isinstance(worker, KnowledgeWorker):
                    raise PlanViolation("此执行器无法复核提取档案。")
                try:
                    saved = worker.restore_extraction(self._retry_from)
                except (OSError, ValueError, TypeError, KeyError, IndexError, AttributeError, RuntimeFailure):
                    raise PlanViolation("提取档案不完整或与新任务不一致，未自动重建。") from None
                plan, elapsed = saved.plan, 0
                record("规划通过", source=saved.source, plan=plan.as_payload())
            else:
                meter.check_next()
                with attempt_scope(None):
                    generated = await self._loop.generate(
                        RuntimeContext("builder", run.run_id, True),
                        system=_PLANNER_SYSTEM,
                        task=self._planning_task(run),
                        stop=stop,
                    )
                plan = validate_plan(generated.text, tuple(batch.batch_id for batch in run.batches))
                elapsed = generated.request.elapsed_ms
                record("规划通过", output=generated.text, plan=plan.as_payload())
            meter.checkpoint()
        except BuildLimitReached:
            raise
        except (RuntimeFailure, PlanViolation) as failure:
            if stop.is_set():
                return GraphResult("cancelled")
            message = f"规划失败（{failure}）。"
            record("规划拒绝", reason=message)
            progress.state = {**progress.state, "failures": [message]}
            await emit(Progress("规划", message, "builder"))
            if stop.is_set():
                return GraphResult("cancelled")
            return GraphResult("failed", (message,))
        if stop.is_set():
            return GraphResult("cancelled")
        await emit(Progress(
            "规划", "构建计划已通过校验。", "builder", elapsed_ms=elapsed, plan=plan.as_payload(),
        ))
        if stop.is_set():
            return GraphResult("cancelled")

        state = await self._run_plan(plan, run.run_id, worker, emit, stop, meter, progress)
        failures, analyzed = tuple(state["failures"]), tuple(state["analyzed"])
        if stop.is_set():
            return GraphResult("cancelled", failures, analyzed)
        if state["status"] == "candidate":
            meter.checkpoint()
        return GraphResult(state["status"], failures, analyzed, tuple(state["warnings"]))

    @staticmethod
    async def _run_plan(
        plan: Plan, run_id: str, worker: StageWorker, emit: EventSink, stop: Event,
        meter: BuildMeter, progress: _GraphProgress,
    ) -> _GraphState:
        workflow = StateGraph(_GraphState)
        previous = START
        dispatch: list[StageTask] = []
        for step in plan.steps:
            gate = f"{step.agent}_dispatch"
            join = f"{step.agent}_join"
            workflow.add_node(gate, lambda _: {})
            if previous == START:
                workflow.add_edge(START, gate)
            else:
                workflow.add_conditional_edges(previous, _next_node, {"continue": gate, "end": END})
            nodes = []
            batches: tuple[str | None, ...] = step.inputs or (None,)
            for number, batch in enumerate(batches, 1):
                node = f"{step.agent}_{number:08d}"
                stage = StageTask(step.agent, step.task, batch, 1)
                dispatch.append(stage)
                workflow.add_node(node, _stage_node(stage, worker, emit, stop, meter, progress))
                workflow.add_edge(gate, node)
                nodes.append(node)
            workflow.add_node(join, _barrier(step.agent, step.inputs, progress, stop))
            workflow.add_edge(nodes, join)
            previous = join
        workflow.add_edge(previous, END)

        try:
            async with AsyncSqliteSaver.from_conn_string(":memory:") as checkpointer:
                graph = workflow.compile(checkpointer=checkpointer)
                initial = _initial_state()
                initial["analyzed"] = list(progress.state["analyzed"])  # 仅独立接续已通过核查的原图有初值。
                state = await graph.ainvoke(initial, config={
                    "configurable": {"thread_id": run_id},
                    "recursion_limit": len(plan.steps) * 3 + 2,
                }, durability="sync")
            return cast(_GraphState, state)
        finally:
            for stage in dispatch:
                if (stage.agent, stage.batch) not in progress.started:
                    record("未启动", agent=stage.agent, batch=stage.batch, task=stage.task)
