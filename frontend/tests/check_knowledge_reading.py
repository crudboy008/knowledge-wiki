"""用隔离的合成接口核对桌面知识阅读，不启动服务或访问运行库。"""

import argparse
import mimetypes
from pathlib import Path
from urllib.parse import parse_qs, unquote, urlsplit

from playwright.sync_api import expect, sync_playwright

from check_library_workspace import sample_library, sample_run


def check(browser, build, width, evidence_dir):
    def entry(page_id, title, category, **fields):
        return dict(page_id=page_id, title=title, category=category, snippet=None, **fields)

    def detail(page, markdown, links=(), citations=(), **fields):
        return dict(page=page, markdown=markdown, links=list(links), citations=list(citations), **fields)

    version = "synthetic-21"
    run = sample_run(version, "18", "桌面阅读合成版")
    older = sample_run("synthetic-20", "17", "阅读历史版")
    library = sample_library("library-21", "阅读合成库", version, (older["run_id"], version))
    doc = dict(doc_id="sample", name="合成监管条款原文", has_original=False)
    index = entry("_index", "知识索引", "知识索引", description="按业务主题查制度。")
    rule = entry("rule", "账户资金监管执行规定及各级机构在不同业务阶段的内部操作程序" + "示例附则" * 6,
                 "实体", description="说明可核对的拨款条件、历史条款及例外情形。")
    split = entry("split", "拨款例外条款", "实体", description="拨款例外条款")
    issues = entry("issues", "构建疑问 · 合成监管制度", "构建疑问")
    guideline = entry("guide", "阅读指南", "阅读指南")
    catalog_only = entry("catalog-only", "合成目录参考页", "实体")
    extra = [entry(f"other-{i}", f"账户资金规则 · {i:02}", "实体") for i in range(1, 51)]
    anchor = "fact-01234567012345670123456701234567"
    page_map = {
        item["page"]["page_id"]: item for item in [
            detail(index, "# 知识索引\n\n## 业务导读\n- 起点：[[rule]]、[[guide]]\n"
                   "- 这个句子中的 [[rule]]、[[guide]] 保持同行。\n\n## 制度目录\n- [[rule]] — 执行规定。",
                   (rule, guideline), backlinks=[]),
            detail(rule, f"# {rule['title']}\n\n## 现行条款\n\n段落事实：拨款前须核验。[1]\n\n"
                   "- 裁定范围\n  - 子项保留。\n\n## 特殊情形\n"
                   f'<a id="{anchor}"></a>\n- 准确落点：按已登记例外执行。[1] 详见 [[split]]。'
                   f"\n- [[unregistered]]\n- [[{catalog_only['page_id']}]]",
                   (split,), ("case-c1",), backlinks=[index], split_pages=[split],
                   aliases=["资金监管规程", "账户拨款办法"]),
            detail(split, "## 延续阅读\n- 历史证据。[case-c1]", citations=("case-c1",)),
            detail(guideline, "# 阅读指南\n\n## 阅读方法\n先阅读业务导读。"),
            detail(catalog_only, f"# {catalog_only['title']}\n\n仅用于同版目录未登记引用核对。"),
            detail(issues, "# 构建疑问\n\n## 缺少拨款日期\n- 发现于提取，资料 sample。\n"
                   "- 发现证据：[1]\n- 当前材料不足：协议没有登记拨款日期。\n- 处置后仍待补齐：拨款回执。\n"
                   "\n## 查证中断\n- 未处理：达到本轮上限。\n"
                   "\n## 补充协议推翻原处置\n- 发现于核查，资料 sample。\n- 未处理：有反证。\n"
                   "- 核查反证关联疑问：旧条款。\n"
                   "\n## 已查清例外条件\n- 已解决：按例外条款。\n"
                   f"- 处置依据定位：[[rule]] [定位事实](../entities/rule.md#{anchor}) [1]\n"
                   "- [未登记的相对链接](../wiki/entities/other.md)\n", (rule,), ("case-c1",)),
            *(detail(entry, f"# {entry['title']}\n\n本条只供分页核对。") for entry in extra),
        ]
    }
    directory = [index, rule, split, issues, guideline, catalog_only, *extra]
    lines = [f"合成正文第 {number} 行" for number in range(1, 45)]
    lines[27:29] = ["第二十八行合成依据", "第二十九行合成依据"]
    citation = dict(cid="case-c1", doc_id="sample", zh=dict(start=28, end=29, excerpt="\n".join(lines[27:29])),
                    original=None, as_of=None, basis=None)
    errors = []
    fetched_pages = []
    issues_fetch_count = 0
    resolved_issue = dict(
        issue_id="iss-1",
        doc_id="sample",
        question="已查清例外条件",
        status="resolved",
        selected=True,
        reason="按例外条款执行，详见 [[rule]]。",
        needed=None,
        page_id="rule",
        anchor=anchor,
        citations=["case-c1"],
    )
    unresolvable_issue = dict(
        issue_id="iss-2",
        doc_id="sample",
        question="缺少拨款日期",
        status="unresolvable",
        selected=True,
        reason="协议没有登记拨款日期。",
        needed="拨款回执。",
        page_id=None,
        anchor=None,
        citations=[],
    )
    unselected_issue = dict(
        issue_id="iss-3",
        doc_id="sample",
        question="查证中断",
        status="unselected",
        selected=False,
        reason="达到本轮上限。",
        needed=None,
        page_id=None,
        anchor=None,
        citations=[],
    )
    added_issue = dict(
        issue_id="iss-4",
        doc_id="sample",
        question="补充协议推翻原处置",
        status="added",
        selected=False,
        reason="核查发现反证。",
        needed=None,
        page_id=None,
        anchor=None,
        citations=[],
    )
    issues_payload = dict(
        run_id=version,
        rounds=[dict(
            run_id=version,
            label="桌面阅读合成版",
            candidate_count=5,
            selected_count=2,
            checked_count=2,
            items=[resolved_issue, unresolvable_issue],
        )],
        items=[resolved_issue, unresolvable_issue, unselected_issue, added_issue],
        warnings=[],
    )
    page = browser.new_page(viewport={"width": width, "height": 900})
    page.on("pageerror", lambda error: errors.append(str(error)))

    def dispatch(route):
        request = route.request
        url = urlsplit(request.url)
        if url.netloc == "knowledge-reading.invalid" and request.method == "GET":
            if not url.path.startswith("/api/v1/"):
                file = build / unquote(url.path[1:] or "index.html")
                if file.is_file() and file.resolve().is_relative_to(build):
                    return route.fulfill(path=file, content_type=mimetypes.guess_type(file)[0])
            api = url.path.removeprefix("/api/v1/").strip("/")
            fixtures = {
                "libraries": [library], "runs": [older, run], "samples": [], "chats": [],
                f"libraries/{library['library_id']}/chats": dict(library_id=library["library_id"], chats=[], failed_run_ids=[]),
                f"runs/{version}": dict(run=run, documents=[doc], plan=None, report=None, events=[], last_seq=0),
                f"runs/{version}/overview": dict(run_id=version, document_count=1, page_count=len(directory), documents=[doc]),
                f"runs/{version}/documents": dict(run_id=version, documents=[doc]),
                f"runs/{version}/gaps": [dict(origin="chat", message="合成会话的临时缺口", chat_id=None, turn_no=None)],
                f"runs/{version}/issues": issues_payload,
                f"runs/{version}/documents/sample": dict(doc_id="sample", lang="zh", lines=lines, url=None),
                f"runs/{version}/citations/case-c1": citation,
            }
            if api in fixtures:
                if api == f"runs/{version}/issues":
                    nonlocal issues_fetch_count
                    issues_fetch_count += 1
                return route.fulfill(json=fixtures[api])
            prefix = f"runs/{version}/pages"
            if api == prefix:
                query = parse_qs(url.query).get("q", [""])[0]
                return route.fulfill(json=[item for item in directory if query in item["title"]])
            if api.startswith(prefix + "/") and (key := unquote(api[len(prefix) + 1:])) in page_map:
                fetched_pages.append(key)
                return route.fulfill(json=page_map[key])
        errors.append(f"意外请求 {request.method} {request.url}")
        return route.abort()

    def screenshot(name):
        assert page.evaluate("document.documentElement.scrollWidth <= innerWidth")
        if evidence_dir:
            page.screenshot(path=evidence_dir / f"knowledge-reading-{width}-{name}.png")

    page.route("**/*", dispatch)
    page.goto("http://knowledge-reading.invalid/")
    page.get_by_role("button", name="阅读合成库", exact=False).first.click()
    page.locator(".sidebar-nav").get_by_role("button", name="知识页面", exact=True).click()
    content = page.locator(".content")
    content.locator(".page-row").get_by_text("知识索引", exact=True).first.click()
    nav_links = content.locator(".knowledge-index-links")
    expect(nav_links.get_by_role("link")).to_have_count(2)
    expect(content.get_by_text("保持同行。", exact=False)).to_be_visible()
    first_link = nav_links.get_by_role("link", name="查看" + rule["title"])
    first_link.hover()
    tooltip = content.get_by_role("tooltip")
    expect(tooltip).to_contain_text("实体 · 阅读合成库 V2")
    expect(tooltip).to_contain_text(rule["title"])
    expect(tooltip).to_contain_text(rule["description"])
    screenshot("index-preview")
    first_link.click()
    expect(content.get_by_role("heading", name=rule["title"], exact=True)).to_have_count(1)
    expect(content.locator(".knowledge-meta > small")).to_have_text("实体 · 阅读合成库 V2")
    page_info = content.locator(".knowledge-page-info")
    page_info.locator("summary").click()
    expect(page_info.get_by_text("页面编号 · rule", exact=True)).to_be_visible()
    expect(page_info.get_by_text("别名 · 资金监管规程、账户拨款办法", exact=True)).to_be_visible()
    screenshot("page-info")
    expect(content.get_by_text("子项保留。")).to_be_visible()
    expect(content.locator("ul ul")).to_have_count(1)
    expect(content.get_by_role("link")).to_have_count(1)
    expect(content.get_by_role("link", name=split["title"], exact=False)).to_have_count(1)
    expect(content.get_by_role("button", name="查看引用 [1]", exact=True)).to_have_count(2)
    expect(content.get_by_text("[[unregistered]]")).to_have_count(0)
    expect(content.get_by_text(f"[[{catalog_only['page_id']}]]")).to_have_count(0)
    for label in ("相关知识页", catalog_only["title"]):
        expect(content.get_by_role("link", name=label, exact=False)).to_have_count(0)
        expect(content.get_by_role("button", name=label, exact=False)).to_have_count(0)
        node = content.get_by_text(label, exact=True)
        expect(node).to_be_visible()
        assert node.evaluate("el => !el.closest('a, button, [role=link], [role=button]')")
        node.click(force=True)
        expect(content.get_by_role("heading", name=rule["title"], exact=True)).to_have_count(1)
        expect(page_info.get_by_text("页面编号 · rule", exact=True)).to_be_visible()
    assert catalog_only["page_id"] not in fetched_pages
    content.get_by_role("button", name="全部收起").click()
    expect(content.get_by_text("子项保留。")).to_be_hidden()
    content.get_by_role("button", name="全部展开").click()
    content.get_by_text("引用此页 · 1 / 拆分记录", exact=True).click()
    expect(page_info.get_by_text("别名 · 资金监管规程、账户拨款办法", exact=True)).to_be_hidden()
    expect(content.locator(".knowledge-observation").get_by_role("button", name="知识索引")).to_be_visible()
    screenshot("observation")
    content.locator(".knowledge-observation").get_by_role("button", name=split["title"]).click()
    expect(content.locator(".knowledge-description")).to_have_count(0)
    expect(content.locator(".knowledge-observation")).to_have_count(0)
    page_info.locator("summary").click()
    expect(page_info.get_by_text("页面编号 · split", exact=True)).to_be_visible()
    expect(page_info.get_by_text("别名", exact=False)).to_have_count(0)
    content.get_by_role("button", name="查看引用 [case-c1]", exact=True).click()
    dialog = page.get_by_role("dialog")
    expect(dialog.locator(".located")).to_have_text(lines[27:29])
    assert dialog.locator(".source-lines").evaluate("node => node.scrollTop > 0")
    screenshot("citation")
    page.keyboard.press("Escape")
    content.get_by_role("button", name="返回上一页").click()
    expect(content.locator(".knowledge-observation").get_by_role("button", name="知识索引")).to_be_visible()
    content.locator(".knowledge-observation").get_by_role("button", name="知识索引").click()
    expect(nav_links.get_by_role("link")).to_have_count(2)
    content.get_by_role("button", name="← 返回目录").click()

    search = content.get_by_role("searchbox")
    search.fill("账户资金规则")
    content.get_by_role("combobox", name="每页数量").first.select_option("20")
    content.get_by_role("button", name="第 2 页", exact=True).first.click()
    expect(content.locator(".pg-stat").first).to_have_text("第 21–40 条，共 50 条")
    row = content.locator(".page-row").last
    row.scroll_into_view_if_needed()
    scroll = content.evaluate("node => node.scrollTop")
    assert scroll > 0
    row.click()
    expect(content.get_by_role("heading", name="账户资金规则 · 40", exact=True)).to_be_visible()
    content.get_by_role("button", name="← 返回目录").click()
    expect(search).to_have_value("账户资金规则")
    expect(content.locator(".pg-stat").first).to_have_text("第 21–40 条，共 50 条")
    assert abs(content.evaluate("node => node.scrollTop") - scroll) < 3

    content.get_by_role("button", name="已选中疑问", exact=True).click()
    expect(content.locator(".ib-summary-card")).to_contain_text("候选疑问")
    expect(content.locator(".ib-summary-card")).to_contain_text("2 / 2")
    expect(content.locator(".ib-issue-doc").first).to_have_text(doc["name"])
    missing_item = content.locator(".ib-issue-item", has_text="缺少拨款日期")
    missing_item.locator(".ib-issue-summary").click()
    expect(missing_item.get_by_text("协议没有登记拨款日期。", exact=True)).to_be_visible()
    expect(missing_item.get_by_text("拨款回执。", exact=True)).to_be_visible()
    resolved_item = content.locator(".ib-issue-item", has_text="已查清例外条件")
    resolved_item.locator(".ib-issue-summary").click()
    expect(resolved_item.get_by_text("[[rule]]")).to_have_count(0)
    expect(resolved_item.get_by_text(rule["title"], exact=False)).to_be_visible()
    resolved_item.get_by_role("button", name="查看原文依据", exact=False).click()
    expect(dialog.locator(".located")).to_have_text(lines[27:29])
    page.keyboard.press("Escape")
    screenshot("selected-issues")
    resolved_item.get_by_role("button", name="查看答案所在知识页", exact=False).click()
    expect(content.locator("[data-fact].fact-located")).to_have_count(1)
    expect(content.get_by_text("准确落点：按已登记例外执行。", exact=False)).to_be_in_viewport()
    content.get_by_role("button", name="← 返回已选中疑问").click()
    expect(content.locator(".ib-issue-question", has_text="已查清例外条件")).to_be_visible()

    content.get_by_role("button", name="全部疑问 4", exact=True).click()
    assert issues_fetch_count == 1
    expect(content.get_by_text("共 1 份文档 · 4 条疑问", exact=False)).to_be_visible()
    content.get_by_role("button", name="会话发现 1", exact=True).click()
    expect(content.get_by_text("合成会话的临时缺口")).to_be_visible()
    content.get_by_role("button", name="构建发现 4", exact=True).click()
    content.locator(".ib-doc-toggle", has_text=doc["name"]).click()
    expect(content.locator(".ib-selected-badge").first).to_have_text("本轮已选中")
    screenshot("all-issues")
    content.get_by_role("button", name="查看原文档疑问页", exact=False).click()
    expect(content.get_by_role("link", name="未登记的相对链接")).to_have_count(0)
    content.get_by_role("button", name="← 返回全部疑问").click()
    expect(content.locator(".ib-doc-toggle", has_text=doc["name"])).to_be_visible()
    assert not errors, errors
    page.close()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("build", type=Path)
    parser.add_argument("--chromium", type=Path)
    parser.add_argument("--evidence", type=Path)
    args = parser.parse_args()
    if args.evidence:
        args.evidence.mkdir(parents=True, exist_ok=True)
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(executable_path=args.chromium)
        for width in (1440, 1100):
            check(browser, args.build.resolve(), width, args.evidence)
            print(f"知识阅读桌面 {width} 像素隔离核验通过")
