"""桌面追加候选的只读差异和放弃操作。"""

import sqlite3
from collections.abc import Callable

from fastapi import APIRouter, Header
from fastapi.responses import JSONResponse

from ..domain.materials import BuildError
from ..infrastructure.knowledge_store import KnowledgeStore
from ..infrastructure.maintenance import discard, preview
from .material_routes import _error_response


def maintenance_router(getter: Callable[[], KnowledgeStore]) -> APIRouter:
    router = APIRouter(prefix="/api/v1")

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

    return router
