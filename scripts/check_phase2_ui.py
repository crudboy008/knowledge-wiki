"""二期页面验收。只使用独立浏览器、离线前端包与临时内存夹具。"""

import asyncio
import os
from collections.abc import AsyncIterator
from threading import Event
from typing import Any
from urllib.parse import urlsplit

from fastapi import Request
from fastapi.responses import JSONResponse

from playwright.sync_api import Browser, Page, expect, sync_playwright

from .check_ui import OUTPUT, click, scenario
from .ui_fixture import DemoFixture, InterleavedFixture, event_body, sample


def navigation(page: Page, name: str) -> None:
    if page.get_by_role("button", name="打开工作空间导航").is_visible():
        click(page, "打开工作空间导航")
    page.locator(".sidebar-nav").get_by_role("button", name=name, exact=True).click()


def viewport(page: Page) -> None:
    assert page.evaluate("document.documentElement.scrollWidth <= innerWidth+1")
    assert page.evaluate("""[...document.querySelectorAll('.content, .exam, .answer-clock')]
        .every(el=>el.scrollWidth<=el.clientWidth+1) &&
        [...document.querySelectorAll('.build-stage-pin')].every(el=>{
            const r=el.getBoundingClientRect()
            return r.left>=0 && r.right<=innerWidth
        })""")


def reports(browser: Browser, width: int) -> None:
    fixture = DemoFixture(published=True)
    with scenario(browser, fixture, f"评测集-{width}", width) as page:
        navigation(page, "评测")
        entries = page.locator(".entry-link")
        expect(entries).to_have_count(4)
        assert page.locator(".evaluation-scope").evaluate("e=>e.scrollWidth<=e.clientWidth")
        viewport(page)
        page.screenshot(path=OUTPUT / f"评测目录-{width}.png")
        for index in range(4):
            with page.expect_popup() as opened:
                entries.nth(index).click()
            tab = opened.value
            tab.set_default_timeout(5000)
            try:
                tab.wait_for_load_state()
                assert urlsplit(tab.url).netloc == urlsplit(page.url).netloc
                if index == 0:
                    expect(tab.locator(".measure")).to_have_count(8)
                    expect(tab.locator("#excluded")).not_to_have_attribute("open", "")
                    tab.screenshot(path=OUTPUT / f"二期报告-{width}.png")
                    tab.locator("#excluded summary").click()
                    groups = tab.locator("#excluded .reason-group")
                    expect(groups).to_have_count(2)
                    expect(groups.first.locator("h3")).to_contain_text("不可算")
                    expect(groups.last.locator("h3")).to_contain_text("不适用")
                    first_reason = tab.locator("#reasons .reason-links a").first
                    expect(first_reason.locator("span")).to_have_count(2)
                    title = first_reason.locator("span").last.inner_text()
                    assert title.strip()
                    expect(tab.locator("#process")).to_be_visible()
                    first_reason.click()
                    open_question = tab.locator("#items > details[open] > summary").filter(has_text=title).first
                    expect(open_question).to_be_visible()
                    expect(open_question).to_have_css("position", "sticky")
                    open_question.evaluate("e=>e.scrollIntoView({block:'start'})")
                    tab.screenshot(path=OUTPUT / f"判定与原题-{width}.png")
                    viewport(tab)
                elif index == 1:
                    assert tab.url.endswith("#retest")
                    expect(tab.locator("body")).to_contain_text("复测清单")
                else:
                    expect(tab.locator("h1").first).to_be_visible()
                    # 首轮逐题判卷和复测清单按同一原题定位，跨页时应自动翻页。
                    tab.evaluate("location.hash='BF-001'")
                    expect(tab.locator("#BF-001")).to_be_visible()
                    expect(tab.locator("#BF-001")).to_contain_text("工程款专户")
                    if index == 2:
                        expect(tab.locator("#BF-001")).to_have_attribute("open", "")
                    if index == 3:
                        for anchor in tab.locator('a[href$=".json"],a[href$=".md"],a[href$=".jsonl"]').all():
                            url = anchor.evaluate("a=>a.href")
                            assert urlsplit(url).netloc == urlsplit(page.url).netloc
                            assert tab.request.get(url).ok
                viewport(tab)
            finally:
                tab.close()
        click(page, "评测集")
        page.locator(".pack").first.click()
        rows = page.locator(".question-list button")
        expect(rows.first).to_be_visible()
        expect(page.locator(".exam")).not_to_contain_text("正在读取")
        original = rows.first.inner_text()
        page.locator('[aria-label="下一页"]').first.click()
        assert rows.first.inner_text() != original
        page.get_by_placeholder("输入题号、题干或资料编号").fill("BF-050")
        expect(rows).to_have_count(1)
        expect(rows.first).to_contain_text("BF-050")
        page.locator("#case-view .standards summary").click()
        expect(page.locator(".standards button").first).to_be_visible()
        viewport(page)
        page.locator(".standards button").first.click()
        click(page, "查看完整制度")
        expect(page.locator("dialog")).to_contain_text("第 ")
        page.keyboard.press("Escape")
        click(page, "原始资料 50")
        size = page.get_by_label("每页数量", exact=True).first
        size.select_option("5")
        assert size.evaluate("s=>s.clientHeight>=30 && s.scrollHeight<=s.clientHeight+1")
        jump = page.locator(".pg-jump input").first
        jump.fill("3")
        jump.press("Enter")
        expect(page.locator(".pg-stat").first).to_contain_text("11–15")
        viewport(page)
        assert not any(k.startswith("POST") for k in fixture.calls)


