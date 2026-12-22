"""装配单体服务的资料、构建、知识阅读、问答和正式前端。"""

import os
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager, nullcontext
from html import escape
from pathlib import Path
from secrets import token_hex

import httpx
from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .api.build_routes import build_router
from .api.chat_routes import chat_router
from .api.library_routes import library_router
from .api.maintenance_routes import maintenance_router
from .api.material_routes import catalog_router
from .api.reading_routes import reading_router
from .api.trace_routes import trace_router
from .api.workspace_routes import workspace_router
from .application.build_ports import EventSink
from .application.build_service import BuildService
from .application.chat_service import ChatService
from .application.inquiry_port import ObserverFactory
from .application.material_intake import MaterialIntake
from .application.reader import ReadingService
from .domain.materials import BuildError, PreparedRun, RunRecord
from .model_route import BANK_EVAL, COMPAT_MODE, MAGPIE_MODE as MAGPIE_MODE, ROUTE_LABEL, application_connection, project_key
from .infrastructure.build_repository import BuildRepository
from .infrastructure.builtin_materials import load_archives, load_builtin_samples
from .infrastructure.knowledge_store import KnowledgeStore
from .infrastructure.library_repository import LibraryRepository
from .infrastructure.trace_reader import TraceReader
from .infrastructure.version_reader import VersionReader
from .infrastructure.workspace_reader import WorkspaceReader
from .original_names import original_names_middleware
from .private_web import PrivateWebAssets, PrivateWebRoot, is_private_web_path
from .runtime.build_funds import BuildFunds
from .runtime.build_graph import BuildGraph
from .runtime.gateway import ApplicationModel
from .runtime.protocol import PRODUCTION_STREAM, Model
from .runtime.inquiry import InquiryEngine
from .runtime.knowledge import KnowledgeWorker
from .runtime.loop import Budget, ToolLoop
from .runtime.limits import BuildLimits

PROJECT_DIR = Path(__file__).resolve().parents[2]
DIST_DIR = PROJECT_DIR / "frontend" / "dist"
INDEX_FILE = DIST_DIR / "index.html"
ASSETS_DIR = DIST_DIR / "assets"
BANK_BATCH_CHARS = 3_000  # 冻结评测原有的默认正文批目标。


def _batch_chars() -> int:
    """配置在服务启动时生效。误配时提示修正，避免无声地用旧值装批。"""
    raw = os.environ.get("WIKI_BATCH_CHARS", str(BANK_BATCH_CHARS)).strip()
    try:
        target = int(raw) if raw.isascii() and raw.isdecimal() else 0
    except ValueError:
        target = 0
    if target <= 0:
        raise ValueError("WIKI_BATCH_CHARS（每批正文字符软目标）必须是正整数。")
    return target


def _general_prompts(private_web: PrivateWebRoot | None) -> bool:
    """桌面产品使用通用指令，独立评测保持原装配。"""
    return not BANK_EVAL


def _build_worker_loop(
    model: Model, *, general_materials: bool = False, private_build: bool = False, generic_recovery: bool = False,
) -> ToolLoop:
    """仅限制单轮工具回填，完整上下文由模型容量决定。"""
    return ToolLoop(model, budget=Budget(round_tool_bytes=128 * 1024),
                    general_materials=general_materials, private_build=private_build, generic_recovery=generic_recovery)


