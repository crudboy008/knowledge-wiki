"""构建受理、独立调度、取消和发布收尾。"""

import asyncio
import json
import logging
from collections.abc import AsyncIterator
from dataclasses import asdict, dataclass, field, replace
from typing import Literal, Protocol

from ..domain.build_usage import BuildUsage
from ..domain.materials import BuildError, BuildSelection, PreparedRun, RunRecord, UncheckedRange
from ..domain.plan import validate_plan
from .build_ports import AppendEvidence, WithdrawalEvidence, CandidateAudit, GraphRunner, Progress, ReleaseEvidence, WorkerFactory
from .material_intake import MaterialIntake
from .build_records import RecordSink, record, recording
from .build_trail import BuildTrail

_LOG = logging.getLogger(__name__)
_ACTIVE = {"queued", "running"}
_STOPPED = "服务停止，构建未完成。"
_INTERRUPTED = "构建执行中断，请查看进度并重新发起。"
_RECHECK_FAILED = "构建产物未通过发布复验。"
_COVERAGE_FAILED = "实际提取、核查或批次覆盖与本次清单不一致。"

FailureStatus = Literal["failed", "incomplete"]
EventData = dict[str, object]  # 已脱敏的接口事件字段。


@dataclass(frozen=True)
class BuildFailure:
    phase: str  # 失败阶段，程序核验使用中文阶段名。
    batch: str | None  # 失败批次，全局操作为空。
    reason: str  # 已脱敏的未恢复错误。


@dataclass(frozen=True)
class BuildReport:
    expected: int = 0  # 应处理的正文片段数。
    covered: int = 0  # 实际通过提取及核查的本次不同正文片段数。
    failures: tuple[BuildFailure, ...] = ()  # 未恢复的角色或程序失败。
    issues: tuple[str, ...] = ()  # 已合入的业务疑问及处置。
    checks: tuple[str, ...] = ()  # 实际执行的完整性检查结果。
    unchecked: tuple[UncheckedRange, ...] = ()  # 本次已提取但未成功核查的片段，按装批顺序列出。

    append: AppendEvidence | None = None  # 派生版本的继承和整理范围。
    withdrawal: WithdrawalEvidence | None = None

    def payload(self) -> dict[str, object]:
        return {
            "expected": self.expected, "covered": self.covered,
            "failures": [failure.reason for failure in self.failures],
            "issues": list(self.issues), "checks": list(self.checks),
            **({"unchecked": [asdict(part) for part in self.unchecked]} if self.unchecked else {}),
            **({"append": asdict(self.append)} if self.append else {}),
            **({"withdrawal": asdict(self.withdrawal)} if self.withdrawal is not None else {}),
        }


@dataclass(frozen=True)
class EventBatch:
    events: tuple[EventData, ...]  # 严格晚于请求游标的任务事件。
    last_seq: int  # 同一读取截面的最后序号，序号从一开始。
    terminal: bool  # 该截面是否已经到业务终态。


class BuildRepositoryPort(Protocol):
    def records(self, run_id: str) -> RecordSink: ...
    def current(self, run_id: str) -> RunRecord: ...
    def require_access(self, run_id: str) -> None: ...
    def detail(self, run_id: str, *, progress_only: bool = False) -> dict[str, object]: ...
    def rename(self, run_id: str, name: str) -> RunRecord: ...
    def request_cancel(self, run_id: str) -> RunRecord: ...
    def events(self, run_id: str, after: int) -> EventBatch: ...
    def progress(self, run: PreparedRun, progress: Progress) -> str | None: ...
    def write_candidate(self, run_id: str, report: BuildReport, pages: bytes) -> dict[str, str]: ...
    def publish_maintained(self, run: PreparedRun) -> RunRecord: ...
    def publish(self, run_id: str, proof: ReleaseEvidence) -> RunRecord: ...
    def finish(self, run_id: str, status: FailureStatus, report: BuildReport, usage: BuildUsage | None = None) -> RunRecord: ...


