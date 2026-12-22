"""会话管理、按轮次读写及两侧独立回答事件。"""

import json
from collections.abc import AsyncIterator, Callable, Coroutine
from typing import Annotated, Any

from fastapi import APIRouter, Path, Query, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.routing import APIRoute

from ..application.chat_service import AnswerEvent, ChatService
from ..domain.materials import BuildError
from .material_routes import _error_response

_TurnNo = Annotated[int, Path(ge=1, le=(1 << 63) - 1)]  # SQLite 支持的正轮次编号。
_RequiredQuery = Annotated[str, Query(min_length=1)]  # 版本和执行流必须显式指定。


class _ChatRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        route = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                if request.method == 'POST':
                    _instance(request)
                return await route(request)
            except BuildError as error:
                return _error_response(error)
            except RequestValidationError as error:
                fields = tuple(dict.fromkeys(str(item["loc"][-1]) for item in error.errors()))
                return _error_response(BuildError(422, "INVALID_INPUT", "会话参数无效。", fields))

        return handle


async def _object(request: Request) -> dict[str, object]:
    try:
        body = json.loads(await request.body(), object_pairs_hook=_unique_keys)
    except (ValueError, RecursionError):
        raise BuildError(422, "INVALID_INPUT", "请提交有效的 JSON 对象。") from None
    if not isinstance(body, dict):
        raise BuildError(422, "INVALID_INPUT", "请提交有效的 JSON 对象。")
    return body


def _unique_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("请求字段不得重复。")
    return result


def _text(body: dict[str, object], field: str) -> str:
    value = body.get(field)
    if body.keys() != {field} or not isinstance(value, str) or not value.strip():
        raise BuildError(422, "INVALID_INPUT", "请求缺少必填文本、含空值或包含未定义的字段。", (field,))
    try:
        value = value.strip()
        value.encode("utf-8")
    except UnicodeEncodeError:
        raise BuildError(422, "INVALID_INPUT", "请求字段包含无效的文本字符。", (field,)) from None
    return value


def _instance(request: Request) -> None:
    instances = request.headers.getlist("X-Wiki-Instance")
    expected = getattr(request.app.state, "wiki_instance", None)
    if len(instances) != 1 or not expected or instances[0] != expected:
        raise BuildError(409, "STATE_CHANGED", "服务实例已变更，请重新打开会话。", ("X-Wiki-Instance",))


def _retry_stream(request: Request) -> str | None:
    streams = request.headers.getlist("X-Wiki-Retry-Stream")
    if not streams:
        return None
    if len(streams) != 1 or not streams[0].strip() or "," in streams[0]:
        raise BuildError(422, "INVALID_INPUT", "请提供一个待重试的原文流编号。", ("X-Wiki-Retry-Stream",))
    return streams[0]


def _key(request: Request) -> str:
    keys = request.headers.getlist("Idempotency-Key")
    if len(keys) != 1 or not keys[0].strip() or "," in keys[0]:
        raise BuildError(422, "INVALID_INPUT", "请提供一个动作去重键。", ("Idempotency-Key",))
    return keys[0]


def _cursor(request: Request) -> int:
    raw = request.headers.get("Last-Event-ID", request.query_params.get("after", "0"))
    try:
        if not raw.isascii() or not raw.isdecimal():
            raise ValueError
        return int(raw)
    except ValueError:
        raise BuildError(422, "INVALID_INPUT", "回答事件游标必须为非负整数。") from None


async def _sse(events: AsyncIterator[AnswerEvent | None]) -> AsyncIterator[str]:
    async for event in events:
        if event is None:
            yield ": 心跳\n\n"
        else:
            data = json.dumps(event, ensure_ascii=False, separators=(",", ":"))
            yield f"id: {event['seq']}\ndata: {data}\n\n"


def chat_router(
    getter: Callable[[], ChatService], check_model: Callable[[], None] | None = None,
) -> APIRouter:
    router = APIRouter(prefix="/api/v1/chats", route_class=_ChatRoute)

    @router.get("")
    def chats(run_id: _RequiredQuery) -> JSONResponse:
        return JSONResponse(getter().chats(run_id))

    @router.post("", status_code=201)
    async def create(request: Request) -> JSONResponse:
        run_id = _text(await _object(request), "run_id")
        return JSONResponse(getter().create(run_id, _key(request)), status_code=201)

    @router.get("/{chat_id}")
    def chat(chat_id: str) -> JSONResponse:
        return JSONResponse(getter().chat(chat_id))

    @router.patch("/{chat_id}")
    async def rename(chat_id: str, request: Request) -> JSONResponse:
        name = _text(await _object(request), "name")
        return JSONResponse(getter().rename(chat_id, name))

    @router.delete("/{chat_id}", status_code=204)
    async def delete(chat_id: str) -> Response:
        getter().delete(chat_id)
        return Response(status_code=204)

    @router.get("/{chat_id}/sources")
    def sources(chat_id: str) -> JSONResponse:
        return JSONResponse(getter().sources(chat_id))

    @router.get("/{chat_id}/turns")
    def turns(chat_id: str) -> JSONResponse:
        return JSONResponse(getter().turns(chat_id))

    @router.post("/{chat_id}/turns", status_code=202)
    async def ask(chat_id: str, request: Request) -> JSONResponse:
        question = _text(await _object(request), "question")
        return JSONResponse(getter().ask(chat_id, question, _key(request), check_model=check_model), status_code=202)

    @router.get("/{chat_id}/turns/{turn_no}")
    def turn(chat_id: str, turn_no: _TurnNo) -> JSONResponse:
        return JSONResponse(getter().turn(chat_id, turn_no))

    @router.post("/{chat_id}/turns/{turn_no}/compare", status_code=202)
    async def compare(chat_id: str, turn_no: _TurnNo, request: Request) -> JSONResponse:
        if await request.body():
            raise BuildError(422, "INVALID_INPUT", "原文对照请求无需提交正文。")
        turn = getter().compare(chat_id, turn_no, _key(request), _retry_stream(request), check_model=check_model)
        return JSONResponse(turn, status_code=202)

    @router.post("/{chat_id}/turns/{turn_no}/stop", status_code=202)
    async def stop(chat_id: str, turn_no: _TurnNo, stream_id: _RequiredQuery, request: Request) -> JSONResponse:
        if await request.body():
            raise BuildError(422, "INVALID_INPUT", "停止请求无需提交正文。")
        return JSONResponse(getter().stop(chat_id, turn_no, stream_id, _key(request)), status_code=202)

    @router.get("/{chat_id}/turns/{turn_no}/events")
    async def events(chat_id: str, turn_no: _TurnNo, stream_id: _RequiredQuery, request: Request) -> Response:
        stream = getter().events(chat_id, turn_no, stream_id, _cursor(request))
        return StreamingResponse(_sse(stream), media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"})

    return router
