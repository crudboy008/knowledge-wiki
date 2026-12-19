"""P6 页面验收，真实浏览器只连接本机隔离夹具，不走推理服务。"""

import os
import re
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

from playwright.sync_api import Browser, FilePayload, Page, expect, sync_playwright

from .check_baseline import serve
from .ui_fixture import DemoFixture, InterleavedFixture, PartialReviewFixture, UsageFixture, sample

OUTPUT = Path(os.getenv("WIKI_UI_OUTPUT") or Path(__file__).resolve().parents[1] / "artifacts/verification")


@contextmanager
def scenario(browser: Browser, fixture: DemoFixture, name: str, width: int = 1440) -> Iterator[Page]:
    with serve(fixture.app()) as base:
        page = browser.new_page(viewport={"width": width, "height": 844})
        page.set_default_timeout(4500)
        page.on("pageerror", lambda error: fixture.errors.append(str(error)))
        page.on("request", lambda req: fixture.errors.append("发现外部请求")
                if not req.url.startswith(base + "/") or "/forbidden.png" in req.url else None)
        try:
            page.goto(base, wait_until="load")
            yield page
            assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
            assert not fixture.errors, fixture.errors
            print("模拟浏览器通过", name, dict(fixture.calls))
        finally:
            page.screenshot(path=OUTPUT / f"模拟-{name}.png", full_page=True)
            page.close()


def click(page: Page, label: str) -> None:
    page.get_by_role("button", name=label, exact=True).first.click()


def choose_sample(page: Page) -> None:
    with page.expect_file_chooser():
        click(page, "上传文档")
    click(page, "内置案例")


def check_upload(browser: Browser) -> None:
    fixture = DemoFixture(published=True)
    with scenario(browser, fixture, "上传文档与追加资料") as page:
        form = page.locator(".build-form")
        submit = form.get_by_role("button", name="开始构建", exact=True)
        for action in ("上传文档", "添加文档"):
            if action == "添加文档":
                click(page, "原始资料")
            with page.expect_file_chooser() as event:
                click(page, action)
            assert event.value.is_multiple()
            files: list[FilePayload] = [
                {"name": name, "mimeType": "text/plain", "buffer": "合成资料".encode()}
                for name in ("制度.txt", "说明.md")
            ]
            event.value.set_files(files)
            expect(form.locator(".file-row")).to_have_count(2)
            if action == "添加文档":
                expect(form.locator(".build-kept-list input").first).to_be_checked()
            expect(submit).to_be_disabled()
            form.get_by_label("我确认清单内资料均可外发").check()
            expect(submit).to_be_enabled()
            form.get_by_role("button", name="移除").first.click()
            expect(submit).to_be_disabled()
            click(page, "取消")
        assert not any(key.startswith("POST") for key in fixture.calls)


def check_build(browser: Browser) -> None:
    fixture = DemoFixture(published=False)
    with scenario(browser, fixture, "构建断线恢复") as page:
        expect(page.get_by_role("heading", name="暂无已发布版本")).to_be_visible()
        choose_sample(page)
        page.locator(".build-form select").select_option("demo")
        submit = page.get_by_role("button", name="开始构建", exact=True)
        expect(submit).to_be_disabled()
        assert fixture.calls["POST runs"] == 0
        page.get_by_label("我确认清单内资料均可外发").check()
        expect(submit).to_be_enabled()
        page.screenshot(path=OUTPUT / "模拟-核对外发.png")
        submit.evaluate("(button) => { button.click(); button.click() }")
        expect(page.get_by_text("规划校验失败", exact=False).first).to_be_visible()
        expect(page.get_by_text("最后记录阶段 · 构建规划")).to_be_visible()
        expect(page.locator('.build-stage-orb[data-alarm]')).to_be_visible()
        expect(page.locator('#build-usage-title')).to_be_visible()
        expect(page.locator('[data-usage-budget]')).to_have_count(0)
        assert fixture.calls["POST runs"] == fixture.calls["GET runs/r1/events"] == 1
        assert fixture.calls["GET runs/r1"] >= 2
    with scenario(browser, DemoFixture(published=False), "手机空态", 390) as page:
        expect(page.get_by_role("heading", name="暂无已发布版本")).to_be_visible()


