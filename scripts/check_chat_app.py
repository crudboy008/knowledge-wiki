"""P7 本机浏览器复验。正式单体入口使用临时发布和内存模型，全部问答内容为合成。"""

import asyncio
import json
import os
import sys
from collections import Counter
from collections.abc import AsyncIterator
from ipaddress import ip_address
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

from playwright.sync_api import Browser, Route, expect, sync_playwright

from backend.tests.release_fixture import prepare_release
from backend.tests.test_inquiry_runtime import _call, _frames, _Script
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BilingualMap, BuildSelection, BuiltinSample, LineMapping, SourceInput, digest
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.main import create_app
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, TextDelta

from .check_baseline import serve
from .check_ui import click

OUTPUT = Path(os.getenv("WIKI_UI_OUTPUT") or Path(__file__).resolve().parents[1] / "artifacts" / "verification")
DIST = Path(os.getenv("WIKI_UI_DIST") or Path(__file__).resolve().parents[1] / "frontend" / "dist")
VERSION = "合成问答验收版"
QUESTION = "合成交易每股多少钱？"
FOLLOW_UP = "这个价格的单位是什么？"
SOURCE_ZH = "材料事实标记：合成交易每股八十元。"
SOURCE_EN = "SYNTHETIC SOURCE ONLY: eighty yuan per share."
WIKI_START, RAW_START = "合成问答：每股", "原文复核：每股"
ANSWER_END = "八十元 [1]。"


def restrict_network(blocked: list[str]) -> None:
    """拒绝 Python 进程向非回环地址解析、绑定或连接。"""
    def audit(event: str, args: tuple[object, ...]) -> None:
        address: object
        if event in {"socket.connect", "socket.bind"}:
            address = args[1]
            address = address[0] if isinstance(address, tuple) else None
        elif event in {"socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"}:
            address = args[0]
        else:
            return
        if isinstance(address, str):
            try:
                if ip_address(address).is_loopback:
                    return
            except ValueError:
                pass
        blocked.append(event)
        raise PermissionError("浏览器复验禁止访问非回环网络。")

    sys.addaudithook(audit)


def publish(data: Path) -> tuple[str, str]:
    """在临时业务库准备可供正式读取入口核验的合成发布。"""
    zh, en = (SOURCE_ZH + "\n").encode(), (SOURCE_EN + "\n").encode()
    primary = SourceInput("合成公告.txt", zh, simulated=True, en_bytes=en, bilingual=BilingualMap(
        digest(zh), digest(en), (LineMapping((1, 1), (1, 1)),),
    ))
    secondary = SourceInput("合成检索附录.txt", "另一份合成交易资料。\n".encode(), simulated=True)
    store = KnowledgeStore(data)
    try:
        materials = MaterialIntake(store, {"demo": BuiltinSample("合成问答", (primary, secondary))})
        accepted = materials.accept(BuildSelection(True, sample_id="demo", version_name=VERSION), "浏览器夹具")
        run = materials.start(accepted.run.run_id)
        store.publish(run.run_id, prepare_release(store.path(run.run_id), run))
        return run.run_id, run.documents[0].citations[0].cid
    finally:
        store.close()


class _BrowserScript(_Script):
    """模型送出第一帧后暂停，让浏览器在终答前核对临时文字。"""

    ready = True  # 隔离测试不需要真实模型密钥。

    def __init__(self, citation: str) -> None:
        self.wiki_frame = Event()  # 模型已输出第一帧，正文尚未确定。
        self.raw_frame = Event()  # 原文模型已输出第一帧。
        self.wiki_visible = Event()  # 浏览器已检查知识侧预览及整页刷新。
        self.raw_visible = Event()  # 浏览器已检查原文侧预览及两侧隔离。
        ending = ANSWER_END.replace("[1]", f"[{citation}]")
        super().__init__(
            (ModelReply(calls=(_call(1, "read_lines", scope="wiki", target="_index", start=1, end=60),)),),
            (ModelReply(calls=(_call(2, "read_lines", scope="wiki", target="example", start=2, end=2),)),),
            _frames(WIKI_START, ending),
            (ModelReply(calls=(_call(1, "search", scope="raw", query="合成交易", cursor=None),)),),
            (ModelReply(calls=(_call(2, "read_lines", scope="raw", target="d0001", start=1, end=1),)),),
            _frames(RAW_START, ending),
            (ModelReply(calls=(_call(1, "read_lines", scope="wiki", target="example", start=2, end=2),)),),
            _frames(f"单位是元 [{citation}]。"),
        )

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply | TextDelta]:
        gate = {2: self.wiki_visible, 5: self.raw_visible}.get(len(self.requests))
        async for frame in super().receive(request):
            yield frame
            if isinstance(frame, TextDelta) and gate is not None:
                (self.wiki_frame if gate is self.wiki_visible else self.raw_frame).set()
                async with asyncio.timeout(20):
                    while not gate.is_set():
                        await asyncio.sleep(0.02)
                gate = None


