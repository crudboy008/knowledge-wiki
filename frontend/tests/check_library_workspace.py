"""针对已构建静态前端的桌面验收，仅使用内存中的合成库和会话。"""

import argparse
import json
import mimetypes
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from playwright.sync_api import expect, sync_playwright


def sample_run(identifier, day, title, status="ready"):
    stamp = f"2026-12-{day}T09:00:00+08:00"
    return dict(run_id=identifier, status=status, version_name=title, phase=None, created_at=stamp,
                finished_at=stamp, cancel_requested=False)


def sample_library(identifier, title, version=None, members=()):
    return dict(library_id=identifier, name=title, description="合成演示资料", favorite=False, archived=False,
                current_run_id=version, run_ids=list(members), evaluation=False, evaluation_run_id=None)


def check(browser, build, width, evidence):
    runs = {
        run["run_id"]: run for run in [
            sample_run("a1", "11", "第一版"),
            sample_run("a2", "12", "第二版"),
            sample_run("b1", "15", "其他资料"),
            sample_run("c1", "16", None, "failed"),
        ]
    }
    libraries = {
        "a": sample_library("a", "并购测试库", "a1", ("a1", "a2")),
        "b": sample_library("b", "制度测试库", "b1", ("b1",)),
        "c": sample_library("c", "待发布测试库", None, ("c1",)),
    }
    libraries["b"].update(evaluation=True, evaluation_run_id="b1")
    chats = {
        "old-only": dict(chat_id="old-only", run_id="a2", title="并购历史对话", updated_at="2026-12-13T12:00:00Z"),
        "unrelated": dict(chat_id="unrelated", run_id="b1", title="制度库历史对话", updated_at="2026-12-14T12:00:00Z"),
    }
    created_versions = []
    errors = []
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.on("pageerror", lambda error: errors.append(str(error)))

    def dispatch(route):
        req = route.request
        url = urlsplit(req.url)
        if url.netloc != "wiki-workspace.invalid":
            errors.append(f"发现外部请求 {url.netloc}")
            return route.abort()
        if not url.path.startswith("/api/v1/"):
            file = build / unquote(url.path[1:] or "index.html")
            if file.is_file() and file.resolve().is_relative_to(build):
                return route.fulfill(path=file, content_type=mimetypes.guess_type(file)[0])
            errors.append(f"未知静态地址 {url.path}")
            return route.fulfill(status=404)
        path = url.path.removeprefix("/api/v1/").strip("/").split("/")
        if path == ["libraries"] and req.method == "GET":
            return route.fulfill(json=list(libraries.values()))
        if path == ["libraries"] and req.method == "POST":
            body = req.post_data_json
            library = sample_library("new", body["name"])
            library["description"] = body["description"]
            libraries["new"] = library
            return route.fulfill(status=201, json=library)
        if path[0] == "libraries" and len(path) == 2 and req.method == "PATCH":
            library = libraries[path[1]]
            updates = req.post_data_json
            if "current_run_id" in updates:
                assert updates["current_run_id"] in library["run_ids"]
            library.update(updates)
            return route.fulfill(json=library)
        if path == ["runs"]:
            return route.fulfill(json=list(runs.values()))
        if path[0] == "runs" and len(path) == 2:
            return route.fulfill(json=dict(run=runs[path[1]], documents=[], plan=None, report=None, events=[], last_seq=0))
        if path[0] == "runs" and len(path) == 3 and path[2] == "pages":
            return route.fulfill(json=[])
        if path == ["samples"]:
            return route.fulfill(json=[])
        if path == ["chats"] and req.method == "GET":
            version, = parse_qs(url.query)["run_id"]
            return route.fulfill(json=[chat for chat in chats.values() if chat["run_id"] == version])
        if path == ["chats"] and req.method == "POST":
            version = req.post_data_json["run_id"]
            created_versions.append(version)
            chat_id = f"new-{len(created_versions)}"
            chat = dict(chat_id=chat_id, run_id=version, title=chat_id, updated_at="2026-12-18T12:00:00Z")
            chats[chat_id] = chat
            return route.fulfill(status=201, json=chat)
        if path[0] == "chats" and len(path) == 2:
            return route.fulfill(json=chats[path[1]])
        if path[0] == "chats" and len(path) == 3 and path[2] == "turns":
            return route.fulfill(json=[])
        errors.append(f"未知请求 {req.method} {url.path}")
        return route.fulfill(status=404, json={})

    def click(label, target=page):
        target.get_by_role("button", name=label, exact=True).click()

    def screenshot(suffix):
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if evidence:
            page.screenshot(path=evidence / f"workspace-{width}-{suffix}.png")

    page.route("**/*", dispatch)
    page.goto("http://wiki-workspace.invalid/")
    content = page.locator(".content")
    header = page.locator(".topbar")
    sidebar = page.locator(".sidebar")
    dialog = page.get_by_role("dialog")
    expect(content.get_by_role("heading", name="我的知识库")).to_be_visible()
    expect(sidebar).to_be_hidden()
    expect(header.get_by_text("宁波银行", exact=True)).to_be_visible()
    screenshot("home")
    click("新建对话", header)
    expect(dialog.get_by_role("button", name="开始对话")).to_be_disabled()
    expect(dialog.locator(".scopeRow").filter(has_text="待发布测试库")).to_be_disabled()
    dialog.locator(".scopeRow").filter(has_text="并购测试库").click()
    expect(dialog.get_by_label("查询版本")).to_have_value("a1")
    dialog.get_by_label("查询版本").select_option("a2")
    click("开始对话", dialog)
    expect(content.locator(".boundScope")).to_have_text("并购测试库 · V2")
    expect(header.locator(".scope")).to_have_text("会话 V2 · 工作空间 V1")
    expect(sidebar.locator(".localHistory")).to_contain_text("并购历史对话")
    expect(sidebar.locator(".localHistory")).not_to_contain_text("制度库历史对话")
    page.get_by_role("textbox", name="输入问题").fill("保留未发送草稿")
    screenshot("historic-chat")
    click("收起侧栏", header)
    expect(sidebar).to_be_hidden()
    expect(header.get_by_text("宁波银行", exact=True)).to_be_visible()
    click("展开侧栏", header)
    expect(sidebar.get_by_text("宁波银行", exact=True)).to_be_visible()
    click("全部知识库", header)
    expect(content.get_by_role("heading", name="最近访问")).to_be_visible()
    content.locator(".recentBook").filter(has_text="并购测试库").click()
    expect(page.get_by_role("textbox", name="输入问题")).to_have_value("保留未发送草稿")
    click("新建对话", sidebar)
    expect(content.locator(".boundScope")).to_have_text("并购测试库 · V1")
    click("版本管理", sidebar)
    second = content.locator("article").filter(has_text="V2 · 第二版")
    click("设为当前", second)
    expect(second).to_contain_text("当前使用")
    assert libraries["a"]["current_run_id"] == "a2"
    assert created_versions == ["a2", "a1"]
    click("评测中心", sidebar)
    expect(content.get_by_role("heading", name="评测中心")).to_be_visible()
    expect(content).to_contain_text("此知识库还没有关联的评测报告")
    click("← 返回知识概览", content)
    expect(content.get_by_role("heading", name="当前版本")).to_be_visible()
    click("全部知识库", header)
    click("制度测试库", content)
    evaluation = next(pack for pack in json.loads((build / "assets/evaluation/catalog.json").read_text("utf-8"))["sets"]
                      if pack["version"] == "v2")
    expect(content).to_contain_text(f"{evaluation['docs']:,} 份制度 · {evaluation['questions']:,} 道题 · "
                                    f"{evaluation['points']:,} 个必要知识点")
    expect(content.get_by_role("button", name="并购历史演示样例 →")).to_have_count(0)
    click("查看评测集", content)
    expect(content.get_by_role("button", name="评测集", exact=True)).to_have_attribute("aria-pressed", "true")
    click("← 返回知识概览", content)
    expect(content.get_by_role("heading", name="当前版本")).to_be_visible()
    click("全部知识库", header)
    click("待发布测试库", content)
    expect(content).to_contain_text("构建记录")
    expect(sidebar.get_by_role("button", name="上传文档")).to_be_enabled()
    expect(sidebar.get_by_role("button", name="智能问答")).to_be_disabled()
    expect(sidebar).not_to_contain_text("并购历史对话")
    click("全部知识库", header)
    content.get_by_label("搜索知识库名称或简介").fill("并购")
    expect(content.locator(".librow")).to_have_count(1)
    click("并购测试库更多操作", content)
    click("修改名称与简介", dialog)
    dialog.get_by_label("知识库名称").fill("并购测试库已改")
    click("保存", dialog)
    expect(content.locator(".librow")).to_contain_text("并购测试库已改")
    click("并购测试库已改更多操作", content)
    click("收藏知识库", dialog)
    click("已收藏", content)
    expect(content.locator(".librow")).to_have_count(1)
    click("并购测试库已改更多操作", content)
    click("下架知识库", dialog)
    click("确认下架", dialog)
    click("已下架", content)
    expect(content.locator(".librow")).to_contain_text("并购测试库已改")
    expect(content.locator(".recentBook")).to_have_count(0)
    click("新建对话", header)
    expect(dialog.locator(".scopeRow").filter(has_text="并购测试库已改")).to_have_count(0)
    click("取消", dialog)
    click("重新上架", content)
    click("确认重新上架", dialog)
    assert libraries["a"]["current_run_id"] == "a2"
    click("新建知识库", content)
    dialog.get_by_label("知识库名称").fill("新建测试库")
    with page.expect_file_chooser():
        click("创建并添加文档", dialog)
    expect(dialog).to_be_visible()
    expect(sidebar.locator(".libswitch")).to_contain_text("新建测试库")
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path, help="前端静态构建目录")
    parser.add_argument("--evidence", type=Path, help="可选截图目录")
    parser.add_argument("--chromium", type=Path, help="可选本机 Chromium 可执行文件")
    args = parser.parse_args()
    if args.evidence:
        args.evidence.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium)
        for width in (1440, 1100):
            check(browser, args.build.resolve(), width, args.evidence)
            print(f"桌面 {width} 像素离线核验通过")