def check_usage(browser: Browser) -> None:
    """按已报、估算、累计三种口径验收，旧序号与重复事件不能增加用量。"""
    for width in (1440, 390):
        fixture = UsageFixture(published=True)
        with scenario(browser, fixture, f"构建用量-{width}", width) as page:
            page.get_by_text("查看本版本构建过程", exact=True).click()
            panel = page.locator('section[aria-labelledby="build-usage-title"]')
            expect(panel.locator('[data-usage-budget="requests"]')).to_contain_text("26 / 48")
            expect(panel.locator('[data-usage-budget="tokens"]')).to_contain_text("166,000 / 320,000")
            expect(panel.locator('[data-usage-budget="time"]')).to_contain_text("145 秒 / 300 秒")
            toggle = panel.locator('button[aria-controls="build-usage-roles"]')
            expect(toggle).to_have_attribute("aria-expanded", "true" if width > 720 else "false")
            if width < 720:
                toggle.click()
            total = panel.locator('tfoot tr[data-usage-role="total"]')
            expect(total).to_be_visible()
            for value in ("134,200", "31,800", "18,800", "166,000", "133.4 秒"):
                expect(total).to_contain_text(value)
            expect(panel.locator('tbody [data-usage-role]')).to_have_count(5)
            expect(panel.locator('[data-usage-role="extractor"]')).to_contain_text("68,000")
            assert panel.evaluate("(p) => p.scrollWidth <= p.clientWidth")
            toggle.focus()
            page.keyboard.press("Enter")
            expect(total).to_be_hidden()
            page.keyboard.press("Space")
            expect(total).to_be_visible()
            assert fixture.calls["POST runs"] == fixture.calls["GET runs/r1/events"] == 0
            total.scroll_into_view_if_needed()
            expect(total).to_be_in_viewport()
            toggle.evaluate("(b) => b.blur()")
            if width < 720:
                # 工作区内层可滚动。先按实际手机视口验收，再仅增高视口以截全长表。
                page.set_viewport_size({"width": width, "height": panel.evaluate("(p) => p.scrollHeight + 400")})
            panel.screenshot(path=OUTPUT / f"构建用量区域-{width}.png")
            if width < 720:
                page.set_viewport_size({"width": width, "height": 844})
                toggle.click()
                panel.evaluate("(p) => p.scrollIntoView({block: 'center'})")
            else:
                page.get_by_role("button", name="返回构建记录").click()
                page.get_by_text("构建 #r2", exact=True).click()
                expect(panel).to_contain_text("没有可展示的模型用量记录")
                expect(panel.locator("[data-usage-budget]")).to_have_count(0)
                page.get_by_role("button", name="返回构建记录").click()
                page.get_by_text("构建 #r1", exact=True).click()
                expect(panel.locator('[data-usage-budget="tokens"]')).to_contain_text("166,000 / 320,000")
                page.reload()
                expect(panel.locator('[data-usage-budget="tokens"]')).to_contain_text("166,000 / 320,000")
                assert fixture.calls["POST runs"] == 0

    exceeded = UsageFixture(published=False)
    exceeded.started = exceeded.failed = True
    exceeded.usage = {**sample("build_usage_complete"), "token_limit": 160000}
    with scenario(browser, exceeded, "构建用量-超额展示", 768) as page:
        page.get_by_role("button", name="构建记录", exact=True).last.click()
        page.get_by_text("构建 #r1", exact=True).click()
        budget = page.locator('[data-usage-budget="tokens"]')
        expect(budget).to_contain_text("166,000 / 160,000")
        expect(budget).to_contain_text("103.75%")
        assert budget.evaluate("(b) => b.scrollWidth <= b.clientWidth")

    live = UsageFixture(published=False)
    with scenario(browser, live, "构建用量-部分回执与取消") as page:
        choose_sample(page)
        page.locator(".build-form select").select_option("demo")
        page.get_by_label("我确认清单内资料均可外发").check()
        click(page, "开始构建")
        panel = page.locator('section[aria-labelledby="build-usage-title"]')
        budget = panel.locator('[data-usage-budget="tokens"]')
        expect(budget).to_contain_text("4,416 / 320,000")
        expect(panel).to_contain_text("4,096")
        expect(panel).to_contain_text("1 / 2")
        expect(panel.locator('[data-usage-role="resolver"]')).to_contain_text("未调用")
        toggle = panel.locator('button[aria-controls="build-usage-roles"]')
        toggle.click()
        live.advance.set()
        expect(page.get_by_text("合成工具已回读，未产生新调用。", exact=True)).to_be_visible()
        assert live.resumed.wait(8), "等待断线重连超时"
        expect(budget).to_contain_text("4,416 / 320,000")
        expect(toggle).to_have_attribute("aria-expanded", "false")
        click(page, "取消构建")
        click(page, "确认取消")
        expect(page.get_by_text("已取消", exact=True).first).to_be_visible()
        expect(budget).to_contain_text("4,416 / 320,000")
        assert live.calls["POST runs"] == live.calls["POST runs/r1/cancel"] == 1


