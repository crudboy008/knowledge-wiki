"""启动预置知识库的本机演示入口。"""

import argparse
import os
import re
import shutil
import socket
import sqlite3
from contextlib import closing
from pathlib import Path
from subprocess import SubprocessError
from tempfile import TemporaryDirectory, mkdtemp
from urllib.parse import urlsplit
from zipfile import BadZipFile, ZipFile

import uvicorn
from fastapi import FastAPI, Request, Response
from starlette.middleware.base import RequestResponseEndpoint

# 演示固定沿用银行发布库验证过的订阅渠道，须在装配模块导入前选择。
os.environ["WIKI_BANK_EVAL"] = "1"

from backend.wiki.api.material_routes import _error_response
from backend.wiki.domain.materials import BuildError
from backend.wiki.infrastructure.material_files import _safe_path
from backend.wiki.main import INDEX_FILE, PROJECT_DIR, create_app
from backend.wiki.runtime.gateway import ApplicationModel, _MAGPIE_URL
from scripts.bank_channel import Channel, verify

SEED = PROJECT_DIR / "data" / "演示知识库.zip"
DATA = SEED.parent / "演示运行库"
CHAT_PATH = "/api/v1/chats"
CHAT_RESOURCE = re.compile(r"/api/v1/chats/[^/]+")
QUESTION_ACTION = re.compile(r"/api/v1/chats/[^/]+/turns(?:/\d+/stop)?")


class BrowseOnly(ApplicationModel):
    """代理或订阅未就绪时，应用仍可读取发布版本。"""

    @property
    def ready(self) -> bool:
        return False


def prepare_data(archive: Path, target: Path) -> None:
    if (target / "knowledge.sqlite").is_file():
        return
    with TemporaryDirectory(dir=target.parent, prefix="演示解包-") as temporary:
        root = Path(temporary)
        staged = root / "版本"
        staged.mkdir()
        with ZipFile(archive) as files:
            for entry in files.infolist():
                path = _safe_path(staged, entry.filename)
                path.parent.mkdir(parents=True, exist_ok=True)
                with files.open(entry) as source, path.open("xb") as destination:
                    shutil.copyfileobj(source, destination)
        # 先校验完整副本，再将目录一次性移入正式位置。重启不会覆盖本机库。
        database = staged / "knowledge.sqlite"
        with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True)) as catalog:
            counts = catalog.execute("SELECT status, count(*) FROM runs GROUP BY status").fetchall()
            if (catalog.execute("PRAGMA quick_check").fetchall() != [("ok",)]
                    or catalog.execute("PRAGMA foreign_key_check").fetchall()
                    or len(counts) != 1 or counts[0][0] != "ready"):
                raise ValueError("演示快照的发布记录未通过本地校验。")
            for (run_id,) in catalog.execute("SELECT run_id FROM runs"):
                # 由现有启动恢复逻辑补写发布终态，本地生成的事件不随快照分发。
                _safe_path(staged, f"runs/{run_id}/events.jsonl").touch(exist_ok=False)
        try:
            staged.rename(target)
        except OSError:
            if not (target / "knowledge.sqlite").is_file():
                raise


def demo_app() -> FastAPI:
    prepare_data(SEED, DATA)
    log_root = DATA / "问答渠道记录"
    log_root.mkdir(exist_ok=True)
    logs = Path(mkdtemp(prefix="服务-", dir=log_root))
    model: ApplicationModel
    try:
        endpoint = urlsplit(_MAGPIE_URL)
        assert endpoint.hostname is not None and endpoint.port is not None
        with socket.create_connection((endpoint.hostname, endpoint.port), timeout=1):
            pass
        verify(logs)
        model = Channel(logs)
    except (OSError, ValueError, KeyError, TypeError, SubprocessError):
        model = BrowseOnly()
        print("Magpie 或 OpenCode Go 暂不可用，已启动离线浏览。", flush=True)
    app = create_app(data_dir=DATA, sample_root=DATA / "空样例", bank_channel=model)

    @app.middleware("http")
    async def wiki_only(request: Request, call_next: RequestResponseEndpoint) -> Response:
        path = request.url.path.rstrip("/")
        method = request.method
        if method in {"GET", "HEAD"}:
            return await call_next(request)
        if method == "POST" and (path == CHAT_PATH or QUESTION_ACTION.fullmatch(path)):
            return await call_next(request)
        if method in {"PATCH", "DELETE"} and CHAT_RESOURCE.fullmatch(path):
            return await call_next(request)
        return _error_response(BuildError(403, "ACCESS_DENIED", "预置演示开放知识库问答。本入口的构建和原文对照未启用。"))

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="启动预置中文 Wiki 演示。")
    parser.add_argument("--port", type=int, default=8000, help="本机端口，默认为 8000")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("端口必须在 1 到 65535 之间。")
    if not INDEX_FILE.is_file():
        parser.exit(1, "前端尚未构建。请按 README 的本地启动章节完成安装。\n")
    try:
        app = demo_app()
    except (OSError, ValueError, sqlite3.Error, BadZipFile):
        parser.exit(1, "无法加载演示快照。请核对 Git 中的演示知识库.zip 和本机运行目录。\n")
    uvicorn.run(app, host="127.0.0.1", port=args.port)


if __name__ == "__main__":
    main()
