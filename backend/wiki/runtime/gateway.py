"""固定应用路由的聊天补全请求、流式组装与回执校验。"""

import asyncio
import logging
import re
from collections.abc import AsyncGenerator, AsyncIterator, Awaitable, Callable
from contextlib import aclosing, asynccontextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from dataclasses import dataclass, field
from hashlib import blake2b
from pathlib import Path
from secrets import token_bytes
from time import monotonic

import httpx
import yaml

from ..model_route import (
    BANK_EVAL, BASE_URL, COMPAT_MODE, MAGPIE_BASE_URL, MAGPIE_FLASH_MODEL, MAGPIE_MODE,
    MODEL_CONFIG_PATH, OFFICIAL_MODEL, Connection, allowed_models,
)
from .archive import current_inquiry, current_request, record_transport, restricted
from .protocol import (
    EFFORT, MODEL, REPORTED_EFFORT_LABELS, ROLES, DeliveryStopped, Json, JsonObject, LocalToolLoop, ModelReply, ModelRequest,
    ErrorCode, NonRetryableTransport, RejectedModelReply, RetryableTransport, Role, RuntimeFailure, TextDelta,
    ToolCall, Usage, encode, parse_object, request_body,
)
from .transport_archive import StreamArchive, record_response_payload
from .transport_worker import WorkerExitUnconfirmed, WorkerLaunchError, WorkerPermanentError, WorkerTransport

_DEEPSEEK_URL = "https://api.deepseek.com/chat/completions"
_MAGPIE_URL = MAGPIE_BASE_URL + "chat/completions"
_CONFIG_PATH = MODEL_CONFIG_PATH
_SESSION_SALT = token_bytes(32)  # 进程级随机密钥，只用于生成代理会话编号。
_LINE_END = re.compile(rb"\r\n?|\n")
_LOG = logging.getLogger(__name__)
_DEFAULT_RESPONSE_BYTES = 4 * 1024 * 1024  # 普通请求解压后响应体的默认上限
_MAX_RESPONSE_BYTES = _DEFAULT_RESPONSE_BYTES  # 隔离测试可收紧解压后的响应体上限
_OFFICIAL_STREAM_BYTES = 65_536 * 1024  # 内置 Flash 默认流式响应上限，预留分帧与心跳。
_GENERIC_HTTP_CLOSE_SECONDS = 10
_PRIVATE_DRAIN_SECONDS = 10  # 协议拒收后尽力消费剩余传输的时限。
_REJECTED_FINISH_REASONS = ("length", "content_filter")  # 合法结束并可回报用量，产物不能交给工具循环。
_SAFE_UPSTREAM_ERRORS = frozenset((
    "authentication_error", "context_length_exceeded", "context_window_exceeded", "insufficient_quota",
    "invalid_api_key", "invalid_request", "invalid_request_error", "model_not_found", "permission_denied",
    "rate_limit_error", "rate_limit_exceeded", "server_error", "service_unavailable",
))


_PRIVATE_REJECTIONS = {
    "authentication_error": "鉴权拒绝",
    "invalid_api_key": "鉴权拒绝",
    "permission_denied": "鉴权拒绝",
    "unauthorized": "鉴权拒绝",
    "forbidden": "鉴权拒绝",
    "insufficient_quota": "额度不足",
    "quota_exceeded": "额度不足",
    "billing_hard_limit_reached": "额度不足",
    "rate_limit_error": "上游限流",
    "rate_limit_exceeded": "上游限流",
}
_PRIVATE_REJECTION_STATUS = {401: "鉴权拒绝", 402: "额度不足", 403: "鉴权拒绝", 429: "上游限流"}


class StreamResponseTooLong(RuntimeFailure):
    """Flash 默认流式请求的解压后响应体超出本地传输上限。"""

    def __init__(self, role: Role) -> None:
        super().__init__("BUDGET_EXHAUSTED")
        stage = "问答" if role in ("analyst", "baseline") else "构建"
        self.args = (f"{stage}模型响应过长，超过解压后的流式响应体上限。本次失败与{stage}费用无关。",)


class ConfirmedLocalToolLoop(LocalToolLoop, RejectedModelReply):
    """专用渠道已核实单笔本机拦截终态，按零输入和输出结算。"""

    def __init__(self, reasoning: int | None) -> None:
        RejectedModelReply.__init__(self, Usage(0, 0, reasoning))


def _settings(path: Path) -> dict[str, str]:
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        if (
            MODEL not in allowed_models(bank_eval=BANK_EVAL)
            or not isinstance(data, dict) or data.get("model") != MODEL
        ):
            raise ValueError("获准模型配置无效")
        if not BANK_EVAL:
            return {}
        roles = data.get("roles")
        if set(data) != {"model", "roles"} or not isinstance(roles, dict) or set(roles) != ROLES:
            raise ValueError("获准角色配置无效")
        if any(role != {"reasoning_effort": EFFORT} for role in roles.values()):
            raise ValueError("角色必须使用获准高档")
        return {name: EFFORT for name in roles}
    except (OSError, ValueError, yaml.YAMLError):
        raise RuntimeFailure("FORBIDDEN") from None


