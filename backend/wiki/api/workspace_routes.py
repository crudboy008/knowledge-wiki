"""桌面工作空间的已发布版本概览、资料和库内会话查询。"""

from collections.abc import Callable

from fastapi import APIRouter
from fastapi.responses import JSONResponse

from ..domain.materials import BuildError
from ..infrastructure.workspace_reader import WorkspaceReader
from .material_routes import _error_response


def workspace_router(getter: Callable[[], WorkspaceReader]) -> APIRouter:
    router = APIRouter(prefix="/api/v1")

    @router.get("/runs/{run_id}/overview")
    def overview(run_id: str) -> JSONResponse:
        try:
            return JSONResponse(getter().overview(run_id), headers={"Cache-Control": "no-store"})
        except BuildError as error:
            return _error_response(error)

    @router.get("/runs/{run_id}/documents")
    def documents(run_id: str) -> JSONResponse:
        try:
            return JSONResponse(getter().documents(run_id), headers={"Cache-Control": "no-store"})
        except BuildError as error:
            return _error_response(error)

    @router.get("/libraries/{library_id}/chats")
    def library_chats(library_id: str) -> JSONResponse:
        try:
            return JSONResponse(getter().library_chats(library_id), headers={"Cache-Control": "no-store"})
        except BuildError as error:
            return _error_response(error)

    return router