def check_knowledge(browser: Browser) -> None:
    fixture = DemoFixture(published=True)
    with scenario(browser, fixture, "阅读与净化") as page:
        click(page, "知识页面")
        page.get_by_text("合成交易条款", exact=True).first.click()
        expect(page.locator(".markdown strong")).to_have_text("修订后的条款")
        expect(page.locator(".markdown img, .markdown script")).to_have_count(0)
        click(page, "引用 1")
        expect(page.get_by_text("收购价为每股八美元。", exact=False).first).to_be_visible()


def check_partial_review(browser: Browser) -> None:
    """仅按本版登记的原文片段提示。检查切换、刷新、窄屏与可提问状态。"""
    for width in (1440, 390):
        fixture = PartialReviewFixture(published=True)
        with scenario(browser, fixture, f"部分核查-{width}", width) as page:
            def nav(label: str) -> None:
                if width == 390:
                    click(page, "打开工作空间导航")
                page.locator(".sidebar-nav").get_by_role("button", name=label, exact=True).click()

            def check_notice() -> None:
                notice = page.locator(".unchecked-notice")
                expect(notice).to_have_count(1)
                expect(notice).to_contain_text("部分资料未核查")
                click(page, "查看未核查片段")
                dialog = page.get_by_role("dialog", name="部分资料未核查")
                items = dialog.locator(".unchecked-list li")
                expect(items).to_have_count(2)
                expect(items.first).to_contain_text(str(fixture.document["name"]))
                expect(items.first).to_contain_text("批次 b0002 · 片段 f0002 · 中文第 14–18 行 · 资料编号 d1")
                expect(items.last).to_contain_text("批次 b0003 · 片段 f0003 · 中文第 24 行 · 资料编号 d1")
                assert dialog.evaluate("x => x.scrollWidth <= x.clientWidth")
                click(page, "关闭弹窗")

            versions = page.locator("#knowledge-version")
            expect(versions.locator('option[value="r1"]')).to_contain_text("部分资料未核查")
            check_notice()
            if width == 390:
                click(page, "打开工作空间导航")
            versions.select_option("r2")
            expect(page.locator(".unchecked-notice")).to_have_count(0)
            if width == 390:
                click(page, "打开工作空间导航")
            versions.select_option("r1")
            check_notice()
            nav("知识页面")
            check_notice()
            nav("构建记录")
            line = page.locator("button.line").filter(has_text="部分资料未核查")
            expect(line).to_have_count(1)
            line.click()
            check_notice()
            expect(page.locator("section").filter(has_text="构建报告").last).to_contain_text("已核查 1 / 3 个片段")
            nav("智能问答")
            check_notice()
            page.reload()
            expect(page.locator(".unchecked-notice")).to_be_visible()
            if not page.locator("textarea").first.is_visible():
                page.locator(".workspace").get_by_role("button", name="新建对话", exact=True).first.click()
            expect(page.locator("textarea").first).to_be_enabled()
            click(page, "查看未核查片段")
            page.screenshot(path=OUTPUT / f"未核查清单-{width}.png")
            click(page, "关闭弹窗")
            assert not any(name.startswith("POST runs") for name in fixture.calls)


