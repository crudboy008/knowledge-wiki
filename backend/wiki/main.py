"""装配单体服务的资料、构建、知识阅读、问答和正式前端。"""

import os
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from html import escape
from pathlib import Path

from fastapi import FastAPI, HTTPException
from fastapi.responses import HTMLResponse
from fastapi.staticfiles import StaticFiles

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
from .runtime.build_funds import BuildFunds, BuildFundsError
from .runtime.build_graph import BuildGraph
from .runtime.gateway import ApplicationModel
from .runtime.protocol import PRODUCTION_STREAM, Model
from .runtime.inquiry import InquiryEngine
from .runtime.knowledge import KnowledgeWorker
from .runtime.loop import Budget, ToolLoop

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


def _build_worker_loop(model: Model) -> ToolLoop:
    """仅限制单轮工具回填，完整上下文由模型容量决定。"""
    return ToolLoop(model, budget=Budget(round_tool_bytes=128 * 1024))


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
) -> FastAPI:
    store: KnowledgeStore | None = None  # 此次服务进程复用的数据库连接。
    intake: MaterialIntake | None = None  # 此次服务的本机样例和资料预检入口。
    builds: BuildService | None = None  # 当前进程独占的构建调度与事件服务。
    chats: ChatService | None = None  # 会话、轮次和执行流只随当前服务实例存活。
    reading: ReadingService | None = None  # 只允许访问经复验的已发布包。
    traces: TraceReader | None = None  # 已登记构建的只读档案索引。

    model_ready = False  # 仅表示当前渠道具备发送条件，不代表曾联网验证。

    def check_model() -> None:
        if not model_ready:
            raise BuildError(403, "ACCESS_DENIED", "未配置 DeepSeek 官方密钥。请填写本机 .env 后重启服务。")

    @asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        nonlocal store, intake, builds, reading, traces, chats, model_ready
        if BANK_EVAL != (bank_channel is not None) or (BANK_EVAL and (
            data_dir.resolve() == (PROJECT_DIR / "data").resolve() or retry_from is not None
            or sample_root.resolve() == (PROJECT_DIR / "samples").resolve()
        )):
            raise ValueError("银行评测须使用独立入口、订阅保护、独立库及空样例目录，禁止续建。")
        samples = load_builtin_samples(sample_root)
        store = KnowledgeStore(data_dir)
        try:
            database = store
            model = bank_channel or ApplicationModel(stream=PRODUCTION_STREAM, api_key=project_key())
            model_ready = model.ready
            loop = ToolLoop(model)
            worker_loop = _build_worker_loop(model)
            funds = None if BANK_EVAL else _open_build_funds(database)
            graph = BuildGraph(loop, funds=funds, retry_from=retry_from)

            def check_manifest(run: PreparedRun) -> None:
                if funds is None and not BANK_EVAL:
                    raise BuildError(500, "STORAGE_ERROR", "构建费用账本不可用，请恢复原账本后重启。")
                check_model()  # 选材校验后、入队前拒绝，避免制造空的失败版本。
                graph.check_manifest(run)

            intake = MaterialIntake(database, samples, batch_chars=_batch_chars(), check_manifest=check_manifest)

            def worker(run: PreparedRun, emit: EventSink) -> KnowledgeWorker:
                # 目录与资料从同一已受理任务派生，模型无权另选路径。
                root = database.path(run.run_id)
                return KnowledgeWorker(worker_loop, run, root / "text", root / "wiki", emit)

            builds = BuildService(intake, BuildRepository(database), graph, worker)
            reader = VersionReader(database)
            reading = ReadingService(reader)
            traces = TraceReader(database)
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

    application.include_router(catalog_router(samples, runs, load_archives(sample_root)))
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
        html = INDEX_FILE.read_text(encoding="utf-8").replace("</head>", meta + "</head>", 1)
        return HTMLResponse(html, headers={"Cache-Control": "no-store"})

    if ASSETS_DIR.is_dir():
        application.mount("/assets", StaticFiles(directory=ASSETS_DIR), name="assets")
    return application


app = create_app()