async def _offered_efforts() -> frozenset[str]:
    process = await asyncio.create_subprocess_exec(
        "magpie", "model", "efforts", MODEL, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        async with asyncio.timeout(10):
            stdout, _ = await process.communicate()
    finally:
        if process.returncode is None:
            process.kill()
            await process.wait()
    if process.returncode != 0:
        raise RuntimeFailure("UPSTREAM_ERROR")
    return frozenset(stdout.decode("utf-8").split("·", 1)[0].replace(",", " ").split())


def _object(value: Json) -> JsonObject:
    if not isinstance(value, dict):
        raise ValueError("响应需要对象")
    return value


def _string(value: Json) -> str:
    if not isinstance(value, str):
        raise ValueError("响应需要字符串")
    return value


def _tokens(value: Json) -> int | None:
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else None


def _usage(value: Json, previous: Usage = Usage()) -> Usage:
    if not isinstance(value, dict):
        return previous
    details = value.get("completion_tokens_details")  # 推理明细由提供方选填
    input_tokens = _tokens(value.get("prompt_tokens"))
    output_tokens = _tokens(value.get("completion_tokens"))
    reasoning_tokens = _tokens(details.get("reasoning_tokens")) if isinstance(details, dict) else None
    return Usage(
        previous.input_tokens if input_tokens is None else input_tokens,
        previous.output_tokens if output_tokens is None else output_tokens,
        previous.reasoning_tokens if reasoning_tokens is None else reasoning_tokens,
    )


def _call(value: Json) -> ToolCall:
    data = _object(value)
    if data.get("type") != "function":
        raise ValueError("响应调用类型无效")
    function = _object(data.get("function"))
    return ToolCall(_string(data.get("id")), _string(function.get("name")), _string(function.get("arguments")))


def _choices(data: JsonObject) -> list[Json]:
    choices = data.get("choices")
    if not isinstance(choices, list) or len(choices) > 1:
        raise ValueError("只接收单一模型结果")
    return choices


def _check_finish(reason: Json, has_calls: bool) -> None:
    if reason != ("tool_calls" if has_calls else "stop"):
        raise ValueError("模型结果未正常结束")


def _context_error(data: JsonObject) -> None:
    # 只识别供应商明确给出的容量错误，不能按请求大小或任意 400 响应推断。
    error = data.get("error")
    if not isinstance(error, dict):
        return
    if (error.get("code") in ("context_length_exceeded", "context_window_exceeded")
            or re.search(r"maximum context length|context length exceeded|exceeds the context window",
                         str(error.get("message", "")), re.I)):
        raise RuntimeFailure("CONTEXT_EXCEEDED")


def _safe_upstream_error(data: JsonObject) -> str:
    error = data.get("error")
    if isinstance(error, dict):
        for field_name in ("code", "type"):
            category = error.get(field_name)
            if isinstance(category, str) and category in _SAFE_UPSTREAM_ERRORS:
                return category
    return "未识别"


def _private_rejection(data: JsonObject) -> str | None:
    error = data.get("error")
    if isinstance(error, dict):
        for field in ("code", "type"):
            value = error.get(field)
            if isinstance(value, str) and value in _PRIVATE_REJECTIONS:
                return _PRIVATE_REJECTIONS[value]
    return None


def _opencode_session(request: ModelRequest) -> str:
    """以工具对话中保持不变的首条用户消息生成不透明的会话编号。"""
    first_user = next((message for message in request.messages if message.get("role") == "user"), None)
    data = encode([request.role, first_user]).encode("ascii")
    return blake2b(data, key=_SESSION_SALT, digest_size=16).hexdigest()


def _generic_session(request: ModelRequest) -> str:
    physical, inquiry = current_request.get(), current_inquiry.get()
    conversation = physical.conversation if physical is not None else inquiry.conversation if inquiry is not None else None
    if conversation is None:
        return _opencode_session(request)
    data = encode([request.role, conversation]).encode("ascii")
    return blake2b(data, key=_SESSION_SALT, digest_size=16).hexdigest()


def _validate_route(data: JsonObject, *, compatible: bool = False) -> bool:
    _context_error(data)
    if compatible:
        # 兼容端点的返回模型可能是别名对应的快照，计量尾帧也可能省略模型。
        model = data.get("model")
        if model is not None and (not isinstance(model, str) or not model.strip()):
            raise ValueError("响应模型标识格式无效")
        if data.get("error") is not None or data.get("code") not in (None, "", 0, "0"):
            raise ValueError("网关发送错误")
        return True
    if "error" in data:
        raise ValueError("网关发送错误")
    if "model" in data and data["model"] != MODEL:
        raise ValueError("响应模型不符合批准路由")
    if BANK_EVAL and data.get("reasoning_effort") not in (None, EFFORT):
        raise ValueError("响应思考强度不符合批准路由")
    return data.get("model") == MODEL


def _reported_effort(data: JsonObject) -> str | None:
    effort = data.get("reasoning_effort")
    return effort if isinstance(effort, str) and effort in REPORTED_EFFORT_LABELS else None


def _complete(
    data: JsonObject, *, compatible: bool = False, pass_reasoning: bool = False,
) -> ModelReply | RejectedModelReply:
    if not _validate_route(data, compatible=compatible) or not (choices := _choices(data)):
        raise ValueError("响应缺少获准模型结果")
    choice = _object(choices[0])
    message = _object(choice.get("message"))
    if message.get("role") != "assistant":
        raise ValueError("响应角色无效")
    reason = choice.get("finish_reason")
    if isinstance(reason, str) and reason in _REJECTED_FINISH_REASONS:
        return RejectedModelReply(_usage(data.get("usage")), reason)
    calls = message.get("tool_calls")  # 已完整收到的工具调用清单
    if calls is not None and not isinstance(calls, list):
        raise ValueError("工具调用列表非法")
    _check_finish(reason, bool(calls))
    content = message.get("content")  # 工具请求可无正文
    reasoning = None if compatible and not pass_reasoning else message.get("reasoning_content")
    tool_calls = tuple(_call(call) for call in calls or [])
    if compatible:
        _check_compatible_calls(tool_calls)
    return ModelReply(
        None if content is None else _string(content),
        tool_calls,
        _usage(data.get("usage")),
        None if reasoning is None else _string(reasoning),
        _reported_effort(data),
    )


def _check_compatible_calls(calls: tuple[ToolCall, ...]) -> None:
    identifiers = {call.id for call in calls}
    if len(identifiers) != len(calls) or any(not call.id.strip() or not call.name.strip() for call in calls):
        raise ValueError("工具调用编号或名称无效")
    for call in calls:
        parse_object(call.arguments)


@dataclass
class _CallParts:
    id: str = field(default="", repr=False)  # 依收到顺序拼接上游工具调用编号
    name: str = field(default="", repr=False)  # 依收到顺序拼接请求工具名
    arguments: list[str] = field(default_factory=list, repr=False)  # 工具参数 JSON 增量
    is_function: bool = False  # 已确认该调用声明为函数

    def add(self, part: JsonObject) -> bool:
        progressed = False
        if "type" in part:
            if part["type"] != "function":
                raise ValueError("工具类型无效")
            progressed = not self.is_function
            self.is_function = True
        if part.get("id") is not None:
            identifier = _string(part["id"])
            self.id += identifier
            progressed |= bool(identifier)
        if part.get("function") is not None:
            function = _object(part["function"])
            if function.get("name") is not None:
                name = _string(function["name"])
                self.name += name
                progressed |= bool(name)
            if function.get("arguments") is not None:
                arguments = _string(function["arguments"])
                if arguments:
                    self.arguments.append(arguments)
                    progressed = True
        return progressed

    def finish(self) -> ToolCall:
        if not self.is_function or not self.id or not self.name or not self.arguments:
            raise ValueError("工具参数尚未收齐")
        arguments = "".join(self.arguments)
        parse_object(arguments)
        return ToolCall(self.id, self.name, arguments)


@dataclass
class _Stream:
    compatible_tools: bool = False  # 专用建库和兼容端点允许按唯一调用编号定位续片。
    compatible_route: bool = False  # 通用端点允许省略模型和首帧角色字段。
    pass_reasoning: bool = False
    model_confirmed: bool = False  # 本次响应已声明获准模型
    reported_effort: str | None = None  # 最后一次可识别的档位回显，缺失时未知。
    assistant_seen: bool = False  # 已看到模型发言角色
    reason: str | None = None  # 正常结束标记，缺失时视作流未完成
    content: list[str] = field(default_factory=list, repr=False)  # 本轮模型正文增量
    reasoning: list[str] = field(default_factory=list, repr=False)  # 同轮工具回填用私有推理增量
    calls: dict[int, _CallParts] = field(default_factory=dict, repr=False)  # 按上游调用序号组装
    usage: Usage = field(default_factory=Usage)  # 上游最后报告的用量

    response_id: str | None = field(default=None, repr=False)  # 仅内存核对本次流式响应的订阅回执。

    def add(self, data: JsonObject, *, require_model: bool = False) -> bool:
        identifier = data.get("id")
        if not self.response_id and isinstance(identifier, str) and 0 < len(identifier) <= 256:
            self.response_id = identifier
        confirmed = _validate_route(data, compatible=self.compatible_route)
        if require_model and not confirmed:
            raise ValueError("流式响应帧缺少获准模型标识")
        self.model_confirmed |= confirmed
        self.reported_effort = _reported_effort(data) or self.reported_effort
        if data.get("usage") is not None:
            self.usage = _usage(data["usage"], self.usage)
        if self.compatible_route and "choices" not in data and isinstance(data.get("usage"), dict):
            return False
        if not (choices := _choices(data)):
            return False
        if self.reason is not None:
            raise ValueError("结束后收到模型结果")
        choice = _object(choices[0])
        if "index" in choice and (type(choice["index"]) is not int or choice["index"] != 0):
            raise ValueError("单一响应序号必须为零")
        delta = _object(choice.get("delta"))
        progressed = False
        if delta.get("role") is not None:
            if delta["role"] != "assistant":
                raise ValueError("响应角色无效")
            progressed = not self.assistant_seen
            self.assistant_seen = True
        if delta.get("content") is not None:
            content = _string(delta["content"])
            if content:
                self.content.append(content)
                progressed = True
        # 专用建库网关还会用另一字段发送增量。只据此刷新空闲时限，
        # 不作为正文、工具参数或下一轮回填内容，不拼接两个字段。
        if self.compatible_tools and delta.get("reasoning") is not None:
            progressed |= bool(_string(delta["reasoning"]).strip())
        if delta.get("reasoning_content") is not None:
            reasoning = _string(delta["reasoning_content"])
            if reasoning:
                if not self.compatible_route or self.pass_reasoning:
                    self.reasoning.append(reasoning)
                progressed = True
            elif (not self.compatible_route or self.pass_reasoning) and not self.reasoning:
                self.reasoning.append("")  # 保留显式空字段用于工具回填，不延长无进度时限。
        calls = delta.get("tool_calls")  # 当前分帧中携带的工具增量列表
        if calls is not None:
            if not isinstance(calls, list):
                raise ValueError("工具调用增量无效")
            seen: dict[int, bool] = {}
            for call in calls:
                part = _object(call)
                index = part.get("index")  # 模型声明的调用位置，从零开始
                if self.compatible_tools and index is None:
                    identifier = part.get("id")
                    if isinstance(identifier, str) and identifier:
                        matched = [i for i, prior in self.calls.items() if prior.id == identifier]
                        if len(matched) == 1:
                            index = matched[0]
                            part = {k: v for k, v in part.items() if k != "id"}
                        elif not matched and isinstance(part.get("function"), dict):
                            function = _object(part["function"])
                            if function.get("name") and (self.compatible_route or part.get("type") == "function"):
                                index = len(self.calls)
                                if index in self.calls:
                                    raise ValueError("工具序号不连续")
                function = part.get("function")
                arguments_only = (
                    self.compatible_route and part.get("index") is not None
                    and part.get("id") is None and part.get("type") is None
                    and isinstance(function, dict) and function.get("name") is None
                    and isinstance(function.get("arguments"), str) and bool(function["arguments"])
                )
                if (type(index) is not int or index < 0
                        or (index in seen and not (seen[index] and arguments_only))):
                    raise ValueError("工具调用序号无效")
                prior = self.calls.get(index)
                if self.compatible_route:
                    part = dict(part)
                    if part.get("type") is None:
                        part.pop("type", None)
                        if part.get("id") and isinstance(part.get("function"), dict):
                            part["type"] = "function"  # 部分兼容实现首片只发函数对象。
                    if prior is not None and part.get("id") == prior.id:
                        part.pop("id")  # 部分网关在续片重复发完整调用编号。
                if (self.compatible_tools and "type" in part and part["type"] is None
                        and index in self.calls and self.calls[index].is_function and not part.get("id")
                        and not _object(part.get("function")).get("name")):
                    part = {k: v for k, v in part.items() if k != "type"}
                current = self.calls.setdefault(index, _CallParts())
                progressed |= current.add(part)
                # 同帧可跟参数续片的首片，是新声明或已声明调用的纯参数增量。
                seen.setdefault(
                    index, self.compatible_route and (prior is None or arguments_only)
                    and current.is_function and bool(current.id.strip()) and bool(current.name.strip()),
                )
        if choice.get("finish_reason") is not None:
            self.reason = _string(choice["finish_reason"])
            if self.reason not in _REJECTED_FINISH_REASONS:
                _check_finish(self.reason, bool(self.calls))
            progressed = True
        return progressed

    def finish(self) -> ModelReply | RejectedModelReply:
        if not self.model_confirmed:
            raise ValueError("流式响应缺少获准模型标识")
        if self.reason in _REJECTED_FINISH_REASONS:
            return RejectedModelReply(self.usage, self.reason, self.response_id)
        if (not self.assistant_seen and not self.compatible_route) or sorted(self.calls) != list(range(len(self.calls))):
            raise ValueError("流式模型结果不完整")
        _check_finish(self.reason, bool(self.calls))
        calls = tuple(self.calls[index].finish() for index in sorted(self.calls))
        if self.compatible_route:
            _check_compatible_calls(calls)
        return ModelReply(
            "".join(self.content) if self.content else None,
            calls,
            self.usage,
            "".join(self.reasoning) if self.reasoning else None,
            self.reported_effort,
            response_id=self.response_id,
        )


async def _bounded_chunks(response: httpx.Response, *, default_output_role: Role | None = None) -> AsyncIterator[bytes]:
    limit = _OFFICIAL_STREAM_BYTES if default_output_role is not None else _MAX_RESPONSE_BYTES
    received = 0
    async for chunk in response.aiter_bytes():
        received += len(chunk)
        if received > limit:
            _LOG.warning("网关响应超过字节上限 角色=%s 上限=%d", default_output_role or "普通请求", limit)
            if default_output_role is not None:
                raise StreamResponseTooLong(default_output_role)
            raise RuntimeFailure("BUDGET_EXHAUSTED")
        yield chunk


async def _sse_data(
    response: httpx.Response, *, default_output_role: Role | None = None,
    stream: AsyncIterator[bytes] | None = None, compatible: bool = False, archive: StreamArchive | None = None,
    reject_error_event: bool = False, classify_error_event: bool = False,
) -> AsyncGenerator[str, None]:
    payload: list[str] = []  # 同一事件的全部数据行，由空行结束
    chunks: list[bytes] = []  # 尚未收到行尾的原始字节，行内可能跨 UTF-8 字符
    first_line = True  # 允许事件流开头携带 UTF-8 字节序标记
    skip_lf = False  # 上个分片以回车结束，本分片可以紧跟换行
    error_event = False
    try:
        async for chunk in stream if stream is not None else _bounded_chunks(response, default_output_role=default_output_role):
            # 即使传输连续交付心跳，仍给外层等待时限与取消回调执行机会。
            await asyncio.sleep(0)
            start = 1 if skip_lf and chunk.startswith(b"\n") else 0
            skip_lf = chunk.endswith(b"\r")
            for end in _LINE_END.finditer(chunk, start):
                chunks.append(chunk[start:end.start()])
                line = b"".join(chunks).decode("utf-8-sig" if first_line else "utf-8")
                chunks.clear()
                first_line = False
                start = end.end()
                if not line:
                    if classify_error_event and error_event:
                        try:
                            error_data = parse_object("\n".join(payload))
                        except (ValueError, RecursionError):
                            raise NonRetryableTransport() from None
                        raise _service_failure(error_data, retry_after=_retry_after(response.headers.get("Retry-After")))
                    if payload:
                        data = "\n".join(payload)
                        payload.clear()
                        if data.strip():
                            if archive is not None:
                                archive.frames.append(data)
                            yield data
                elif not line.startswith(":"):
                    key, _, value = line.partition(":")
                    if key == "data":
                        payload.append(value.removeprefix(" "))
                    elif key == "event" and value.strip() == "error":
                        if reject_error_event:
                            raise ValueError("网关返回错误事件")
                        error_event = True
                    elif not compatible and key not in ("event", "id", "retry"):
                        raise ValueError("事件流字段无效")
            if start < len(chunk):
                chunks.append(chunk[start:])
        if classify_error_event and error_event:
            raise NonRetryableTransport()
        if payload or (chunks and not (compatible and b"".join(chunks).startswith(b":"))):
            raise ValueError("事件流末帧不完整")
    finally:
        if archive is not None:
            archive.partial_bytes += sum(len(chunk) for chunk in chunks) + sum(len(line.encode("utf-8")) for line in payload)


async def _response_body(response: httpx.Response, *, archive: bool) -> bytearray:
    payload = bytearray()
    complete = False
    try:
        async for chunk in _bounded_chunks(response):
            payload.extend(chunk)
        complete = True
        return payload
    finally:
        if archive:
            record_response_payload(payload, complete=complete)


def _elapsed(started: float) -> int:
    return round((monotonic() - started) * 1000)


def _measured(number: int | None) -> int | str:
    return "未知" if number is None else number


@dataclass
class _RequestTiming:
    started: float = field(default_factory=monotonic)  # 网关适配开始时的单调时钟
    stage: str = "检查网关档位"  # 当前阶段，仅使用固定中文标签
    effort_ms: int | None = None  # 档位检查所耗毫秒，检查未开始时未知
    request_bytes: int | None = None  # 交给 HTTP 传输层的未压缩请求体字节数
    http_started: float = 0.0  # 交给 HTTP 传输层时的单调时钟
    headers_ms: int | None = None  # HTTP 发起至收到响应头的毫秒数
    http_status: int | None = None  # 收到响应头时的 HTTP 状态码
    upstream_error: str | None = None  # 银行评测非成功响应的白名单错误类型
    first_frame_ms: int | None = None  # HTTP 发起至首个有效内容帧的毫秒数，非流式时未知
    complete_ms: int | None = None  # HTTP 发起至收到完整有效响应的毫秒数

    def log(self, request: ModelRequest, stream: bool) -> None:
        _LOG.info(
            "模型网关 角色=%s 流式=%s 未压缩请求字节=%s 档位检查耗时毫秒=%s 响应头耗时毫秒=%s "
            "HTTP状态=%s 首个有效帧耗时毫秒=%s 完整响应耗时毫秒=%s 中断耗时毫秒=%s 阶段=%s%s",
            request.role, "是" if stream else "否", _measured(self.request_bytes), _measured(self.effort_ms),
            _measured(self.headers_ms), _measured(self.http_status), _measured(self.first_frame_ms),
            _measured(self.complete_ms), _elapsed(self.started) if self.complete_ms is None else "未知", self.stage,
            f" 上游错误类型={self.upstream_error}" if self.upstream_error is not None else "",
        )


active_transport_timeout = ContextVar[tuple[asyncio.Timeout, Callable[[], float | None]] | None](
    "active_transport_timeout", default=None,
)


def _failure_category(error: BaseException) -> str:
    if isinstance(error, asyncio.CancelledError):
        observation = active_transport_timeout.get()
        if observation is not None:
            idle, remaining = observation
            seconds = remaining()
            if idle.expired() or (seconds is not None and seconds <= 0):
                return "读取超时"
        return "请求取消"
    if isinstance(error, (TimeoutError, httpx.TimeoutException)):
        return "读取超时"
    if isinstance(error, httpx.HTTPStatusError):
        return "HTTP状态"
    if isinstance(error, (httpx.RequestError, OSError)):
        return "HTTP传输"
    return "网关适配"


@dataclass
class TransportDiagnostics:
    """单次专用请求的脱敏诊断快照，只保存第一个失败点。"""

    on_rejection: Callable[[str], None] | None = None  # 由专用渠道同步封住后续发送。
    rejection: str | None = None  # 网关明确拒绝的白名单类型。
    response_id: str | None = field(default=None, repr=False)  # 首个有效响应号，供取消后核对。
    response_conflict: bool = False  # 专用问答流内响应号无效或前后不一，异常收尾不能凭此关联。
    frames: int = 0  # 已读到的 SSE 数据事件，包括完成标记和随后拒收的事件。
    http_status: int | None = None  # 连接收到的状态，尚未收到响应头时为空。
    done: bool = False  # 是否实际收到 SSE 完成标记。
    failure: JsonObject | None = None  # 固定字段，不保存异常对象或原始栈。

    def reject(self, reason: str | None) -> None:
        if reason is None or self.rejection is not None:
            return
        self.rejection = reason
        if self.on_rejection is not None:
            self.on_rejection(reason)

    def capture(self, error: BaseException, stage: str, *, category: str | None = None) -> None:
        if self.failure is not None:
            return
        root = error
        for _ in range(8):
            if root.__cause__ is None or root.__cause__ is error:
                break
            root = root.__cause__
        origin = root.__traceback__ or error.__traceback__
        while origin is not None and origin.tb_next is not None:
            origin = origin.tb_next
        file = Path(origin.tb_frame.f_code.co_filename).name if origin is not None else ""
        function = origin.tb_frame.f_code.co_name if origin is not None else ""
        error_class = type(error).__name__
        root_class = type(root).__name__
        self.failure = {
            "分类": category if category is not None else _failure_category(error),
            "异常类": error_class if re.fullmatch(r"[A-Za-z0-9_]{1,80}", error_class) else "未知",
            "底层异常类": root_class if re.fullmatch(r"[A-Za-z0-9_]{1,80}", root_class) else "未知",
            "调用文件": file if re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", file) else "未知",
            "调用点": function if re.fullmatch(r"[A-Za-z0-9_<>]{1,80}", function) else "未知",
            "代码行": origin.tb_lineno if origin is not None else None,
            "阶段": stage, "已读帧数": self.frames, "HTTP状态": self.http_status, "收到完成标识": self.done,
            "渠道拒绝": self.rejection,
        }
        if type(error) is ValueError and str(error) in {
            "工具调用序号无效", "工具类型无效", "工具序号不连续", "工具参数尚未收齐",
        }:
            self.failure["工具分片错误"] = str(error)


async def _close_generic_http(close: Callable[[], Awaitable[None]]) -> None:
    try:
        async with asyncio.timeout(_GENERIC_HTTP_CLOSE_SECONDS):
            await close()
    except (httpx.HTTPError, OSError) as error:
        _LOG.warning("通用 HTTP 收尾异常 类型=%s", type(error).__name__)


class _GenericBody(httpx.AsyncByteStream):
    """让 HTTPX 读至末尾时的自动关闭和业务解析各自完成。"""

    def __init__(self, stream: httpx.AsyncByteStream) -> None:
        self._stream = stream

    def __aiter__(self) -> AsyncIterator[bytes]:
        return self._stream.__aiter__()

    async def aclose(self) -> None:
        await _close_generic_http(self._stream.aclose)


@dataclass
class _TransportPermit:
    owner: asyncio.Task[object] | None
    worker: WorkerTransport | None = None
    used: bool = False


class ApplicationModel:
    def __init__(
        self, *, stream: bool | None = None, transport: httpx.AsyncBaseTransport | None = None,
        config_path: Path | None = None, efforts: Callable[[], Awaitable[frozenset[str]]] | None = None,
        api_key: str | None = None,
        protected_subscription: bool = False,
        connection: Connection | None = None, concurrency: int = 5,
    ) -> None:
        self._protected_subscription = protected_subscription  # 专用订阅渠道需要解析代理拒绝回执。
        self._stream = stream  # 未显式选择时有工具才默认使用流式协议
        self._transport = transport  # 显式注入的离线替身在当前进程运行。
        self._connection = connection
        self._slots = asyncio.BoundedSemaphore(concurrency) if connection is not None else None
        self._healthy_slots = concurrency if connection is not None else 0
        self._slots_exhausted = asyncio.Event()
        self._permit: ContextVar[_TransportPermit | None] = ContextVar("transport_permit", default=None)
        self._connection_failure: ErrorCode | None = None
        self._compatible = COMPAT_MODE and not BANK_EVAL
        self._roles = {} if self._compatible or connection is not None else _settings(config_path or _CONFIG_PATH)
        self._official = not self._compatible and MODEL == OFFICIAL_MODEL
        self._magpie = MAGPIE_MODE and not self._official and not self._compatible
        key = api_key.strip() if (self._official or self._compatible) and api_key else ""
        self._api_key = key if key and all("!" <= character <= "~" for character in key) else None
        self._compatible_ready = self._compatible and (api_key is None or self._api_key is not None)
        self._efforts = (efforts or _offered_efforts) if BANK_EVAL else None

    @property
    def ready(self) -> bool:
        """固定路由具备发起请求所需的本地配置。"""
        if self.connection is not None:
            return self.connection.ready and self._connection_failure is None and self._healthy_slots > 0
        return self._magpie or self._compatible_ready or (self._official and self._api_key is not None)

    @property
    def transport_slots_exhausted(self) -> bool:
        """未确认退出的传输进程占满本实例的槽位。"""
        return self._connection_failure is None and self._slots_exhausted.is_set()

    @property
    def connection(self) -> Connection | None:
        return self._connection

    @property
    def destination_digest(self) -> str | None:
        return self.connection.destination_digest if self.connection is not None else None

    def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply | TextDelta | None]:
        return self.receive_with_send(request, None)

    def receive_with_send(
        self, request: ModelRequest, on_send: Callable[[], None] | None,
    ) -> AsyncIterator[ModelReply | TextDelta | None]:
        """通用应用与既有构建、接续脚本共用的发送契约。"""
        if self.connection is not None:
            return self._receive_generic(request, on_send, self.connection)
        return self._receive_transport(request, on_send)

    def _ensure_connection(self, connection: Connection) -> None:
        failure = self._connection_failure
        if failure is not None:
            raise NonRetryableTransport(failure, connection_invalid=True)
        if not connection.ready:
            raise NonRetryableTransport("FORBIDDEN", connection_invalid=True)
        if self._healthy_slots == 0:
            raise NonRetryableTransport(cleanup_unconfirmed=True)

    def _quarantine_slot(self) -> None:
        self._healthy_slots -= 1
        _LOG.error("隔离传输未确认退出，已隔离并发槽，剩余健康槽=%d", self._healthy_slots)
        if self._healthy_slots == 0:
            self._slots_exhausted.set()

    async def _acquire_slot(self, slots: asyncio.BoundedSemaphore) -> None:
        acquired = asyncio.create_task(slots.acquire())
        exhausted = asyncio.create_task(self._slots_exhausted.wait())
        try:
            await asyncio.wait((acquired, exhausted), return_when=asyncio.FIRST_COMPLETED)
            if not acquired.done():
                raise NonRetryableTransport(cleanup_unconfirmed=True)
        except BaseException:
            if acquired.done() and not acquired.cancelled() and acquired.result():
                slots.release()
            raise
        finally:
            acquired.cancel()
            exhausted.cancel()

    @asynccontextmanager
    async def admit_transport(self) -> AsyncIterator[_TransportPermit]:
        """把并发排队放在网络空闲计时之外，许可只供当前任务用一次。"""
        connection, slots = self.connection, self._slots
        assert connection is not None and slots is not None
        self._ensure_connection(connection)
        await self._acquire_slot(slots)
        permit = _TransportPermit(asyncio.current_task())
        token = self._permit.set(permit)
        try:
            self._ensure_connection(connection)
            yield permit
        finally:
            self._permit.reset(token)
            if permit.worker is None or permit.worker.exit_confirmed:
                slots.release()
            else:
                permit.worker.release_after_exit(slots.release, self._quarantine_slot)

    @asynccontextmanager
    async def _active_permit(self) -> AsyncIterator[_TransportPermit]:
        permit = self._permit.get()
        if permit is not None and permit.owner is asyncio.current_task():
            if permit.used:
                raise NonRetryableTransport("FORBIDDEN")
            yield permit
        else:
            async with self.admit_transport() as owned:
                yield owned

    async def _receive_generic(
        self, request: ModelRequest, on_send: Callable[[], None] | None, connection: Connection,
    ) -> AsyncIterator[ModelReply | TextDelta | None]:
        self._ensure_connection(connection)
        if (request.model != connection.model or request.role not in ROLES
                or (request.stream_text and request.tools and request.role not in ("analyst", "baseline"))):
            raise NonRetryableTransport("FORBIDDEN")
        stream = request.stream_text or (bool(request.tools) if self._stream is None else self._stream)
        headers = {"Authorization": f"Bearer {connection.api_key}"} if connection.api_key else {}
        if connection.session_extension:
            headers["x-opencode-session"] = _generic_session(request)
        body = request_body(request, stream=stream, bank_eval=False, connection=connection)
        reply: ModelReply | None = None
        async with self._active_permit() as permit:
            permit.used = True
            worker = WorkerTransport() if self._transport is None else None
            permit.worker = worker
            try:
                transport = worker if worker is not None else self._transport
                client = httpx.AsyncClient(transport=transport, trust_env=False, follow_redirects=False, timeout=None)
                cancelled = False
                try:
                    try:
                        outbound = client.build_request("POST", connection.endpoint, headers=headers, json=body)
                    except (ValueError, httpx.InvalidURL):
                        raise NonRetryableTransport("INVALID_ARGUMENT") from None
                    if worker is not None:
                        await worker.start()
                    self._ensure_connection(connection)
                    if on_send is not None:
                        on_send()
                    try:
                        response = await client.send(outbound, stream=True)
                        if isinstance(response.stream, httpx.AsyncByteStream):
                            response.stream = _GenericBody(response.stream)
                        try:
                            async with aclosing(_parse_generic(response, request, connection, stream=stream)) as frames:
                                async for frame in frames:
                                    if isinstance(frame, ModelReply):
                                        reply = frame
                                    else:
                                        yield frame
                        finally:
                            await _close_generic_http(response.aclose)
                    except (httpx.TimeoutException, TimeoutError):
                        raise RetryableTransport("UPSTREAM_TIMEOUT") from None
                    except (httpx.HTTPError, OSError):
                        raise RetryableTransport() from None
                except (asyncio.CancelledError, GeneratorExit):
                    cancelled = True
                    raise
                finally:
                    if worker is None:
                        await _close_generic_http(client.aclose)
                    else:
                        try:
                            await client.aclose()
                        except WorkerExitUnconfirmed:
                            if reply is None and not cancelled:
                                raise
                            _LOG.error("隔离传输暂未确认退出，保留并发占用")
            except NonRetryableTransport as failure:
                if failure.connection_invalid:
                    self._connection_failure = failure.code
                raise
            except WorkerPermanentError:
                self._connection_failure = "FORBIDDEN"
                raise NonRetryableTransport("FORBIDDEN", connection_invalid=True) from None
            except WorkerLaunchError:
                raise NonRetryableTransport() from None
            except WorkerExitUnconfirmed:
                raise NonRetryableTransport(cleanup_unconfirmed=True) from None
        if reply is None:
            raise RetryableTransport()
        yield reply

    async def _receive_transport(
        self, request: ModelRequest, on_send: Callable[[], None] | None, *, private_session: str | None = None,
        diagnostics: TransportDiagnostics | None = None,
    ) -> AsyncIterator[ModelReply | TextDelta | None]:
        if (
            not self.ready or request.model != MODEL or request.role not in ROLES
            or (private_session is not None and (not self._magpie or not self._protected_subscription
                                                 or re.fullmatch(r"[0-9a-f]{32}", private_session) is None))
            or (BANK_EVAL and self._roles.get(request.role) != request.reasoning_effort)
            or (request.stream_text and request.tools and request.role not in ("analyst", "baseline"))
        ):
            raise RuntimeFailure("FORBIDDEN")
        stream = request.stream_text or (bool(request.tools) if self._stream is None else self._stream)
        timing = _RequestTiming(stage="检查网关档位" if BANK_EVAL else "准备请求")
        archive = current_request.get() is not None
        archive_payload = archive and not self._compatible  # 兼容端点的未经验证响应不写入受限原文档案。
        send_called = False
        received = False  # 完成路由、传输和回执校验后才允许交付模型产物。
        try:
            if self._efforts is not None:
                effort_started = monotonic()
                try:
                    offered = await self._efforts()
                finally:
                    timing.effort_ms = _elapsed(effort_started)
                if request.reasoning_effort not in offered:
                    raise RuntimeFailure("UPSTREAM_ERROR")
            # 只在提交 HTTP 报文之前允许再建连一次。已发送或收流中断不重发模型请求。
            transport = self._transport
            if transport is None and self._official:
                transport = httpx.AsyncHTTPTransport(trust_env=False, retries=1)
            # 不预读响应体，因而可以在两种协议中都独立测量响应头。
            async with httpx.AsyncClient(
                transport=transport, trust_env=False, follow_redirects=False, timeout=None,
            ) as client:
                timing.stage = "准备请求"
                url = BASE_URL + "/chat/completions" if self._compatible else (
                    _DEEPSEEK_URL if self._official else _MAGPIE_URL
                )
                headers = {"Authorization": f"Bearer {self._api_key}"} if self._api_key else {}
                if self._magpie and request.model == MAGPIE_FLASH_MODEL:
                    headers["User-Agent"] = "KnowledgeWiki/1.0"
                    headers["x-opencode-session"] = private_session or _opencode_session(request)
                body = request_body(request, stream=stream, bank_eval=BANK_EVAL, compatible=self._compatible)
                outbound = client.build_request("POST", url, headers=headers, json=body)
                timing.request_bytes = len(outbound.content)
                if archive:
                    restricted("拟交传输报文", serialized=outbound.content.decode("utf-8"), bytes=timing.request_bytes,
                               stream=stream, upstream_payload="网关转发报文不可见")
                timing.stage = "等待响应头"
                timing.http_started = monotonic()
                if on_send is not None:
                    on_send()
                send_called = True
                response = await client.send(outbound, stream=True)
                try:
                    timing.headers_ms = _elapsed(timing.http_started)
                    timing.http_status = response.status_code
                    timing.stage = "检查响应头"
                    if diagnostics is not None:
                        diagnostics.http_status = response.status_code
                        diagnostics.reject(_PRIVATE_REJECTION_STATUS.get(response.status_code))
                    if (BANK_EVAL or self._protected_subscription) and not response.is_success:
                        timing.upstream_error = "未识别"
                    if timing.upstream_error is not None or response.status_code in (400, 422):
                        diagnostic = await _response_body(response, archive=archive_payload)
                        error_data = parse_object(diagnostic.decode("utf-8-sig"))
                        if diagnostics is not None:
                            diagnostics.reject(_private_rejection(error_data))
                        if timing.upstream_error is not None:
                            timing.upstream_error = _safe_upstream_error(error_data)
                        if response.status_code in (400, 422):
                            _context_error(error_data)
                    response.raise_for_status()
                    if stream:
                        timing.stage = "等待首个有效帧"
                        state = _Stream(
                            compatible_route=self._compatible,
                            compatible_tools=self._compatible or (private_session is not None and request.role in (
                                "extractor", "resolver", "analyzer", "organizer",
                            )),
                        )
                        default_output = (
                            not self._compatible and request.model in (OFFICIAL_MODEL, MAGPIE_FLASH_MODEL)
                            and request.max_tokens is None
                            and _MAX_RESPONSE_BYTES == _DEFAULT_RESPONSE_BYTES
                        )
                        default_output_role = request.role if default_output else None
                        capture = StreamArchive() if archive_payload else None
                        if private_session is None:
                            events = _sse_data(response, default_output_role=default_output_role,
                                               compatible=self._compatible, archive=capture,
                                               reject_error_event=self._compatible)
                            chunks = None
                        else:
                            chunks = _bounded_chunks(response, default_output_role=default_output_role)
                            events = _sse_data(response, stream=chunks, compatible=True, archive=capture)
                        done = False
                        complete = False
                        try:
                            async for data in events:
                                if diagnostics is not None:
                                    diagnostics.frames += 1
                                if done:
                                    raise ValueError("完成标记后仍收到模型数据")
                                if (data.strip() if self._compatible or chunks is not None else data) == "[DONE]":
                                    if chunks is None and not self._compatible:
                                        reply = state.finish()
                                        complete = True
                                        break
                                    done = True
                                    if diagnostics is not None:
                                        diagnostics.done = True
                                    timing.stage = "消费完成标记后的传输尾部"
                                    continue
                                before = len(state.content)
                                frame = parse_object(data)
                                if diagnostics is not None and request.role not in ("analyst", "baseline"):
                                    frame_id = frame.get("id")
                                    if frame_id not in (None, "") and (
                                        not isinstance(frame_id, str) or not frame_id.strip() or len(frame_id) > 256
                                        or (state.response_id is not None and state.response_id != frame_id)
                                    ):
                                        diagnostics.reject("流式响应编号不一致")
                                        raise ValueError("流式响应编号不一致")
                                    if isinstance(frame_id, str) and frame_id:
                                        diagnostics.response_id = frame_id
                                elif diagnostics is not None and not diagnostics.response_conflict:
                                    # 专用问答只存实际响应号供异常收尾核对，不据此拒收或改变正常交付。
                                    frame_id = frame.get("id")
                                    if frame_id not in (None, ""):
                                        if (isinstance(frame_id, str) and frame_id.strip() and len(frame_id) <= 256
                                                and diagnostics.response_id in (None, frame_id)):
                                            diagnostics.response_id = frame_id
                                        else:
                                            diagnostics.response_id = None
                                            diagnostics.response_conflict = True
                                if diagnostics is not None and (rejection := _private_rejection(frame)) is not None:
                                    diagnostics.reject(rejection)
                                    raise ValueError("网关返回明确拒绝事件")
                                if diagnostics is not None and (
                                    ("model" in frame and frame["model"] != MODEL)
                                    or (BANK_EVAL and frame.get("reasoning_effort") not in (None, EFFORT))
                                ):
                                    diagnostics.reject("模型或档位不符" if BANK_EVAL else "模型不符")
                                progressed = state.add(frame, require_model=self._official)
                                if not request.tools and state.calls:
                                    raise ValueError("无工具阶段收到了工具请求")
                                if not progressed:
                                    continue
                                if timing.first_frame_ms is None:
                                    timing.first_frame_ms = _elapsed(timing.http_started)
                                    timing.stage = "等待完整响应"
                                if (request.stream_text and state.reason not in _REJECTED_FINISH_REASONS
                                        and len(state.content) > before):
                                    yield TextDelta(state.content[-1])
                                else:
                                    yield None
                            else:
                                if not done:
                                    raise ValueError("连接结束时未收到完成标记")
                                timing.stage = "核对完整事件流"
                                reply = state.finish()
                                complete = True
                        except (ValueError, TypeError, KeyError, RecursionError) as protocol_error:
                            if diagnostics is not None:
                                diagnostics.capture(protocol_error, timing.stage, category="SSE协议")
                            if chunks is not None:
                                failed_stage = timing.stage
                                timing.stage = "协议拒收后清理传输"
                                try:
                                    async with asyncio.timeout(_PRIVATE_DRAIN_SECONDS):
                                        if capture is not None:
                                            async for _ in events:
                                                await asyncio.sleep(0)
                                        async for _ in chunks:
                                            if capture is not None:
                                                capture.partial_bytes += len(_)
                                            await asyncio.sleep(0)
                                except (TimeoutError, RuntimeFailure, httpx.HTTPError, OSError, ValueError) as drain_error:
                                    _LOG.info("专用网关清理未完成 角色=%s 阶段=%s 协议异常=%s 清理异常=%s",
                                              request.role, failed_stage, type(protocol_error).__name__,
                                              type(drain_error).__name__)
                                else:
                                    _LOG.info("专用网关拒收并消费至流尾 角色=%s 阶段=%s 协议异常=%s",
                                              request.role, failed_stage, type(protocol_error).__name__)
                            raise
                        finally:
                            await events.aclose()
                            if capture is not None:
                                capture.commit(complete=complete)
                    else:
                        timing.stage = "读取完整响应"
                        payload = await _response_body(response, archive=archive_payload)
                        payload_data = parse_object(payload.decode("utf-8-sig"))
                        if diagnostics is not None and (rejection := _private_rejection(payload_data)) is not None:
                            diagnostics.reject(rejection)
                            raise ValueError("网关返回明确拒绝响应")
                        reply = _complete(payload_data, compatible=self._compatible)
                        if self._compatible and not request.tools and isinstance(reply, ModelReply) and reply.calls:
                            raise ValueError("无工具阶段收到了工具请求")
                    complete_ms = _elapsed(timing.http_started)
                    timing.stage = "关闭响应"
                    received = True
                except (Exception, asyncio.CancelledError) as exc:
                    if diagnostics is not None:
                        diagnostics.capture(exc, timing.stage)
                    raise
                finally:
                    try:
                        await response.aclose()
                    except Exception as exc:
                        if diagnostics is not None:
                            diagnostics.capture(exc, "关闭响应")
                        if request.role in ("analyst", "baseline"):
                            raise
                        # 已完成的构建结果遇到收尾失败时仍结算已校验用量。
                        if received and isinstance(reply, ModelReply):
                            reply = RejectedModelReply(reply.usage, "close_error", reply.response_id)
                        _LOG.info("构建响应收尾异常 角色=%s", request.role)
            timing.complete_ms = complete_ms
            if isinstance(reply, RejectedModelReply):
                timing.stage = "模型产物不可用"
                raise reply
            timing.stage = "已完整接收"
        except asyncio.CancelledError as exc:
            if diagnostics is not None:
                diagnostics.capture(exc, timing.stage)
            if private_session is not None:
                _LOG.info("专用网关读取取消 角色=%s 阶段=%s 异常类别=CancelledError", request.role, timing.stage)
            if received and request.role not in ("analyst", "baseline"):
                if isinstance(reply, RejectedModelReply):
                    raise reply from None
                raise RejectedModelReply(reply.usage, "close_error", reply.response_id) from None
            raise
        except (httpx.HTTPError, OSError, ValueError, TypeError, KeyError, RecursionError) as exc:
            if diagnostics is not None:
                diagnostics.capture(exc, timing.stage)
            origin = exc.__traceback__
            while origin is not None and origin.tb_next is not None:
                origin = origin.tb_next
            _LOG.info("响应未通过 角色=%s 阶段=%s 异常类型=%s 位置=%s", request.role, timing.stage, type(exc).__name__,
                      origin.tb_frame.f_code.co_name if origin else "未知")
            if self._compatible and send_called:
                # 已交给传输但未收到有效业务回执，不能把同一轮重新作为新请求发送。
                raise DeliveryStopped() from None
            raise RuntimeFailure("UPSTREAM_ERROR") from None
        except RejectedModelReply:
            raise
        except Exception as exc:
            if diagnostics is not None:
                diagnostics.capture(exc, timing.stage)
            raise
        finally:
            timing.log(request, stream)
            if archive:
                record_transport("网关传输终态", handed_to_transport=send_called, gateway_http_status=timing.http_status,
                                 complete=received, stage=timing.stage,
                                 upstream_status="须核对网关所记上游终态" if send_called else "未调用应用传输")
        yield reply


