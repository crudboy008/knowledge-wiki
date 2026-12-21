"""装配单体服务的资料、构建、知识阅读、问答和正式前端。"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager, nullcontext
from html import escape
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.trustedhost import TrustedHostMiddleware

from .api.build_routes import build_router
from .api.chat_routes import chat_router
from .api.library_routes import library_router
from .api.material_routes import catalog_router
from .api.reading_routes import reading_router
from .api.trace_routes import trace_router
from .application.build_ports import EventSink
from .application.build_service import BuildService
from .application.chat_service import ChatService
from .application.inquiry_port import ObserverFactory
from .application.material_intake import MaterialIntake
from .application.reader import ReadingService
from .domain.materials import BuildError, PreparedRun, RunRecord
from .model_route import BANK_EVAL, ROUTE_LABEL, project_key
from .infrastructure.build_repository import BuildRepository
from .infrastructure.builtin_materials import load_archives, load_builtin_samples
from .infrastructure.knowledge_store import KnowledgeStore
from .infrastructure.library_repository import LibraryRepository
from .infrastructure.trace_reader import TraceReader
from .infrastructure.version_reader import VersionReader
from .private_web import PrivateWebAssets, PrivateWebRoot
from .runtime.build_funds import BuildFunds, BuildFundsError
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
DEMO_BATCH_CHARS = 3_000  # 中文演示每批正文字符软目标，按实际边界切分。


def _batch_chars() -> int:
    """配置在服务启动时生效。误配时提示修正，避免无声地用旧值装批。"""
    raw = os.environ.get("WIKI_BATCH_CHARS", str(DEMO_BATCH_CHARS)).strip()
    try:
        target = int(raw) if raw.isascii() and raw.isdecimal() else 0
    except ValueError:
        target = 0
    if target <= 0:
        raise ValueError("WIKI_BATCH_CHARS（每批正文字符软目标）必须是正整数。")
    return target


def _general_prompts(private_web: PrivateWebRoot | None) -> bool:
    """两种产品入口使用同版通用指令。独立评测保持原装配。"""
    return not BANK_EVAL


def _build_worker_loop(
    model: Model, *, general_materials: bool = False, private_build: bool = False,
) -> ToolLoop:
    """仅限制单轮工具回填，完整上下文由模型容量决定。"""
    return ToolLoop(model, budget=Budget(round_tool_bytes=128 * 1024),
                    general_materials=general_materials, private_build=private_build)


def _open_build_funds(store: KnowledgeStore) -> BuildFunds | None:
    """独立账本损坏或曾绑定后丢失时只关闭新构建，历史版本仍可阅读。"""
    path = store.data_dir / "build-funds.sqlite"
    with store.transaction() as connection:
        bound = connection.execute("SELECT 1 FROM build_funds_binding").fetchone() is not None
        if path.is_symlink() or (bound and not path.is_file()):
            return None
        try:
            funds = BuildFunds(path)
        except (BuildFundsError, OSError):
            return None
        if not bound:
            connection.execute("INSERT INTO build_funds_binding (singleton) VALUES (1)")
    return funds


def create_app(
    *, data_dir: Path = PROJECT_DIR / "data", sample_root: Path = PROJECT_DIR / "samples",
    retry_from: Path | None = None,  # 仅本机隔离复测指定原提取任务目录。
    bank_channel: ApplicationModel | None = None,  # 仅银行评测进程注入含订阅保护及计量的渠道。
    bank_observer: ObserverFactory | None = None,  # 仅独立评测进程接收逐题诊断。
    private_web: PrivateWebRoot | None = None,  # 由本机专用网页入口显式注入。
) -> FastAPI:
    if private_web is not None:
        if (
            BANK_EVAL or os.environ.get("WIKI_BANK_EVAL", "") not in ("", "0")
            or bank_channel is not None or bank_observer is not None or retry_from is not None
            or data_dir != PROJECT_DIR / "data" or sample_root != PROJECT_DIR / "samples"
        ):
            raise ValueError("专用网页禁止混用评测、续建或已有资料目录。")
        data_dir, sample_root = private_web.data, private_web.samples

    store: KnowledgeStore | None = None  # 此次服务进程复用的数据库连接。
    intake: MaterialIntake | None = None  # 此次服务的本机样例和资料预检入口。
    builds: BuildService | None = None  # 当前进程独占的构建调度与事件服务。
    chats: ChatService | None = None  # 会话、轮次和执行流只随当前服务实例存活。
    reading: ReadingService | None = None  # 只允许访问经复验的已发布包。
    traces: TraceReader | None = None  # 已登记构建的只读档案索引。

    registered_archives: tuple[dict[str, str], ...] = ()  # 普通模式启动时登记历史说明。
    model_ready = False  # 仅表示当前渠道具备发送条件，不代表曾联网验证。
    stop_file = private_web.audit / "停止.json" if private_web is not None else None

    def check_model() -> None:
        if stop_file is not None and (not model_ready or stop_file.exists()):
            raise BuildError(503, "ACCESS_DENIED", "专用订阅渠道已停止，请核查本机审计记录。")
        if not model_ready:
            raise BuildError(403, "ACCESS_DENIED", "未配置 DeepSeek 官方密钥。请填写本机 .env 后重启服务。")

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal store, intake, builds, reading, traces, chats, model_ready, registered_archives
        if BANK_EVAL != (bank_channel is not None) or (BANK_EVAL and (
            data_dir.resolve() == (PROJECT_DIR / "data").resolve() or retry_from is not None
            or sample_root.resolve() == (PROJECT_DIR / "samples").resolve()
        )):
            raise ValueError("银行评测须使用独立入口、订阅保护、独立库及空样例目录，禁止续建。")
        lock = private_web.hold(PROJECT_DIR) if private_web is not None else nullcontext()
        with lock:
            model: ApplicationModel | None = None
            if private_web is not None:
                from scripts.bank_channel import LOG, PrivateWebChannel

                model = PrivateWebChannel(private_web.audit, trial=private_web.trial,
                                          trial_resume=private_web.trial_resume)
                if not model.ready:
                    raise ValueError("专用网页渠道未通过启动核验。")
                samples = {}
            else:
                samples = load_builtin_samples(sample_root)
                registered_archives = load_archives(sample_root)
            store = KnowledgeStore(data_dir, audit=private_web.audit if private_web else None)
            try:
                database = store
                model = model or bank_channel or ApplicationModel(stream=PRODUCTION_STREAM, api_key=project_key())
                model_ready = model.ready
                private_build = private_web is not None
                general_materials = _general_prompts(private_web)
                loop = ToolLoop(model, general_materials=general_materials, private_build=private_build)
                worker_loop = _build_worker_loop(model, general_materials=general_materials, private_build=private_build)
                subscription_metered = BANK_EVAL or private_build
                funds = None if subscription_metered else _open_build_funds(database)
                limits = BuildLimits(seconds=21 * 3600, requests=25_000) if private_build else BuildLimits()
                graph = BuildGraph(loop, limits=limits, funds=funds, retry_from=retry_from,
                                   subscription_metered=subscription_metered,
                                   batch_parallelism=5 if private_build else None)

                def check_manifest(run: PreparedRun) -> None:
                    if funds is None and not subscription_metered:
                        raise BuildError(500, "STORAGE_ERROR", "构建费用账本不可用，请恢复原账本后重启。")
                    check_model()  # 选材校验后、入队前拒绝，避免制造空的失败版本。
                    if private_web and private_web.trial:
                        expected = private_web.trial_resume
                        if (len(run.batches) != 5 or run.resume_run_id != expected
                                or run.resume_stage != ("resolver" if expected else None)):
                            raise BuildError(422, "INVALID_INPUT", "五批试跑的来源、批数或续接阶段不符。")
                    graph.check_manifest(run)

                batch_chars = private_web.batch_chars if private_web is not None else _batch_chars()
                from .infrastructure.resolver_resume import ResolverResume

                intake = MaterialIntake(database, samples, batch_chars=batch_chars, check_manifest=check_manifest,
                                        allow_resume=private_build,
                                        resolver_resume=(ResolverResume(database, audit=private_web.audit, usage_log=LOG,
                                                                        trial_resume=private_web.trial_resume)
                                                         if private_web is not None else None))

                def worker(run: PreparedRun, emit: EventSink) -> KnowledgeWorker:
                    # 目录与资料从同一已受理任务派生，模型无权另选路径。
                    root = database.path(run.run_id)
                    result = KnowledgeWorker(worker_loop, run, root / "text", root / "wiki", emit)
                    if run.resume_run_id is not None and private_build:
                        from .infrastructure.candidate_journal import submitted
                        from .infrastructure.request_journal import active_source, denied, require_clear

                        with database.transaction() as db:
                            if active_source(db, run.run_id) != active_source(db, run.resume_run_id):
                                raise denied()
                            require_clear(db, run.resume_run_id)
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
                                    observer_factory=bank_observer if BANK_EVAL else None, live_retrieval=not BANK_EVAL)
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

    def samples() -> list[dict[str, object]]:
        if intake is None:
            raise HTTPException(status_code=503, detail="资料服务尚未初始化。")
        return intake.list_samples()

    def runs() -> tuple[RunRecord, ...]:
        if store is None:
            raise HTTPException(status_code=503, detail="构建登记库尚未初始化。")
        return store.list_runs()

    def libraries() -> LibraryRepository:
        if store is None:
            raise HTTPException(status_code=503, detail="知识库目录尚未初始化。")
        return LibraryRepository(store)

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
        application.add_middleware(TrustedHostMiddleware, allowed_hosts=["127.0.0.1"])
    application.include_router(catalog_router(samples, runs, lambda: registered_archives))
    application.include_router(library_router(libraries))
    application.include_router(chat_router(chat_service, check_model))
    application.include_router(build_router(build_service))
    application.include_router(reading_router(reading_service))
    application.include_router(trace_router(trace_reader))

    @application.api_route("/", methods=["GET", "HEAD"], response_class=HTMLResponse)
    def index() -> HTMLResponse:
        if not INDEX_FILE.is_file():
            raise HTTPException(status_code=503, detail="前端尚未构建，构建完成后请重启服务。")
        # 向页面传递固定渠道显示名和可用状态，不传递凭据、网关地址或配置文件。
        meta = (f'<meta name="wiki-model-route" content="{escape(ROUTE_LABEL)}">'
                f'<meta name="wiki-model-ready" content="{str(model_ready).lower()}">')
        if private_web is not None:
            meta += '<meta name="wiki-resume-extraction" content="true">'
        html = INDEX_FILE.read_text(encoding="utf-8").replace("</head>", meta + "</head>", 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    if ASSETS_DIR.is_dir():
        assets = PrivateWebAssets if private_web is not None else StaticFiles
        application.mount("/assets", assets(directory=ASSETS_DIR), name="assets")
    return application


app = create_app()
