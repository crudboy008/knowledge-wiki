"""一次只读问答的边界。模型执行只接收本侧可见信息，服务统一提交终态。"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Literal, NotRequired, Protocol, TypeAlias, TypedDict
from uuid import uuid4

from .reader import Evidence

if TYPE_CHECKING:
    from ..runtime.loop import InquiryCheckpoint

Mode = Literal["wiki", "raw"]  # 知识侧、原文侧。
InquiryObserver: TypeAlias = Callable[[str, dict[str, object]], None]  # 单次执行的只读诊断事件出口。
# 新回答只报告引文是否可核验，保留旧版的五种证据判定以便读取旧结果。
Judgment = Literal["cited", "unverified", "supported", "partial", "conflict", "missing", "clarify"]
HISTORY_TURNS = 3  # 当前会话允许供知识侧补全指代的最近用户提问数。
_HISTORY_CHARS = 1600  # 历史用户提问的总字符数，不含本轮用户问题。


@dataclass(frozen=True)
class InquiryIdentity:
    """由会话服务确定的本次执行标识，不随模型报文传输。"""

    run_id: str  # 已发布知识版本编号。
    chat_id: str  # 本次提问所在的会话编号。
    turn_no: int  # 会话内的轮次，从一开始。
    mode: Mode  # 本次实际发起的执行侧。
    stream_id: str  # 单次执行流编号。
    request_id: str  # 与终态错误共用的追踪号。


ObserverFactory: TypeAlias = Callable[[InquiryIdentity], InquiryObserver | None]  # 仅隔离评测进程注入。


class RetrievalEvent(TypedDict):
    title: str  # 本次实际发生的查读动作或回执。
    detail: str  # 已脱敏纯文本，按实际记录呈现。
    call_id: NotRequired[str]  # 可安全展示的上游工具调用编号。


@dataclass(frozen=True)
class HistoryTurn:
    question: str  # 同会话已有明确知识回答的用户原始提问，只用于补全指代。


def bounded_history(turns: Sequence[HistoryTurn]) -> tuple[HistoryTurn, ...]:
    """按从旧到新的顺序保留预算内连续的近期原句，完整长度计入预算。"""
    selected: list[HistoryTurn] = []
    remaining = _HISTORY_CHARS
    for turn in reversed(turns[-HISTORY_TURNS:]):
        size = len(turn.question)
        if size > remaining or not turn.question.strip():
            break
        selected.append(turn)
        remaining -= size
    return tuple(reversed(selected))


@dataclass
class InquiryProgress:
    """仅在这一条执行里共享，不能进入模型上下文或作为证据。"""

    request_id: str = field(default_factory=lambda: uuid4().hex)  # 关联本次工具诊断与终态错误。
    resolved_question: str | None = None  # 首次成功查读时已接收的补全，失败或停止也能用于对照。
    checkpoint: InquiryCheckpoint | None = field(default=None, repr=False, compare=False)  # 实例内的问答查读断点。
    observer: InquiryObserver | None = field(default=None, repr=False, compare=False)  # 仅本次执行的诊断回调。
    preview: Callable[[str | None], Awaitable[None]] | None = field(default=None, repr=False, compare=False)  # 临时普通正文，空值清除。


@dataclass(frozen=True)
class InquiryRequest:
    run_id: str  # 当前会话绑定的已发布版本。
    mode: Mode  # 本次执行的只读范围。
    question: str  # 知识侧传原问题，原文侧优先用补全问题，没有则回到原问题。
    history: tuple[HistoryTurn, ...] = ()  # 从旧到新的用户历史提问，原文侧必须为空。
    progress: InquiryProgress = field(default_factory=InquiryProgress, compare=False, repr=False)  # 本次执行的临时进度。


@dataclass(frozen=True)
class InquiryResult:
    resolved_question: str | None  # 补全后可独立查证的问题，需澄清时可为空。
    answer: str  # 本侧完整回答，与已转发的增量保持一致。
    evidence: Judgment  # 本侧引文核验结果，不能据此断言业务结论正确。
    citations: tuple[Evidence, ...] = ()  # 已从本版登记核验，按正文编号排序。
    gap: str | None = None  # 兼容旧版缺口。新回答把缺失信息和建议直接写入正文。
    tokens: int | None = None  # 全部请求均有回执时的输入与输出词元合计。
    trace: tuple[str, ...] = ()  # 不含推理和报文的步骤摘要。
    retrieved_doc_ids: tuple[str, ...] = ()  # 实际检索命中或读取中文原文的资料编号。
    retrieval_complete: bool = True  # 检索日志是否完整，缺报不能推断无命中。


class InquiryPort(Protocol):
    async def answer(
        self, request: InquiryRequest, emit: Callable[[str], Awaitable[None]], stop: asyncio.Event,
    ) -> InquiryResult: ...