def create_app(
    *, private_web: PrivateWebRoot | None = None,
    data_dir: Path | None = None, sample_root: Path | None = None,
    retry_from: Path | None = None,  # 冻结评测禁止指定续建目录。
    bank_channel: ApplicationModel | None = None,  # 冻结评测注入含订阅保护及计量的渠道。
    bank_observer: ObserverFactory | None = None,  # 独立评测接收逐题诊断。
    model_transport: httpx.AsyncBaseTransport | None = None,  # 仅进程内离线替身使用。
) -> FastAPI:
    """桌面产品使用显式外置根，冻结评测使用独立的受保护渠道。"""
    if private_web is not None:
        if (
            BANK_EVAL or os.environ.get("WIKI_BANK_EVAL", "") not in ("", "0")
            or bank_channel is not None or bank_observer is not None or retry_from is not None
            or data_dir is not None or sample_root is not None
        ):
            raise ValueError("专用网页禁止混用评测、续建或已有资料目录。")
        if not isinstance(private_web, PrivateWebRoot):
            raise ValueError("专用网页须显式提供外置资料根配置。")
        if private_web.trial is not None:
            raise ValueError("历史五批试跑仅支持离线查证，请移除试跑参数。")
        return _assemble_app(
            data_dir=private_web.data, sample_root=private_web.samples, private_web=private_web,
            model_factory=lambda: _product_model(private_web, model_transport),
            batch_chars=lambda: private_web.batch_chars,
        )

    if (
        not BANK_EVAL or bank_channel is None or retry_from is not None or model_transport is not None
        or data_dir is None or sample_root is None
        or data_dir.resolve() == (PROJECT_DIR / "data").resolve()
        or sample_root.resolve() == (PROJECT_DIR / "samples").resolve()
    ):
        raise ValueError("银行评测须使用独立入口、订阅保护、独立库及空样例目录，禁止续建。桌面网页须显式指定外置根。")
    if is_private_web_path(data_dir) or is_private_web_path(sample_root):
        raise ValueError("银行评测的数据和样例路径须独立于桌面产品根。")
    return _assemble_app(
        data_dir=data_dir, sample_root=sample_root, model_factory=lambda: (bank_channel, None),
        batch_chars=_batch_chars, bank_observer=bank_observer, bank_eval=True,
    )


def _product_model(
    private_web: PrivateWebRoot, model_transport: httpx.AsyncBaseTransport | None,
) -> tuple[ApplicationModel, str | None]:
    connection = application_connection(project_key)
    model = ApplicationModel(
        stream=PRODUCTION_STREAM, connection=connection, transport=model_transport,
        concurrency=private_web.concurrency,
    )
    return model, connection.destination_digest if connection is not None else None


