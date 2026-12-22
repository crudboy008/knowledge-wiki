"""桌面工作空间的知识库目录接口。"""

import sqlite3
from collections.abc import Callable, Coroutine
from threading import Lock
from typing import Annotated, Any

from fastapi import APIRouter, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict, StringConstraints, model_validator

from ..domain.materials import BuildError
from ..infrastructure.library_repository import Library, LibraryRepository
from .material_routes import _error_response

_Name = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=48)]
_Description = Annotated[str, StringConstraints(strip_whitespace=True, max_length=100)]
_RunId = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)]


class _Create(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: _Name  # 知识库名称。
    description: _Description  # 描述，允许空字符串。


class _Changes(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    name: _Name | None = None  # 修改知识库名称。
    description: _Description | None = None  # 修改描述，可用空字符串清除。
    favorite: bool | None = None  # 收藏或取消收藏。
    archived: bool | None = None  # 下架或重新上架。
    current_run_id: _RunId | None = None  # 指定本库已发布版本，省略时保留当前版本。

    expected_current_run_id: _RunId | None = None  # 操作前用户所见的当前版。
    confirm_unresolved: bool = False  # 仅用于本候选疑点确认。

    @model_validator(mode="after")
    def check_changes(self) -> "_Changes":
        fields = self.model_fields_set
        if fields & {"expected_current_run_id", "confirm_unresolved"} and "current_run_id" not in fields:
            raise ValueError("版本条件只能随切换操作提交。")
        if not fields or any(getattr(self, field) is None for field in fields - {"expected_current_run_id"}):
            raise ValueError("请至少指定一个有效修改字段。")
        return self


class _LibraryRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        route = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await route(request)
            except BuildError as error:
                return _error_response(error)
            except (RequestValidationError, UnicodeError):
                return _error_response(BuildError(422, "INVALID_INPUT", "知识库名称、描述或修改字段无效。"))
            except sqlite3.Error:
                return _error_response(BuildError(500, "STORAGE_ERROR", "无法读取或保存知识库登记。"))

        return handle


def library_router(getter: Callable[[], LibraryRepository]) -> APIRouter:
    router = APIRouter(prefix="/api/v1/libraries", route_class=_LibraryRoute)

    # 单进程桌面服务的切版回执。版本指针仍由仓储事务比较和写入，不引入切换序号。
    switches: dict[tuple[str, str], tuple[dict[str, Any], Library]] = {}  # 库与动作键对应原输入和成功回执。
    switch_lock = Lock()

    @router.get("")
    def libraries() -> list[Library]:
        return getter().list()

    @router.post("", status_code=201)
    def create(body: _Create) -> Library:
        return getter().create(body.name, body.description)

    @router.patch("/{library_id}")
    def update(library_id: str, body: _Changes, request: Request) -> Library:
        changes = body.model_dump(exclude_unset=True)
        key = request.headers.get("Idempotency-Key")
        if not key or "current_run_id" not in changes:
            return getter().update(library_id, changes)
        with switch_lock:
            saved = switches.get((library_id, key))
            if saved is not None:
                if saved[0] != changes:
                    raise BuildError(409, "STATE_CHANGED", "同一次切换的输入已变化，请重新选择版本。")
                return saved[1]
            result = getter().update(library_id, changes)
            switches[library_id, key] = changes, result
            return result

    return router
