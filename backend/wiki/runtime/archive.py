"""记录构建文件每次已提交的变化及对应的工具调用编号。"""

from contextvars import ContextVar

from ..application.build_records import record
from ..domain.materials import digest

current_call: ContextVar[str | None] = ContextVar("本次文件操作的工具调用", default=None)


def record_change(
    path: str, before: str | None, after: str | None, operation: str, call_id: str | None = None,
) -> None:
    if before != after:
        record("文件变更", path=str(path), operation=operation, call_id=call_id or current_call.get(),
               before_sha256=None if before is None else digest(before.encode()),
               after_sha256=None if after is None else digest(after.encode()), before=before, after=after)