def _assemble_app(
    *, data_dir: Path, sample_root: Path,
    model_factory: Callable[[], tuple[ApplicationModel, str | None]], batch_chars: Callable[[], int],
    private_web: PrivateWebRoot | None = None, bank_eval: bool = False,
    bank_observer: ObserverFactory | None = None, retry_from: Path | None = None,
    funds_factory: Callable[[KnowledgeStore], BuildFunds | None] | None = None,
) -> FastAPI:
    store: KnowledgeStore | None = None  # 此次服务进程复用的数据库连接。
    intake: MaterialIntake | None = None  # 此次服务的本机样例和资料预检入口。
    builds: BuildService | None = None  # 当前进程独占的构建调度与事件服务。
    chats: ChatService | None = None  # 会话、轮次和执行流只随当前服务实例存活。
    reading: ReadingService | None = None  # 只允许访问经复验的已发布包。
    traces: TraceReader | None = None  # 已登记构建的只读档案索引。

    registered_archives: tuple[dict[str, str], ...] = ()  # 普通模式启动时登记历史说明。
    model_ready = False  # 仅表示当前渠道具备发送条件，不代表曾联网验证。
    model: ApplicationModel | None = None

    def check_model() -> None:
        if model_ready and model is not None and not model.ready:
            raise BuildError(503, "ACCESS_DENIED", "模型连接已被服务拒绝，请核对本机配置。")
        if not model_ready:
            hint = "未配置模型服务所需的密钥。请核对本机配置后重启服务。" if COMPAT_MODE else (
                "未配置 DeepSeek 官方密钥。请填写本机 .env 后重启服务。"
            )
            raise BuildError(403, "ACCESS_DENIED", hint)

    @asynccontextmanager
    async def lifespan(application: FastAPI) -> AsyncIterator[None]:
        nonlocal store, intake, builds, reading, traces, chats, model, model_ready, registered_archives
        lock = private_web.hold(PROJECT_DIR) if private_web is not None else nullcontext()
        with lock:
            application.state.wiki_instance = token_hex(16)
            if private_web is not None:
                samples = {}
            else:
                samples = load_builtin_samples(sample_root)
                registered_archives = load_archives(sample_root)
            model, destination_digest = model_factory()
            generic_recovery = destination_digest is not None and getattr(model, "destination_digest", None) == destination_digest
            application.state.destination_digest = destination_digest
            store = KnowledgeStore(
                data_dir, recovery_destination=destination_digest if generic_recovery else None,
                original_names_table=private_web.audit / "original-names.json" if private_web is not None else None,
            )
            try:
                database = store
                model_ready = model.ready
                private_build = private_web is not None
                general_materials = _general_prompts(private_web)
                loop = ToolLoop(model, general_materials=general_materials, private_build=private_build,
                                generic_recovery=generic_recovery)
                worker_loop = _build_worker_loop(model, general_materials=general_materials, private_build=private_build,
                                                 generic_recovery=generic_recovery)
                # 兼容服务继续记录用量，不套用 DeepSeek 官方价格账本。
                subscription_metered = funds_factory is None
                funds = funds_factory(database) if funds_factory is not None else None
                limits = BuildLimits(seconds=21 * 3600, requests=25_000) if private_build else BuildLimits()
                graph = BuildGraph(loop, limits=limits, funds=funds, retry_from=retry_from,
                                   subscription_metered=subscription_metered,
                                   batch_parallelism=private_web.concurrency if private_web is not None else None)

                def check_manifest(run: PreparedRun) -> None:
                    if funds is None and not subscription_metered:
                        raise BuildError(500, "STORAGE_ERROR", "构建费用账本不可用，请恢复原账本后重启。")
                    if private_web is not None and getattr(model, "transport_slots_exhausted", False) is True:
                        raise BuildError(503, "UPSTREAM_ERROR", "无法确认本地传输进程已退出，所有并发槽均已隔离。")
                    check_model()  # 选材校验后、入队前拒绝，避免制造空的失败版本。
                    graph.check_manifest(run)

                from .infrastructure.resolver_resume import ResolverResume

                allow_resume = private_build or generic_recovery
                intake = MaterialIntake(database, samples, batch_chars=batch_chars(), check_manifest=check_manifest,
                                        allow_resume=allow_resume,
                                        resolver_resume=ResolverResume(database) if allow_resume else None)

                def worker(run: PreparedRun, emit: EventSink) -> KnowledgeWorker:
                    # 目录与资料从同一已受理任务派生，模型无权另选路径。
                    root = database.path(run.run_id)
                    result = KnowledgeWorker(worker_loop, run, root / "text", root / "wiki", emit)
                    if run.resume_run_id is not None and allow_resume:
                        from .infrastructure import operation_receipts, retry_ledger
                        from .infrastructure.candidate_journal import replay, submitted
                        from .infrastructure.request_journal import active_source, denied, require_clear

                        with database.transaction() as db:
                            if active_source(db, run.run_id) != active_source(db, run.resume_run_id):
                                raise denied()
                            require_clear(db, run.resume_run_id)
                            if retry_ledger.protocol(db, run.resume_run_id) is not None:
                                result.resume_local_tools = operation_receipts.verified_tools(db, run.resume_run_id)
                                if run.resume_stage == "extractor":
                                    result.resume_local_candidate = replay(db, run.resume_run_id).entries
                            if run.interruption:
                                from .infrastructure.interrupted_build import interruption
                                if interruption(db, database.path(run.resume_run_id)) != run.interruption:
                                    raise denied()
                            if run.resume_receipt:
                                checkpoint = submitted(db, run.resume_run_id)
                                if not checkpoint or checkpoint.receipt != run.resume_receipt:
                                    raise denied()
                                result.resume_committed = checkpoint.entries
                            if run.resume_segment:
                                from .infrastructure.review_resume import review_source
                                if active_source(db, run.resume_segment) != active_source(db, run.run_id):
                                    raise denied()
                                require_clear(db, run.resume_segment)
                                overlay = review_source(db, database.path(run.resume_segment), run)
                                if not overlay or overlay.stamp != run.segment_stamp:
                                    raise denied()
                                result.review_overlay = overlay
                        result.resume_root = database.path(run.resume_run_id)
                    return result

                builds = BuildService(intake, BuildRepository(database), graph, worker)
                reader = VersionReader(database)
                reading = ReadingService(reader)
                traces = TraceReader(database, max_file_bytes=private_web.trace_bytes if private_web is not None else None)
                # 保证构建能够回读的单行在问答时也可交付，仍按模型所选行段按需读取。
                chats = ChatService(database, InquiryEngine(worker_loop, reader),
                                    observer_factory=bank_observer if bank_eval else None, live_retrieval=not bank_eval)
                yield
            finally:
                try:
                    try:
                        if chats is not None:
                            await chats.close()
                    finally:
                        if builds is not None:
                            await builds.close()
                finally:
                    store.close()
                    store = None
                    model = None
                    model_ready = False
                    intake = None
                    builds = None
                    reading = None
                    traces = None
                    chats = None
                    registered_archives = ()

    application = FastAPI(
        title="中文知识库演示", docs_url=None, redoc_url=None, openapi_url=None, lifespan=lifespan,
    )

    application.state.wiki_instance = token_hex(16)
    application.state.destination_digest = None

    def samples() -> list[dict[str, object]]:
        if intake is None:
            raise HTTPException(status_code=503, detail="资料服务尚未初始化。")
        return intake.list_samples()

    def runs() -> tuple[RunRecord, ...]:
        if store is None:
            raise HTTPException(status_code=503, detail="构建登记库尚未初始化。")
        return store.list_runs()

    def maintenance_store() -> KnowledgeStore:
        if store is None:
            raise HTTPException(status_code=503, detail="知识库维护服务尚未初始化。")
        return store

    def libraries() -> LibraryRepository:
        if store is None:
            raise HTTPException(status_code=503, detail="知识库目录尚未初始化。")
        return LibraryRepository(store)

    def workspace_reader() -> WorkspaceReader:
        if store is None:
            raise HTTPException(status_code=503, detail="工作空间读取服务尚未初始化。")
        return WorkspaceReader(store)

    def build_service() -> BuildService:
        if builds is None:
            raise HTTPException(status_code=503, detail="构建服务尚未初始化。")
        return builds

    def reading_service() -> ReadingService:
        if reading is None:
            raise HTTPException(status_code=503, detail="知识阅读服务尚未初始化。")
        return reading

    def trace_reader() -> TraceReader:
        if traces is None:
            raise HTTPException(status_code=503, detail="构建档案读取服务尚未初始化。")
        return traces

    def chat_service() -> ChatService:
        if chats is None:
            raise HTTPException(status_code=503, detail="问答服务尚未初始化。")
        return chats

    if private_web is not None:
        application.middleware("http")(original_names_middleware(private_web.audit, lambda: store))
        application.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])
    application.include_router(catalog_router(samples, runs, lambda: registered_archives))
    application.include_router(library_router(libraries))
    application.include_router(maintenance_router(maintenance_store, build_service))
    application.include_router(chat_router(chat_service, check_model))
    application.include_router(build_router(build_service))
    application.include_router(reading_router(reading_service))
    application.include_router(trace_router(trace_reader))
    application.include_router(workspace_router(workspace_reader))

    @application.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def index() -> HTMLResponse:
        if not INDEX_FILE.is_file():
            raise HTTPException(status_code=503, detail="前端尚未构建，构建完成后请重启服务。")
        # 页面展示外发目的地和可用状态。渠道标签是转义后的展示文本。
        ready = model_ready and model is not None and model.ready
        meta = (f'<meta name="wiki-model-route" content="{escape(ROUTE_LABEL)}">'
                f'<meta name="wiki-model-ready" content="{str(ready).lower()}">')
        if not bank_eval:
            meta += f'<meta name="wiki-instance" content="{application.state.wiki_instance}">'
            meta += '<meta name="wiki-resume-extraction" content="true">'
        html = INDEX_FILE.read_text(encoding="utf-8").replace("</head>", meta + "</head>", 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    if ASSETS_DIR.is_dir():
        assets = PrivateWebAssets if private_web is not None else StaticFiles
        application.mount("/assets", assets(directory=ASSETS_DIR), name="assets")
    return application