def check_browser(browser: Browser, base: str, script: _BrowserScript, run_id: str, citation: str) -> None:
    outside: list[str] = []  # 被浏览器拦截的非目标本机应用请求。
    errors: list[str] = []  # 浏览器运行错误或接口失败。
    calls: Counter[tuple[str, str]] = Counter()  # 浏览器调用按方法和路径计数。

    def local_only(route: Route) -> None:
        if route.request.url.startswith(base + "/"):
            route.continue_()
        else:
            outside.append(route.request.resource_type)
            route.abort()

    context = browser.new_context(viewport={"width": 1440, "height": 900}, service_workers="block")
    context.route("**/*", local_only)
    page = context.new_page()
    page.set_default_timeout(8000)
    page.on("pageerror", lambda error: errors.append(str(error)))
    page.on("response", lambda response: errors.append(f"{response.status} {urlsplit(response.url).path}")
            if response.status >= 400 else None)
    page.on("request", lambda request: calls.update([(request.method, urlsplit(request.url).path)]))
    try:
        page.goto(base, wait_until="load")
        expect(page.get_by_role("heading", name=VERSION, exact=True)).to_be_visible()
        click(page, "智能问答")
        with page.expect_response(lambda response: response.request.method == "POST"
                                  and urlsplit(response.url).path == "/api/v1/chats") as created:
            click(page, "新建对话")
        assert created.value.status == 201
        chat_id = created.value.json()["chat_id"]
        assert isinstance(chat_id, str)
        turns = f"/api/v1/chats/{chat_id}/turns"
        turn = f"{turns}/1"
        events = f"{turn}/events"
        question = page.get_by_label("输入问题")
        send = page.get_by_role("button", name="发送问题")
        expect(page.locator(".compose input[type=checkbox]")).to_have_count(0)
        question.fill("   ")
        expect(send).to_be_disabled()
        question.fill(QUESTION)
        expect(send).to_be_enabled()
        page.screenshot(path=OUTPUT / "P7-chat-mock-直接提问.png")
        with page.expect_request(lambda req: req.method == "POST" and urlsplit(req.url).path == turns) as sent:
            send.evaluate("(button) => { button.click(); button.click() }")
        assert sent.value.post_data_json == {"question": QUESTION}
        primary = page.locator(".answer")
        assert script.wiki_frame.wait(10)
        expect(primary.locator(".preview")).to_have_text(WIKI_START)
        question.fill(FOLLOW_UP)
        expect(send).to_be_disabled()
        expect(primary.locator(".tag")).to_have_text("生成中的文字 · 待核验")
        primary_logo = primary.locator(".answer-label img")
        expect(primary_logo).to_be_visible()
        expect(primary_logo).to_have_attribute("src", "/assets/wiki.png")
        expect(primary_logo).to_have_attribute("alt", "")
        expect(primary_logo).not_to_have_js_property("naturalWidth", 0)
        expect(primary.get_by_role("button", name="查看引用 [1]", exact=True)).to_have_count(0)
        assert len(script.requests) == 3

        with page.expect_request(lambda request: urlsplit(request.url).path == events) as resumed:
            page.reload(wait_until="load")
        assert parse_qs(urlsplit(resumed.value.url).query)["after"] == ["0"]
        expect(primary.locator(".preview")).to_have_text(WIKI_START)
        expect(primary.locator(".tag")).to_have_text("生成中的文字 · 待核验")
        assert calls["GET", events] == 2
        assert len(script.requests) == 3
        page.screenshot(path=OUTPUT / "P7-chat-mock-生成中刷新.png")
        script.wiki_visible.set()

        inline = primary.get_by_role("button", name="查看引用 [1]", exact=True)
        expect(inline).to_be_visible()
        expect(primary.locator(".reply")).to_contain_text(WIKI_START + ANSWER_END)
        expect(primary.locator(".preview")).to_have_count(0)
        expect(primary_logo).to_be_visible()
        with page.expect_response(lambda response: urlsplit(response.url).path
                                  == f"/api/v1/runs/{run_id}/citations/{citation}") as proof:
            inline.click()
        assert proof.value.status == 200
        expect(page.get_by_role("heading", name="引用详情", exact=True)).to_be_visible()
        line = page.locator(".source-lines .located")
        expect(line).to_have_text(SOURCE_ZH)
        click(page, "查看英文正文")
        expect(line).to_have_text(SOURCE_EN)
        page.screenshot(path=OUTPUT / "P7-chat-mock-引用定位.png")
        click(page, "← 返回证据")
        expect(page.get_by_role("heading", name="查看证据", exact=True)).to_be_visible()
        click(page, "收起")

        click(page, "原文对照")
        raw = page.locator(".side > .comparison-card")
        assert script.raw_frame.wait(10)
        expect(raw.locator(".preview")).to_have_text(RAW_START)
        expect(raw.locator(".tag")).to_have_text("生成中的文字 · 待核验")
        expect(raw.locator(".answer-label img")).to_have_count(0)
        expect(primary.locator(".reply")).to_contain_text(WIKI_START + ANSWER_END)
        page.set_viewport_size({"width": 390, "height": 844})
        mobile_logo = page.locator(".side .mobile-knowledge .answer-label img")
        expect(mobile_logo).to_be_visible()
        expect(mobile_logo).to_have_attribute("src", "/assets/wiki.png")
        expect(page.locator(".side .mobile-knowledge .answer-label")).to_have_text("知识库回答")
        expect(raw.locator(".preview")).to_have_text(RAW_START)
        page.screenshot(path=OUTPUT / "P7-chat-mock-窄屏对照生成中.png")
        page.set_viewport_size({"width": 1440, "height": 900})
        assert len(script.requests) == 6
        script.raw_visible.set()
        expect(raw.locator(".reply")).to_contain_text(RAW_START + ANSWER_END)
        expect(raw.get_by_role("button", name="查看引用 [1]", exact=True)).to_be_visible()
        page.screenshot(path=OUTPUT / "P7-chat-mock-双侧回答.png")

        page.reload(wait_until="load")
        expect(primary.locator(".reply")).to_contain_text(WIKI_START + ANSWER_END)
        click(page, "查看对照结果")
        expect(raw.locator(".reply")).to_contain_text(RAW_START + ANSWER_END)
        click(page, "会话资料")
        expect(page.get_by_role("button", name="已引用 · 1", exact=True)).to_be_visible()
        expect(page.get_by_role("button", name="仅检索 · 1", exact=True)).to_be_visible()
        click(page, "第 1 轮 · 原文对照 · 引用")
        expect(page.locator(".bubble.located")).to_have_text(QUESTION)
        expect(raw.locator(".reply")).to_contain_text(RAW_START + ANSWER_END)

        assert calls["POST", "/api/v1/chats"] == calls["POST", turns] == calls["POST", f"{turn}/compare"] == 1
        assert calls["GET", events] == 3, calls
        assert [request.role for request in script.requests] == ["analyst"] * 3 + ["baseline"] * 3
        assert WIKI_START not in json.dumps([r.messages for r in script.requests[3:]], ensure_ascii=False)

        click(page, "收起")
        page.set_viewport_size({"width": 390, "height": 844})
        question.fill(FOLLOW_UP)
        expect(page.locator(".compose input[type=checkbox]")).to_have_count(0)
        expect(send).to_be_enabled()
        expect(send).to_be_in_viewport()
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        page.screenshot(path=OUTPUT / "P7-chat-mock-窄屏追问.png")
        with page.expect_request(lambda req: req.method == "POST" and urlsplit(req.url).path == turns) as follow:
            send.click()
        assert follow.value.post_data_json == {"question": FOLLOW_UP}
        expect(primary.last.locator(".reply")).to_contain_text("单位是元")
        expect(question).to_have_value("")
        assert calls["POST", turns] == 2 and calls["GET", f"{turns}/2/events"] == 1
        assert [request.role for request in script.requests[6:]] == ["analyst"] * 2
        assert not outside and not errors, (outside, errors)
        print(f"合成版本 {run_id}，会话 {chat_id}，首问和追问，引用 {citation}")
        print("临时文字、刷新的只读重接、桌面及窄屏标题标志、双语行段、双侧结果、会话资料分类与原轮高亮通过。")
        print("桌面首问和窄屏追问均只提交问题。1 次新建、2 次提问、1 次对照、4 次流订阅，内存桩 8 次。")
        print("生成中和完成后各刷新 1 次，引用阅读及再次打开对照结果均未新增模型桩请求。")
    finally:
        script.wiki_visible.set()
        script.raw_visible.set()
        context.close()