_TEMPORARY_STATUS = frozenset({408, 425, 500, 502, 503, 504})
_TEMPORARY_ERRORS = frozenset({"server_error", "service_unavailable", "overloaded_error", "timeout"})
_RATE_LIMIT_ERRORS = frozenset({"rate_limit_error", "rate_limit_exceeded", "too_many_requests"})
_QUOTA_ERRORS = frozenset({"insufficient_quota", "quota_exceeded", "billing_hard_limit_reached",
                           "billing_not_active", "payment_required"})
_CONNECTION_ERRORS = frozenset({"authentication_error", "invalid_api_key", "permission_denied",
                                "unauthorized", "forbidden", "model_not_found", "invalid_model"})


def _retry_after(value: str | None) -> float | None:
    if value is None:
        return None
    value = value.strip()
    if value.isascii() and value.isdecimal() and len(value) <= 18:
        return float(value)
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is not None:
            return max(0.0, (date - datetime.now(timezone.utc)).total_seconds())
    except (ValueError, OverflowError, TypeError):
        pass
    return None


def _service_failure(
    data: JsonObject, *, status: int = 200, retry_after: float | None = None,
) -> RuntimeFailure:
    _context_error(data)
    raw = data.get("error")
    error = raw if isinstance(raw, dict) else data
    categories = {value.casefold() for field in ("code", "type") if isinstance(value := error.get(field), str)}
    if status == 402 or categories & _QUOTA_ERRORS:
        return NonRetryableTransport("SUBSCRIPTION_EXHAUSTED", connection_invalid=True)
    if status in (401, 403, 404, 405) or 300 <= status < 400 or categories & _CONNECTION_ERRORS:
        return NonRetryableTransport("FORBIDDEN", connection_invalid=True)
    if status == 429 or categories & _RATE_LIMIT_ERRORS:
        if categories & _RATE_LIMIT_ERRORS or (status == 429 and retry_after is not None and not categories):
            return RetryableTransport(retry_after=retry_after)
        return NonRetryableTransport()
    if status in _TEMPORARY_STATUS or categories & _TEMPORARY_ERRORS:
        return RetryableTransport(retry_after=retry_after)
    return NonRetryableTransport()


