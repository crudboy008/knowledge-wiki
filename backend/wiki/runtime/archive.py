"""记录构建文件每次已提交的变化及对应的工具调用编号。"""

from contextvars import ContextVar
from collections.abc import Callable
from dataclasses import dataclass, field
from secrets import token_hex
import json
import re

from ..application.build_records import record
from ..domain.materials import digest
from ..domain.record_privacy import public_value
from .protocol import JsonObject, ModelReply, RuntimeFailure, ToolCall

current_call: ContextVar[str | None] = ContextVar("本次文件操作的工具调用", default=None)

RESTRICTED_EVENT = "受限记录"


class ArchiveFailure(RuntimeFailure):
    """记录缺口影响当前构建的可信交付。"""

    def __init__(self) -> None:
        super().__init__("CHANNEL_STOPPED")
        self.args = ("构建过程记录未能完整保存，请核对本地档案和发送状态。",)


@dataclass
class RoundStart:
    round: int
    purpose: str
    input_digest: str
    destination: str
    input_snapshot: str = field(repr=False)
    request_key: str = field(default_factory=lambda: token_hex(16))
    round_id: str | None = None
    task_id: str | None = None
    ordinal: int = 1
    ready_after: float = 0.0
    blocked: bool = False
    restored_snapshot: str | None = field(default=None, repr=False)
    selected_reply: ModelReply | None = field(default=None, repr=False)


@dataclass(frozen=True)
class SelectedReply:
    round_id: str
    request_key: str
    task_id: str


current_selected: ContextVar[SelectedReply | None] = ContextVar("选定的构建回执", default=None)


@dataclass
class PhysicalRequest:
    round: int  # 角色尝试内的模型轮次。
    physical_attempt: int  # 同一轮内的物理请求序号，从一开始。
    request_key: str = field(default_factory=lambda: token_hex(16))  # 组装时生成，重发换号。
    charge_id: str | None = None  # 取得计量预留后才有计量编号。
    archive_failed: bool = False  # 已执行请求的归档缺口，先核对用量再终止。
    close_dispatch: Callable[[], None] | None = field(default=None, repr=False)  # 禁止新增派发。
    tool_names: frozenset[str] = frozenset()  # 当前模型请求实际授予的工具名单。
    conversation: str | None = field(default=None, repr=False)  # 建库工具对话编号，仅传输层使用。
    previous_request: str | None = None  # 同一轮获准补试时关联上一笔请求。
    cleanup_pending: bool = False
    selected: SelectedReply | None = None  # 仅通用构建提供选定回执的提交权。


current_request: ContextVar[PhysicalRequest | None] = ContextVar("构建物理请求", default=None)


@dataclass(frozen=True)
class InquiryTurn:
    """问答与原文对照的逻辑对话，只供专用网页传输关联，不进模型报文、构建档案或计量。"""

    conversation: str = field(repr=False)  # 每次独立工具对话随机生成一次，同一对话多轮不变。
    round: int  # 对话内的模型轮次。
    attempt: str | None = None  # 通用传输内部尝试，不影响对话身份。


current_inquiry: ContextVar[InquiryTurn | None] = ContextVar("问答传输对话", default=None)
current_tool: ContextVar[int | None] = ContextVar("构建工具位置", default=None)
_PATH_FIELDS = {"file_path", "path"}
_EXCLUDED_FIELDS = {"unauthorized_content", "private_notes", "hidden_reasoning"}
_MALFORMED_PATH = re.compile(r'"(?:file_path|path)"\s*:\s*"((?:\\.|[^"\\])*)')


def _outside_run(path: object) -> bool:
    if not isinstance(path, str) or not path:
        return False
    normalized = path.removeprefix("./").removesuffix("/")
    return (normalized.startswith("/") or any(char in normalized for char in "\\:\0")
            or ".." in normalized.split("/") or normalized.split("/", 1)[0] not in ("wiki", "batches", "raw"))


