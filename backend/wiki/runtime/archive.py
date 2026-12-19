"""记录构建文件每次已提交的变化及对应的工具调用编号。"""

from contextvars import ContextVar

from ..application.build_records import record
from ..domain.materials import digest
from .protocol import JsonObject, ToolCall

current_call: ContextVar[str | None] = ContextVar("本次文件操作的工具调用", default=None)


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
        record("文件变更", path=str(path), operation=operation, call_id=call_id or current_call.get(),
               before_sha256=None if before is None else digest(before.encode()),
               after_sha256=None if after is None else digest(after.encode()), before=before, after=after)