async def _check_generic_status(response: httpx.Response) -> None:
    if response.is_success:
        return
    status = response.status_code
    data: JsonObject = {}
    if status in (400, 422, 429) or status in _TEMPORARY_STATUS:
        try:
            data = parse_object((await _response_body(response, archive=False)).decode("utf-8-sig"))
        except (ValueError, RecursionError, httpx.HTTPError):
            pass
        except asyncio.CancelledError:
            # 未读到明确 429 类型时不能判断是否为短期限流。
            if status not in _TEMPORARY_STATUS:
                raise NonRetryableTransport() from None
            raise
    raise _service_failure(data, status=status, retry_after=_retry_after(response.headers.get("Retry-After")))


async def _parse_generic(
    response: httpx.Response, request: ModelRequest, connection: Connection, *, stream: bool,
) -> AsyncGenerator[ModelReply | TextDelta | None, None]:
    try:
        await _check_generic_status(response)
        if stream:
            state = _Stream(compatible_route=True, compatible_tools=True, pass_reasoning=connection.pass_reasoning)
            default_output = request.role if (connection.large_default_stream and request.max_tokens is None
                                               and _MAX_RESPONSE_BYTES == _DEFAULT_RESPONSE_BYTES) else None
            done = False
            async with aclosing(_sse_data(response, default_output_role=default_output, compatible=True,
                                          classify_error_event=True)) as events:
                async for data in events:
                    if done:
                        raise ValueError("完成标记后仍收到模型数据")
                    if data.strip() == "[DONE]":
                        done = True
                        continue
                    frame = parse_object(data)
                    if frame.get("error") is not None or frame.get("code") not in (None, "", 0, "0"):
                        raise _service_failure(frame, retry_after=_retry_after(response.headers.get("Retry-After")))
                    before = len(state.content)
                    progressed = state.add(frame, require_model=False)
                    if not request.tools and state.calls:
                        raise ValueError("无工具阶段收到了工具请求")
                    if progressed:
                        if request.stream_text and len(state.content) > before:
                            yield TextDelta(state.content[-1])
                        else:
                            yield None
            if not done:
                raise ValueError("连接结束时未收到完成标记")
            reply = state.finish()
        else:
            frame = parse_object((await _response_body(response, archive=False)).decode("utf-8-sig"))
            if frame.get("error") is not None or frame.get("code") not in (None, "", 0, "0"):
                raise _service_failure(frame, retry_after=_retry_after(response.headers.get("Retry-After")))
            reply = _complete(frame, compatible=True, pass_reasoning=connection.pass_reasoning)
        if isinstance(reply, RejectedModelReply):
            raise reply
        if not request.tools and reply.calls:
            raise ValueError("无工具阶段收到了工具请求")
        if not reply.calls and not (reply.content and reply.content.strip()):
            raise ValueError("模型响应为空")
    except (ValueError, TypeError, KeyError, RecursionError, httpx.HTTPError, OSError) as error:
        code: ErrorCode = "UPSTREAM_TIMEOUT" if isinstance(error, httpx.TimeoutException) else "UPSTREAM_ERROR"
        raise RetryableTransport(code) from None
    yield reply
