"""构建用例和运行时共享的调用约定。计划经校验后才交给应用保存。"""

from asyncio import Event
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal, Protocol

from ..domain.build_usage import BuildUsage
from ..domain.materials import PreparedRun, UncheckedRange
from ..domain.plan import Stage as Stage


@dataclass(frozen=True)
class StageTask:
    agent: Stage  # 当前角色，不含构建规划。
    task: str  # 来自已校验计划的中文任务。
    batch: str | None  # 本次批次编号，全局解疑和整理为空。
    attempt: int  # 同一角色和批次从一开始的尝试序号。
    analyzed: tuple[str, ...] = ()  # 已经成功核查的批次，保持实际完成顺序。
    failures: tuple[str, ...] = ()  # 到当前为止仍未恢复的脱敏执行错误。


@dataclass(frozen=True)
class Progress:
    phase: str  # 中文阶段名，供构建历史回查。
    message: str  # 不含原始报文或推理的中文摘要。
    agent: str | None = None  # 角色标识，程序核验时为空。
    batch: str | None = None  # 批次编号，全局操作为空。
    elapsed_ms: int | None = None  # 已完成操作耗时毫秒，未知为空。
    tool: str | None = None  # 工具标识，非工具事件为空。
    plan: dict[str, object] | None = None  # 仅规划成功时附带原始校验通过的计划。
    usage: BuildUsage | None = None  # 构建图本次采样的累计用量，未采样时为空。
    attempt: int | None = None  # 批次尝试序号，从一开始，全局事件和历史记录为空。
    batch_state: Literal["started", "succeeded", "failed", "interrupted"] | None = None  # 尝试状态，工具事件留空。
    late_doc_ids: tuple[str, ...] = ()  # 本次新确认需要参与撤回复查的存续原件。


EventSink = Callable[[Progress], Awaitable[None]]  # 先持久化再允许后续调度。
UsageSink = Callable[[BuildUsage], None]  # 图交回最终快照，应用在既有发布检查或终态事务中保存。


class StageWorker(Protocol):
    async def execute(self, stage: StageTask, stop: Event) -> None:
        """单次提交即时共享。尝试成功才计入覆盖，失败抛出异常交由调度器按角色处理。"""
        ...


@dataclass(frozen=True)
class GraphResult:
    status: Literal["candidate", "failed", "cancelled", "incomplete"]  # 候选、失败、取消或不完整。
    failures: tuple[str, ...] = ()  # 未恢复的执行错误，发布前必须为空。
    analyzed: tuple[str, ...] = ()  # 实际核查成功的批次。
    warnings: tuple[str, ...] = ()  # 已保留提交且允许继续的解疑或核查失败，写入报告。


class GraphRunner(Protocol):
    async def run(
        self, run: PreparedRun, worker: StageWorker, emit: EventSink, stop: Event,
        *, finish_usage: UsageSink | None = None,
    ) -> GraphResult:
        """图只调度和报告执行结果，发布仍由应用层核验。"""
        ...


@dataclass(frozen=True)
class AppendEvidence:
    base_run_id: str
    inherited_doc_ids: tuple[str, ...]
    new_doc_ids: tuple[str, ...]
    inherited_unchecked: tuple[UncheckedRange, ...]
    organizer_available_pages: tuple[str, ...] = ()
    organizer_read_pages: tuple[str, ...] = ()
    organizer_written_pages: tuple[str, ...] = ()


@dataclass(frozen=True)
class WithdrawalEvidence:
    inherited_unchecked: tuple[UncheckedRange, ...]


@dataclass(frozen=True)
class CandidateAudit:
    extracted: frozenset[str]  # 提取已完整处理的不同正文片段编号。
    checked: frozenset[str]  # 核查已复核的不同正文片段编号。
    issues: tuple[str, ...]  # 成功合入的全部业务疑问，含最终处置。
    checks: tuple[str, ...]  # 已执行的索引、定位与完整性检查摘要。
    failures: tuple[str, ...]  # 未通过的产物校验，不含仍待补材料的业务疑问。
    pages: bytes  # 页清单的 UTF-8 编码内容，未生成时为空字节串。
    digests: dict[str, str]  # 已回读的知识文件，键为含 wiki/ 前缀的相对路径，值为 SHA-256。
    append: AppendEvidence | None = None


class CandidateWorker(StageWorker, Protocol):
    def audit(self) -> CandidateAudit:
        """核对当前候选文件和已合入记录，失败路径也可读取已有诊断。"""
        ...


WorkerFactory = Callable[[PreparedRun, EventSink], CandidateWorker]  # 每次构建独占候选区。


@dataclass(frozen=True)
class ReleaseEvidence:
    run_id: str  # 本轮任务编号，不能用于其他版本。
    extracted: frozenset[str]  # 实际通过提取的片段集合。
    checked: frozenset[str]  # 实际通过核查的片段集合。
    analyzed: tuple[str, ...]  # 调度器确认核查成功的批次。
    digests: dict[str, str]  # 复验通过的全部相对路径及摘要，含计划、报告、页面清单。
