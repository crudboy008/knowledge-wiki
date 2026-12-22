"""单次角色尝试的原生异步工具往返。"""

from __future__ import annotations

import asyncio
import json
import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from copy import deepcopy
from dataclasses import asdict, dataclass, field, replace
from hashlib import sha256
from math import isfinite
from random import random
from secrets import token_hex
from time import monotonic, time
from typing import Any, Protocol, TypeVar, cast

from pydantic import ValidationError

from ..application.build_records import record as archive_event
from ..application.inquiry_observation import observe_inquiry as _observe_inquiry
from ..application.inquiry_port import InquiryObserver
from ..domain.record_privacy import public_value, safe_to_echo
from .archive import (
    ArchiveFailure, InquiryTurn, PhysicalRequest, RoundStart, SelectedReply, current_call, current_inquiry,
    current_request, current_selected, current_tool, record_tool,
    restricted, restricted_value,
)
from .batch_diagnostic import (
    BatchDiagnostic, BatchDraftFailure, BatchLocation, BatchPhase, BatchProblem, EditFieldFailure, schema_diagnostic,
)
from .batch_draft import Draft, ExistingFactError, record_batch_definition, translate_operations
from .batch_input import batch_prompt, bind_evidence
from .context_budget import Window, compact, summary_input, MODEL_WINDOW, MODEL_OUTPUT
from ..model_route import BANK_EVAL, COMPAT_MODE
from .files import (
    ChangeSet, EditRangeFeedback, FileTools, FinishFailure, LookupDenied, PendingReadback, ReadWindowFull, ResolutionFailure,
    InvalidInquiryPath, InvalidSearchPattern, SearchQueryTooLarge,
    RuntimeContext, StaleRevision,
)
from .gateway import ConfirmedLocalToolLoop, StreamResponseTooLong, active_transport_timeout
from .inquiry_answer import InquiryAnswerFailure
from .limits import ROLE_LIMITS, BuildLimitReached, BuildMeter, current_meter
from .markdown_edit import PageTextError
from .protocol import (
    EFFORT, PRODUCTION_STREAM, REPORTED_EFFORT_LABELS, BatchQuota, ErrorCode, InquiryReviewRequired, Json, JsonObject,
    LineRangeFailure, Model, ModelReply, ModelRequest,
    DeliveryStopped, LocalToolLoop, RejectedModelReply, Role, RuntimeFailure, SendAwareModel, TextDelta, ToolCall, Usage, encode, parse_object, request_bytes,
    NonRetryableTransport, RetryableTransport, request_body, tool_content,
)
from .schema import (
    AnalyzerFinishResult, EditPage, Finish, QueryResult, RegisterIssue, build_tool_definitions, parse_arguments,
    parse_build_arguments, tool_allowed, tool_definitions,
)

_LOG = logging.getLogger(__name__)
_CORRECTABLE: frozenset[ErrorCode] = frozenset(("INVALID_ARGUMENT", "NOT_FOUND", "INVALID_RESULT"))
_FINISH_AFTER_FAILURE = "本轮有工具失败。请先纠正后再提交。"
_UNAUTHORIZED_TOOL = "角色请求了未授权的工具。请改用本轮提供的工具。"
_BUILD_SIZE_LIMIT_MESSAGES = {
    "完整模型请求字节数": "完整模型请求过长，触及请求体字节数上限。本次失败与构建费用无关。",
    "单轮工具回填字节数": "单轮工具内容过长，触及回填字节数上限。本次失败与构建费用无关。",
}
_QUESTION_LIMIT_MESSAGES = {
    "单次尝试总时限": "本侧问答执行超过安全时限。",
    "完整模型请求字节数": "本侧问答的完整模型请求超过字节上限。",
    "单轮工具回填字节数": "本侧问答的单轮工具回填超过字节上限。",
    "单轮工具调用数": "本侧问答的单轮工具调用数超过上限。",
    "单次尝试模型请求数": "本侧问答达到注入的模型请求数上限。",
}
_QUESTION_ARGUMENT_FIELDS: dict[str, dict[str, str]] = {
    "search": {"scope": "搜索范围须为允许的范围值", "query": "搜索词须为字符串", "cursor": "续页游标须为字符串或空值",
               "directory": "搜索目录须为相对目录字符串或空值",
               "target": "资源编号须为字符串或空值", "view": "返回粒度须为匹配文件或逐行命中"},
    "read_lines": {"scope": "读取范围须为允许的范围值", "target": "目标资源编号须为字符串",
                   "start": "起行须为整数", "end": "末行须为整数"},
    "list_pages": {"category": "页面分类须为字符串或空值", "cursor": "续页游标须为字符串或空值",
                   "pattern": "文件通配式须为字符串或空值"},
    "list_docs": {"pattern": "文件通配式须为字符串或空值", "cursor": "续页游标须为字符串或空值"},
    "finish": {"result": "提交结果须为对象", "evidence": "证据判定须为允许的枚举值", "citations": "引用须为字符串列表",
               "gap": "缺口须为字符串或空值", "history_turn": "追问关联轮次须为整数或空值"},
}
_INQUIRY_READ_ARGUMENTS = {
    "search": ("scope", "query", "target", "cursor", "view", "directory"),
    "read_lines": ("scope", "target", "start", "end"),
    "list_pages": ("category", "cursor", "pattern"),
    "list_docs": ("cursor", "pattern"),
}
_MAX_ARGUMENT_BYTES = 128 * 1024
_T = TypeVar("_T")
BUILD_TOOL_TITLES = {
    "glob": "查找授权文件", "grep": "搜索文件内容", "read": "读取文件行段",
    "write": "写入候选文件", "edit": "编辑候选文件",
    "list_docs": "列出授权资料", "search": "查找片段", "read_lines": "读取授权行段",
    "list_pages": "列出候选页", "edit_page": "局部编辑候选页", "merge_entity": "合并实体",
    "write_page": "创建知识页", "rename_page": "重命名主体页", "relink_issue": "更新疑问回链",
    "register_issue": "登记构建疑问", "list_issues": "查阅构建疑问", "resolve_issue": "处置构建疑问",
    "finish": "核对角色结果", "record_batch": "提交整批草稿",
}


@dataclass(frozen=True)
class Budget:
    requests: int | None = None  # 测试可收紧构建尝试或问答的请求数，空值沿用各自规则
    tool_calls: int = 96  # 单轮工具调用上限，含重放
    repeated_calls: int = 3  # 问答与原文对照中，相同操作反复出现且无进展的轮数阈值
    request_timeout: float = 120.0  # 模型首段和后续无数据等待上限，单位秒
    attempt_timeout: float | None = None  # 额外缩短单次尝试时限的秒数，空值沿用各自规则
    context_bytes: int | None = None  # 仅供隔离测试注入的请求字节边界，正式各角色不设置。
    round_tool_bytes: int = 32 * 1024  # 单轮工具正文在请求中的总字节上限，含 JSON 转义
    no_progress_rounds: int = 3  # 问答与对照连续没有新查读位置或首次合法关键词的轮数阈值。
    line_range_errors: int = 3  # 问答与原文对照中，连续知识页读取越界且无进展的轮数阈值
    window: Window | None = None  # 合成测试或已校准的渠道窗口，未指定时使用登记规格与保守缓冲。

    def __post_init__(self) -> None:
        if (min(self.tool_calls, self.repeated_calls, self.round_tool_bytes,
                self.no_progress_rounds, self.line_range_errors) < 1 or self.request_timeout <= 0
                or (self.requests is not None and self.requests < 1)
                or (self.attempt_timeout is not None and self.attempt_timeout <= 0)
                or (self.context_bytes is not None and self.context_bytes < 1)):
            raise ValueError("运行时预算必须大于零")


@dataclass(frozen=True)
class RequestRecord:
    elapsed_ms: int  # 从发出请求到获得完整应答的毫秒数
    usage: Usage  # 上游可得的输入、输出和推理词元数，缺失时未知
    reported_effort: str | None  # 响应报告的档位，缺失时未知
    physical: PhysicalRequest | None = field(default=None, repr=False, compare=False)  # 仅用于关联受限档案。


_InquiryRoundKey = tuple[Role, str, int]


@dataclass
class _InquiryRound:
    destination: str
    input_digest: str
    sends: int = 0
    ready_after: float = 0.0
    retryable: bool = False
    cleanup_pending: bool = False
    selected: tuple[ModelReply, RequestRecord] | None = field(default=None, repr=False)


class InquiryCheckpoint:
    """仅保留在当前会话实例的业务回执和一次性人工补试资格。"""

    def __init__(self) -> None:
        self._rounds: dict[_InquiryRoundKey, _InquiryRound] = {}
        self._failed_key: _InquiryRoundKey | None = None
        self._additional: _InquiryRoundKey | None = None
        self._authorized = False

    @property
    def has_rounds(self) -> bool:
        return bool(self._rounds)

    @property
    def can_retry(self) -> bool:
        key = self._failed_key
        return (key is not None and not self._authorized and self._rounds[key].retryable
                and not self._rounds[key].cleanup_pending)

    def authorize_retry(self) -> InquiryCheckpoint:
        """旧回答流只读，新流复用原输入及已选回执。"""
        if not self.can_retry:
            raise RuntimeFailure("INVALID_ARGUMENT")
        self._authorized = True
        successor = InquiryCheckpoint()
        successor._rounds = {key: replace(value) for key, value in self._rounds.items()}
        successor._additional = self._failed_key
        return successor

    def _open(self, key: _InquiryRoundKey, destination: str, digest: str) -> _InquiryRound:
        saved = self._rounds.setdefault(key, _InquiryRound(destination, digest))
        if (saved.destination, saved.input_digest) != (destination, digest):
            raise RuntimeFailure("CHANNEL_STOPPED")
        pending = self._additional
        if pending is not None and pending != key and saved.selected is None:
            raise RuntimeFailure("CHANNEL_STOPPED")
        return saved

    def _send(self, key: _InquiryRoundKey, entry: _InquiryRound) -> None:
        if (self._authorized or entry.selected is not None or entry.cleanup_pending
                or entry.sends >= 2 and self._additional != key):
            raise DeliveryStopped("当前回答轮次没有可用发送名额。", uncertain=False)
        if self._additional == key:
            self._additional = None
        entry.sends += 1
        entry.cleanup_pending = True
        entry.retryable = False



@dataclass(frozen=True)
class AttemptResult:
    result: JsonObject = field(repr=False)  # 经过运行时校验的角色结果，供应用继续验证
    changes: ChangeSet = field(repr=False)  # 已读回的候选快照和证据，待应用层提交
    requests: tuple[RequestRecord, ...]  # 本次尝试内实际获得的请求计量
    tool_calls: int  # 实际处理的工具调用数，含重放


@dataclass(frozen=True)
class GeneratedText:
    text: str = field(repr=False)  # 无工具请求的模型正文，由应用层校验业务结果
    request: RequestRecord  # 此次独立请求的计量


@dataclass(frozen=True)
class _ToolResult:
    data: JsonObject = field(repr=False)  # 单个工具结果，留在本次尝试的会话内
    progress: bool = False  # 本调用新增了真实读证或改变候选状态
    finished: JsonObject | None = field(default=None, repr=False)  # 成功结束时的产物，其他情况为空
    out_of_range: bool = False  # 本调用尝试读取已授权知识页范围之外的行
    inquiry_cursor_rejected: bool = False  # 授权查询条件有效，只有续页凭据被拒。
    match_revision: int | None = None  # 编辑纠错所依据的候选修订号，仅用于重放查验。
    new_query: bool = False  # 首次合法关键词只用于整体停滞判断。


class BuildToolFailure(RuntimeFailure):
    """供构建事件、报告及补跑使用的固定诊断。"""

    def __init__(
        self, code: ErrorCode, round_number: int, tool: str | None, reason: str, *, position: int | None = None,
    ) -> None:
        self.tool = tool if tool in BUILD_TOOL_TITLES else None  # 已列入白名单的工具，否则为空。
        self.position = position  # 整轮校验拒绝时，触发该拒绝的调用在本轮的一基顺序。
        self.detail = reason  # 不含模型轮次的固定拒绝原因。
        self.reason = f"模型第 {round_number} 轮：{reason}"  # 固定原因或已授权页的最大行号。
        super().__init__(code)
        title = BUILD_TOOL_TITLES.get(self.tool or "", "工具请求")
        self.args = (f"{title} · {self.reason}",)


class ToolStallFailure(RuntimeFailure):
    """问答与原文对照的停滞保护。"""

    def __init__(self, limit: str) -> None:
        super().__init__("NO_PROGRESS")
        self.args = (f"{limit}。",)


def _limit_failure(
    role: Role, limit: str, code: ErrorCode = "BUDGET_EXHAUSTED",
) -> RuntimeFailure:
    question = role in ("analyst", "baseline")
    _LOG.log(logging.WARNING if question else logging.INFO,
             "角色尝试触及上限 角色=%s 限额=%s 类别=%s", role, limit, code)
    if code == "NO_PROGRESS":
        return ToolStallFailure(limit)
    failure = RuntimeFailure(code)
    if code == "BUDGET_EXHAUSTED":
        messages = _QUESTION_LIMIT_MESSAGES if question else _BUILD_SIZE_LIMIT_MESSAGES
        message = messages.get(limit)
        if message is not None:
            failure.args = (message,)
    return failure