def stages(browser: Browser, width: int) -> None:
    fixture = InterleavedFixture(published=True)
    with scenario(browser, fixture, f"构建过程-{width}", width) as page:
        page.get_by_text("查看本版本构建过程", exact=True).click()
        rail = page.locator(".build-stage-rail")
        ball = page.locator(".build-stage-orb")
        expect(ball).to_be_visible()
        a, b = rail.bounding_box(), ball.bounding_box()
        assert a and b
        assert abs(a["y"] + a["height"]/2 - b["y"] - b["height"]/2) <= 1, (a, b)
        expect(page.locator(".build-stage-pin")).to_have_count(5)
        page.locator(".build-replay-toggle").click()
        click(page, "暂停")
        click(page, "下一步")
        page.locator(".build-trace-scope select").select_option(index=1)
        click(page, "查看提取阶段")
        expect(page.locator(".build-phase-panel")).to_be_visible()
        # 到达提取槽位后，检查球心与槽位中心。检查期间不触发任何业务操作。
        page.wait_for_function("""()=>{const box=s=>document.querySelector(s).getBoundingClientRect()
            const b=box('.build-stage-orb'),d=box('[aria-label="查看提取阶段"] .build-stage-dot')
            return Math.abs(b.x+b.width/2-d.x-d.width/2)<1 && Math.abs(b.y+b.height/2-d.y-d.height/2)<1
        }""")
        page.locator(".build-process-heading").evaluate("e=>e.scrollIntoView({block:'start'})")
        viewport(page)
        assert not any(k.startswith("POST") for k in fixture.calls)


class Live(DemoFixture):
    """手动放行每段，保证验证的是流未结束时的画面。"""

    def __init__(self, failure: bool = False) -> None:
        super().__init__(published=True)
        self.failure = failure
        self.preview = Event()
        self.finish = Event()

    async def respond(self, path: str, request: Request) -> Any:
        # 基类的原文受理样例没有词元。保留本场已交付的知识库回答及其计量。
        prior = self.turn
        result = await super().respond(path, request)
        if path == "chats/c1/turns/1/compare" and prior and self.turn and request.method == "POST":
            self.turn["wiki"] = prior["wiki"]
            return JSONResponse(self.turn, status_code=202)
        return result

    async def await_gate(self, gate: Event) -> None:
        for _ in range(600):
            if gate.is_set():
                break
            await asyncio.sleep(0.02)
        gate.clear()

    async def answer(self, stream: str) -> AsyncIterator[str]:
        mode = "wiki" if stream == "w1" else "raw"
        base = "answer_first_delta" if mode == "wiki" else "comparison_delta"
        record = {"title": "检索资料", "detail": "查读修订公告"}
        yield event_body(base, stream_id=stream, kind="retrieval", delta=None, retrieval=record)
        await self.await_gate(self.preview)
        if self.failure:
            assert self.turn is not None
            failed = {**sample("answer_failed")["result"], "stream_id": stream, "mode": mode,
                      "retrieval_events": [record]}
            self.turn[mode] = failed
            yield event_body("answer_failed", seq=2, mode=mode, stream_id=stream, result=failed)
            return
        yield event_body(base, stream_id=stream, kind="preview", delta="每股八", seq=2)
        await self.await_gate(self.finish)
        yield event_body(base, stream_id=stream, kind="retrieval_done", delta=None, seq=3)
        yield event_body(base, stream_id=stream, kind="delta", delta="每股八美元。", seq=4)
        done = sample("turn_supported" if mode == "wiki" else "comparison_done")
        result = {**done[mode], "retrieval_events": [record], "tokens": 123}
        if mode == "raw" and self.turn:
            done["wiki"] = self.turn["wiki"]
        self.turn = {**done, mode: result}
        yield event_body("answer_done" if mode == "wiki" else "comparison_done_event", result=result, seq=5)