def main() -> None:
    if not __debug__:
        raise SystemExit("验收需要启用断言。")
    blocked: list[str] = []
    restrict_network(blocked)
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with TemporaryDirectory(prefix="knowledge-wiki-chat-mock-") as folder:
        data, samples = Path(folder) / "data", Path(folder) / "samples"
        samples.mkdir()
        run_id, citation = publish(data)
        script = _BrowserScript(citation)
        # 两侧各在一次会话中查读，终轮核引后交付正文，使用隔离打包路径与临时发布目录。
        with patch("backend.wiki.main.INDEX_FILE", DIST / "index.html"), patch(
            "backend.wiki.main.ASSETS_DIR", DIST / "assets",
        ), patch("backend.wiki.main.project_key", return_value=None), patch(
            "backend.wiki.main.ApplicationModel", return_value=script,
        ) as model, serve(create_app(
            data_dir=data, sample_root=samples,
        )) as base, sync_playwright() as driver:
            browser = driver.chromium.launch(channel=os.getenv("WIKI_BROWSER", "chrome"), args=[
                "--disable-background-networking", "--disable-component-update", "--disable-sync", "--disable-quic",
                "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1", f"--proxy-server={base}",
            ])
            try:
                print(f"正式单体入口 {base}，浏览器 {browser.version}；正式模型已由内存桩替换。")
                check_browser(browser, base, script, run_id, citation)
                model.assert_called_once_with(stream=True, api_key=None)
                assert not blocked, blocked
                print("未记录非回环访问尝试。")
            finally:
                browser.close()


if __name__ == "__main__":
    main()
