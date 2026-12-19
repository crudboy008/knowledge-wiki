"""构建追溯分页接口，参数非法时沿用读取接口错误格式。"""

from collections.abc import Callable
from typing import Annotated

from fastapi import APIRouter, Query

from ..infrastructure.trace_reader import TraceObject, TraceQuery, TraceReader, TraceView
from .reading_routes import _ReadingRoute


def trace_router(get_reader: Callable[[], TraceReader]) -> APIRouter:
    router = APIRouter(prefix="/api/v1/runs", route_class=_ReadingRoute)

    @router.get("/{run_id}/trace", response_model=None)
    def trace(
        run_id: str,
        view: TraceView = "batches",
        batch: Annotated[int, Query(ge=0, le=999_999_999)] = 0,
        stage: Annotated[int, Query(ge=1, le=4)] = 1,
        doc: Annotated[str, Query(max_length=64)] = "",
        path: Annotated[str, Query(max_length=224)] = "",
        filter: Annotated[str, Query(max_length=40)] = "",
        q: Annotated[str, Query(max_length=200)] = "",
        page: Annotated[int, Query(ge=1, le=1_000_000)] = 1,
        size: Annotated[int, Query(ge=1, le=50)] = 5,
        focus: Annotated[str, Query(max_length=128)] = "",
    ) -> TraceObject:
        return get_reader().read(run_id, TraceQuery(view, batch, stage, doc, path, filter, q.strip(), page, size, focus))

    return router
