"""构建的写入口、详情快照和进度事件编码。"""

import json
from collections.abc import AsyncIterator, Callable
from dataclasses import asdict

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse, Response, StreamingResponse

from ..application.build_service import BuildService, EventBatch
from ..domain.materials import BuildError
from .material_routes import _error_response, _read_selection


def _cursor(request: Request) -> int:
    raw = request.headers.get("Last-Event-ID", request.query_params.get("after", "0"))
    try:
        if not raw.isascii() or not raw.isdecimal():
            raise ValueError
        return int(raw)
    except ValueError:
        raise BuildError(422, "INVALID_INPUT", "构建事件游标必须为非负整数。") from None


async def _stream(service: BuildService, run_id: str, initial: EventBatch) -> AsyncIterator[str]:
    try:
        async for event in service.follow(run_id, initial):
            if event is None:
                yield ": 心跳\n\n"
            else:
                data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
                yield f"id: {event['seq']}\ndata: {data}\n\n"
    except BuildError:
        # 已开始的订阅结束，由客户端重读快照确认权威状态。
        return


def build_router(get_service: Callable[[], BuildService]) -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    @router.post("/runs", status_code=202)
    async def accept(request: Request) -> JSONResponse:
        try:
            selection, action_key = await _read_selection(request)
            service = get_service()
            run = await service.accept(selection, action_key)
            receipt = await service.accept_receipt(run) if selection.operation == "append" or selection.resume_run_id else asdict(run)
            return JSONResponse(receipt, status_code=202)
        except BuildError as error:
            return _error_response(error)

    @router.get("/runs/{run_id}/resume-preview")
    async def resume_preview(run_id: str, request: Request) -> JSONResponse:
        try:
            libraries = request.headers.getlist("X-Library-Id")
            if len(libraries) != 1 or not libraries[0].strip():
                raise BuildError(422, "INVALID_INPUT", "请提供唯一的目标知识库编号。")
            return JSONResponse(await get_service().preview(libraries[0].strip(), run_id),
                                headers={"Cache-Control": "no-store"})
        except BuildError as error:
            return _error_response(error)

    @router.get("/runs/{run_id}")
    async def detail(run_id: str, view: str | None = None) -> JSONResponse:
        try:
            return JSONResponse(await get_service().detail(run_id, progress_only=view == "progress"))
        except BuildError as error:
            return _error_response(error)

    @router.patch("/runs/{run_id}")
    async def rename(run_id: str, request: Request) -> JSONResponse:
        try:
            try:
                body = await request.json()
            except ValueError:
                body = None
            if not isinstance(body, dict) or set(body) != {"name"} or not isinstance(body["name"], str):
                raise BuildError(422, "INVALID_INPUT", "请仅提交新的版本名称。", ("name",))
            return JSONResponse(asdict(await get_service().rename(run_id, body["name"])))
        except BuildError as error:
            return _error_response(error)

    @router.get("/runs/{run_id}/events")
    async def events(run_id: str, request: Request) -> Response:
        try:
            cursor = _cursor(request)
            service = get_service()
            initial = await service.events(run_id, cursor)
            return StreamingResponse(
                _stream(service, run_id, initial), media_type="text/event-stream",
                headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
            )
        except BuildError as error:
            return _error_response(error)

    @router.post("/runs/{run_id}/cancel", status_code=202)
    async def cancel(run_id: str, request: Request) -> JSONResponse:
        try:
            if await request.body():
                raise BuildError(422, "INVALID_INPUT", "取消请求无需提交正文。")
            run = await get_service().cancel(run_id, request.headers.get("Idempotency-Key", ""))
            return JSONResponse(asdict(run), status_code=202)
        except BuildError as error:
            return _error_response(error)

    return router