@dataclass
class _ActiveBuild:
    stop: asyncio.Event = field(default_factory=asyncio.Event)  # 到达安全边界时停止，最终状态由数据库决定。
    phase: str = "准备资料"  # 供未预期中断定位。
    batch: str | None = None  # 当前批次，全局操作为空。
    reported: dict[str, BuildFailure] = field(default_factory=dict)  # 事件中的执行错误，用于恢复失败上下文。
    plan_sha: str | None = None  # 实际计划保存时的字节摘要。
    report: BuildReport = field(default_factory=BuildReport)  # 截至当前的终态诊断输入。
    usage: BuildUsage | None = None  # 实际进入构建图后才能得到的最终用量快照。


class BuildService:
    def __init__(
        self, intake: MaterialIntake, repository: BuildRepositoryPort, graph: GraphRunner, workers: WorkerFactory,
    ) -> None:
        self._intake = intake  # 本轮受理与已确认资料准备。
        self._repository = repository  # 构建状态、进度与发布持久化。
        self._graph = graph  # 按真实计划执行的异步调度器。
        self._workers = workers  # 每次构建独占的工作区。
        self._requests: set[asyncio.Task[RunRecord]] = set()  # 正在提交的构建受理，持续到本地调度登记。
        self._jobs: dict[str, tuple[_ActiveBuild, asyncio.Task[None]]] = {}  # 任务编号对应停止信号与执行任务。
        self._cancels: dict[tuple[str, str], RunRecord] = {}  # 每个取消路径和动作去重键的首次响应快照。
        self._changed = asyncio.Event()  # 当前读截面之后的任意构建变更。
        self._closing = False  # 服务关闭后停止受理动作。

    def _signal(self) -> None:
        change = self._changed
        self._changed = asyncio.Event()
        change.set()

    def _require_open(self) -> None:
        if self._closing:
            raise BuildError(409, "STATE_CHANGED", "服务正在停止，当前不能受理新动作。")

    async def accept(self, selection: BuildSelection, action_key: str) -> RunRecord:
        """请求断开后继续完成本地受理和调度。"""
        self._require_open()
        task = asyncio.create_task(self._accept(selection, action_key))
        self._requests.add(task)
        task.add_done_callback(self._acceptance_finished)
        return await asyncio.shield(task)

    def _acceptance_finished(self, task: asyncio.Task[RunRecord]) -> None:
        self._requests.discard(task)
        if not task.cancelled():
            task.exception()  # 断开后也消费异常，避免日志回显用户输入或外部报文。

    async def _accept(self, selection: BuildSelection, action_key: str) -> RunRecord:
        accepted = await asyncio.to_thread(self._intake.accept, selection, action_key)
        run_id = accepted.run.run_id
        if accepted.is_new:
            active = _ActiveBuild()
            execution = self._build(run_id, active, selection)
            try:
                task = asyncio.create_task(execution)
            except Exception:
                execution.close()
                try:
                    await asyncio.to_thread(self._intake.fail_dispatch, run_id)
                finally:
                    self._signal()
                raise BuildError(500, "STORAGE_ERROR", "构建调度失败，请读取当前任务核实状态。") from None
            self._jobs[run_id] = (active, task)
            task.add_done_callback(lambda _: self._jobs.pop(run_id, None))
            self._signal()
        return accepted.run

    async def cancel(self, run_id: str, action_key: str) -> RunRecord:
        if not action_key.strip():
            raise BuildError(422, "INVALID_INPUT", "取消请求缺少动作去重键。")
        self._require_open()
        key = (run_id, action_key)
        previous = self._cancels.get(key)
        if previous is not None:
            self._repository.require_access(run_id)
            return previous
        # 持久化取消标记后立即设置停止信号，再交回事件循环。
        state = self._repository.request_cancel(run_id)
        job = self._jobs.get(run_id)
        if job is not None:
            job[0].stop.set()
        self._cancels[key] = state
        self._signal()
        return state

    async def preview(self, library_id: str, run_id: str) -> dict[str, object]:
        return await asyncio.to_thread(self._intake.preview, library_id, run_id)

    async def accept_receipt(self, run: RunRecord) -> dict[str, object]:
        metadata = await asyncio.to_thread(self._intake.store.derivation, run.run_id)
        return {**asdict(run), **(metadata or {})}

    async def detail(self, run_id: str, *, progress_only: bool = False) -> dict[str, object]:
        if progress_only:
            return await asyncio.to_thread(self._repository.detail, run_id, progress_only=True)
        return await asyncio.to_thread(self._repository.detail, run_id)

    async def rename(self, run_id: str, name: str) -> RunRecord:
        return await asyncio.to_thread(self._repository.rename, run_id, name)

    async def events(self, run_id: str, after: int) -> EventBatch:
        return await asyncio.to_thread(self._repository.events, run_id, after)

    async def follow(
        self, run_id: str, initial: EventBatch, *, heartbeat_seconds: float = 15,
    ) -> AsyncIterator[EventData | None]:
        """先补发初始截面，再读后续变更。空值是心跳，不占事件序号。"""
        batch = initial
        for entry in batch.events:
            yield entry
        while not batch.terminal:
            change = self._changed
            batch = await self.events(run_id, batch.last_seq)
            for entry in batch.events:
                yield entry
            if not batch.terminal and not batch.events:
                try:
                    await asyncio.wait_for(change.wait(), timeout=heartbeat_seconds)
                except TimeoutError:
                    yield None

    async def close(self) -> None:
        self._closing = True
        for active, _ in self._jobs.values():
            active.stop.set()
        if self._requests:
            await asyncio.gather(*tuple(self._requests), return_exceptions=True)
        jobs = tuple(self._jobs.values())
        for active, _ in jobs:
            active.stop.set()
        if jobs:
            await asyncio.gather(*(task for _, task in jobs))

    async def _build(self, run_id: str, active: _ActiveBuild, selection: BuildSelection) -> None:
        try:
            trail = BuildTrail(self._repository.records(run_id))
            with recording(trail):
                record("构建请求", archive_version=2, confirmed=selection.confirmed, sample_id=selection.sample_id,
                       base_run_id=selection.base_run_id, keep_ids=selection.keep_ids, version_name=selection.version_name,
                       resume_run_id=selection.resume_run_id, resume_stage=selection.resume_stage,
                       files=[item.display_name for item in selection.files], selection="selection.json",
                       **({"operation": "withdraw_source", "doc_id": selection.withdraw_doc_id}
                          if selection.operation == "withdraw_source" else {}))
                await self._execute(run_id, active, trail)
                state = await asyncio.to_thread(self._repository.current, run_id)
                record("构建终态", status=state.status, report=active.report.payload(),
                       snapshot="wiki/", usage=None if active.usage is None else active.usage.model_dump(mode="json"))
        except Exception:
            state = await asyncio.to_thread(self._repository.current, run_id)
            if state.status in _ACTIVE:
                self._add_failure(active, active.phase, "构建档案或执行记录写入失败。")
                await self._finish(run_id, active, "failed")
            else:
                _LOG.error("构建 %s 的本机档案收尾未完成。", run_id)
        finally:
            await asyncio.to_thread(self._intake.discard, run_id)
            self._signal()

    async def _execute(self, run_id: str, active: _ActiveBuild, trail: BuildTrail, *,
                       checkpoint: tuple[PreparedRun, list[Progress]] | None = None) -> None:
        try:
            if checkpoint is None:
                count = await asyncio.to_thread(self._intake.pending_fragments, run_id)
                active.report = replace(active.report, expected=count)
            before = await asyncio.to_thread(self._repository.current, run_id)
            if active.stop.is_set() or before.cancel_requested:
                await self._stop(run_id, active)
                return

            trajectory: list[Progress] = []
            if checkpoint is None:
                run = await asyncio.to_thread(self._intake.start, run_id)
            else:
                run, trajectory = checkpoint
                if (run.run_id != run_id or before.status != "running" or not active.plan_sha
                        or not trajectory or trajectory[-1].phase != before.phase):
                    raise ValueError("既有批次或已落盘进度与本次构建不一致。")
            self._signal()
            expected = frozenset(fragment.fragment_id for batch in run.batches for fragment in batch.fragments)
            active.report = replace(active.report, expected=len(expected))
            if (base := run.derived_base) is not None and run.withdrawal is None:
                active.report = replace(active.report, append=AppendEvidence(
                    base.run_id, tuple(doc.doc_id for doc in base.documents),
                    tuple(doc.doc_id for doc in run.documents[len(base.documents):]), base.unchecked,
                ))
            if active.stop.is_set():
                await self._stop(run_id, active)
                return

            if checkpoint is None:
                record("资料准备完成", batches="batches.json", sources="sources.json", expected=len(expected))
            if run.withdrawal is not None:
                assert run.derived_base is not None
                active.report = replace(active.report, withdrawal=WithdrawalEvidence(run.derived_base.unchecked))
                if not run.batches:
                    await asyncio.to_thread(self._repository.publish_maintained, run)
                    return
            event_lock = asyncio.Lock()

            async def emit(progress: Progress) -> None:
                async with event_lock:
                    await persist(progress)

            async def persist(progress: Progress) -> None:
                nonlocal run, expected
                if progress.late_doc_ids:
                    from .withdrawal import promote_withdrawal

                    run = promote_withdrawal(run, progress.late_doc_ids)
                    assert run.derived_base is not None
                    expected = frozenset(part.fragment_id for batch in run.batches for part in batch.fragments)
                    active.report = replace(active.report, expected=len(expected),
                                            withdrawal=WithdrawalEvidence(run.derived_base.unchecked))
                active.phase, active.batch = progress.phase, progress.batch
                if progress.plan is not None:
                    validate_plan(json.dumps(progress.plan), tuple(batch.batch_id for batch in run.batches))
                plan_sha = await asyncio.to_thread(self._repository.progress, run, progress)
                trajectory.append(progress)
                active.reported[progress.message] = BuildFailure(progress.phase, progress.batch, progress.message)
                if plan_sha is not None:
                    active.plan_sha = plan_sha
                self._signal()

            def finish_usage(usage: BuildUsage) -> None:
                active.usage = usage

            worker = self._workers(run, emit)
            result = await self._graph.run(run, worker, emit, active.stop, finish_usage=finish_usage)
            active.report = replace(active.report, failures=tuple(
                active.reported.get(reason, BuildFailure(active.phase, active.batch, reason))
                for reason in result.failures
            ))
            audit: CandidateAudit | None = None
            try:
                audit = await asyncio.to_thread(worker.audit)
            except Exception:
                self._add_failure(active, "发布检查", "候选产物审核未完成。")
            reviewed = set(result.analyzed)
            checked = {f.fragment_id for batch in run.batches if batch.batch_id in reviewed for f in batch.fragments}
            if audit is not None:
                names = {doc.doc_id: doc.source.display_name for doc in run.documents}
                unchecked = tuple(
                    UncheckedRange(f.doc_id, names[f.doc_id], batch.batch_id, f.fragment_id, f.start, f.end)
                    for batch in run.batches if batch.batch_id not in reviewed for f in batch.fragments
                ) if result.status == "candidate" else ()
                active.report = replace(
                    active.report, covered=len(expected & audit.extracted & audit.checked),
                    issues=audit.issues, unchecked=unchecked,
                    append=(audit.append or active.report.append) if run.withdrawal is None else None,
                    checks=(*_execution_checks(run, trajectory), *result.warnings, *trail.summaries(), *audit.checks),
                )
                record("程序核对", extracted=sorted(audit.extracted), checked=sorted(audit.checked),
                       analyzed=result.analyzed, failures=audit.failures, report=active.report.payload(),
                       snapshot=audit.digests)
            if active.stop.is_set() or result.status == "cancelled":
                await self._stop(run_id, active)
                return
            if result.status == "failed":
                if not active.report.failures:
                    self._add_failure(active, active.phase, _INTERRUPTED, active.batch)
                await self._finish(run_id, active, "failed")
                return
            if audit is not None:
                for reason in audit.failures:
                    self._add_failure(active, "发布检查", reason)
                if result.status == "candidate" and (
                    expected != audit.extracted or not checked or checked != audit.checked
                    or len(reviewed) != len(result.analyzed) or not reviewed <= {b.batch_id for b in run.batches}
                ):
                    self._add_failure(active, "发布检查", _COVERAGE_FAILED)
            if result.status == "candidate":
                matched = trail.matches(run, trajectory, result.analyzed)
                record("轨迹核对", matched=matched, events=len(trajectory), analyzed=result.analyzed)
                if not matched:
                    self._add_failure(active, "发布检查", "计划、派发、尝试、阶段汇合或回放轨迹不一致。")
                else:
                    active.report = replace(active.report, checks=(*active.report.checks, "实派、回放、阶段汇合和核查批次与计划一致。"))
            if result.status == "incomplete" or active.report.failures:
                await self._finish(run_id, active, "incomplete")
                return
            if audit is None or active.plan_sha is None or not audit.pages or not audit.checks:
                self._add_failure(active, "发布检查", "构建缺少可供发布的计划、报告检查或页面清单。")
                await self._finish(run_id, active, "incomplete")
                return

            await emit(Progress("发布检查", "正在复核计划、覆盖范围和候选知识文件。", usage=active.usage))
            digests = await asyncio.to_thread(self._repository.write_candidate, run_id, active.report, audit.pages)
            proof = ReleaseEvidence(run_id, audit.extracted, audit.checked, result.analyzed,
                                    {**audit.digests, **digests, "plan.json": active.plan_sha})
            if active.stop.is_set():
                await self._stop(run_id, active)
                return
            try:
                await asyncio.to_thread(self._repository.publish, run_id, proof)
            except BuildError as error:
                if error.code != "STATE_CHANGED":
                    raise
                state = await asyncio.to_thread(self._repository.current, run_id)
                if state.status in _ACTIVE:
                    if not state.cancel_requested:
                        self._add_failure(active, "发布检查", _RECHECK_FAILED)
                    await self._finish(run_id, active, "incomplete")
        except Exception as exc:
            # 连接返回异常也可能已经提交，先读权威状态再决定是否补做收尾。
            if checkpoint is not None:
                _LOG.error("接续执行异常类型 %s", type(exc).__name__)
            try:
                state = await asyncio.to_thread(self._repository.current, run_id)
                if state.status in _ACTIVE:
                    if not state.cancel_requested:
                        self._add_failure(active, active.phase, _INTERRUPTED, active.batch)
                    await self._finish(run_id, active, "failed")
            except Exception:
                _LOG.error("构建 %s 的终态暂时无法核实，请检查本地存储。", run_id)

    async def _stop(self, run_id: str, active: _ActiveBuild) -> None:
        state = await asyncio.to_thread(self._repository.current, run_id)
        if not state.cancel_requested:
            self._add_failure(active, active.phase, _STOPPED, active.batch)
        await self._finish(run_id, active, "failed")

    @staticmethod
    def _add_failure(active: _ActiveBuild, phase: str, reason: str, batch: str | None = None) -> None:
        current = active.report
        active.report = replace(current, failures=(*current.failures, BuildFailure(phase, batch, reason)))

    async def _finish(self, run_id: str, active: _ActiveBuild, status: FailureStatus) -> None:
        await asyncio.to_thread(self._repository.finish, run_id, status, active.report, active.usage)

def _execution_checks(run: PreparedRun, events: list[Progress]) -> tuple[str, ...]:
    """只从明确的尝试状态统计，历史缺项和全局阶段不推测。"""
    checks = []
    all_batches = {batch.batch_id for batch in run.batches}
    for agent, phase in (("extractor", "提取"), ("analyzer", "核查")):
        states = {item.batch: item.batch_state for item in events
                  if item.agent == agent and item.batch is not None and item.batch_state}
        successful = {key for key, state in states.items() if state == "succeeded"}
        checks.append(f"{phase}预计 {len(all_batches)} 批，成功 {len(successful)} 批。")
        for code, title in (("failed", "失败"), ("interrupted", "中断"), ("started", "未收尾"), (None, "未启动")):
            missing = sorted(key for key in all_batches if states.get(key) == code)
            if missing:
                checks.append(f"{phase}{title}批次 " + "、".join(missing))
        if agent == "extractor":
            names = {doc.doc_id: doc.source.display_name for doc in run.documents}
            archived = dict.fromkeys(names[f.doc_id] for batch in run.batches if batch.batch_id in successful
                                     for f in batch.fragments)
            checks.append("已归档文件 " + ("、".join(archived) or "无"))
    return tuple(checks)
