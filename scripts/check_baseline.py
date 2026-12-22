"""本机工程验收。临时服务只绑定回环地址，不访问应用模型。"""

import argparse
import asyncio
import os
import socket
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Thread
from types import SimpleNamespace
from typing import TypedDict
from unittest.mock import patch

import httpx
import uvicorn
from fastapi import FastAPI, UploadFile
from fastapi.responses import StreamingResponse
from langchain_core.runnables import RunnableConfig, RunnableLambda
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from langgraph.graph import END, START, StateGraph


@contextmanager
def serve(app: FastAPI | str) -> Iterator[str]:
    """先占用临时端口，再把同一个套接字交给服务器，避免端口复用竞态。"""
    with ExitStack() as sockets:
        # 本机可能分到浏览器拒绝访问的临时端口。先保留这些套接字，换用另一个端口。
        while True:
            sock = sockets.enter_context(socket.socket())
            sock.bind(("127.0.0.1", 0))
            if sock.getsockname()[1] not in range(6665, 6670):
                break
        base = f"http://127.0.0.1:{sock.getsockname()[1]}"
        server = uvicorn.Server(uvicorn.Config(app, log_level="warning"))
        thread = Thread(target=server.run, kwargs={"sockets": [sock]}, daemon=True)
        thread.start()
        try:
            deadline = time.monotonic() + 15
            while not server.started:
                if not thread.is_alive() or time.monotonic() > deadline:
                    raise RuntimeError("测试服务未就绪")
                time.sleep(0.05)
            yield base
        finally:
            server.should_exit = True
            thread.join(timeout=5)
            if thread.is_alive():
                raise RuntimeError("临时服务未按时关闭")


def check_transport() -> None:
    # 测试专用应用。不得把这个回显路由挂载到生产服务。
    fixture = FastAPI()

    @fixture.post("/probe")
    async def echo(file: UploadFile) -> StreamingResponse:
        text = (await file.read()).decode("utf-8")
        return StreamingResponse(iter([f"data: {text}\n\n", "data: 完成\n\n"]),
                                 media_type="text/event-stream")

    with serve(fixture) as base, httpx.Client(base_url=base, trust_env=False) as client:
        with client.stream("POST", "/probe", files={"file": ("样例.txt", "测试".encode())}) as r:
            r.raise_for_status()
            assert r.headers["content-type"].startswith("text/event-stream")
            assert list(r.iter_lines()) == ["data: 测试", "", "data: 完成", ""]
    print("T4 隔离应用的中文文件上传和流式事件分隔通过")


def check_home(screenshots: Path | None) -> None:
    from playwright.sync_api import sync_playwright

    from backend.wiki.main import create_app
    from backend.wiki.private_web import PrivateWebRoot

    with (
        TemporaryDirectory() as folder,
        patch("backend.wiki.main._product_model", return_value=(SimpleNamespace(ready=False), None)),
        serve(create_app(private_web=PrivateWebRoot(Path(folder).resolve()))) as base,
        httpx.Client(base_url=base, trust_env=False) as client,
    ):
        assert client.get("/").status_code == client.head("/").status_code == 200
        assert client.get("/api/v1/runs").raise_for_status().json() == []
        assert client.get("/api/v1/samples").raise_for_status().json() == []
        for url in ("/probe", "/AGENTS.md", "/assets/%2e%2e/AGENTS.md", "/config/应用模型配置.yaml"):
            assert client.get(url).status_code == 404, url
        print("T4 实际服务", base, "首页 200，非公开路径 404")
        with sync_playwright() as playwright:
            channel = os.getenv("WIKI_BROWSER", "chrome")
            browser = playwright.chromium.launch(channel=channel)
            print(channel, browser.version)
            for width, height in [(1440, 900), (390, 844)]:
                page = browser.new_page(viewport={"width": width, "height": height})
                errors: list[str] = []
                page.on("pageerror", lambda exc: errors.append(str(exc)))
                page.on("requestfailed", lambda req: errors.append(req.resource_type))
                page.on("response", lambda r: errors.append(str(r.status)) if not r.ok else None)
                page.goto(base, wait_until="load")
                page.get_by_role("heading", name="暂无已发布版本", exact=True).wait_for(timeout=5000)
                assert page.get_by_role("heading", name="概览", exact=True).is_visible()
                assert page.locator(".brand-mark img").evaluate("img => img.naturalWidth > 0")
                assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
                assert not errors, errors
                if screenshots:
                    screenshots.mkdir(parents=True, exist_ok=True)
                    page.screenshot(path=screenshots / f"正式首页-{width}.png", full_page=True)
                page.close()
                print(f"T4 首页 {width}×{height} 通过")
            browser.close()


class State(TypedDict):
    trace: str  # 隔离测试的执行次序，初始为空


def stage(name: str) -> Callable[[State], State]:
    def run(state: State) -> State:
        return {"trace": state["trace"] + name}

    return run


async def check_graph() -> None:
    # 不模拟真实构建或发布，只验证图的节点次序和两类检查点的存续范围。
    config: RunnableConfig = {"configurable": {"thread_id": "probe"}}
    with TemporaryDirectory() as directory:
        for storage in (":memory:", str(Path(directory) / "probe.sqlite")):
            for order in (["甲", "乙"], ["乙", "甲"]):
                builder = StateGraph(State)
                previous = START
                for name in order:
                    builder.add_node(name, RunnableLambda(stage(name)))
                    builder.add_edge(previous, name)
                    previous = name
                builder.add_edge(previous, END)
                async with AsyncSqliteSaver.from_conn_string(storage) as saver:
                    graph = builder.compile(checkpointer=saver)
                    output = await graph.ainvoke({"trace": ""}, config=config)
                    assert output["trace"] == "".join(order)
                    assert (await graph.aget_state(config)).values == output
                async with AsyncSqliteSaver.from_conn_string(storage) as reopened:
                    restored = await builder.compile(checkpointer=reopened).aget_state(config)
                    assert restored.values == ({} if storage == ":memory:" else output)
    print("T5 动态次序、内存关闭后清空及隔离文件重开通过，SQLite", sqlite3.sqlite_version)


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("复测需要启用断言")
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--screenshots", type=Path, help="可选的本地截图目录")
    args = parser.parse_args()
    asyncio.run(check_graph())
    check_transport()
    check_home(args.screenshots)