def check_interleaved(browser: Browser) -> None:
    for width in (1440, 390):
        fixture = InterleavedFixture(published=True)
        with scenario(browser, fixture, f"交错补跑-{width}", width) as page:
            page.get_by_text("查看本版本构建过程", exact=True).click()
            expect(page.locator(".build-stage-pin")).to_have_count(5)
            click(page, "查看提取阶段")
            stage = page.locator(".build-phase-panel")
            expect(stage.get_by_role("heading", name="知识提取")).to_be_visible()
            expect(stage.locator(".build-batches details")).to_have_count(2)
            click(page, "查看核查阶段")
            expect(stage.get_by_role("heading", name="知识核查")).to_be_visible()
            expect(stage.locator("summary")).to_have_text(["批次 b0001 · 已完成", "批次 b0002 · 已完成"])
            group = stage.locator("details").first
            if width == 390:
                group.locator("summary").click()
            expect(group.get_by_text("第 1 次尝试 · 本次失败", exact=True)).to_be_visible()
            expect(group.get_by_text("第 2 次尝试 · 已完成", exact=True)).to_be_visible()
            expect(stage.locator("details").last.locator(".build-attempt")).to_have_count(1)
            assert not any(name.startswith("POST") for name in fixture.calls)


def check_issue_links(browser: Browser) -> None:
    for width in (1440, 390):
        fixture = DemoFixture(published=True)
        with scenario(browser, fixture, f"构建发现-{width}", width) as page:
            if width == 390:
                click(page, "打开工作空间导航")
            click(page, "知识页面")
            click(page, "待解决问题")
            expect(page.locator(".gap-row .markdown")).to_contain_text("[[p99]]")
            expect(page.locator(".gap-row .inline-reference")).to_have_count(2)
            click(page, "查看合成交易条款")
            expect(page.locator(".markdown strong")).to_have_text("修订后的条款")
            click(page, "← 返回构建发现")
            click(page, "核对原文 [1]")
            expect(page.get_by_text("收购价为每股八美元。", exact=False).first).to_be_visible()
            assert fixture.calls["GET runs/r1/pages/p99"] == 0
            assert not any(name.startswith("POST") for name in fixture.calls)


def check_history(browser: Browser) -> None:
    fixture = DemoFixture(published=True)
    fixture.chat_created = True
    past = sample("turn_supported")
    past["wiki"] = {**past["wiki"], "answer": "【历史值】初始每股八美元。[1]"}
    failed = sample("turn_failed")
    failed.update(turn_no=3, wiki={**failed["wiki"], "stream_id": "w3"})
    fixture.history = [past, sample("turn_missing"), failed]
    with scenario(browser, fixture, "历史值与缺证") as page:
        click(page, "价格核对")
        expect(page.get_by_text("含历史值", exact=True)).to_be_visible()
        expect(page.locator(".answer-gaps")).to_have_text("资料未覆盖 · " + sample("turn_missing")["gap"])
        expect(page.get_by_text("模型网关不可用", exact=False).first).to_be_visible()
        click(page, "会话资料")
        expect(page.get_by_text("部分检索记录不完整", exact=False)).to_be_visible()
        assert not any(key.startswith("POST") for key in fixture.calls)
    fixture = DemoFixture(published=False)
    with scenario(browser, fixture, "离线历史") as page:
        expect(page.get_by_role("heading", name="暂无已发布版本")).to_be_visible()
        click(page, "历史演示材料")
        page.get_by_text("合成演示记录", exact=True).click()
        expect(page.get_by_text("此为预先准备的演示文本。")).to_be_visible()
        assert fixture.calls["GET archives"] == 1


def ask(page: Page) -> None:
    click(page, "智能问答")
    question = page.locator("textarea").first
    if not question.is_visible():
        click(page, "新建对话")
    submit = page.get_by_role("button", name="发送问题")
    expect(page.locator(".compose input[type=checkbox]")).to_have_count(0)
    question.fill("   ")
    expect(submit).to_be_disabled()
    question.fill(sample("ask_question")["question"])
    expect(submit).to_be_enabled()
    submit.click()