def restricted_value(value: object, path: tuple[str | int, ...], exclusion: list[dict[str, object]]) -> object:
    if isinstance(value, dict):
        forbidden = next((key for key in _PATH_FIELDS if _outside_run(value.get(key))), None)
        if forbidden is not None:
            exclusion.append({"path": [*path, forbidden], "reason": "工具参数指向构建授权目录外"})
            return {"excluded": "越界的工具参数"}
        result = {}
        request = current_request.get()
        name = value.get("name")
        for position, (key, item) in enumerate(value.items(), 1):
            if key in _EXCLUDED_FIELDS or not public_value({key: None}):
                exclusion.append({"path": [*path, position], "reason": "凭据、私有推理或不允许持久化的字段"})
                continue
            if (key == "arguments" and isinstance(name, str) and "frames" not in path and request is not None
                    and name not in request.tool_names):
                exclusion.append({"path": [*path, key], "reason": "本轮未授予该工具，排除其参数"})
                continue
            result[key] = restricted_value(item, (*path, key), exclusion)
        return result
    if isinstance(value, (list, tuple)):
        return [restricted_value(item, (*path, index), exclusion) for index, item in enumerate(value, 1)]
    if isinstance(value, str) and value.lstrip().startswith(("{", "[", '"', "\ufeff")):
        try:
            parsed = json.loads(value.removeprefix("\ufeff"), object_pairs_hook=_unique_fields)
        except (ValueError, RecursionError):
            for match in _MALFORMED_PATH.finditer(value):
                if _outside_run(match[1]):
                    exclusion.append({"path": list(path), "reason": "损坏参数含构建授权目录外路径"})
                    return "【已排除越界的损坏参数】"
        else:
            start = len(exclusion)
            sanitized = restricted_value(parsed, path, exclusion)
            if len(exclusion) > start:
                return json.dumps(sanitized, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    cleaned = public_value(value)
    if cleaned != value:
        exclusion.append({"path": list(path), "reason": "含凭据、认证地址、私有推理或无法确认安全的内容"})
    return cleaned


def checked_restricted_text(value: str) -> tuple[str, list[dict[str, object]]]:
    exclusions: list[dict[str, object]] = []
    return str(restricted_value(value, (), exclusions)), exclusions


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    parsed = dict(pairs)
    if len(parsed) != len(pairs):
        raise ValueError("存在重复字段")
    return parsed


def restricted(kind: str, **details: object) -> None:
    """与普通事件分开，归档失败通过现有构建终止通道传播。"""
    request = current_request.get()
    fields = ({"round": request.round, "physical_attempt": request.physical_attempt,
               "request_key": request.request_key, "charge_id": request.charge_id} if request is not None else {})
    try:
        # 在交给任何档案接收器前排除越界材料，包括只在内存中订阅的审查方。
        excluded: list[dict[str, object]] = []
        safe = restricted_value(details, (), excluded)
        if not isinstance(safe, dict):
            raise ValueError("受限档案事件必须是对象。")
        record(RESTRICTED_EVENT, action=kind, _exclusions=excluded, **fields, **safe)
    except (OSError, ValueError, TypeError, RecursionError):
        if request is not None:
            request.archive_failed = True
            if request.close_dispatch is not None:
                request.close_dispatch()
        raise ArchiveFailure() from None


def record_transport(kind: str, **details: object) -> None:
    """已进入传输后若归档失败，先按原请求核对回执和计量，禁止执行工具。"""
    request = current_request.get()
    if request is None:
        return
    try:
        restricted(kind, **details)
    except ArchiveFailure:
        request.archive_failed = True


def record_tool(
    call: ToolCall, result: JsonObject, *, round_number: int, position: int, elapsed_ms: int,
    replay: bool = False,
) -> None:
    # 单条回执在模型续轮和进度通知之前落盘，末轮也可以按顺序独立核对。
    details: dict[str, object] = {
        "round": round_number, "position": position, "call_id": call.id,
        "tool": call.name if call.name != "unavailable_tool" else None,
        "replay": replay, "elapsed_ms": elapsed_ms,
    }
    if result["ok"]:
        record("工具回执", **details, arguments=call.arguments, result=result)
    else:
        if result["code"] != "FORBIDDEN":
            details.update(arguments=call.arguments, result=result)
        record("工具拒绝", **details, code=result["code"], reason=result["message"])


def record_change(
    path: str, before: str | None, after: str | None, operation: str, call_id: str | None = None,
) -> None:
    if before != after:
        restricted("文件效果", position=current_tool.get(), path=path, operation=operation,
                   call_id=call_id or current_call.get(), before=before, after=after,
                   effective="本次候选文件已变更，是否生效见角色和逐问提交事件")
        record("文件变更", path=str(path), operation=operation, call_id=call_id or current_call.get(),
               before_sha256=None if before is None else digest(before.encode()),
               after_sha256=None if after is None else digest(after.encode()), before=before, after=after)
