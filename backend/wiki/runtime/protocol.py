"""运行时内部协议。模型报文只在当前尝试内存活。"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import AsyncIterator, Literal, Protocol, TypeAlias, cast, runtime_checkable

from ..model_route import BANK_EVAL, COMPAT_MODE, MAGPIE_FLASH_MODEL, MODEL as MODEL, OFFICIAL_MODEL, Connection

Role = Literal["builder", "extractor", "resolver", "analyzer", "organizer", "analyst", "baseline"]
Scope = Literal["wiki", "raw"]
Json: TypeAlias = str | int | float | bool | None | list["Json"] | dict[str, "Json"]
JsonObject: TypeAlias = dict[str, Json]

EFFORT = "high"
REPORTED_EFFORT_LABELS = {
    "none": "关闭", "minimal": "最低", "low": "低", "medium": "中", "high": "高", "xhigh": "极高", "max": "最高",
}  # 已识别的上游档位回显及日志中文名称，不作为请求配置。
ROLES = frozenset(("builder", "extractor", "resolver", "analyzer", "organizer", "analyst", "baseline"))

ErrorCode = Literal[
    "INVALID_ARGUMENT", "NOT_FOUND", "FORBIDDEN", "BUDGET_EXHAUSTED", "NO_PROGRESS",
    "CHANNEL_STOPPED", "SUBSCRIPTION_EXHAUSTED", "UPSTREAM_ERROR", "UPSTREAM_TIMEOUT", "TOOL_ERROR", "INVALID_RESULT", "CANCELLED", "CONTEXT_EXCEEDED",
]

_MESSAGES: dict[ErrorCode, str] = {
    "INVALID_ARGUMENT": "工具参数不符合要求",
    "NOT_FOUND": "授权范围内无法定位所请求内容",
    "FORBIDDEN": "超出本次尝试授权范围",
    "BUDGET_EXHAUSTED": "本次尝试已达到预算上限",
    "NO_PROGRESS": "连续工具请求没有产生新证据或写入",
    "CONTEXT_EXCEEDED": "模型上下文容量不足，本轮未完成。",
    "CHANNEL_STOPPED": "模型渠道已停止，请核对代理及订阅记录",
    "SUBSCRIPTION_EXHAUSTED": "模型订阅窗口已无剩余额度",
    "UPSTREAM_ERROR": "模型响应异常或连接中断",
    "UPSTREAM_TIMEOUT": "等待模型响应超时",
    "TOOL_ERROR": "受限工具执行异常",
    "INVALID_RESULT": "角色产物尚未通过运行时检查",
    "CANCELLED": "本次尝试已停止",
}


class RuntimeFailure(Exception):
    """只携带可向调用方报告的固定中文原因。"""

    def __init__(self, code: ErrorCode) -> None:
        self.code = code  # 稳定的错误类别，供应用层决定收尾方式
        super().__init__(_MESSAGES[code])


class RetryableTransport(RuntimeFailure):
    """没有完整结果，允许由业务轮账本决定是否补试。"""

    def __init__(self, code: ErrorCode = "UPSTREAM_ERROR", *, retry_after: float | None = None) -> None:
        self.retry_after = retry_after
        super().__init__(code)


class NonRetryableTransport(RuntimeFailure):
    """传输拒绝或本地执行者未能确认退出。"""

    def __init__(self, code: ErrorCode = "UPSTREAM_ERROR", *, connection_invalid: bool = False,
                 cleanup_unconfirmed: bool = False) -> None:
        self.connection_invalid = connection_invalid
        self.cleanup_unconfirmed = cleanup_unconfirmed
        super().__init__(code)
        if cleanup_unconfirmed:
            self.args = ("无法确认本地传输进程已退出，暂停该并发许可，请检查本机。",)
        elif connection_invalid and code == "FORBIDDEN":
            self.args = ("模型连接被拒绝，请核对地址、模型与认证配置。",)


class InquiryReviewRequired(RuntimeFailure):
    """缺证判定尚需本侧查证。只暴露校验状态，不携带查询内容或命中位置。"""

    def __init__(self, pending_hits: bool, *, pending_page: bool = False) -> None:
        self.pending_hits = pending_hits  # 为真时已有命中尚未读行，否则需要补查缺少的内容。
        self.pending_page = pending_page  # 为真时还有未核实的搜索续页。
        super().__init__("INVALID_RESULT")


class LineRangeFailure(RuntimeFailure):
    """只对已授权且已校验的候选页给出实际长度，禁止透露其他资源是否存在。"""

    def __init__(self, line_count: int) -> None:
        self.line_count = line_count  # 当前页实际行数，空页为零
        super().__init__("NOT_FOUND")


@dataclass
class BatchQuota:
    """显式注入的测试配额，正式构建按累计费用控制，不创建此配额。"""

    requests_left: int = 12  # 测试同批首次及补跑共享请求数
    tools_left: int = 120  # 可继续执行的工具数，含失败及重放

    def check_request(self) -> None:
        if self.requests_left <= 0 or self.tools_left <= 0:
            logging.getLogger(__name__).info("同批累计预算耗尽 剩余请求=%d 剩余工具=%d", self.requests_left, self.tools_left)
            raise RuntimeFailure("BUDGET_EXHAUSTED")

    def consume_request(self) -> None:
        self.check_request()
        self.requests_left -= 1

    def consume_tools(self, count: int) -> None:
        if count < 1 or count > self.tools_left:
            logging.getLogger(__name__).info("同批累计工具预算不足 剩余工具=%d", self.tools_left)
            raise RuntimeFailure("BUDGET_EXHAUSTED")
        self.tools_left -= count


@dataclass(frozen=True)
class Usage:
    input_tokens: int | None = None  # 输入词元数，缺失表示上游未提供
    output_tokens: int | None = None  # 输出词元数，缺失表示上游未提供
    reasoning_tokens: int | None = None  # 推理词元数，缺失表示上游未提供


class DeliveryStopped(RuntimeFailure):
    """本轮不可再发送，留待人工续接。"""

    def __init__(self, message: str = "无法确认送达或上游终态，已停止后续派发。", *, uncertain: bool = True) -> None:
        self.uncertain = uncertain  # 送达不明需全局停止，已确认终态的纠错耗尽只结束当前角色。
        super().__init__("UPSTREAM_ERROR")
        self.args = (message,)


class LocalToolLoop(RuntimeFailure):
    """本机代理明确未外发，要求纠正工具循环。"""


class RejectedModelReply(RuntimeFailure):
    """保留可核对的用量及白名单结束原因，不携带上游原文。"""

    def __init__(self, usage: Usage, reason: str | None = None, response_id: str | None = None) -> None:
        super().__init__("UPSTREAM_ERROR")
        self.response_id = response_id  # 仅在内存核对供应商用量归属。
        self.usage = usage  # 有效回报的词元用量，缺失字段仍为空。
        self.reason = reason if reason in ("length", "content_filter", "close_error") else None  # 未知原因不外传。

    @property
    def build_message(self) -> str:
        """构建和问答共用固定结束原因，禁止回显供应商返回的自由文本。"""
        if self.reason == "length":
            return "模型达到长度限制，输出被截断，本轮结果未执行"
        if self.reason == "content_filter":
            return "模型返回内容过滤标记，本轮结果未执行"
        if self.reason == "close_error":
            return "模型回执已收齐，但关闭响应失败，本轮结果未执行"
        return _MESSAGES[self.code]


@dataclass(frozen=True)
class ToolCall:
    id: str = field(repr=False)  # 上游调用编号，只用于当前尝试匹配工具结果
    name: str = field(repr=False)  # 请求的工具名，经服务端白名单校验
    arguments: str = field(repr=False)  # 模型生成的完整 JSON 参数，原样保留供协议回填

    def message(self) -> JsonObject:
        return {
            "id": self.id,  # 上游工具调用编号
            "type": "function",  # 协议定义的函数类型
            "function": {"name": self.name, "arguments": self.arguments},  # 工具名及完整参数
        }


@dataclass(frozen=True)
class ModelReply:
    content: str | None = field(default=None, repr=False)  # 模型正文，工具阶段不会向用户返回
    calls: tuple[ToolCall, ...] = ()  # 已收齐的工具调用，依照响应顺序
    usage: Usage = field(default_factory=Usage)  # 该次请求的可得词元数
    reasoning_content: str | None = field(default=None, repr=False)  # 同轮回填所需私有推理
    reported_effort: str | None = None  # 上游响应报告的档位，缺失时未知

    response_id: str | None = field(default=None, repr=False, compare=False)  # 仅核对本次模型响应，绝不回填。

    def tool_message(self) -> JsonObject:
        message: JsonObject = {
            "role": "assistant",  # 协议定义的模型发言角色
            "content": self.content,  # 协议中的正文或空值
            "tool_calls": [call.message() for call in self.calls],  # 本轮完整工具请求
        }
        if self.reasoning_content is not None:
            message["reasoning_content"] = self.reasoning_content  # 同轮工具回填所需私有推理
        return message


@dataclass(frozen=True)
class ModelRequest:
    role: Role  # 本次已授予的应用角色，由后端选择
    messages: tuple[JsonObject, ...] = field(repr=False)  # 当前尝试的指令、数据和工具回填
    tools: tuple[JsonObject, ...] = field(default=(), repr=False)  # 仅本角色可调用工具的定义
    stream_text: bool = False  # 最终正文需要原生增量时才开启
    max_tokens: int | None = None  # 可选输出上限，正式构建与问答均使用模型默认值

    @property
    def model(self) -> str:
        return MODEL

    @property
    def reasoning_effort(self) -> str | None:
        return EFFORT if BANK_EVAL else None


@dataclass(frozen=True)
class TextDelta:
    text: str = field(repr=False)  # 最终生成阶段实时收到的正文分帧


class Model(Protocol):
    def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply | TextDelta | None]:
        """中间数据产出心跳或正文分帧，结束时产出一个完整响应。"""
        ...


@runtime_checkable
class SendAwareModel(Protocol):
    def receive_with_send(
        self, request: ModelRequest, on_send: Callable[[], None],
    ) -> AsyncIterator[ModelReply | TextDelta | None]:
        """先完成本地检查，交给传输层前同步通知一次。"""
        ...


def _unique_pairs(pairs: list[tuple[str, Json]]) -> JsonObject:
    value: JsonObject = {}
    for key, item in pairs:
        if key in value:
            raise ValueError("重复字段")
        value[key] = item
    return value


def _invalid_constant(_: str) -> Json:
    raise ValueError("非标准数字")


def parse_object(raw: str) -> JsonObject:
    value: object = json.loads(raw, object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant)
    if not isinstance(value, dict):
        raise ValueError("预期为 JSON 对象")
    return cast(JsonObject, value)


def encode(value: Json) -> str:
    """内部参数指纹维持稳定的 ASCII 表示，不能作为工具正文。"""
    return json.dumps(value, ensure_ascii=True, sort_keys=True, separators=(",", ":"), allow_nan=False)


def tool_content(value: Json) -> str:
    """以中文原文回填，外层 HTTP 请求仅对 JSON 语法字符转义。"""
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


PRODUCTION_STREAM = True  # 正式应用所有角色（含无工具规划）统一流式传输。


def request_body(
    request: ModelRequest, *, stream: bool, bank_eval: bool | None = None, compatible: bool | None = None,
    connection: Connection | None = None,
) -> JsonObject:
    """统一构造网关报文，调用预算和实际发送覆盖相同字段。"""
    bank_eval = BANK_EVAL if bank_eval is None else bank_eval
    compatible = COMPAT_MODE if compatible is None else compatible
    messages = list(request.messages)
    if (not connection.pass_reasoning if connection is not None else compatible):
        messages = [
            {key: value for key, value in message.items() if key not in ("reasoning_content", "reasoning")}
            for message in messages
        ]
    body: JsonObject = {
        "model": connection.model if connection is not None else request.model,  # 启动时固定的模型路由
        "messages": cast(list[Json], messages),  # 含工具回填和历史消息
        "stream": stream,  # 是否请求流式响应
    }
    if bank_eval:
        body["reasoning_effort"] = EFFORT  # 独立评测保留原档位。
    if (connection.thinking if connection is not None else not compatible and request.model == OFFICIAL_MODEL):
        body["thinking"] = {"type": "enabled"}  # 固定官方直连保留原思考开关。
    if request.tools:
        body["tools"] = list(request.tools)  # 仅包含当前角色获准工具
    if request.max_tokens is not None:
        body["max_tokens"] = request.max_tokens  # 本轮可用的生成额度，含推理
    if stream and (connection is not None or compatible or request.model in (OFFICIAL_MODEL, MAGPIE_FLASH_MODEL)
                   or request.role not in ("analyst", "baseline") or request.max_tokens is not None):
        body["stream_options"] = {"include_usage": True}  # 请求结束前返回词元用量，缺失时按预留值记账
    return body


def request_bytes(request: ModelRequest, *, connection: Connection | None = None) -> int:
    """按正式网关的流式策略和 HTTPX 的紧凑 UTF-8 编码计算完整请求体字节。"""
    body = request_body(request, stream=PRODUCTION_STREAM, connection=connection)
    return len(json.dumps(body, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode("utf-8"))