def check_answers(browser: Browser) -> None:
    fixture = DemoFixture(published=True)
    with scenario(browser, fixture, "双侧问答") as page:
        ask(page)
        primary = page.locator(".answer .markdown.reply")
        expect(primary).to_contain_text("每股八美元。")
        assert "每股每股" not in page.locator("body").inner_text()
        click(page, "原文对照")
        expect(page.locator(".comparison-card .preview")).to_have_text("每股八")
        expect(primary).to_contain_text("每股八美元。")
        expect(page.locator(".comparison-card .markdown.reply")).to_contain_text("每股八美元。")
        assert fixture.calls["POST chats/c1/turns/1/compare"] == 1
        assert fixture.calls["POST chats/c1/turns"] == 1
    fixture = DemoFixture(published=True)
    fixture.stall = True
    with scenario(browser, fixture, "生成中停止") as page:
        ask(page)
        expect(page.get_by_text("每股", exact=True).first).to_be_visible()
        page.get_by_role("button", name=re.compile("停止")).first.click()
        expect(page.get_by_text("每股", exact=True)).to_have_count(0)
        assert fixture.calls["POST chats/c1/turns/1/stop"] == 1


def check_interrupted(browser: Browser) -> None:
    fixture = DemoFixture(published=False)
    fixture.broken_receipt = True
    with scenario(browser, fixture, "受理回执截断") as page:
        expect(page.get_by_role("heading", name="暂无已发布版本")).to_be_visible()
        choose_sample(page)
        page.locator(".build-form select").select_option("demo")
        page.get_by_label("我确认清单内资料均可外发").check()
        click(page, "开始构建")
        expect(page.get_by_text("回执待核实", exact=False).first).to_be_visible()
        expect(page.get_by_label("我确认清单内资料均可外发")).to_be_disabled()
        click(page, "上传文件")
        click(page, "内置案例")
        expect(page.get_by_label("我确认清单内资料均可外发")).to_be_disabled()
        expect(page.get_by_role("button", name="开始构建")).to_be_disabled()
        assert fixture.calls["GET runs"] >= 2
        assert fixture.calls["POST runs"] == 1


def check_recovery(browser: Browser) -> None:
    for cancel in (True, False):
        fixture = DemoFixture(published=False)
        fixture.cancel_demo = cancel
        fixture.refuse_snapshot = not cancel
        with scenario(browser, fixture, "安全取消" if cancel else "断线拒绝与手工读取") as page:
            expect(page.get_by_role("heading", name="暂无已发布版本")).to_be_visible()
            choose_sample(page)
            page.locator(".build-form select").select_option("demo")
            page.get_by_label("我确认清单内资料均可外发").check()
            click(page, "开始构建")
            if cancel:
                click(page, "取消构建")
                click(page, "确认取消")
                expect(page.get_by_text("已取消", exact=True).first).to_be_visible()
                assert fixture.calls["POST runs/r1/cancel"] == 1
            else:
                expect(page.get_by_text("构建连接已关闭", exact=False)).to_be_visible()
                click(page, "重新读取构建状态")
                expect(page.get_by_text("最后记录阶段 · 构建规划")).to_be_visible()
                expect(page.locator('.build-stage-orb[data-alarm]')).to_be_visible()
                assert fixture.calls["GET runs/r1"] == 3
            assert fixture.calls["POST runs"] == 1
    fixture = DemoFixture(published=True)
    fixture.stall = True
    with scenario(browser, fixture, "窄屏刷新后停止", 390) as page:
        click(page, "打开工作空间导航")
        ask(page)
        expect(page.locator(".answer .preview")).to_have_text("每股")
        page.reload()
        expect(page.locator(".answer .preview")).to_have_text("每股")
        click(page, "停止生成")
        expect(page.get_by_text("已停止生成。", exact=True)).to_be_visible()
        assert fixture.calls["POST chats/c1/turns"] == 1
        assert fixture.calls["POST chats/c1/turns/1/stop"] == 1
        assert fixture.calls["GET chats/c1/turns/1/events"] == 2


if __name__ == "__main__":
    if not __debug__:
        raise SystemExit("验收需要启用断言")
    OUTPUT.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as driver:
        chrome = driver.chromium.launch(channel=os.getenv("WIKI_BROWSER", "chrome"), args=[
            "--disable-background-networking", "--host-resolver-rules=MAP * ~NOTFOUND, EXCLUDE 127.0.0.1",
        ])
        try:
            check_upload(chrome)
            check_build(chrome)
            check_usage(chrome)
            check_knowledge(chrome)
            check_issue_links(chrome)
            check_interleaved(chrome)
            check_partial_review(chrome)
            check_history(chrome)
            check_answers(chrome)
            check_interrupted(chrome)
            check_recovery(chrome)
        finally:
            chrome.close()
