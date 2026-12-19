"""只构建新版银行制度知识库。没有题单、发题、判分、自动重建或接续入口。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import socket
from tempfile import TemporaryDirectory
from time import sleep
from typing import Any
from collections.abc import AsyncIterator, Callable
from pathlib import Path

import httpx
import uvicorn

from backend.wiki.main import create_app
from backend.wiki.model_route import BANK_EVAL, ROOT
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, RuntimeFailure, TextDelta
from scripts.bank_channel import Channel, append, quota, verify
from scripts.bank_run import _build, _InputDocument, _lock, _source_map

SUITE = "银行制度50份305题"
MANIFEST = ROOT / "benchmarks" / SUITE / "正文指纹.json"
OUTPUT = ROOT / "artifacts" / "evaluations" / SUITE / "新版构建"
TARGET = 6000  # 复用首轮每批正文字符软目标，单份制度不拆分。
REQUEST_LIMIT = 4  # 本次独立构建共用的在途请求上限，包含核验回执。


class BuildChannel(Channel):
    """仅允许建库角色。阶段内并行，限制同时打开的上游连接，避免批次数放大突发请求。"""

    def __init__(self, path: Path) -> None:
        super().__init__(path)
        self.request_slots = asyncio.Semaphore(REQUEST_LIMIT)

    async def receive_with_send(
        self, request: ModelRequest, on_send: Callable[[], None] | None,
    ) -> AsyncIterator[ModelReply | TextDelta | None]:
        if request.role not in {"builder", "extractor", "resolver", "analyzer", "organizer"}:
            raise RuntimeFailure("FORBIDDEN")
        async for frame in super().receive_with_send(request, on_send):
            yield frame


def documents(folder: Path) -> list[_InputDocument]:
    """从固定清单选取并逐份验证，提交使用验证过的同一份字节。"""
    expected = json.loads(MANIFEST.read_text("utf8"))
    if (not isinstance(expected, dict) or len(expected) != 50
            or {item.name for item in folder.iterdir()} != expected.keys()):
        raise ValueError("需提供复核过的 50 份制度正文专用目录。")
    items = []
    for name, checksum in sorted(expected.items()):
        path = folder / name
        if (not re.fullmatch(r"A[0-9]{2}_.+[.]md", name) or not path.is_file()
                or path.resolve() != folder.resolve() / name):
            raise ValueError("正文必须是清单中的本地普通文件。")
        data = path.read_bytes()
        if hashlib.sha256(data).hexdigest() != checksum:
            raise ValueError(f"正文摘要不一致：{name}")
        items.append(_InputDocument(name[:3], name, data))
    if len({doc.source_code for doc in items}) != 50:
        raise ValueError("制度编号重复。")
    return items


class _LocalClient(httpx.Client):
    """短暂拥塞只重试本机状态读取。提交永远只发送一次。"""

    def request(self, method: str, url: httpx.URL | str, **kwargs: Any) -> httpx.Response:
        for attempt in range(4):
            try:
                response = super().request(method, url, **kwargs)
            except httpx.TransportError:
                if method != "GET" or attempt == 3:
                    raise
            else:
                if method != "GET" or response.status_code < 500 or attempt == 3:
                    return response
                response.close()
            sleep(2 ** attempt)
        raise RuntimeError("未能读取本机状态。")


def submit(port: int, root: Path, items: list[_InputDocument]) -> None:
    with _lock(root), _LocalClient(base_url=f"http://127.0.0.1:{port}", timeout=120,
                                   trust_env=False, follow_redirects=False) as client:
        run_id, mapping = _build(client, root, items, resume=False, version_label="银行制度二期50份")
        sources = _source_map(root, run_id, mapping)
        append(root / "隔离核验.jsonl", {"版本编号": run_id, "原始字节一致": len(sources)})


def destination(attempt: int) -> Path:
    """每次须独立授权，显式指定序号。旧目录不可复用，禁止按存在性自动递增。"""
    if attempt < 1:
        raise ValueError("构建序号应为正整数。")
    return OUTPUT if attempt == 1 else OUTPUT.with_name(f"{OUTPUT.name}-第{attempt}次")


async def execute(items: list[_InputDocument], *, attempt: int = 1) -> None:
    root = destination(attempt)
    if not BANK_EVAL or root.resolve() != root:
        raise ValueError("需要独立银行渠道和独立本机目录。")
    if root.exists():
        raise FileExistsError("已存在新版构建目录，禁止重复提交。")
    with TemporaryDirectory() as raw:
        preflight = Path(raw)
        verify(preflight)
        root.mkdir(parents=True, exist_ok=False)
        for name in ("渠道核验.jsonl", "订阅额度.jsonl"):
            (root / name).write_bytes((preflight / name).read_bytes())
    (root / "空样例").mkdir()
    (root / "data").mkdir()
    os.environ["WIKI_BATCH_CHARS"] = str(TARGET)
    logging.basicConfig(filename=root / "运行.log", encoding="utf-8", level=logging.WARNING,
                        format="%(asctime)s %(name)s %(message)s")
    # 网关仅记录耗时、阶段和白名单异常类型，不开启 HTTP 客户端调试日志。
    logging.getLogger("backend.wiki.runtime.gateway").setLevel(logging.INFO)
    application = create_app(data_dir=root / "data", sample_root=root / "空样例", bank_channel=BuildChannel(root))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        config = uvicorn.Config(application, host="127.0.0.1", port=port, log_config=None, access_log=False)
        service = uvicorn.Server(config)
        task = asyncio.create_task(service.serve(sockets=[sock]))
        try:
            while not service.started:
                if task.done():
                    await task
                    raise RuntimeError("独立服务未启动。")
                await asyncio.sleep(0.1)
            append(root / "隔离核验.jsonl", {"专属端口": port, "进程": os.getpid(), "正文份数": len(items),
                                           "批次软目标": TARGET, "空样例": True, "请求并发上限": REQUEST_LIMIT})
            await asyncio.to_thread(submit, port, root, items)
        finally:
            service.should_exit = True
            await task
            append(root / "隔离核验.jsonl", {"服务已退出": True})
            try:
                quota(root)
            except Exception as error:
                append(root / "隔离核验.jsonl", {"结束额度查询失败": type(error).__name__})


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="仅含 50 份正文的本机目录")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true", help="只复核文件名和摘要")
    mode.add_argument("--live", action="store_true", help="使用独立订阅渠道提交一次真实构建")
    parser.add_argument("--attempt", type=int, default=1, help="另获授权后显式指定新序号，默认只允许首次构建")
    args = parser.parse_args()
    corpus = documents(args.folder)
    print(f"正文校验通过，共 {len(corpus)} 份。", flush=True)
    if args.live:
        asyncio.run(execute(corpus, attempt=args.attempt))
