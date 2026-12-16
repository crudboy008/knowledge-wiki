"""仅构建调度上下文可见的本机档案出口，普通聊天不绑定。"""

from collections.abc import Callable, Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from typing import TypeAlias

from .build_ports import StageTask

RecordSink: TypeAlias = Callable[[str, dict[str, object]], None]  # 事件类型及经授权的业务内容。
_sink: ContextVar[RecordSink | None] = ContextVar("构建档案", default=None)
_scope: ContextVar[dict[str, object]] = ContextVar("构建尝试", default={})


@contextmanager
def recording(sink: RecordSink) -> Iterator[None]:
    token = _sink.set(sink)
    try:
        yield
    finally:
        _sink.reset(token)


@contextmanager
def attempt_scope(stage: StageTask | None) -> Iterator[None]:
    values: dict[str, object] = ({"agent": "builder", "batch": None, "attempt": 1}
              if stage is None else asdict(stage))
    token = _scope.set(values)
    try:
        yield
    finally:
        _scope.reset(token)


def record(kind: str, **details: object) -> None:
    sink = _sink.get()
    if sink is not None:
        sink(kind, {**_scope.get(), **details})
