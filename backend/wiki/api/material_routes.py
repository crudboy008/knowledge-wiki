"""选材表单、内置案例和构建受理回执。"""

import asyncio
from collections.abc import Callable
from dataclasses import asdict, replace
from uuid import uuid4

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import FormData, UploadFile
from starlette.exceptions import HTTPException

from ..application.material_intake import AcceptedBuild, MaterialIntake
from ..domain.materials import BuildError, BuildSelection, RunRecord, SourceInput

_FIELDS = frozenset({"confirmed", "sample_id", "base_run_id", "keep_ids", "files", "version_name", "resume_run_id",
                     "resume_stage", "preview_digest", "extra_rounds", "operation", "allow_same_name"})


def _error_response(error: BuildError) -> JSONResponse:
    return JSONResponse({
        "code": error.code, "message": str(error), "request_id": uuid4().hex,
        "retryable": error.code == "BUSY", "items": error.items,
    }, status_code=error.status)


def catalog_router(
    samples: Callable[[], list[dict[str, object]]], runs: Callable[[], tuple[RunRecord, ...]],
    archives: Callable[[], tuple[dict[str, str], ...]] | None = None,  # 单独审核的历史说明。
) -> APIRouter:
    """目录接口独立于构建调度，仅读取已登记的业务条目。"""
    router = APIRouter(prefix="/api/v1")

    @router.get("/samples")
    def list_samples() -> list[dict[str, object]]:
        return samples()

    @router.get("/runs")
    def list_runs() -> list[dict[str, object]]:
        return [asdict(run) for run in runs()]

    @router.get("/archives")
    def list_archives() -> list[dict[str, str]]:
        return [dict(item) for item in archives()] if archives is not None else []

    return router


def _text(form: FormData, key: str) -> str | None:
    values = form.getlist(key)
    if not values:
        return None
    if len(values) != 1 or not isinstance(values[0], str):
        raise BuildError(422, "INVALID_INPUT", "该表单字段需要一个文本值。", (key,))
    return values[0]


async def _selection(form: FormData) -> BuildSelection:
    if _text(form, "confirmed") != "true":
        raise BuildError(403, "ACCESS_DENIED", "请先确认本批资料可以发送至指定模型渠道。")
    if set(form) - _FIELDS:
        raise BuildError(422, "INVALID_INPUT", "表单包含未定义的字段。")
    operation = _text(form, "operation")
    same_name = _text(form, "allow_same_name")
    if operation not in (None, "append") or (
        same_name is not None and (operation != "append" or same_name not in ("true", "false"))
    ):
        raise BuildError(422, "INVALID_INPUT", "操作类型或同名确认字段无效。")
    sample_id = _text(form, "sample_id")
    base_run_id = _text(form, "base_run_id")
    version_name = _text(form, "version_name")
    retained: list[str] = []
    for item in form.getlist("keep_ids"):
        if not isinstance(item, str):
            raise BuildError(422, "INVALID_INPUT", "保留资料编号必须为文本。")
        retained.append(item)
    keep_ids = None if "keep_ids" not in form else () if retained == [""] else tuple(retained)
    extra_rounds: list[str] = []
    for item in form.getlist("extra_rounds"):
        if not isinstance(item, str):
            raise BuildError(422, "INVALID_INPUT", "待补轮次摘要必须为文本。", ("extra_rounds",))
        extra_rounds.append(item)
    files: list[SourceInput] = []
    for upload in form.getlist("files"):
        if not isinstance(upload, UploadFile):
            raise BuildError(422, "INVALID_INPUT", "上传资料必须使用文件字段。")
        try:
            files.append(SourceInput(upload.filename or "", await upload.read()))
        except OSError:
            raise BuildError(422, "INVALID_INPUT", "无法读取上传的文件。") from None
    return BuildSelection(True, sample_id, base_run_id, keep_ids, tuple(files), version_name,
                          resume_run_id=_text(form, "resume_run_id"), resume_stage=_text(form, "resume_stage"),
                          preview_digest=_text(form, "preview_digest"), extra_rounds=tuple(extra_rounds),
                          operation=operation, allow_same_name=same_name == "true")


async def _read_selection(request: Request) -> tuple[BuildSelection, str]:
    if request.headers.get("content-type", "").partition(";")[0].strip().lower() != "multipart/form-data":
        raise BuildError(422, "INVALID_INPUT", "构建受理请求必须使用多段表单。")
    try:
        async with request.form() as form:
            selection = await _selection(form)
    except HTTPException:
        raise BuildError(422, "INVALID_INPUT", "无法解析多段表单。") from None
    library_ids = request.headers.getlist("X-Library-Id")
    if selection.operation == "append" and not library_ids:
        raise BuildError(422, "INVALID_INPUT", "追加必须明确目标知识库。")
    if selection.resume_stage is not None and not library_ids:
        raise BuildError(422, "INVALID_INPUT", "解疑续接必须明确目标库。")
    if library_ids:
        if len(library_ids) != 1 or not library_ids[0].strip():
            raise BuildError(422, "INVALID_INPUT", "请提供一个有效的目标知识库编号。", ("X-Library-Id",))
        selection = replace(selection, library_id=library_ids[0].strip())
    return selection, request.headers.get("Idempotency-Key", "")


def material_router(intake: MaterialIntake, on_accepted: Callable[[str], None]) -> APIRouter:
    """保留已有选材入口和受理回调的装配方式。"""
    router = APIRouter(prefix="/api/v1")
    actions: set[asyncio.Task[AcceptedBuild]] = set()  # 客户端断开后仍需完成已开始受理的动作。

    @router.get("/samples")
    def samples() -> list[dict[str, object]]:
        return intake.list_samples()

    async def dispatch(selection: BuildSelection, action_key: str) -> AcceptedBuild:
        accepted = await run_in_threadpool(intake.accept, selection, action_key)
        if accepted.is_new:
            try:
                on_accepted(accepted.run.run_id)
            except Exception:
                await run_in_threadpool(intake.fail_dispatch, accepted.run.run_id)
                raise BuildError(500, "STORAGE_ERROR", "构建调度失败，请读取当前任务核实状态。") from None
        return accepted

    @router.post("/runs", status_code=202)
    async def accept(request: Request) -> JSONResponse:
        try:
            selection, action_key = await _read_selection(request)
            task = asyncio.create_task(dispatch(selection, action_key))
            actions.add(task)
            task.add_done_callback(completed)
            response = await asyncio.shield(task)
            return JSONResponse(asdict(response.run), status_code=202)
        except BuildError as error:
            return _error_response(error)

    def completed(done: asyncio.Task[AcceptedBuild]) -> None:
        actions.discard(done)
        if not done.cancelled():
            done.exception()

    return router