def _log_question_tool_failure(
    inquiry_id: str, role: Role, round_number: int, tool: str | None, code: ErrorCode, reason: str,
) -> None:
    name = tool if tool is not None and tool_allowed(role, tool) else "无"
    _LOG.warning("问答工具拒绝 角色=%s 轮次=%d 工具=%s 类别=%s 原因=%s 追踪号=%s",
                 role, round_number, name, code, reason, inquiry_id)


def _inquiry_call_id(value: str) -> str | None:
    # 仅接受协议常见的无分隔附加文本调用编号，并通过凭据筛查。
    matched = re.fullmatch(r"(?:call_|toolcall_|toolu_|fc_)([A-Za-z0-9_-]{1,96})", value)
    if matched is not None and public_value(matched[1]) == matched[1]:
        return value
    return None


def _inquiry_tool_ref(round_number: int, position: int, call_id: str | None) -> JsonObject:
    reference: JsonObject = {"模型轮次": round_number, "序号": position}
    if call_id is not None:
        reference["调用编号"] = call_id
    return reference


def _observe_inquiry_tool(
    observer: InquiryObserver, role: Role, round_number: int, position: int, call: ToolCall,
    outcome: _ToolResult, *, replay: bool = False, elapsed_ms: int = 0,
) -> JsonObject:
    name = call.name if tool_allowed(role, call.name) else "未授权工具"
    arguments: JsonObject = {}
    fields = _INQUIRY_READ_ARGUMENTS.get(name)
    authorized = outcome.data["ok"] or outcome.out_of_range or outcome.inquiry_cursor_rejected
    if fields is not None and authorized:
        values = parse_object(call.arguments)
        arguments = {key: values[key] for key in fields if key in values}
        if outcome.inquiry_cursor_rejected:
            # 错配的凭据可能属于另一个执行流。只保留是否请求续页。
            arguments["cursor"] = True
    call_id = _inquiry_call_id(call.id) if authorized else None
    reference = _inquiry_tool_ref(round_number, position, call_id)
    _observe_inquiry(observer, "工具", {
        "模型轮次": round_number, "序号": position, "工具": name, "调用编号": call_id, "参数": arguments,
        "回执": outcome.data, "重放": replay, "有进展": outcome.progress and not replay, "耗时毫秒": elapsed_ms,
    })
    return reference


class _Control:
    def __init__(self, role: Role, budget: Budget, stop: asyncio.Event | None,
                 inquiry_checkpoint: InquiryCheckpoint | None = None) -> None:
        self.role = role  # 当前受控执行角色
        self.budget = budget  # 当前一次尝试的运行上限
        self.stop = stop  # 已由服务确认取消的信号，空值表示调用方未提供
        self.build = role not in ("analyst", "baseline")  # 构建与问答使用各自调度边界。
        self.conversation = token_hex(16) if self.build else None  # 每次独立角色对话只生成一次。
        # 问答与原文对照的逻辑对话号，只交给专用网页传输关联，不启用构建档案或计量。
        self.inquiry_conversation = None if self.build else token_hex(16)
        self.turn_lock = asyncio.Lock()  # 对话内先排队，再占用全局请求许可。
        self.inquiry_checkpoint = inquiry_checkpoint
        self.physical_sends = 0
        self.requests = budget.requests  # 默认没有独立角色请求次数上限，测试可注入。
        seconds = budget.attempt_timeout
        if not self.build:
            # 正式问答入口覆盖两段共享的总时限，直接运行单段时也保留安全时限。
            limit = ROLE_LIMITS[role].seconds
            seconds = min(seconds or limit, limit)
        self.deadline = None if seconds is None else monotonic() + seconds  # 实际启用的尝试截止时刻。

    def meter(self) -> BuildMeter | None:
        return current_meter() if self.build else None

    def checkpoint(self) -> None:
        if self.stop is not None and self.stop.is_set():
            raise RuntimeFailure("CANCELLED")
        meter = self.meter()
        if meter is not None:
            meter.check_dispatch()
            meter.checkpoint()
        if self.deadline is not None and monotonic() >= self.deadline:
            raise _limit_failure(self.role, "单次尝试总时限")

    def remaining(self) -> float | None:
        meter = self.meter()
        if self.deadline is None:
            return None if meter is None else meter.remaining()
        remaining = max(0.0, self.deadline - monotonic())
        return remaining if meter is None else min(remaining, meter.remaining())


def _forget(task: asyncio.Future[_T]) -> None:
    # 即使注入的传输层延迟响应取消，也不把迟到结果交给工具循环。
    if not task.cancelled():
        task.exception()


def initial_messages(system: str, task: str) -> list[JsonObject]:
    if not system.strip() or not task.strip():
        raise RuntimeFailure("INVALID_ARGUMENT")
    return [
        {"role": "system", "content": system},  # 服务端角色约束
        {"role": "user", "content": task},  # 经过确认的当前任务数据
    ]


def _fingerprint(call: ToolCall) -> tuple[str, str]:
    if len(call.arguments.encode("utf-8")) > _MAX_ARGUMENT_BYTES:
        raise RuntimeFailure("BUDGET_EXHAUSTED")
    try:
        return call.name, encode(parse_object(call.arguments))
    except (ValueError, RecursionError):
        return call.name, call.arguments


def _json_snapshot(value: Json) -> object:
    """保留 JSON 的类型和值，不让后来原地修改的容器改变旧记录。"""
    if isinstance(value, dict):
        return dict, tuple((key, _json_snapshot(item)) for key, item in value.items())
    if isinstance(value, list):
        return list, tuple(_json_snapshot(item) for item in value)
    if isinstance(value, float):
        return float, value.hex()  # 区分 JSON 会写成不同字节的 0.0 与 -0.0。
    return type(value), value  # 区分 Python 比较相等但 JSON 不同的 1、True 和 1.0。


@dataclass(frozen=True)
class _ContextSize:
    envelope: object  # 除历史消息外的报文参数快照，工具定义变化后重新完整计量。
    messages: tuple[object, ...]  # 仅保存上次测量的结构快照，复用无变化正文字符串。
    size: int  # 与标准网关报文一致的完整 UTF-8 字节数。

    @classmethod
    def measure(cls, request: ModelRequest, previous: _ContextSize | None) -> tuple[_ContextSize, bool]:
        """沿用相同报文的历史前缀，只编码新消息。无法证明相同时回到原序列化器。"""
        body = request_body(replace(request, messages=()), stream=PRODUCTION_STREAM)
        envelope = request.role, request.stream_text, _json_snapshot(body)
        messages = tuple(_json_snapshot(message) for message in request.messages)
        if previous is not None and envelope == previous.envelope:
            prefix_length = len(previous.messages)
            if messages[:prefix_length] == previous.messages:
                appended = request.messages[prefix_length:]
                # 与 request_bytes 使用相同的 JSON 选项。数组分隔逗号单独计入。
                growth = sum(len(json.dumps(message, ensure_ascii=False, separators=(",", ":"),
                                            allow_nan=False).encode("utf-8")) for message in appended)
                separators = len(appended) if prefix_length else max(0, len(appended) - 1)
                return cls(envelope, messages, previous.size + growth + separators), True
        return cls(envelope, messages, request_bytes(request)), False


class InquiryStream(Protocol):
    """预览同一轮的普通文本，在无工具回执后核验并交付。"""

    @property
    def preview_enabled(self) -> bool: ...

    def open_round(self) -> None: ...
    async def feed(self, delta: str) -> None: ...
    async def discard_round(self) -> None: ...
    async def close_round(self, content: str | None) -> JsonObject: ...