def chat(browser: Browser, width: int, failed: bool = False) -> None:
    fixture = Live(failed)
    name = "失败光晕" if failed else "两侧作答"
    with scenario(browser, fixture, f"{name}-{width}", width) as page:
        if width == 320:
            page.emulate_media(reduced_motion="reduce")
        navigation(page, "智能问答")
        question = page.locator("textarea").first
        if not question.is_visible():
            click(page, "新建对话")
        question.fill("测试")
        question.press("Shift+Enter")
        expect(question).to_have_value("测试\n")
        assert "POST chats/c1/turns" not in fixture.calls
        question.fill(sample("ask_question")["question"])
        question.press("Enter")
        for side in (".answer", ".comparison-card"):
            if side == ".comparison-card":
                click(page, "原文对照")
            panel = page.locator(side).last
            logo = panel.locator(".answer-logo .orb")
            expect(logo).to_have_attribute("data-motion", "jumping")
            panel.locator(".answer-trace summary").first.click()
            expect(panel.locator(".answer-trace")).to_contain_text("查读修订公告")
            expect(panel.locator(".answer-trace-nodes button").first).to_contain_text("检索资料")
            if side == ".answer":
                page.wait_for_timeout(260)
                if not failed:
                    page.screenshot(path=OUTPUT / f"实时查读-{width}.png")
            fixture.preview.set()
            if failed:
                expect(logo).to_have_attribute("data-alarm", "")
                page.wait_for_timeout(1800)
                assert logo.evaluate("el=>!el.style.getPropertyValue('--tremor')")
                viewport(page)
                if side == ".answer":
                    page.screenshot(path=OUTPUT / f"知识库失败-{width}.png")
                    continue
                return
            expect(panel.locator(".preview")).to_have_text("每股八")
            expect(logo).to_have_attribute("data-motion", "idle")
            fixture.finish.set()
            expect(panel.locator(".markdown.reply")).to_contain_text("每股八美元")
            clock = panel.locator(".answer-clock")
            expect(clock).to_contain_text("首段响应")
            expect(clock).to_contain_text("总耗时")
            expect(clock).to_contain_text("123")
            expect(clock).not_to_contain_text("后端")
            viewport(page)
        assert fixture.calls["POST chats/c1/turns"] == 1
        assert fixture.calls["POST chats/c1/turns/1/compare"] == 1
        expect(page.locator(".answer-clock").filter(has_text="词元未返回")).to_have_count(0)
        page.wait_for_timeout(750)  # 取成功反光结束后的稳定画面。
        page.screenshot(path=OUTPUT / f"回答完成-{width}.png")
        page.locator(".comparison-card").last.get_by_role("button", name="检索过程", exact=True).click()
        expect(page.locator(".backend-clock").first).to_contain_text("后端耗时")
        expect(page.locator(".answer-trace-nodes button").first).to_contain_text("检索资料")
        expect(page.locator(".answer-trace-events details").first).to_have_attribute("open", "")
        viewport(page)


if __name__ == "__main__":
    with sync_playwright() as driver:
        chrome = driver.chromium.launch(channel=os.getenv("WIKI_BROWSER") or None, args=[
            "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1"
        ])
        try:
            for size in (1440, 390, 320):
                reports(chrome, size)
                stages(chrome, size)
                chat(chrome, size)
                chat(chrome, size, True)
        finally:
            chrome.close()
