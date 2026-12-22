"""桌面追加候选的只读差异和放弃操作。"""

import sqlite3
from collections.abc import Callable, Coroutine
from typing import Any, Literal

from fastapi import APIRouter, Header, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.routing import APIRoute
from pydantic import BaseModel, ConfigDict
from fastapi.responses import JSONResponse

from ..application.build_service import BuildService
from ..domain.materials import BuildError, BuildSelection
from ..infrastructure.knowledge_store import KnowledgeStore
from ..infrastructure.maintenance import discard, preview
from ..infrastructure.page_maintenance import change_page, history, list_pages
from .material_routes import _error_response


class _Withdrawal(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")

    base_run_id: str
    doc_id: str
    confirmed: bool


class _Base(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    base_run_id: str  # 请求生成时的当前版本。
    expected_revision_id: str  # 读取时的修订或删除记录。


class _Edit(_Base):
    action: Literal["edit"]
    content: str  # 用户修改后的完整正文。


class _Rename(_Base):
    action: Literal["rename"]
    name: str  # 新的知识文件名。


class _Delete(_Base):
    action: Literal["delete"]
    confirmed: Literal[True]  # 单独确认删除。


class _Restore(_Base):
    action: Literal["restore"]
    revision_id: str  # 选择恢复的正文修订。
    restore_name: str | None = None  # 路径被占用时可选的新名。


class _MaintenanceRoute(APIRoute):
    def get_route_handler(self) -> Callable[[Request], Coroutine[Any, Any, Response]]:
        route = super().get_route_handler()

        async def handle(request: Request) -> Response:
            try:
                return await route(request)
            except BuildError as error:
                return _error_response(error)
            except RequestValidationError:
                return _error_response(BuildError(422, "INVALID_INPUT", "请核对维护动作、版本和必填信息。"))
            except (ValueError, KeyError):
                return _error_response(BuildError(409, "STATE_CHANGED", "无法核实本版页面、目录或原件引证。"))
            except (sqlite3.Error, OSError):
                return _error_response(BuildError(500, "STORAGE_ERROR", "维护记录无法读写，请查看原任务。"))
        return handle



def maintenance_router(getter: Callable[[], KnowledgeStore],
                       builds: Callable[[], BuildService] | None = None) -> APIRouter:
    router = APIRouter(prefix="/api/v1", route_class=_MaintenanceRoute)

    if builds is not None:
        @router.post("/libraries/{library_id}/source-withdrawals", status_code=202)
        async def withdraw(library_id: str, body: _Withdrawal,
                           idempotency_key: str = Header(min_length=1)) -> dict[str, str]:
            selection = BuildSelection(
                body.confirmed, library_id=library_id, base_run_id=body.base_run_id, operation="withdraw_source",
                withdraw_doc_id=body.doc_id,
            )
            run = await builds().accept(selection, idempotency_key)
            return {"run_id": run.run_id, "operation": "withdraw_source", "base_run_id": body.base_run_id,
                    "doc_id": body.doc_id}

    @router.get("/runs/{run_id}/changes")
    def changes(run_id: str) -> JSONResponse:
        try:
            return JSONResponse(preview(getter(), run_id))
        except BuildError as error:
            return _error_response(error)
        except (OSError, ValueError, sqlite3.Error):
            return _error_response(BuildError(500, "STORAGE_ERROR", "无法核实原版与候选版的差异。"))

    @router.post("/runs/{run_id}/discard")
    def discard_candidate(run_id: str, idempotency_key: str = Header(min_length=1)) -> JSONResponse:
        try:
            if not idempotency_key.strip():
                raise BuildError(422, "INVALID_INPUT", "放弃候选缺少动作去重键。")
            discard(getter(), run_id, idempotency_key)
            return JSONResponse({"run_id": run_id})
        except BuildError as error:
            return _error_response(error)
        except sqlite3.Error:
            return _error_response(BuildError(500, "STORAGE_ERROR", "无法核实候选放弃结果。"))

    @router.get("/libraries/{library_id}/pages")
    def pages(library_id: str, run_id: str, include_deleted: bool = False) -> list[dict[str, Any]]:
        return list_pages(getter(), library_id, run_id, include_deleted)

    @router.get("/libraries/{library_id}/pages/{page_id}/revisions")
    def revisions(library_id: str, page_id: str, run_id: str) -> Any:
        return history(getter(), library_id, run_id, page_id)

    @router.get("/libraries/{library_id}/pages/{page_id}/revisions/{revision_id}")
    def revision(library_id: str, page_id: str, revision_id: str, run_id: str) -> Any:
        return history(getter(), library_id, run_id, page_id, revision_id)

    @router.post("/libraries/{library_id}/pages/{page_id}/changes", status_code=202)
    def change(library_id: str, page_id: str, body: _Edit | _Rename | _Delete | _Restore,
               idempotency_key: str = Header(min_length=1)) -> dict[str, str]:
        run_id = change_page(getter(), library_id, page_id, idempotency_key, body.model_dump(exclude_none=True))
        return {"run_id": run_id}

    return router