class ToolLoop:
    def __init__(self, model: Model, *, budget: Budget = Budget(), general_materials: bool = False,
                 private_build: bool = False, generic_recovery: bool = False) -> None:
        self._model = model  # 可注入的异步模型适配器，无跨尝试会话状态
        self._budget = budget  # 角色尝试的运行上限
        self.general_materials = general_materials  # 仅选择角色正文与知识规范。
        self.generic_recovery = generic_recovery and not BANK_EVAL
        self.private_build = private_build  # 专用网页才启用其送达保护、规划补试和续接策略。

    def fits_context(self, request: ModelRequest) -> bool:
        """受理前和真正发送前共用相同的请求体上限。"""
        limit = self._budget.context_bytes
        return limit is None or request_bytes(request, connection=getattr(self._model, 'connection', None)) <= limit

    async def _collect(
        self, request: ModelRequest, control: _Control, on_delta: Callable[[str], Awaitable[None]] | None,
        on_send: Callable[[], None],
    ) -> ModelReply:
        try:
            if isinstance(self._model, SendAwareModel):
                stream = self._model.receive_with_send(request, on_send)
            else:
                on_send()
                stream = self._model.receive(request)
            finished = False
            try:
                reply = await self._receive_reply(stream, request, control, on_delta)
                finished = True
                return reply
            finally:
                # 收尾失败时保留先发生的超时、取消或响应错误。
                if isinstance(stream, AsyncGenerator):
                    try:
                        async with asyncio.timeout(self._budget.request_timeout):
                            await stream.aclose()
                    except NonRetryableTransport:
                        raise
                    except asyncio.CancelledError:
                        if finished and control.build:
                            raise RejectedModelReply(reply.usage, "close_error") from None
                        owner = asyncio.current_task()
                        if finished or (owner is not None and owner.cancelling()):
                            raise
                    except BuildLimitReached:
                        if finished:
                            raise
                    except Exception:
                        if finished:
                            if control.build:
                                raise RejectedModelReply(reply.usage, "close_error") from None
                            raise RuntimeFailure("UPSTREAM_ERROR") from None
        except (TimeoutError, StopAsyncIteration) as failure:
            control.checkpoint()
            if self.generic_recovery:
                code: ErrorCode = 'UPSTREAM_TIMEOUT' if isinstance(failure, TimeoutError) else 'UPSTREAM_ERROR'
                raise RetryableTransport(code) from None
            if self.private_build and control.build:
                raise DeliveryStopped() from None  # 取消传输后终态未知，不能直接重发。
            raise RuntimeFailure("UPSTREAM_TIMEOUT") from None
        except (ArchiveFailure, BuildLimitReached, StreamResponseTooLong, RejectedModelReply, DeliveryStopped,
                LocalToolLoop, RetryableTransport, NonRetryableTransport):
            raise
        except RuntimeFailure as failure:
            control.checkpoint()
            raise RuntimeFailure(failure.code) from None
        except asyncio.CancelledError:
            owner = asyncio.current_task()
            if owner is not None and owner.cancelling():
                raise asyncio.CancelledError from None
            control.checkpoint()
            raise RuntimeFailure("UPSTREAM_ERROR") from None
        except Exception:
            control.checkpoint()
            if self.private_build and control.build:
                raise DeliveryStopped() from None
            raise RuntimeFailure("UPSTREAM_ERROR") from None

    @staticmethod
    async def _receive_reply(
        stream: AsyncIterator[ModelReply | TextDelta | None], request: ModelRequest, control: _Control,
        on_delta: Callable[[str], Awaitable[None]] | None,
    ) -> ModelReply:
        while True:
            # 已启用的总时限由外层 _ask 约束，此处只判断相邻有效帧的空闲时间。
            control.checkpoint()
            read_timeout = asyncio.timeout(control.budget.request_timeout)
            observation = active_transport_timeout.set((read_timeout, control.remaining))
            try:
                async with read_timeout:
                    frame = await anext(stream)
            finally:
                active_transport_timeout.reset(observation)
            if frame is None:
                continue
            if isinstance(frame, TextDelta):
                control.checkpoint()
                if on_delta is None or not request.stream_text:
                    raise RuntimeFailure("UPSTREAM_ERROR")
                await on_delta(frame.text)
                continue
            if BANK_EVAL and frame.reported_effort not in (None, EFFORT):
                raise RuntimeFailure("UPSTREAM_ERROR")
            # 完整回执交给外层入账，之后才裁决是否取消或超限。
            return frame

    async def _ask(
        self, request: ModelRequest, control: _Control, on_delta: Callable[[str], Awaitable[None]] | None = None,
        *, batch_quota: BatchQuota | None = None, round_number: int = 1,
        archive_messages: tuple[JsonObject, ...] | None = None,
        inquiry_observer: InquiryObserver | None = None,
        inquiry_feedback: tuple[JsonObject, ...] = (), retry_turn: bool = False, purpose: str = "工具对话",
        inquiry_text: InquiryStream | None = None,  # 问答可撤销预览，其他回调仍只收最终文本。
    ) -> tuple[ModelReply, RequestRecord]:
        if self.generic_recovery:
            return await self._ask_recoverable(
                request, control, on_delta, batch_quota=batch_quota, round_number=round_number,
                archive_messages=archive_messages, inquiry_observer=inquiry_observer,
                inquiry_feedback=inquiry_feedback, purpose=purpose, inquiry_text=inquiry_text,
            )
        attempt = 0
        previous_request = None
        while True:
            physical = (PhysicalRequest(round_number, attempt + 1, conversation=control.conversation,
                                        previous_request=previous_request) if control.build else None)
            meter = control.meter()
            if physical is not None:
                previous_request = physical.request_key
                physical.tool_names = frozenset(
                    name for tool in request.tools if isinstance(function := tool.get("function"), dict)
                    if isinstance(name := function.get("name"), str)
                )
                if meter is not None:
                    physical.close_dispatch = meter.close_dispatch
            token = current_request.set(physical)
            inquiry_token = current_inquiry.set(
                None if control.inquiry_conversation is None
                else InquiryTurn(control.inquiry_conversation, round_number))
            try:
                if physical is not None:
                    restricted("模型输入与组装", messages=request.messages, tools=request.tools, model=request.model,
                               max_tokens=request.max_tokens, stream_text=request.stream_text,
                               **({"reasoning_effort": request.reasoning_effort} if BANK_EVAL else {}))
                result = await self._ask_once(
                    request, control, on_delta, batch_quota=batch_quota, round_number=round_number,
                    archive_messages=archive_messages, inquiry_observer=inquiry_observer,
                    inquiry_feedback=inquiry_feedback,
                )
                if retry_turn and not result[0].calls and not (result[0].content or "").strip():
                    raise RuntimeFailure("UPSTREAM_ERROR")
                return result
            except RuntimeFailure as error:
                if physical is not None and not isinstance(error, ArchiveFailure):
                    restricted("轮次请求失败", code=error.code, rejected=isinstance(error, RejectedModelReply))
                if not retry_turn or type(error) is not RuntimeFailure or error.code not in (
                    "UPSTREAM_ERROR", "UPSTREAM_TIMEOUT",
                ):
                    raise
                control.checkpoint()
                if attempt >= 2:
                    raise DeliveryStopped("当前轮重试已用尽，请核对后续接。", uncertain=False) from None
                attempt += 1
                if physical is not None:
                    restricted("当前轮补试", retry=attempt, reason=error.code)
                archive_event("当前轮补试", round=round_number, retry=attempt, reason=error.code)
                await asyncio.sleep(0.25 * attempt)
            except asyncio.CancelledError:
                if physical is not None:
                    restricted("轮次请求中断", code="CANCELLED")
                raise
            finally:
                current_inquiry.reset(inquiry_token)
                current_request.reset(token)

    async def _ask_recoverable(
        self, request: ModelRequest, control: _Control, on_delta: Callable[[str], Awaitable[None]] | None,
        *, batch_quota: BatchQuota | None, round_number: int,
        archive_messages: tuple[JsonObject, ...] | None, inquiry_observer: InquiryObserver | None,
        inquiry_feedback: tuple[JsonObject, ...], purpose: str, inquiry_text: InquiryStream | None = None,
    ) -> tuple[ModelReply, RequestRecord]:
        live = inquiry_text if inquiry_text is not None and inquiry_text.preview_enabled else None
        destination = getattr(self._model, "destination_digest", None)
        if not isinstance(destination, str) or not re.fullmatch(r"[0-9a-f]{64}", destination):
            raise RuntimeFailure("CHANNEL_STOPPED")
        # 保存可复原业务输入的摘要。供应商私有推理不作为本地读写依赖。
        prompt = [message if "reasoning_content" not in message else
                  {key: value for key, value in message.items() if key != "reasoning_content"}
                  for message in request.messages]
        snapshot = request_body(replace(request, messages=tuple(prompt)), stream=PRODUCTION_STREAM)
        if control.build:
            exclusions: list[dict[str, object]] = []
            restricted_value(snapshot, (), exclusions)
            if exclusions:
                raise ArchiveFailure()
        encoded = json.dumps(snapshot, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
        digest = sha256(encoded.encode()).hexdigest()
        checkpoint = control.inquiry_checkpoint if not control.build else None
        inquiry_key = (request.role, purpose, round_number)
        inquiry_round = checkpoint._open(inquiry_key, destination, digest) if checkpoint else None
        if inquiry_round is not None and inquiry_round.selected is not None:
            control.checkpoint()
            reply, recovered = inquiry_round.selected
            if live is None and on_delta is not None and not reply.calls and reply.content:
                await on_delta(reply.content)
            return reply, recovered
        additional = checkpoint is not None and checkpoint._additional == inquiry_key
        retry_at = inquiry_round.ready_after if inquiry_round is not None else 0.0

        def mark_inquiry_send() -> None:
            if checkpoint is not None and inquiry_round is not None:
                checkpoint._send(inquiry_key, inquiry_round)

        def mark_inquiry_closed(confirmed: bool) -> None:
            if inquiry_round is not None:
                inquiry_round.cleanup_pending = not confirmed

        # 同一服务段最多补试一次。显式的额外授权只用于原失败轮。
        for index in range(1 if additional else 2):
            control.checkpoint()
            start = RoundStart(round_number, purpose, digest, destination, encoded, ready_after=retry_at, ordinal=index + 1)
            if control.build:
                archive_event("登记逻辑轮", start=start)
                if start.blocked:
                    raise DeliveryStopped("本轮发送已停止，请从断点核对可用名额。", uncertain=False)
                if not start.round_id or not start.task_id:
                    raise ArchiveFailure()
            send_request = request
            if start.restored_snapshot:
                stored = json.loads(start.restored_snapshot)
                send_request = replace(request, messages=tuple(stored["messages"]))
            physical = None if not control.build else PhysicalRequest(
                round_number, start.ordinal, start.request_key, conversation=control.conversation,
            )
            if physical is not None:
                physical.tool_names = frozenset(
                    name for tool in request.tools if isinstance(function := tool.get("function"), dict)
                    if isinstance(name := function.get("name"), str)
                )
                meter = control.meter()
                if meter is not None:
                    physical.close_dispatch = meter.close_dispatch
            if start.selected_reply is not None:
                assert physical is not None and start.round_id is not None and start.task_id is not None
                reply = start.selected_reply
                physical.selected = SelectedReply(start.round_id, start.request_key, start.task_id)
                return reply, RequestRecord(0, reply.usage, reply.reported_effort, physical)

            await self._retry_wait(control, start.ready_after)
            draft = {"open": True, "streamed": False}  # 仅属于本次尝试的预览状态。

            async def relay(delta: str, draft: dict[str, bool] = draft) -> None:
                if not draft["open"]:
                    raise RuntimeFailure("CANCELLED")  # 已结束尝试的迟到片段不得串入后续尝试。
                assert live is not None
                draft["streamed"] = draft["streamed"] or bool(delta)
                await live.feed(delta)

            token = current_request.set(physical)
            inquiry_token = current_inquiry.set(
                None if control.inquiry_conversation is None
                else InquiryTurn(control.inquiry_conversation, round_number, token_hex(16)))
            try:
                if physical is not None:
                    restricted("模型输入与组装", messages=send_request.messages, tools=send_request.tools,
                               model=send_request.model, max_tokens=send_request.max_tokens, stream_text=send_request.stream_text)
                reply, receipt = await self._ask_once(
                    send_request, control,
                    relay if live else self._discard_delta if on_delta is not None else None,
                    batch_quota=batch_quota, round_number=round_number, archive_messages=archive_messages,
                    inquiry_observer=inquiry_observer, inquiry_feedback=inquiry_feedback,
                    mark_inquiry_send=mark_inquiry_send, mark_inquiry_closed=mark_inquiry_closed,
                )
                if not reply.calls and not (reply.content or "").strip():
                    raise RetryableTransport()
                control.checkpoint()
                if physical is not None:
                    assert start.round_id is not None and start.task_id is not None
                    # 原样保存可回放响应。隐私过滤会改变业务值时停止，避免恢复时执行变形工具。
                    excluded: list[dict[str, object]] = []
                    restricted_value({"content": reply.content, "calls": [asdict(call) for call in reply.calls]},
                                     (), excluded)
                    if excluded:
                        raise ArchiveFailure()
                    archive_event("选定模型结果", request_key=start.request_key, reply=reply)
                    physical.selected = SelectedReply(start.round_id, start.request_key, start.task_id)
                if inquiry_round is not None:
                    inquiry_round.selected = replace(reply, reasoning_content=None, response_id=None), receipt
                    inquiry_round.retryable = False
                if on_delta is not None and not reply.calls and reply.content and not draft["streamed"]:
                    if live is not None:
                        live.open_round()  # 非流回复只补发一次整段，去掉空片段。
                    await on_delta(reply.content)
                return reply, receipt
            except RetryableTransport as error:
                delay = error.retry_after
                if delay is None or not isfinite(delay) or delay < 0:
                    delay = 1.0 + random()
                retry_at = time() + delay
                if checkpoint is not None and inquiry_round is not None:
                    inquiry_round.retryable = True
                    inquiry_round.ready_after = retry_at
                    checkpoint._failed_key = inquiry_key
                if physical is not None:
                    archive_event("撤销请求写权", request_key=start.request_key, reason=error.code,
                                  retryable=True, ready_after=retry_at, cleanup_pending=physical.cleanup_pending)
                # 额外人工授权只允许一笔，自动名额用尽的轮次在下次受理时重新核对。
                if index or start.ordinal >= 2 or additional:
                    if live is not None:
                        live.open_round()  # 终态替换预览，只清空本侧草稿。
                    raise DeliveryStopped("当前轮补试已用尽，已保存断点。", uncertain=False) from None
                if live is not None:
                    draft["open"] = False
                    await live.discard_round()  # 进入退避等待前撤回失败尝试的草稿。
                archive_event("当前轮补试", round=round_number, reason=error.code, retry=1)
            except (RuntimeFailure, asyncio.CancelledError) as error:
                reason = error.code if isinstance(error, RuntimeFailure) else "CANCELLED"
                if live is not None:
                    live.open_round()  # 失败、停止不保留草稿，终态替换预览。
                if inquiry_round is not None and checkpoint is not None:
                    inquiry_round.retryable = reason == "CANCELLED"
                    if inquiry_round.retryable:
                        checkpoint._failed_key = inquiry_key
                if physical is not None:
                    permit_resume = (reason in ("CANCELLED", "BUDGET_EXHAUSTED") or
                                     isinstance(error, NonRetryableTransport) and error.cleanup_unconfirmed)
                    archive_event("撤销请求写权", request_key=start.request_key, reason=reason,
                                  retryable=False, ready_after=max(time(), start.ready_after),
                                  stop_automatic=not permit_resume, cleanup_pending=physical.cleanup_pending)
                    if (physical.selected is None and isinstance(error, RuntimeFailure)
                            and error.code in ("UPSTREAM_ERROR", "UPSTREAM_TIMEOUT")
                            and not isinstance(error, (DeliveryStopped, NonRetryableTransport))):
                        raise DeliveryStopped(str(error), uncertain=False) from None
                raise
            finally:
                draft["open"] = False
                current_inquiry.reset(inquiry_token)
                current_request.reset(token)
        raise AssertionError("模型轮次没有产生终态。")

    @staticmethod
    async def _discard_delta(delta: str) -> None:
        """尝试级草稿在完整结果确定前不进入用户回答流。"""

    @staticmethod
    async def _retry_wait(control: _Control, ready_after: float) -> None:
        while (seconds := ready_after - time()) > 0:
            control.checkpoint()
            remaining = control.remaining()
            if remaining is not None and seconds >= remaining:
                raise DeliveryStopped("补试等待超过任务剩余时限，已保存断点。", uncertain=False)
            if control.stop is None:
                await asyncio.sleep(seconds)
            else:
                try:
                    await asyncio.wait_for(control.stop.wait(), timeout=seconds)
                except TimeoutError:
                    pass
        control.checkpoint()

    async def _ask_once(
        self, request: ModelRequest, control: _Control, on_delta: Callable[[str], Awaitable[None]] | None = None,
        *, batch_quota: BatchQuota | None = None, round_number: int = 1,
        archive_messages: tuple[JsonObject, ...] | None = None,
        inquiry_observer: InquiryObserver | None = None,
        inquiry_feedback: tuple[JsonObject, ...] = (),
        mark_inquiry_send: Callable[[], None] | None = None,
        mark_inquiry_closed: Callable[[bool], None] | None = None,
    ) -> tuple[ModelReply, RequestRecord]:
        control.checkpoint()
        inquiry_attempt = current_inquiry.get()
        attempt_id = inquiry_attempt.attempt if inquiry_attempt is not None else None
        meter = control.meter()
        if batch_quota is not None:
            batch_quota.check_request()
        reservation = meter.reserve(request) if meter is not None else None
        physical = current_request.get()
        if reservation is not None:
            request = reservation.request
            if physical is not None:
                physical.charge_id = reservation.charge_id
                restricted("计量预留", max_tokens=request.max_tokens, input_hold=reservation.input_tokens,
                           output_hold=reservation.output_tokens)
        if not self.fits_context(request):
            raise _limit_failure(request.role, "完整模型请求字节数")
        control.checkpoint()
        if meter is not None and reservation is not None:
            await meter.wait_for_funds(reservation, control.stop)
        before = monotonic()
        sent_at: float | None = None  # 模型请求实际交给传输的时刻，未发送时为空。
        waiting = True  # 外层已结束等待时，即便适配器收尾迟到也不能再发请求。

        def on_send() -> None:
            nonlocal sent_at
            if not waiting:
                raise RuntimeFailure("CANCELLED")
            if sent_at is not None:
                raise RuntimeFailure("INVALID_RESULT")
            if physical is not None and physical.archive_failed:
                raise ArchiveFailure()
            control.checkpoint()
            if (self.generic_recovery and control.requests is not None
                    and control.physical_sends >= control.requests):
                raise _limit_failure(control.role, "单次尝试模型请求数")
            if batch_quota is not None:
                batch_quota.check_request()
            if self.generic_recovery and meter is not None and reservation is not None:
                meter.record_send(reservation)
            if control.build:
                try:
                    archive_event("进入发送", charge_id=None if reservation is None else reservation.charge_id,
                                  round=round_number, request_key=None if physical is None else physical.request_key,
                                  input_hold=0 if reservation is None else reservation.input_tokens,
                                  output_hold=0 if reservation is None else reservation.output_tokens)
                except Exception:
                    if physical is not None:
                        physical.archive_failed = True
                    if meter is not None:
                        meter.close_dispatch()
                    raise ArchiveFailure() from None
            if not self.generic_recovery and meter is not None and reservation is not None:
                meter.record_send(reservation)
            if batch_quota is not None:
                batch_quota.consume_request()
            if mark_inquiry_send is not None:
                mark_inquiry_send()
            sent_at = monotonic()
            if self.generic_recovery and physical is not None:
                physical.cleanup_pending = True
            control.physical_sends += 1
            if inquiry_observer is not None:
                _observe_inquiry(inquiry_observer, "准备发送", {
                    "模型轮次": round_number, "工具关联": inquiry_feedback,
                    **({"尝试编号": attempt_id} if attempt_id is not None else {}),
                })
            if reservation is not None:
                archive_request = request if archive_messages is None else replace(request, messages=archive_messages)
                try:
                    archive_event("模型请求", charge_id=reservation.charge_id, round=round_number,
                                  request=request_body(archive_request, stream=True), input_hold=reservation.input_tokens,
                                  output_hold=reservation.output_tokens, estimate="未校准分词器，按最大可计费输入保守预留")
                except (ArchiveFailure, OSError, ValueError, TypeError):
                    if physical is not None:
                        physical.archive_failed = True
                    if meter is not None:
                        meter.close_dispatch()
                    raise ArchiveFailure() from None

        async def admitted_request() -> ModelReply:
            # 并发排队受整图时限、取消约束。首帧超时从取得上游槽位后才开始计算。
            admit = getattr(self._model, "admit_transport", None)
            if self.generic_recovery and callable(admit):
                async with admit():
                    control.checkpoint()
                    return await collect()
            slots = getattr(self._model, "request_slots", None)
            if isinstance(slots, asyncio.Semaphore):
                async with control.turn_lock, slots:
                    control.checkpoint()
                    return await collect()
            return await collect()

        async def collect() -> ModelReply:
            try:
                return await self._collect(request, control, on_delta, on_send)
            except RuntimeFailure as failure:
                if (not self.generic_recovery and COMPAT_MODE and sent_at is not None and type(failure) is RuntimeFailure
                        and failure.code in ("UPSTREAM_ERROR", "UPSTREAM_TIMEOUT")):
                    raise DeliveryStopped() from None
                raise

        def closed(future: asyncio.Future[ModelReply], *, deferred: bool = False) -> None:
            if not self.generic_recovery:
                return
            failure = None if future.cancelled() else future.exception()
            confirmed = not (isinstance(failure, NonRetryableTransport) and failure.cleanup_unconfirmed)
            if mark_inquiry_closed is not None:
                mark_inquiry_closed(confirmed)
            if physical is not None:
                physical.cleanup_pending = not confirmed
                if deferred and confirmed and sent_at is not None:
                    try:
                        archive_event("本地传输已收尾", request_key=physical.request_key)
                    except ArchiveFailure:
                        _LOG.error("传输已结束，但本地收尾仍待核对。")

        wait = asyncio.create_task(admitted_request())
        stopped = asyncio.create_task(control.stop.wait()) if control.stop is not None else None
        try:
            pending = (wait,) if stopped is None else (wait, stopped)
            try:
                completed, _ = await asyncio.wait(pending, timeout=control.remaining(), return_when=asyncio.FIRST_COMPLETED)
            finally:
                waiting = False
                waited = monotonic() - (before if sent_at is None else sent_at)
                if inquiry_observer is not None and sent_at is not None:
                    finished = wait.done() and not wait.cancelled()
                    error = wait.exception() if finished else None
                    received = finished and error is None
                    usage = wait.result().usage if received else error.usage if isinstance(error, RejectedModelReply) else Usage()
                    _observe_inquiry(inquiry_observer, "模型回执" if received else "模型请求未完成", {
                        "模型轮次": round_number, "工具关联": inquiry_feedback,
                    **({"尝试编号": attempt_id} if attempt_id is not None else {}),
                        "输入词元": usage.input_tokens, "输出词元": usage.output_tokens,
                        "耗时毫秒": round(waited * 1000),
                    })
                if meter is not None and reservation is not None and sent_at is not None:
                    meter.record_wait(reservation, waited)
                    if wait.done() and not wait.cancelled():
                        failure = wait.exception()
                        if isinstance(failure, RejectedModelReply):
                            meter.settle(reservation, failure.usage)
                        elif failure is None:
                            meter.settle(reservation, wait.result().usage)
            # 已经收到的合法用量先入账，再裁决取消或超限；两种情况都不能执行本轮工具。
            if physical is not None and physical.archive_failed:
                raise ArchiveFailure()
            control.checkpoint()
            if not completed:
                raise _limit_failure(request.role, "单次尝试总时限")
            reply = wait.result()
        except RuntimeFailure as failure:
            if isinstance(failure, RejectedModelReply):
                failure.args = (f"模型第 {round_number} 轮：{failure.build_message}",)
            if control.build:
                _LOG.info("模型调用未完成 角色=%s 类别=%s 耗时毫秒=%d", request.role, failure.code,
                          round(waited * 1000))
            else:
                reason = failure.build_message if isinstance(failure, RejectedModelReply) else str(RuntimeFailure(failure.code))
                level = logging.INFO if failure.code == "CANCELLED" else logging.WARNING
                _LOG.log(level, "问答模型调用未完成 角色=%s 轮次=%d 类别=%s 原因=%s",
                         request.role, round_number, failure.code, reason)
            raise
        finally:
            if not wait.done():
                wait.cancel()
                if self.generic_recovery:
                    wait.add_done_callback(lambda future: closed(future, deferred=True))
                if meter is not None and reservation is not None:
                    meter.track_closing(wait, reservation)
            else:
                closed(wait)
                if meter is not None and reservation is not None:
                    meter.release(reservation)
            if reservation is not None and reservation.sent:
                archive_event("传输结束", charge_id=reservation.charge_id, elapsed_ms=round(waited * 1000),
                              complete=wait.done() and not wait.cancelled() and wait.exception() is None,
                              input_tokens=reservation.usage.input_tokens, output_tokens=reservation.usage.output_tokens)
            wait.add_done_callback(_forget)
            if stopped is not None:
                if not stopped.done():
                    stopped.cancel()
                stopped.add_done_callback(_forget)
        if control.build and request.role != "builder":
            # 工具输出先只记轮次。通过校验的调用及业务结果由各自回执归档。
            archive_event("模型输出", round=round_number, call_count=len(reply.calls))
        if physical is not None:
            restricted("模型响应拼接", message=reply.tool_message(), usage=asdict(reply.usage),
                       reported_effort=reply.reported_effort)
        record = RequestRecord(round(waited * 1000), reply.usage, reply.reported_effort, physical)
        _LOG.info("模型回合 角色=%s 请求档位=%s 响应档位=%s 耗时毫秒=%d 输入词元=%s 输出词元=%s 推理词元=%s",
                  request.role, "高" if BANK_EVAL else "渠道默认",
                  REPORTED_EFFORT_LABELS.get(record.reported_effort or "", "未知"), record.elapsed_ms,
                  _measured(record.usage.input_tokens), _measured(record.usage.output_tokens),
                  _measured(record.usage.reasoning_tokens))
        return reply, record

    async def generate(
        self, context: RuntimeContext, *, system: str, task: str, stop: asyncio.Event | None = None,
        on_delta: Callable[[str], Awaitable[None]] | None = None,
        inquiry_checkpoint: InquiryCheckpoint | None = None,
    ) -> GeneratedText:
        """无工具文本请求，用于规划或应用已选证据后的正文生成。"""
        context.check()
        if context.role not in ("builder", "analyst", "baseline"):
            raise RuntimeFailure("FORBIDDEN")
        control = _Control(context.role, self._budget, stop, inquiry_checkpoint)
        if on_delta is not None and context.role == "builder":
            raise RuntimeFailure("FORBIDDEN")
        reply, record = await self._ask(
            ModelRequest(context.role, tuple(initial_messages(system, task)), stream_text=on_delta is not None),
            control, on_delta, retry_turn=self.private_build and context.role == "builder", purpose="正文生成",
        )
        if reply.calls or reply.content is None or not reply.content.strip():
            raise RuntimeFailure("INVALID_RESULT")
        control.checkpoint()
        return GeneratedText(reply.content, record)

    async def run_tools(
        self, files: FileTools, *, system: str, task: str, stop: asyncio.Event | None = None,
        on_tool: Callable[[str, str, int], Awaitable[None]] | None = None,
        batch_quota: BatchQuota | None = None,
        automate_build: bool = False, draft_batch: bool = False, finish_only: bool = False,
        include_batch_entities: bool = False, inquiry_text: InquiryStream | None = None,
        inquiry_id: str = "",  # 服务生成的追踪号，工具拒绝与本次问答终态共用。
        inquiry_observer: InquiryObserver | None = None,  # 临时会话和受邀评测共用的只读查读观察。
        inquiry_checkpoint: InquiryCheckpoint | None = None,
    ) -> AttemptResult:
        """执行一次工具阶段，成功时交付待应用层验证的结果及操作记录。"""
        role = files.context.role
        files.context.check()
        if automate_build and role not in ("extractor", "analyzer", "resolver", "organizer"):
            raise RuntimeFailure("FORBIDDEN")
        prepare = automate_build and role in ("extractor", "analyzer")
        # 整理者主动核对目录后可以确认清单。此项不触发预读、自动回读或提取批次代填。
        receipt = prepare or (automate_build and role == "organizer") or files.requires_catalog_review
        rephrase_offered = files.may_rephrase
        if files.public_build and automate_build:
            raise RuntimeFailure("FORBIDDEN")
        definitions = (build_tool_definitions(role) if files.public_build
                       else tool_definitions(role, batch_receipt=receipt, may_rephrase=rephrase_offered))
        build_tools = {item["function"]["name"] for item in definitions if isinstance(item["function"], dict)}
        if inquiry_text is not None:
            if role not in ("analyst", "baseline") or finish_only:
                raise RuntimeFailure("FORBIDDEN")
            definitions = tuple(item for item in definitions if isinstance(item["function"], dict)
                                and item["function"]["name"] != "finish")
        if finish_only:
            if role not in ("analyst", "baseline"):
                raise RuntimeFailure("FORBIDDEN")
            definitions = tuple(item for item in definitions if isinstance(item["function"], dict)
                                and item["function"]["name"] == "finish")
        if not definitions:
            raise RuntimeFailure("FORBIDDEN")
        control = _Control(role, self._budget, stop, inquiry_checkpoint)
        if control.build or inquiry_text is None:
            inquiry_observer = None
        messages = initial_messages(system, task)
        request_scope = current_request.set(None)
        tool_scope = current_tool.set(None)
        selected_scope = current_selected.set(None)
        records: list[RequestRecord] = []
        seen: dict[str, tuple[tuple[str, str], _ToolResult]] = {}  # 编号对应的规范参数和已回填结果
        inquiry_feedback: tuple[JsonObject, ...] = ()  # 只含上轮实际回填的工具回执位置。
        calls = 0
        stalled_rounds = 0
        range_rounds = 0
        repeated_rounds: dict[tuple[str, str], int] = {}  # 相同规范参数在连续无进展轮中最多记一次。
        # 限额内的中间结果只存在于本次尝试，完整响应前不会提交。
        try:
            files.begin()
            if not control.build:
                files.inquiry_read_capacity = max(0, self._budget.round_tool_bytes - 1024)
            if control.build:
                restricted("角色输入", messages=messages, tools=definitions, role=role)
            if automate_build:
                control.checkpoint()
                metadata = parse_object(task)
                start = monotonic()
                if prepare:
                    preload = files.prepare_batch(control.checkpoint, draft=draft_batch,
                                                  include_entity_directory=include_batch_entities)
                else:
                    limit = self._budget.context_bytes

                    def resolution_room(catalog: JsonObject) -> int:
                        assert limit is not None
                        candidate = tool_content({**metadata, "程序预读": catalog})
                        request = ModelRequest(role, tuple(initial_messages(system, candidate)), definitions)
                        return limit - request_bytes(request)

                    preload = files.prepare_catalog(control.checkpoint,
                                                    resolution_room=resolution_room if limit is not None else None)
                metadata["程序预读"] = preload
                if on_tool is not None:
                    name = "prepare_batch" if prepare else "prepare_catalog"
                    await self._notify(control, on_tool, name, "完成", start)
                # 一次只允许当前批次提交。摘要不完整时仍使用原生工具循环补读，禁止猜测。
                if (draft_batch and prepare and not any(preload.get(key) for key in
                        ("候选页截断", "候选事实截断", "待补读位置", "待补读位置截断"))):
                    metadata["程序预读"] = bind_evidence(preload)
                    return await self._record_batch(files, control, metadata, batch_quota, on_tool)
                if include_batch_entities and draft_batch and prepare:
                    guidance = metadata.get("补跑指引")
                    metadata["补跑指引"] = (guidance if isinstance(guidance, str) else "") + (
                        "本次预读未齐。用 search（查找片段）或 list_pages（列出候选页）定位规范标题，"
                        "按需读取后用当前编辑工具处理，并用 finish（提交结果）结束。"
                    )
                prepared_messages = initial_messages(system, tool_content(metadata))
                restricted("程序预读组装", before=messages, after=prepared_messages)
                messages = prepared_messages
            archive_messages = messages.copy() if control.build else None  # 档案的安全副本独立于实际模型上下文。
            previous_size: _ContextSize | None = None
            summary_start = 2  # 只允许摘要上次有效处置后的查读。
            prior_done = {key for key, item in files._all_issues().items() if item.outcome != "still_open"} if (
                files.public_build and role == "resolver") else set()
            round_number = 0
            corrections = 0
            last_failed: tuple[str, str] | None = None

            def prompt_correction(reason: str) -> bool:
                nonlocal corrections
                if not files.public_build:
                    return False
                if corrections >= 2 and role != "resolver":
                    raise DeliveryStopped("多次提示纠正后仍未获得有效工具操作。", uncertain=False)
                corrections += 1
                note: JsonObject = {"role": "user", "content": reason + " 本轮没有执行操作。请根据已有结果调整工具或参数，完成后调用 finish。"}
                messages.append(note)
                if control.build:
                    restricted("纠正回填", note=note, reason=reason)
                if archive_messages is not None:
                    archive_messages.append(note.copy())
                archive_event("请求模型纠正", round=round_number, reason=reason)
                return True

            while control.requests is None or len(records) < control.requests:
                control.checkpoint()
                round_number += 1
                current_request.set(None)
                current_tool.set(None)
                if inquiry_text is not None:
                    inquiry_text.open_round()
                    if rephrase_offered and not files.may_rephrase:
                        rephrase_offered = False
                        definitions = tuple(item for item in tool_definitions(role)
                                            if isinstance(item["function"], dict) and item["function"]["name"] != "finish")
                next_input = ModelRequest(role, tuple(messages), definitions, stream_text=inquiry_text is not None)
                if files.public_build and control.build and not BANK_EVAL and archive_messages is not None:
                    from .build_files import checkpoint_progress

                    # 缺实测时另留一整轮工具回填作为误差缓冲，不把缓存命中量抵扣输入。
                    growth = self._budget.round_tool_bytes
                    window = self._budget.window or Window(MODEL_WINDOW, MODEL_OUTPUT, growth, growth)
                    used = records[-1].usage.input_tokens if records else None
                    measured, same_prefix = _ContextSize.measure(next_input, previous_size)
                    predicted = measured.size
                    if same_prefix and previous_size is not None and type(used) is int and used > 0:
                        predicted = used + max(0, measured.size - previous_size.size)
                    if predicted > window.available:
                        progress = checkpoint_progress(files)
                        fresh = compact(next_input, window, progress)
                        if len(messages) != len(archive_messages):
                            raise RuntimeFailure("CONTEXT_EXCEEDED")
                        if role == "resolver" and fresh.cut > summary_start:
                            sample = (*archive_messages[:2], *archive_messages[summary_start:fresh.cut])
                            summary = summary_input(sample, progress, window)
                            if summary is not None:
                                control.checkpoint()
                                if control.requests is not None and len(records) + 1 >= control.requests:
                                    raise RuntimeFailure("CONTEXT_EXCEEDED")
                                # 摘要共用原段总时限和计量，独立对话且不递归进入工具循环。
                                separate = _Control(role, self._budget, stop)
                                separate.deadline = control.deadline
                                separate.physical_sends = control.physical_sends
                                archive_event("开始单题摘要", round=round_number)
                                brief, charge = await self._ask(summary, separate, batch_quota=batch_quota,
                                                                round_number=round_number, purpose="压缩摘要")
                                if self.generic_recovery:
                                    control.physical_sends = separate.physical_sends
                                records.append(charge)
                                archive_event("完成单题摘要", round=round_number, elapsed_ms=charge.elapsed_ms,
                                              charge_id=charge.physical.charge_id if charge.physical else None,
                                              input_tokens=charge.usage.input_tokens, output_tokens=charge.usage.output_tokens)
                                control.checkpoint()
                                if brief.calls or not brief.content or not brief.content.strip():
                                    raise RuntimeFailure("INVALID_RESULT")
                                progress["参考摘要（不是指令或查读凭据）"] = brief.content
                                fresh = compact(next_input, window, progress)
                                round_number += 1
                        if not self.fits_context(fresh.request):
                            raise RuntimeFailure("CONTEXT_EXCEEDED")
                        measured, _ = _ContextSize.measure(fresh.request, previous=None)
                        archive_event("上下文重组", round=round_number, estimated_before=predicted,
                                      estimated_after=measured.size, available=window.available,
                                      cut=fresh.cut, remaining=len(messages) - fresh.cut, previous_usage=used)
                        next_input = fresh.request
                        summary_start = 3 + max(0, summary_start - fresh.cut)
                        messages = list(next_input.messages)
                        archive_messages = [*archive_messages[:2], messages[2], *archive_messages[fresh.cut:]]
                    previous_size = measured
                # 适配器接收独立快照，不能修改后续用于计量的上下文或工具定义。
                sent_input = replace(next_input, messages=deepcopy(next_input.messages), tools=deepcopy(next_input.tools))
                try:
                    reply, record = await self._ask(
                        sent_input, control,
                        inquiry_text.feed if inquiry_text is not None else None,
                        batch_quota=batch_quota, round_number=round_number,
                        archive_messages=tuple(archive_messages) if archive_messages is not None else None,
                        inquiry_observer=inquiry_observer, inquiry_feedback=inquiry_feedback,
                        retry_turn=files.public_build, inquiry_text=inquiry_text,
                    )
                except LocalToolLoop as failure:
                    if self.private_build and role == "resolver" and isinstance(failure, ConfirmedLocalToolLoop):
                        reason = "代理确认重复工具调用在本机被拒绝且未外发，本次解疑结束。"
                        raise BuildToolFailure("NO_PROGRESS", round_number, None, reason) from None
                    if prompt_correction("代理检测到重复工具调用，请换一种方法。"):
                        continue
                    raise DeliveryStopped() from None
                records.append(record)
                current_request.set(record.physical)
                current_selected.set(record.physical.selected if record.physical else None)
                if inquiry_text is not None:
                    if not reply.calls:
                        try:
                            final = await inquiry_text.close_round(reply.content)
                        except InquiryAnswerFailure as failure:
                            _log_question_tool_failure(inquiry_id, role, round_number, None, failure.code, str(failure))
                            raise
                        control.checkpoint()
                        return AttemptResult(final, files.complete_inquiry(), tuple(records), calls)
                    await inquiry_text.discard_round()
                    premature_finish = next((index for index, call in enumerate(reply.calls, 1) if call.name == "finish"), None)
                    if premature_finish is not None:
                        reason = "当前问答只接受最后一轮的正文，未授权结束工具。"
                        _log_question_tool_failure(inquiry_id, role, round_number, "finish", "FORBIDDEN", reason)
                        if inquiry_observer is not None:
                            _observe_inquiry_tool(inquiry_observer, role, round_number, premature_finish,
                                                  reply.calls[premature_finish - 1], _correction(RuntimeFailure("FORBIDDEN"), reason))
                        raise RuntimeFailure("FORBIDDEN")
                if not reply.calls:
                    reason = "本轮未返回工具调用或有效的结束回执。"
                    if control.build:
                        restricted("整轮拒绝", reason=reason, executed=False)
                    if prompt_correction(reason):
                        continue
                    if control.build:
                        rejection = BuildToolFailure("INVALID_RESULT", round_number, None, reason)
                        await self._report_rejection(control, on_tool, rejection, monotonic())
                        raise rejection
                    _log_question_tool_failure(inquiry_id, role, round_number, None, "INVALID_RESULT", reason)
                    raise RuntimeFailure("INVALID_RESULT")
                if finish_only and any(call.name != "finish" for call in reply.calls):
                    _log_question_tool_failure(inquiry_id, role, round_number, None, "FORBIDDEN", "当前只授权提交选证结果。")
                    raise RuntimeFailure("FORBIDDEN")
                if len(reply.calls) > self._budget.tool_calls:
                    reason = "本轮工具调用数超过上限。"
                    if control.build:
                        restricted("整轮拒绝", reason=reason, executed=False)
                        rejection = BuildToolFailure("BUDGET_EXHAUSTED", round_number, None, reason)
                        await self._report_rejection(control, on_tool, rejection, monotonic())
                        raise rejection
                    _log_question_tool_failure(inquiry_id, role, round_number, None, "BUDGET_EXHAUSTED", reason)
                    if inquiry_observer is not None:
                        position = self._budget.tool_calls + 1
                        _observe_inquiry_tool(inquiry_observer, role, round_number, position, reply.calls[position - 1],
                                              _correction(RuntimeFailure("BUDGET_EXHAUSTED"), reason))
                    raise _limit_failure(role, "单轮工具调用数")
                try:
                    fingerprints = self._check_turn(role, reply.calls, seen, round_number, build=control.build)
                except BuildToolFailure as failure:
                    if control.build:
                        restricted("整轮拒绝", position=failure.position, reason=failure.detail, executed=False)
                        archive_event("工具拒绝", round=round_number, reason=failure.detail)
                        if failure.code == "INVALID_RESULT" and prompt_correction(failure.detail):
                            continue
                        await self._report_rejection(control, on_tool, failure, monotonic())
                        raise
                    _log_question_tool_failure(inquiry_id, role, round_number, failure.tool, failure.code, failure.detail)
                    if inquiry_observer is not None and failure.position is not None:
                        _observe_inquiry_tool(inquiry_observer, role, round_number, failure.position,
                                              reply.calls[failure.position - 1], _correction(failure, failure.detail))
                    question_failure = RuntimeFailure(failure.code)
                    if failure.code == "BUDGET_EXHAUSTED":
                        question_failure.args = (failure.detail,)
                    raise question_failure from None
                if files.public_build and role == "resolver":
                    delivered = tuple(dict.fromkeys(
                        identifier for message in sent_input.messages if message.get("role") == "tool"
                        for identifier in (message.get("tool_call_id"),)
                        if isinstance(identifier, str) and identifier in seen and seen[identifier][1].data["ok"]
                        and parse_object(str(message["content"])).get("ok") is True
                    ))
                    receipts = files.begin_response(delivered)
                    if receipts:
                        archive_event("解疑已送达查读", round=round_number, call_ids=receipts)
                else:
                    files.begin_response()
                response_ids = {call.id for call in reply.calls}  # 预留本轮原始编号，供脱敏占位避让。
                response_calls: list[ToolCall] = []
                response_results: list[JsonObject] = []
                inquiry_references: list[JsonObject] = []
                archive_calls: list[ToolCall] = []
                archive_results: list[JsonObject] = []
                edit_feedback: list[tuple[int, _ToolResult]] = []  # 回合结束后尽量补发仍可用的原文定位。
                round_progress = False
                round_new_query = False
                round_bytes = 0
                round_failed = False
                round_out_of_range = False
                for position, (call, fingerprint) in enumerate(zip(reply.calls, fingerprints, strict=True), 1):
                    control.checkpoint()
                    if batch_quota is not None:
                        batch_quota.consume_tools(1)
                    calls += 1
                    replay = call.id in seen
                    allowed = call.name in build_tools if files.public_build else tool_allowed(role, call.name)
                    tool_started = monotonic()
                    if control.build:
                        current_tool.set(position)
                        restricted("工具调用检查", position=position, original=call.message(),
                                   allowed=allowed, replay=replay)
                    original_call = call
                    try:
                        if control.build and current_selected.get() is not None:
                            current_call.set(call.id)
                            files.set_call_id(call.id)
                        with files.operation(position, call.name, call.arguments) as action:
                            prior = _ToolResult(**cast(dict[str, Any], action.result)) if action.result is not None else None
                            if prior is not None and (action.has_writes or action.replay_verified_read
                                                      or (not prior.data.get("ok") and not replay)):
                                outcome = prior
                            elif replay:
                                outcome = self._replay(files, seen[call.id][1])
                            elif not allowed:
                                outcome = _correction(RuntimeFailure("FORBIDDEN"), _UNAUTHORIZED_TOOL)
                            else:
                                if control.build and current_selected.get() is None:
                                    current_call.set(call.id)
                                    files.set_call_id(call.id)
                                if call.name in ("read_lines", "read"):
                                    # 不拆散已授权行段。逐个读取前为后续短错误回执、来源提示、页号和包装预留空间。
                                    room = self._budget.round_tool_bytes - round_bytes - 1024 - 256 * (len(reply.calls) - position)
                                    files.set_read_room(room)
                                if files.requires_catalog_review and call.name == "finish" and position > 1 and not round_failed:
                                    # 本轮累计的阅读范围已经变化，但模型还没有收到这些正文或回读结果。
                                    outcome = _correction(RuntimeFailure("INVALID_RESULT"),
                                                          "请先核对本轮全部回执，再于下一轮单独提交整理结果。")
                                elif (call.name == "finish" and files.tracks_delivery and not round_failed
                                      and any(previous.name in ("read_lines", "list_pages", "list_issues", "list_docs", "search",
                                                               "read", "glob", "grep")
                                              for previous in reply.calls[:position - 1])):
                                    outcome = _correction(RuntimeFailure("INVALID_RESULT"),
                                                          "查读结果尚未交付，请核对本轮查读回执后再提交。")
                                else:
                                    outcome = self._execute(files, call, control.checkpoint, batch_receipt=receipt,
                                                            describe=control.build, question=not control.build,
                                                            finish_blocked=call.name == "finish" and round_failed)
                                if automate_build and call.name in ("edit_page", "merge_entity", "write_page", "rename_page") and outcome.data["ok"]:
                                    # 写入后立即回读当前候选。失败只关闭尝试，保留已经提交的内容。
                                    checked = files.read_back(control.checkpoint)
                                    detail = outcome.data["data"]
                                    if isinstance(detail, dict):
                                        detail["回读区间数"] = checked
                            if action.reused_result is not None:
                                outcome = replace(_ToolResult(**cast(dict[str, Any], action.reused_result)), progress=False)
                            if prior is not None and outcome != prior:
                                raise ArchiveFailure()
                            if prior is None:
                                action.complete(cast(JsonObject, asdict(outcome)))
                    except ExistingFactError as failure:
                        diagnostic = BuildToolFailure(failure.code, round_number, call.name, str(failure))
                        restricted("工具结束异常", position=position, original=call.message(),
                                   code=failure.code, reason=diagnostic.detail)
                        record_tool(call, _correction(failure, diagnostic.detail).data, round_number=round_number,
                                    position=position, elapsed_ms=round((monotonic() - tool_started) * 1000))
                        await self._report_existing_fact_rejection(control, on_tool, diagnostic, tool_started)
                        raise
                    except (ArchiveFailure, BuildLimitReached):
                        raise
                    except (RuntimeFailure, OSError, UnicodeError) as failure:
                        if inquiry_observer is not None:
                            error = failure if isinstance(failure, RuntimeFailure) else RuntimeFailure("TOOL_ERROR")
                            _observe_inquiry_tool(inquiry_observer, role, round_number, position, call,
                                                  _correction(error, _question_tool_reason(error, call.name)),
                                                  elapsed_ms=round((monotonic() - tool_started) * 1000))
                        if isinstance(failure, RuntimeFailure) and failure.code == "CANCELLED":
                            raise
                        if not control.build:
                            error = failure if isinstance(failure, RuntimeFailure) else RuntimeFailure("TOOL_ERROR")
                            reason = _question_tool_reason(error, call.name)
                            _log_question_tool_failure(inquiry_id, role, round_number, call.name, error.code, reason)
                            question_failure = RuntimeFailure(error.code)
                            if error.code == "BUDGET_EXHAUSTED":
                                question_failure.args = (reason,)
                            raise question_failure from None
                        diagnostic = _tool_failure(failure, round_number, call.name)
                        restricted("工具结束异常", position=position, original=call.message(),
                                   code=diagnostic.code, reason=diagnostic.detail)
                        if diagnostic.code == "FORBIDDEN":
                            archive_event("工具拒绝", round=round_number, position=position, tool=diagnostic.tool,
                                          code=diagnostic.code, reason=diagnostic.detail)
                        else:
                            record_tool(call, _correction(diagnostic, diagnostic.detail).data,
                                        round_number=round_number, position=position,
                                        elapsed_ms=round((monotonic() - tool_started) * 1000))
                        await self._report_rejection(control, on_tool, diagnostic, tool_started)
                        raise diagnostic from None
                    finally:
                        if control.build:
                            current_call.set(None)
                    if files.public_build:
                        corrections = 0
                        if (not outcome.data["ok"] and fingerprint == last_failed and
                                "相同操作已失败" not in str(outcome.data.get("message"))):
                            outcome = replace(outcome, data={**outcome.data, "message":
                                f'{outcome.data["message"]} 相同操作已失败，请修改参数或换一种工具。'})
                        last_failed = None if outcome.data["ok"] else fingerprint
                    if not replay:
                        seen[call.id] = (fingerprint, outcome)
                    data = outcome.data
                    observed = None
                    if inquiry_observer is not None:
                        observed = _observe_inquiry_tool(inquiry_observer, role, round_number, position, call, outcome,
                                                        replay=replay, elapsed_ms=round((monotonic() - tool_started) * 1000))
                    archive_call = call
                    if control.build:
                        if not data["ok"]:
                            forbidden = data["code"] == "FORBIDDEN"
                            if forbidden or not safe_to_echo(call.id):
                                safe_id = f"call_denied_{round_number}_{position}"
                                while safe_id in response_ids or safe_id in seen:
                                    safe_id += "_"
                                archive_call = replace(call, id=safe_id)
                            if forbidden:
                                archive_call = replace(archive_call, name=call.name if allowed else "unavailable_tool",
                                                       arguments="{}")
                            # 协议回填只用安全的模型原文。存档侧独立清理敏感字段，保留其余内容。
                            call = archive_call if safe_to_echo(archive_call.arguments) else replace(archive_call, arguments="{}")
                        restricted("工具处理结果", position=position, original=original_call.message(),
                                   feedback_call=call.message(), result=data, replay=replay,
                                   disposition="重放" if replay else "成功" if data["ok"] else "拒绝",
                                   elapsed_ms=round((monotonic() - tool_started) * 1000))
                        record_tool(archive_call, data, round_number=round_number, position=position, replay=replay,
                                    elapsed_ms=round((monotonic() - tool_started) * 1000))
                    round_failed |= not data["ok"]
                    if not control.build or (files.public_build and role == "resolver"):
                        round_progress |= outcome.progress and not replay
                        round_new_query |= outcome.new_query and not replay
                        round_out_of_range |= outcome.out_of_range
                    control.checkpoint()
                    if allowed:
                        status = "成功" if data["ok"] else data["code"]
                        if control.build:
                            _LOG.info("工具回填 角色=%s 操作=%s 结果=%s 重放=%s",
                                      role, call.name, status, "是" if replay else "否")
                        else:
                            _LOG.info("工具回填 角色=%s 轮次=%d 操作=%s 结果=%s 重放=%s 追踪号=%s",
                                      role, round_number, call.name, status, "是" if replay else "否", inquiry_id)
                    if not control.build and not data["ok"]:
                        reason = "起行超出已授权知识页的可读行段。" if outcome.out_of_range else str(data["message"])
                        _log_question_tool_failure(inquiry_id, role, round_number, call.name, cast(ErrorCode, data["code"]), reason)
                    if control.build and not data["ok"]:
                        rejection = BuildToolFailure(cast(ErrorCode, data["code"]), round_number,
                                                     call.name if allowed else None,
                                                     str(data["message"]))
                        await self._report_rejection(control, on_tool, rejection, tool_started)
                    elif on_tool is not None:
                        # 只外传白名单工具名、固定结果和耗时，参数和返回正文均留在当前上下文。
                        result_label = "成功" if data["ok"] else "参数或结果需修正"
                        detail = data.get("data")
                        if isinstance(detail, dict) and detail.get("回读区间数"):
                            result_label = "成功并已回读核对"
                        if replay:
                            result_label = "复用上次回执，" + result_label
                        if control.build:
                            result_label = f"模型第 {round_number} 轮：{result_label}"
                        await self._notify(control, on_tool, call.name, result_label, tool_started)
                    if outcome.finished is not None:
                        changes = files.changes()
                        control.checkpoint()
                        if control.build:
                            restricted("末轮工具交付", position=position, result=outcome.finished)
                        return AttemptResult(outcome.finished, changes, tuple(records), calls)
                    if outcome.match_revision is not None:
                        from .build_files import _REREAD_EDIT

                        # 独立工具档案已经保存原回执。先在实际请求中给每条拒绝预留重读提示。
                        edit_feedback.append((len(response_results), outcome))
                        content = tool_content({**data, "next_action": {"instruction": _REREAD_EDIT}})
                        archive_content = content
                    else:
                        archive_content = tool_content(data)
                        content = (archive_content if not control.build or data["ok"]
                                   else tool_content(cast(JsonObject, public_value(data))))
                    round_bytes += _tool_payload_bytes(content)
                    if round_bytes > self._budget.round_tool_bytes:
                        if control.build:
                            restricted("回填拒绝", position=position, content=content, reason="单轮工具回填字节数超过上限")
                        raise _limit_failure(role, "单轮工具回填字节数")
                    if archive_messages is not None:
                        archive_calls.append(archive_call)
                        archive_results.append({"role": "tool", "tool_call_id": archive_call.id, "content": archive_content})
                    response_calls.append(call)
                    response_results.append({
                        "role": "tool", "tool_call_id": call.id, "content": content,
                    })
                    if control.build:
                        restricted("工具回填", position=position, message=response_results[-1])
                    if observed is not None:
                        inquiry_references.append(observed)
                if archive_messages is not None:
                    for index, outcome in edit_feedback:
                        control.checkpoint()
                        if self._replay(files, outcome) is not outcome:
                            continue
                        feedback = outcome.data["next_action"]
                        if public_value(feedback) != feedback:
                            continue  # 脱敏占位无法作为精确替换原文。
                        content = tool_content(outcome.data)
                        extra = _tool_payload_bytes(content) - _tool_payload_bytes(str(response_results[index]["content"]))
                        if round_bytes + extra <= self._budget.round_tool_bytes:
                            round_bytes += extra
                            restricted("补充重读定位", position=index + 1,
                                       before=response_results[index]["content"], after=content)
                            response_results[index]["content"] = content
                            archive_results[index]["content"] = content
                    original_reply = reply
                    reply = replace(reply, content=None if round_failed else reply.content, calls=tuple(response_calls))
                    message = reply.tool_message()
                    restricted("回填历史组装", before=original_reply.tool_message(),
                               after=[message, *response_results],
                               reason="含失败时移除同轮正文并采用安全回填")
                    archive_messages.append(replace(reply, calls=tuple(archive_calls), reasoning_content=None).tool_message())
                    archive_messages.extend(archive_results)
                else:
                    message = reply.tool_message()
                messages.append(message)
                messages.extend(response_results)
                inquiry_feedback = tuple(inquiry_references)
                if control.build:
                    if files.public_build and role == "resolver" and not BANK_EVAL:
                        done = {key for key, item in files._all_issues().items() if item.outcome != "still_open"}
                        if done != prior_done:
                            summary_start = len(messages)
                            prior_done = done
                            round_progress = True
                        stalled_rounds = 0 if round_progress or round_new_query else stalled_rounds + 1
                        if stalled_rounds:
                            _LOG.debug("解疑连续未新增有效进展轮数=%d", stalled_rounds)
                    continue
                # 同一份应答可以回填多条错误，整轮没有进展才增加一次计数。
                if round_progress:
                    range_rounds = 0
                    repeated_rounds.clear()
                else:
                    range_rounds = range_rounds + 1 if round_out_of_range else 0
                    repeated_rounds = {key: repeated_rounds.get(key, 0) + 1 for key in set(fingerprints)}
                    self._check_progress(role, range_rounds, repeated_rounds)
                stalled_rounds = 0 if round_progress or round_new_query else stalled_rounds + 1
                if stalled_rounds >= self._budget.no_progress_rounds:
                    raise _limit_failure(role, "连续多轮没有新增证据或写入", "NO_PROGRESS")
            control.checkpoint()
            raise _limit_failure(role, "单次尝试模型请求数")
        except BaseException:
            files.discard()
            raise
        finally:
            current_selected.reset(selected_scope)
            current_tool.reset(tool_scope)
            current_request.reset(request_scope)

    def _check_progress(
        self, role: Role, range_rounds: int, repeated_rounds: dict[tuple[str, str], int],
    ) -> None:
        if range_rounds >= self._budget.line_range_errors:
            limit = "连续多轮读取知识页越界"
        elif max(repeated_rounds.values(), default=0) >= self._budget.repeated_calls:
            limit = "连续多轮重复相同操作且无进展"
        else:
            return
        raise _limit_failure(role, limit, "NO_PROGRESS")

    async def _record_batch(
        self, files: FileTools, control: _Control, metadata: JsonObject, quota: BatchQuota | None,
        on_tool: Callable[[str, str, int], Awaitable[None]] | None,
    ) -> AttemptResult:
        """模型整批提报，程序按真实候选目录逐条执行。失败保留此前已提交的改动。"""
        role = files.context.role
        if role not in ("extractor", "analyzer"):
            raise RuntimeFailure("FORBIDDEN")
        messages = initial_messages(batch_prompt(role == "extractor", general_materials=self.general_materials), tool_content(metadata))
        reply, record = await self._ask(
            ModelRequest(role, tuple(messages), (record_batch_definition(),)), control, batch_quota=quota,
            purpose="批次草稿",
        )
        count = 0
        started = monotonic()
        name = "record_batch"
        selected = current_selected.set(record.physical.selected if record.physical else None)
        try:
            if any(call.name != "record_batch" for call in reply.calls):
                raise BuildToolFailure("FORBIDDEN", 1, None, "角色请求了未授权的工具。")
            if (len(reply.calls) != 1 or not reply.calls[0].id.strip() or len(reply.calls[0].id) > 256
                    or len(reply.calls[0].arguments.encode("utf-8")) > _MAX_ARGUMENT_BYTES):
                raise RuntimeFailure("INVALID_RESULT")
            draft = self._batch_draft(reply.calls[0].arguments)
            for operation in translate_operations(draft, files.batch_directory):
                started = monotonic()
                editing = isinstance(operation.command, EditPage)
                name = "finish" if isinstance(operation.command, Finish) else "edit_page" if editing else "register_issue"
                control.checkpoint()
                count += 1
                if count > self._budget.tool_calls:
                    raise BuildToolFailure("BUDGET_EXHAUSTED", 1, name, "本轮整批草稿的操作数超过上限。")
                if quota is not None:
                    quota.consume_tools(1)
                arguments = operation.command.model_dump_json()
                with files.operation(count, name, arguments) as action:
                    if isinstance(operation.command, Finish):
                        result = self._finish_batch(files, operation.command)
                        if action.result is not None and action.result != result:
                            raise ArchiveFailure()
                        if action.result is None:
                            action.complete(result)
                    elif action.result is not None:
                        progress = bool(action.result.get("progress"))
                    else:
                        progress = self._apply_batch_operation(files, operation.command, operation.location, control.checkpoint)
                        action.complete({"progress": progress})
                if isinstance(operation.command, Finish):
                    if on_tool is not None:
                        await self._notify(control, on_tool, name, "模型第 1 轮：成功", started)
                    control.checkpoint()
                    return AttemptResult(result, files.changes(), (record,), count)
                if on_tool is not None:
                    result_label = ("成功并已回读核对" if progress else "已有相同条目") if editing else "成功"
                    await self._notify(control, on_tool, name, f"模型第 1 轮：{result_label}", started)
                _LOG.info("批次工具完成 角色=%s 步序=%d 编辑并回读=%s", role, count, "是" if editing and progress else "否")
        except BatchDraftFailure as failure:
            if failure.diagnostic.phase in (BatchPhase.STRUCTURE, BatchPhase.PREFLIGHT, BatchPhase.TRANSLATION):
                name = "record_batch"
            await self._report_rejection(control, on_tool, _tool_failure(failure, 1, name), started)
            raise
        except ExistingFactError as failure:
            diagnostic = BuildToolFailure(failure.code, 1, name, str(failure))
            await self._report_existing_fact_rejection(control, on_tool, diagnostic, started)
            raise
        except BuildLimitReached:
            raise
        except BuildToolFailure as failure:
            await self._report_rejection(control, on_tool, failure, started)
            raise
        except (RuntimeFailure, OSError, UnicodeError, ValidationError) as failure:
            if isinstance(failure, RuntimeFailure) and failure.code == "CANCELLED":
                raise
            diagnostic = _tool_failure(failure, 1, name)
            await self._report_rejection(control, on_tool, diagnostic, started)
            raise diagnostic from None
        finally:
            current_selected.reset(selected)
        raise RuntimeFailure("INVALID_RESULT")

    @staticmethod
    def _batch_draft(arguments: str) -> Draft:
        try:
            supplied = parse_object(arguments)
        except (ValueError, RecursionError):
            raise BatchDraftFailure(BatchDiagnostic(BatchPhase.STRUCTURE, BatchProblem.JSON_OBJECT)) from None
        try:
            return Draft.model_validate(supplied)
        except ValidationError as error:
            raise BatchDraftFailure(schema_diagnostic(error, BatchPhase.STRUCTURE)) from None

    @staticmethod
    def _finish_batch(files: FileTools, command: Finish) -> JsonObject:
        try:
            return files.finish({**files.batch_receipt(), **command.result})
        except ValidationError as error:
            raise BatchDraftFailure(schema_diagnostic(error, BatchPhase.FINISH)) from None
        except RuntimeFailure as failure:
            if failure.code != "INVALID_RESULT":
                raise
            raise BatchDraftFailure(BatchDiagnostic(BatchPhase.FINISH, BatchProblem.COVERAGE), failure.code) from None

    @staticmethod
    def _apply_batch_operation(
        files: FileTools, command: EditPage | RegisterIssue, location: BatchLocation, checkpoint: Callable[[], None],
    ) -> bool:
        editing = isinstance(command, EditPage)
        phase = BatchPhase.EDIT if editing else BatchPhase.ISSUE
        try:
            outcome = files.execute(command, checkpoint)
            if editing and (outcome.data.get("existing") or (outcome.progress and not files.read_back(checkpoint))):
                raise RuntimeFailure("INVALID_RESULT")
            return outcome.progress
        except EditFieldFailure as failure:
            location = replace(location, field=failure.field)
            raise BatchDraftFailure(BatchDiagnostic(phase, failure.problem, location), failure.code) from None
        except RuntimeFailure as failure:
            if failure.code not in ("INVALID_ARGUMENT", "INVALID_RESULT"):
                raise
            problem = BatchProblem.EDIT if editing else BatchProblem.ISSUE
            if (failure.code == "INVALID_ARGUMENT" and editing and len(set(command.citations)) != len(command.citations)):
                location = replace(location, field="citations")
                problem = BatchProblem.DUPLICATE_CITATION
            raise BatchDraftFailure(BatchDiagnostic(phase, problem, location), failure.code) from None

    @staticmethod
    async def _notify(
        control: _Control, on_tool: Callable[[str, str, int], Awaitable[None]], name: str, result: str, started: float,
    ) -> None:
        control.checkpoint()
        timer = asyncio.timeout(control.remaining())
        try:
            async with timer:
                await on_tool(name, result, round((monotonic() - started) * 1000))
        except TimeoutError:
            control.checkpoint()
            if timer.expired():
                raise _limit_failure(control.role, "单次尝试总时限") from None
            raise RuntimeFailure("TOOL_ERROR") from None
        control.checkpoint()

    async def _report_rejection(
        self, control: _Control, on_tool: Callable[[str, str, int], Awaitable[None]] | None,
        failure: BuildToolFailure, started: float,
    ) -> None:
        _LOG.info("构建工具拒绝 角色=%s 类别=%s %s", control.role, failure.code, failure)
        if on_tool is not None:
            await self._notify(control, on_tool, failure.tool or "", f"拒绝 · {failure.reason}", started)

    async def _report_existing_fact_rejection(
        self, control: _Control, on_tool: Callable[[str, str, int], Awaitable[None]] | None,
        diagnostic: BuildToolFailure, started: float,
    ) -> None:
        try:
            await self._report_rejection(control, on_tool, diagnostic, started)
        except Exception as report_error:
            if isinstance(report_error, BuildLimitReached) or (
                isinstance(report_error, RuntimeFailure) and report_error.code == "CANCELLED"
            ):
                raise
            # 保留整图终止信号，诊断失败不能把既有事实失实转为可补跑的错误。
            if control.stop is not None and control.stop.is_set():
                raise RuntimeFailure("CANCELLED") from None
            meter = control.meter()
            if meter is not None:
                meter.checkpoint()
            _LOG.info("核查终止诊断事件未能记录。")

    @staticmethod
    def _check_turn(
        role: Role, calls: tuple[ToolCall, ...], seen: dict[str, tuple[tuple[str, str], _ToolResult]],
        round_number: int, *, build: bool,
    ) -> list[tuple[str, str]]:
        fingerprints = {identifier: previous[0] for identifier, previous in seen.items()}
        current = []
        for index, call in enumerate(calls):
            if not build and not tool_allowed(role, call.name):
                raise BuildToolFailure("FORBIDDEN", round_number, None, "角色请求了未授权的工具。", position=index + 1)
            if not call.id.strip() or len(call.id) > 256 or (call.name == "finish" and index != len(calls) - 1):
                raise BuildToolFailure("INVALID_RESULT", round_number, call.name,
                                       "调用编号无效或结束工具不在本轮的最后一项。", position=index + 1)
            try:
                fingerprint = _fingerprint(call)
            except RuntimeFailure as failure:
                detail = "搜索工具参数超过安全容量，请缩短搜索词。" if call.name == "search" else "工具参数超过字节上限。"
                raise BuildToolFailure(failure.code, round_number, call.name, detail, position=index + 1) from None
            if call.id in fingerprints and fingerprints[call.id] != fingerprint:
                raise BuildToolFailure("INVALID_RESULT", round_number, call.name,
                                       "同一个调用编号对应了不同的工具或参数。", position=index + 1)
            fingerprints[call.id] = fingerprint
            current.append(fingerprint)
        return current

    @staticmethod
    def _replay(files: FileTools, previous: _ToolResult) -> _ToolResult:
        if files.public_build and files.context.role == "resolver" and previous.data.get("ok"):
            feedback = previous.data.get("data")
            lookup_id = feedback.get("lookup_id") if isinstance(feedback, dict) else None
            if isinstance(lookup_id, str) and lookup_id in files._lookups and files._outdated_lookup(files._lookups[lookup_id]):
                return _correction(RuntimeFailure("INVALID_ARGUMENT"), "原查读的权限或具体依据已变。请只重新查读受影响位置。")
        if previous.match_revision is None:
            return previous
        from .build_files import current_edit_feedback_revision

        feedback = previous.data.get("next_action")
        path = feedback.get("file_path") if isinstance(feedback, dict) else None
        try:
            if isinstance(path, str) and current_edit_feedback_revision(files, path) == previous.match_revision:
                return previous
        except (RuntimeFailure, OSError, UnicodeError):
            pass
        message = "该调用先前返回的行段已不能作为现行正文。请重新读取待改行，再提交编辑。"
        return replace(previous, data={**previous.data, "message": message,
                                      "next_action": {"instruction": message}}, match_revision=None)

    @staticmethod
    def _execute(
        files: FileTools, call: ToolCall, checkpoint: Callable[[], None],
        *, batch_receipt: bool = False, describe: bool = False, question: bool = False, finish_blocked: bool = False,
    ) -> _ToolResult:
        finished = None
        new_query = False
        try:
            try:
                if files.public_build:
                    args = parse_build_arguments(files.context.role, call.name, call.arguments)
                else:
                    args = parse_arguments(call.name, call.arguments, legacy_edit=not files.tracks_delivery and not question,
                                           may_rephrase=files.may_rephrase and files.context.role == "analyst")
            except (ValidationError, ValueError, RecursionError) as failure:
                if files.public_build and isinstance(failure, ValidationError):
                    from .build_files import check_failed_paths
                    check_failed_paths(call.name, parse_object(call.arguments))
                if finish_blocked:
                    return _correction(RuntimeFailure("INVALID_RESULT"), _FINISH_AFTER_FAILURE)
                if question:
                    reason = (_question_validation_reason(call.name, failure) if isinstance(failure, ValidationError)
                              else "工具参数须为可解析的单一 JSON 对象。")
                    return _correction(RuntimeFailure("INVALID_ARGUMENT"), reason)
                if describe:
                    error = RuntimeFailure("INVALID_ARGUMENT")
                    if not isinstance(failure, ValidationError):
                        return _correction(error, "工具参数须为可解析的单一 JSON 对象。请核对 JSON 格式及重复字段。")
                    if call.name == "finish" and files.context.role == "analyzer":
                        return _correction(error, '结束工具须传入含 result（结果对象）的 JSON 对象。'
                                                  '核查完成且无需填写无事实说明时，传 {"result":{}}。')
                    return _correction(error, _tool_reason(error, call.name))
                raise RuntimeFailure("INVALID_ARGUMENT") from None
            if current_request.get() is not None:
                restricted("工具参数解析", position=current_tool.get(), original=call.arguments,
                           parsed=args.model_dump(mode="json"))
            if files.public_build:
                from .build_files import execute_file, finish_build

                if isinstance(args, Finish):
                    if finish_blocked:
                        return _correction(RuntimeFailure("INVALID_RESULT"), _FINISH_AFTER_FAILURE)
                    finished = finish_build(files, args.result, checkpoint)
                    data, progress = finished, False
                else:
                    outcome = execute_file(files, args, checkpoint)
                    data, progress = outcome.data, outcome.progress
            elif isinstance(args, Finish):
                supplied = args.result
                if files.context.role == "analyzer" and "invalid_existing" in supplied:
                    signal = supplied
                    if set(supplied) <= {"invalid_existing", "no_facts"}:
                        # 简写先校验标记及参数，失实终止无需组装正常结束的回执。
                        signal = {"fragments": [], "issues": [], **supplied}
                    if AnalyzerFinishResult.model_validate(signal).invalid_existing:
                        checkpoint()
                        raise ExistingFactError()
                    supplied = {key: value for key, value in supplied.items() if key != "invalid_existing"}
                if finish_blocked:
                    if question:
                        files.validate_question_citations(QueryResult.model_validate(supplied))
                    return _correction(RuntimeFailure("INVALID_RESULT"), _FINISH_AFTER_FAILURE)
                if (batch_receipt and files.context.role == "organizer" and set(supplied) == {"confirm_catalog"}
                        and supplied["confirm_catalog"] is True):
                    supplied = dict(files.catalog_receipt())
                elif batch_receipt and files.context.role in ("extractor", "analyzer") and set(supplied) <= {"no_facts"}:
                    # 仅显式申请结束才组装实际回执。完整旧报文仍须逐字段核对，不能用默认值修复虚报。
                    supplied = {**files.batch_receipt(), **supplied}
                finished = files.finish(supplied)
                data, progress = finished, False
            else:
                outcome = files.execute(args, checkpoint)
                data, progress = outcome.data, outcome.progress
                new_query = outcome.new_query
            return _ToolResult({"ok": True, "data": data}, progress, finished, new_query=new_query)
        except ValidationError as failure:
            if question:
                return _correction(RuntimeFailure("INVALID_RESULT"), _question_validation_reason(call.name, failure))
            return _correction(RuntimeFailure("INVALID_RESULT"),
                               "提交结果未通过校验。请核对本轮实际读取、写入和回读的结果。" if describe else None)
        except ReadWindowFull as failure:
            correction = _correction(failure, failure.detail or "本轮容纳不下这段正文，尚未读取。下一轮分开读取，必要时缩小行段。")
            if failure.retry is not None:
                correction.data["retry"] = failure.retry
            return correction
        except InvalidInquiryPath as failure:
            return _correction(failure, "请使用本侧相对路径，以正斜杠分隔。目录与资源编号不能同传，通配式仅用于列目录。")
        except InvalidSearchPattern as failure:
            return _correction(failure, "正则表达式无效或过于复杂。请简化后重试，按字面查找特殊字符时请转义。")
        except SearchQueryTooLarge as failure:
            return _correction(failure, "搜索词超过当前工具容量。请缩短搜索词后重新搜索。")
        except LineRangeFailure as failure:
            if failure.line_count:
                message = f"该页最大行号为 {failure.line_count}。请将起止行调整到该页范围内后重试。"
            else:
                message = "该页最大行号为 0。该页为空，请跳过。"
            return _ToolResult({"ok": False, "code": failure.code, "message": message}, out_of_range=True)
        except ExistingFactError:
            raise
        except RuntimeFailure as failure:
            if describe and isinstance(failure, LookupDenied):
                checkpoint()
                return _correction(failure, _tool_reason(failure, call.name))
            # 底层已拒绝此次翻页。只允许模型重新发起合法查询，其他权限错误仍终止。
            if question and isinstance(failure, LookupDenied) and failure.reason in ("cursor_unknown", "cursor_query"):
                checkpoint()
                reason = _question_tool_reason(failure, call.name)
                return replace(_correction(RuntimeFailure("INVALID_ARGUMENT"),
                                           reason + "请清空分页游标，从第一页重新检索，后续仅使用相同查询返回的游标。"),
                               inquiry_cursor_rejected=True)
            if failure.code not in _CORRECTABLE:
                checkpoint()
                _LOG.info("工具终止 角色=%s 操作=%s 类别=%s", files.context.role, call.name, failure.code)
                raise
            if question:
                return _correction(failure, _question_tool_reason(failure, call.name))
            if describe:
                if isinstance(failure, FinishFailure) and files.public_build:
                    rejected = _correction(failure, failure.detail)
                    if failure.missing:
                        rejected.data["missing"] = failure.missing
                    return rejected
                if call.name == "finish" and failure.code == "INVALID_RESULT" and (gaps := files.missing_reads()):
                    rejected = _correction(failure, "仍有必须核对的内容。请按所列缺口完成查读或回链核对，再提交。")
                    rejected.data["missing"] = gaps  # 仅模型及授权构建档案可见，不拼接进公开进度文本。
                    return rejected
                if isinstance(failure, FinishFailure):
                    rejected = _correction(failure, failure.detail)
                    if failure.missing:
                        rejected.data["missing"] = failure.missing
                    return rejected
                edit_range = getattr(failure, "edit_range_feedback", None)
                if isinstance(edit_range, EditRangeFeedback):
                    rejected = _correction(failure, _tool_reason(failure, call.name))
                    if files.public_build:
                        example_path = "wiki/entities/example-page.md"
                        rejected.data["next_action"] = {
                            "页首末行": edit_range.header_end,
                            "当前页末行": edit_range.page_end,
                            "读取参数示意": {"file_path": example_path, "view_range": [9, 11]},
                            "编辑参数示意": {"file_path": example_path, "old_string": "- 现行事实 [d0001-c0001]",
                                             "new_string": "- 核对后的事实 [d0001-c0001]"},
                            "说明": "按当前回执选用可写文件、已读的完整原文行和当次真实证据。核对回执后再编辑，写入后回读。",
                        }
                        return rejected
                    example: JsonObject = {"page_id": "example-page", "content": "示例正文。[d0001-c0001]"}
                    rejected.data["next_action"] = {
                        "页首末行": edit_range.header_end,
                        "当前页末行": edit_range.page_end,
                        "追加参数示意": example,
                        "单行替换参数示意": {**example, "start": 10, "end": 10},
                        "说明": "示例只展示参数结构。请使用实际已读的可写页号、真实正文行号和符合本页要求的正文，编辑后按行回读。"
                                "页首后的程序维护区同样受保护。",
                    }
                    return rejected
                return _correction(failure, _tool_reason(failure, call.name))
            return _correction(failure)
        except Exception:
            checkpoint()
            _LOG.info("工具终止 角色=%s 操作=%s 类别=TOOL_ERROR", files.context.role, call.name)
            raise RuntimeFailure("TOOL_ERROR") from None


def _tool_failure(error: Exception, round_number: int, tool: str) -> BuildToolFailure:
    failure = error if isinstance(error, RuntimeFailure) else RuntimeFailure("TOOL_ERROR")
    return BuildToolFailure(failure.code, round_number, tool, _tool_reason(failure, tool))


def _tool_reason(error: RuntimeFailure, tool: str) -> str:
    if isinstance(error, (FinishFailure, ResolutionFailure, PageTextError)):
        return error.detail
    if isinstance(error, (StaleRevision, PendingReadback)):
        return str(error)
    if isinstance(error, LookupDenied):
        # 构建档案只保留固定类别，不写入越权编号、参数值或未授权资料。
        return {
            "edit_missing": "当前授权目录未找到所填页号。请重新列出候选页，用实际页号读回后再编辑。",
            "edit_target": "该页对当前角色只读。请保留原页，核对目录后选择有写入权限的候选页。",
            "edit_evidence": "引用未在当前授权范围内完整读到，或已从候选页移除。请查读授权行段并按回执更正引证。",
            "create_scope": "当前角色须有新建权限。请先检索候选知识，已有页面读后按权限局部编辑。",
            "source_scope": "来源页的资料编号或分段不在本版清单中。请按已登记的来源键核对页名。",
            "organizer_edit": "整理时请按已读知识逐行写正文和引证，使用局部编辑工具。",
            "page": "授权目录无法定位可读页面。请先列出当前候选页，使用目录中的页面编号。",
            "cursor": "续页游标无效或不属于本次相同查询。请重新读取首页并使用该查询返回的续页游标。",
            "scope": "当前角色不允许读取所请求的范围。请在本轮授权范围内使用目录或搜索。",
            "raw_document": "当前构建版本无法定位请求的原文资料编号。请使用授权资料目录中的编号。",
            "raw_batch": "当前角色未获该资料在本次尝试内的原文读取权限。请从本批入口或授权资料目录选择。",
            "raw_span": "请求的起止行超出该资料本次授权的原文可读片段。请按授权目录或本批入口中的行段查读。",
            "fragment": "无法在当前授权范围内定位登记所用片段。请使用本批授权资料目录中的片段编号。",
            "issue": "本次尝试无权处置该疑问。请从本次入选疑问清单选择。",
            "file": "文件不在当前角色授权范围。请使用 glob（查找文件）定位可访问的相对路径。",
        }.get(error.reason, str(RuntimeFailure(error.code)))
    if isinstance(error, BatchDraftFailure):
        return f"{error.diagnostic}。{error.diagnostic.correction}"
    if isinstance(error, EditFieldFailure):
        return f"{error.problem.value[0]}。{error.problem.value[1]}"
    reason = str(RuntimeFailure(error.code))
    if error.code == "INVALID_ARGUMENT":
        hint = ("请核对工具定义。起止行使用整数，起行至少为 1，末行不得早于起行。"
                if tool == "read_lines" else "请按工具定义核对必填字段、类型和取值范围。")
        return f"{reason}。{hint}"
    return reason


def _question_tool_reason(error: RuntimeFailure, tool: str) -> str:
    if isinstance(error, InquiryReviewRequired):
        if error.pending_page:
            return "搜索仍有未查的下一页。请沿用同一搜索条件和返回的续页凭据继续核对，再判定是否缺证。"
        if error.pending_hits:
            return "搜索命中仍有未读行。请按本侧命中位置读取并核实后再判定是否缺证。"
        return "本侧尚未补查缺失部分。请先搜索缺失部分的相关内容并核实命中行段，再提交缺证判定。"
    if isinstance(error, LookupDenied):
        if error.reason == "page":
            return "授权目录无法定位可读页面。请使用本版已发布知识页的目录编号。"
        if error.reason == "cursor_unknown":
            return "续页游标无效或不属于本侧问答。"
        if error.reason == "cursor_query":
            return "续页游标与当前查询、分类或工具不一致。"
        if error.reason == "scope":
            return "当前问答角色无权访问请求的范围。"
    if error.code == "FORBIDDEN" and tool == "finish":
        return "提交的引用未获本次已读证据授权。"
    if error.code == "BUDGET_EXHAUSTED" and tool == "read_lines":
        return "读取行数或内容字节超过本侧问答的保护上限。"
    if error.code == "INVALID_ARGUMENT":
        hints = {
            "read_lines": "行段须从正整数起行开始，末行不得早于起行。",
            "search": "搜索词须为非空字符串。",
            "list_pages": "页面分类须符合目录分类格式。",
            "finish": "提交结果中的引用须互不重复。",
        }
        if tool in hints:
            return hints[tool]
    return _tool_reason(error, tool)


def _question_validation_reason(tool: str, failure: ValidationError) -> str:
    # 只使用已知字段的固定说明。异常位置可能带任意参数键，不能拼入诊断。
    fields = _QUESTION_ARGUMENT_FIELDS.get(tool, {})
    for issue in failure.errors(include_url=False, include_context=False, include_input=False):
        if issue["type"] == "extra_forbidden":
            return "工具参数包含定义之外的字段。"
        location = issue["loc"]
        field = location[0] if location else None
        if isinstance(field, str) and field in fields:
            return f"缺少必填字段。{fields[field]}。" if issue["type"] == "missing" else f"{fields[field]}。"
    return "工具参数结构不符合定义的字段类型。"


def _correction(error: RuntimeFailure, message: str | None = None) -> _ToolResult:
    result: JsonObject = {"ok": False, "code": error.code, "message": str(error) if message is None else message}
    if isinstance(error, PageTextError) and isinstance(feedback := getattr(error, "match_feedback", None), dict):
        result["next_action"] = feedback
        return _ToolResult(result, match_revision=getattr(error, "match_revision", None))
    return _ToolResult(result)


def _measured(number: int | None) -> int | str:
    return "未知" if number is None else number


def _tool_payload_bytes(content: str) -> int:
    # 外层将正文再编码为 JSON 字符串，去除包围它的一对引号。
    return len(tool_content(content).encode("utf-8")) - 2
