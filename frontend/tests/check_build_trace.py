"""正式构建追溯的隔离浏览器验收。只访问内存夹具和指定的前端构建目录。"""

import os
from math import ceil
from typing import Any

from fastapi import Request
from fastapi.responses import JSONResponse
from playwright.sync_api import Browser, expect, sync_playwright

from scripts.check_ui import scenario
from scripts.check_phase2_ui import navigation
from scripts.ui_fixture import DemoFixture


def knowledge(n: int = 7) -> dict[str, Any]:
    return {"path": f"wiki/entities/p{n:02d}.md", "title": f"合成制度页面 {n:02d}", "kind": "实体"}


class TraceFixture(DemoFixture):
    """让列表跨页、跨批次和跨资料。夹具数据始终留在测试进程。"""

    def __init__(self, mode: str = "ready", *, large: bool = False) -> None:
        super().__init__(published=mode != "failed")
        self.mode = mode
        self.failed = mode == "failed"
        self.started = self.failed
        self.trace_calls = []
        self.batch_count, self.per_batch = (300, 60) if large else (13, 8)
        self.documents = [
            {"id": f"d{n:04d}", "code": f"S{n:05d}" if large else f"A{n:03d}",
             "name": f"合成原文 {n:03d}.txt" if large else f"A{n:03d} - 合成原文 {n:03d}.txt",
             "batch": ceil(n / self.per_batch),
             "extracted": 1, **({"published": 1} if not self.failed else {})}
            for n in range(1, self.batch_count * self.per_batch + 1)
        ]

    def detail(self) -> dict[str, Any]:
        result = super().detail()
        result["plan"] = {"steps": [
            {"agent": "extractor", "task": "从输入提取", "inputs": [], "depends_on": []},
            {"agent": "resolver", "task": "集中处置疑问", "inputs": [], "depends_on": ["extractor"]},
        ]}
        return result

    async def respond(self, path: str, request: Request) -> Any:
        normalized = path.strip("/")
        library = {
            "library_id": "lib-trace",
            "name": "制度测试库",
            "description": "合成演示资料",
            "favorite": False,
            "archived": False,
            "current_run_id": "r1",
            "run_ids": ["r1"],
            "evaluation": False,
            "evaluation_run_id": None,
        }
        if request.method == "GET" and normalized == "libraries":
            key = f"{request.method} {path}"
            self.calls[key] += 1
            return [library]
        if request.method == "GET" and normalized == f"libraries/{library['library_id']}/chats":
            key = f"{request.method} {path}"
            self.calls[key] += 1
            return {"library_id": library["library_id"], "chats": [], "failed_run_ids": []}
        if request.method == "GET" and normalized == "runs/r1/overview":
            key = f"{request.method} {path}"
            self.calls[key] += 1
            detail = self.detail()
            documents = detail["documents"]
            pages = detail.get("pages")
            page_count = detail.get("page_count")
            if not isinstance(page_count, int):
                page_count = len(pages) if isinstance(pages, list) else 0
            return {
                "run_id": "r1",
                "document_count": len(documents),
                "page_count": page_count,
                "documents": documents,
            }
        if path != "runs/r1/trace":
            return await super().respond(path, request)
        assert request.method == "GET"
        if self.mode == "legacy":
            return JSONResponse({}, status_code=404)
        params = dict(request.query_params)
        self.trace_calls.append(params)
        view = params["view"]
        batch = int(params.get("batch", "0"))
        stage = int(params.get("stage", "1"))
        size = int(params.get("size", "5"))
        page = int(params.get("page", "1"))
        query, focus, category = (params.get(key, "") for key in ("q", "focus", "filter"))
        summary: dict[str, Any] = {}
        position = None
        docs = [doc for doc in self.documents if not batch or doc["batch"] == batch]
        citation = "d0068-c0001"
        evidence = {"text": "合成证据 <script>示例</script>", "codes": [citation],
                    "line": 3, "origin": "published", "ranges": {citation: [49, 53]}}
        if self.failed and (view in {"compare", "published"} or (view == "facts" and category == "发布")):
            return {"available": False, "reason": "构建未发布，没有可供对照的发布正文。",
                    "page": 1, "size": size, "total": 0, "items": []}
        if view == "batches":
            rows = []
            for i in range(1, self.batch_count + 1):
                subset = self.documents[(i - 1) * self.per_batch:i * self.per_batch]
                hits = [doc for doc in subset if any(query.casefold() in str(doc[k]).casefold() for k in ("code", "name", "id"))]
                if query and not (query.strip("第 批") == str(i) if query.strip("第 批").isdigit() else hits):
                    continue
                if i == batch:
                    position = len(rows)
                selected = next((doc for doc in subset if doc["id"] == focus), None)
                if selected:
                    position = len(rows)
                previews = {doc["id"]: doc for doc in [*hits, *subset]}
                brief = [{key: doc[key] for key in ("id", "code", "name", "batch")}
                         for doc in list(previews.values())[:3]]
                rows.append({"batch": i, "count": len(subset), "pages": 13, "docs": brief})
            summary = {"batches": self.batch_count, "documents": len(self.documents)}
        elif view in {"documents", "segments"}:
            rows = docs if view == "documents" else [
                {**doc, "segment": "第 1 段 / 共 1 段", "fragment_id": "f" + doc["id"][1:], "start": 1, "end": 75}
                for doc in docs
            ]
            rows = [item for item in rows if query.casefold() in str(item).casefold()]
            position = next((i for i, item in enumerate(rows) if item["id"] == focus), None)
            summary = {"documents": len(docs), "pages": 13}
        elif view == "stage":
            if stage == 2 and category != "共享页面":
                rows = [{"path": knowledge()["path"], "title": "合成提问归属资料", "kind": "已解决",
                         "changes": 1, "published": True, "description": "提出的问题", "detail": "查证结论", "codes": [citation]}]
            elif stage == 3 and category == "核查异常":
                rows = [{"path": "", "title": "第 09 批核查尝试失败", "kind": "核查异常", "changes": 1,
                         "published": False, "detail": "已登记接续", "seq": 19}]
            elif stage == 4 and category == "实体合并":
                rows = [{**knowledge(), "kind": "实体合并", "changes": 1, "published": True,
                         "description": "原页面", "detail": "目标页面", "seq": 8, "receipt": 100}]
            else:
                rows = [{**knowledge(n), "changes": 2, "published": not self.failed}
                        for n in range(1, 14) if query in knowledge(n)["title"]]
            summary = {"counts": {"实体": 13}, "checked_batches": [9]}
        elif view == "compare":
            rows = [
                {"type": "merged", "before": knowledge(1), "after": knowledge(), "seq": 8, "receipt": 100, "evidence": [evidence]},
                {"type": "merged", "before": knowledge(2), "after": None, "marker": 2, "evidence": []},
                {"type": "added", "before": None, "after": knowledge(), "seq": 6, "stage": 3, "evidence": [evidence]},
            ]
            rows = [item for item in rows if not category or item["type"] == category]
            summary = {"merged": 2, "added": 1, "kept": 0, "lost": 0, "extracted": 2, "published": 1}
        elif view == "facts":
            rows = [{**knowledge(), "evidence": [{**evidence, "origin": "published" if category == "发布" else "archive"}]}]
            summary = {"counts": {"实体": 1}}
        elif view == "history":
            rows = [{"seq": n, "stage": 4, "batch": 0, "op": f"变更 {n}",
                     "diff": [[1, 5, f"纯文本 {citation}、转义 \\[{citation}]、登记 [{citation}]、未知 [d9999-c9999]"]],
                     **({"codes": [citation]} if n == 8 else {}),
                     **({"before": "修改前的正文", "after": "修改后的正文"} if str(n) == focus else {})}
                    for n in range(1, 10)]
            position = next((i for i, item in enumerate(rows) if str(item["seq"]) == focus), None)
            summary = {"title": knowledge()["title"], "published": not self.failed}
        elif view == "source":
            rows = [{"line": n, "text": f"合成资料第 {n} 行", **({"hit": True} if focus and 49 <= n <= 53 else {})}
                    for n in range(1, 80)]
            if focus:
                position = 48
            summary = {"title": "合成原始资料", **({"range": [49, 53]} if focus else {})}
        elif view == "page":
            rows = [{"line": 1, "text": f"发布页面正文 [{citation}]", "codes": [citation]}]
            summary = {"title": knowledge()["title"]}
        else:
            assert view == "published", view
            rows = [knowledge(n) for n in range(1, 14) if query in knowledge(n)["title"]]
        if position is not None:
            page = position // size + 1
        page = max(1, min(page, ceil(len(rows) / size)))
        offset = (page - 1) * size
        return {"available": True, "reason": "", "page": page, "size": size, "total": len(rows),
                "items": rows[offset:offset + size], "summary": summary}


def trace_views(browser: Browser, width: int) -> None:
    fixture = TraceFixture()
    fixture.documents[1].update(code="A001", name="A001 - 修订稿.txt")
    with scenario(browser, fixture, f"构建追溯-{width}", width) as page:
        expect(page.get_by_role("heading", name="我的知识库")).to_be_visible()
        page.get_by_role("button", name="制度测试库", exact=True).click()
        navigation(page, "构建记录")
        import re
        page.get_by_role("button", name=re.compile(r"第\s*1\s*次构建|构建\s*#r1(?!\d)")).click()
        trace_switch = page.get_by_role("tab", name="变更轨迹").or_(
            page.get_by_role("button", name="变更轨迹")
        )
        expect(page.locator(".build-run-metrics").or_(trace_switch).first).to_be_visible()
        trace = page.locator(".build-trace")
        if trace_switch.count() > 0 and trace_switch.first.is_visible():
            if not trace.is_visible() or trace.locator(".trace-batch-card").count() == 0:
                trace_switch.first.click()
        batch_search = trace.get_by_role("searchbox", name="批次号或文档编号")
        expect(trace.locator(".trace-batch-card")).to_have_count(6)
        expect(page.locator(".build-run-metrics")).to_be_visible()
        assert trace.evaluate("trace => Boolean(trace.compareDocumentPosition(document.querySelector('.build-run-metrics')) & 2)")
        toc = (
            page.locator("[aria-label*='目录']")
            .or_(page.locator(".build-run-wrap").get_by_text(re.compile(r"目录")))
            .or_(page.locator("main").get_by_text(re.compile(r"目录")))
            .or_(page.get_by_text("目录", exact=True))
        )
        expect(toc.first).to_be_visible()
        expect(page.get_by_text("前置步骤 · 知识提取", exact=True)).to_have_count(1)
        first_shortcut = trace.locator(".trace-quick").first
        expect(first_shortcut).to_have_attribute("title", "A001 - 合成原文 001.txt")
        expect(first_shortcut.locator("span")).to_have_text("合成原文 001.txt")
        expect(trace.locator(".trace-quick").nth(1)).to_have_attribute("title", "A001 - 修订稿.txt")
        expect(page.locator(".build-archived-events")).not_to_have_attribute("open", "")
        assert page.get_by_text("阶段事件", exact=True).is_visible()
        if width == 1440:
            assert page.locator(".build-run-wrap").evaluate(
                "e => { const p = e.parentElement; const s = p ? getComputedStyle(p) : null; const avail = p && s ? p.clientWidth - parseFloat(s.paddingLeft) - parseFloat(s.paddingRight) : 0; return e.clientWidth > 0 && e.scrollWidth <= e.clientWidth + 1 && (avail <= 0 || e.scrollWidth <= avail + 1) && document.documentElement.scrollWidth <= document.documentElement.clientWidth + 1; }"
            )
        batch_pager = trace.locator(".trace-batches [data-pager]")
        batch_pager.get_by_role("button", name="下一页").click()
        expect(trace.locator(".trace-batch-card").first).to_contain_text("第 07 批")
        batch_search.fill("A068")
        batch_search.press("Enter")
        dialog = page.locator(".trace-dialog")
        dialog_title = dialog.get_by_role("heading", name="第 09 批 · 按文档查看")
        expect(dialog_title).to_be_focused()
        expect(dialog_title).to_have_css("outline-style", "none")
        page.keyboard.press("Shift+Tab")
        close_button = dialog.get_by_role("button", name="关闭")
        expect(close_button).to_be_focused()
        expect(close_button).to_have_css("outline-style", "solid")
        expect(dialog.locator(".trace-doc-title")).to_contain_text("合成原文 068.txt")
        expect(dialog.locator(".trace-doc-title")).to_contain_text("提取 1 页 · 发布引用 1 页")
        expect(dialog.get_by_role("button", name="已合并 2")).to_be_visible()
        dialog.get_by_role("button", name="已合并 2").click()
        expect(dialog.locator(".trace-pair-row")).to_have_count(2)
        dialog.get_by_role("button", name="查看迁移标记").click()
        expect(dialog.locator(".trace-change[open]")).to_contain_text("变更档案第 2 行")
        expect(dialog.get_by_role("heading", name=knowledge(2)["title"], exact=True)).to_be_visible()
        dialog.get_by_role("button", name="‹ 返回上一层").click()
        dialog.get_by_role("button", name="查看合并变更").click()
        expect(dialog.locator(".trace-change[open]")).to_contain_text("变更档案第 8 行")
        expect(dialog.get_by_text("修改前正文", exact=True)).to_be_visible()
        expect(dialog.locator(".trace-change[open]").get_by_role("button", name="d0068-c0001")).to_have_count(1)
        expect(dialog.locator(".trace-change[open]").get_by_role("button", name="d9999-c9999")).to_have_count(0)
        dialog.get_by_role("button", name="‹ 返回上一层").click()
        expect(dialog.get_by_role("button", name="已合并 2")).to_have_attribute("aria-pressed", "true")
        dialog.get_by_text("核对本文证据 · 1 条").click()
        dialog.get_by_role("button", name="原文 49–53 行 ↗ · d0068-c0001").click()
        expect(dialog.locator(".trace-text-row.located")).to_have_count(2)
        expect(dialog.locator(".trace-text-row.located").first).to_contain_text("49")
        dialog.get_by_role("button", name="下一页").click()
        expect(dialog.locator(".trace-text-row.located")).to_have_count(3)
        expect(dialog.get_by_text("原文第 49–53 行", exact=False)).to_be_visible()
        dialog.get_by_role("button", name="‹ 返回上一层").click()
        expect(dialog.locator("details[open]")).to_contain_text("发布页第 3 行")
        assert dialog.locator("script").count() == 0
        dialog.get_by_role("button", name="关闭").click()
        expect(trace.locator(".trace-batch-card.chosen")).to_contain_text("第 09 批")
        trace.locator(".trace-batches").get_by_role("button", name="清空").click()
        expect(trace.locator(".trace-batch-card").first).to_contain_text("第 07 批")
        expect(trace.locator(".trace-batch-card.chosen")).to_contain_text("第 09 批")

        expect(trace.locator(".trace-quickbar")).to_be_visible()
        assert trace.locator(".trace-quickbar").evaluate("e=>e.scrollWidth<=e.clientWidth+1")
        trace.get_by_role("button", name="查看分片 ↗").click()
        dialog.get_by_role("searchbox").fill("f0068")
        expect(dialog.locator(".trace-file-row")).to_have_count(1)
        expect(dialog.locator(".trace-file-row")).to_contain_text("原文第 1–75 行")
        dialog.locator(".trace-file-row").click()
        expect(dialog.locator(".trace-doc-title")).to_contain_text("合成原文 068.txt")
        dialog.get_by_role("button", name="‹ 返回上一层").click()
        expect(dialog.get_by_role("searchbox")).to_have_value("f0068")
        dialog.get_by_role("button", name="关闭").click()

        trace.get_by_role("button", name="集中解疑", exact=True).click()
        trace.locator(".trace-stage-record summary").click()
        trace.get_by_role("button", name="d0068-c0001").click()
        expect(dialog.locator(".trace-text-row.located")).to_have_count(2)
        assert dialog.evaluate("e=>e.scrollWidth<=e.clientWidth+1")
        dialog.get_by_role("button", name="关闭").click()
        trace.get_by_role("button", name="核查变更", exact=True).click()
        expect(trace.get_by_text("核查异常 · 1 条")).to_be_visible()
        expect(trace.locator(".trace-stage-record")).not_to_be_visible()
        trace.get_by_text("核查异常 · 1 条").click()
        expect(trace.get_by_text("第 09 批核查尝试失败")).to_be_visible()
        trace.get_by_role("button", name="全局整理", exact=True).click()
        trace.get_by_text("实体合并 · 1 组").click()
        trace.get_by_text("合并回执 100").locator("..").locator("summary").click()
        trace.get_by_role("button", name="查看合并变更").click()
        expect(dialog.locator(".trace-change[open]")).to_contain_text("变更档案第 8 行")
        dialog.get_by_role("button", name="关闭").click()
        trace.get_by_role("button", name="查看发布页 ↗").click()
        dialog.get_by_role("searchbox").fill("07")
        expect(dialog.locator(".trace-record")).to_have_count(1)
        dialog.locator(".trace-record").click()
        expect(dialog.get_by_text("发布页面正文")).to_be_visible()
        dialog.get_by_role("button", name="关闭").click()
        assert not any(call.get("focus") == "100" for call in fixture.trace_calls)
        assert not any(key.startswith("POST") for key in fixture.calls)


def trace_fallback(browser: Browser) -> None:
    for mode in ("legacy", "failed"):
        fixture = TraceFixture(mode)
        with scenario(browser, fixture, f"构建追溯-{mode}", 390) as page:
            navigation(page, "构建记录")
            page.get_by_role("button", name="构建 #r1", exact=False).click()
            expect(page.get_by_role("heading", name="构建报告")).to_be_visible()
            expect(page.get_by_text("文档加工过程", exact=True)).to_be_visible()
            if mode == "legacy":
                expect(page.get_by_text("当前服务没有构建追溯档案接口。", exact=False)).to_be_visible()
                expect(page.get_by_text("阶段事件", exact=True)).not_to_be_visible()
                assert page.locator(".build-run-metrics").evaluate(
                    "metrics => Boolean(metrics.compareDocumentPosition(document.querySelector('.build-progress')) & 4)"
                )
            else:
                page.get_by_role("button", name="按文档对照").click()
                dialog = page.locator(".trace-dialog")
                expect(dialog.get_by_text("构建未发布，没有可供对照的发布正文。")).to_be_visible()
                dialog.get_by_role("button", name="提取全部 1 页").click()
                expect(dialog.get_by_text("变更档案第 3 行")).to_be_visible()
                expect(dialog.get_by_text("发布引用 0 页")).to_have_count(0)


def trace_large(browser: Browser) -> None:
    fixture = TraceFixture(large=True)
    with scenario(browser, fixture, "构建追溯-300批60份", 390) as page:
        navigation(page, "构建记录")
        page.get_by_role("button", name="构建 #r1", exact=False).click()
        sidebar = page.locator(".trace-batches")
        expect(sidebar.locator(".trace-batch-card")).to_have_count(6)
        expect(sidebar.locator(".trace-batch-heading")).to_contain_text("300 批")
        field = sidebar.get_by_role("searchbox")
        field.fill("S14217")
        field.press("Enter")
        dialog = page.locator(".trace-dialog")
        expect(dialog.get_by_role("heading", name="第 237 批 · 按文档查看")).to_be_visible()
        expect(dialog.locator(".trace-doc-title")).to_contain_text("S14217")
        expect(dialog.locator(".trace-directory .pg-stat")).to_contain_text("56–60 份")
        dialog.get_by_role("button", name="关闭").click()
        sidebar.get_by_role("button", name="清空").click()
        expect(sidebar.locator(".trace-batch-card").first).to_contain_text("第 235 批")
        expect(sidebar.get_by_role("button", name="第 237 批", exact=True)).to_have_attribute("aria-pressed", "true")
        expect(sidebar.locator("[aria-current='page']")).to_have_text("40")
        assert any(call.get("batch") == "237" and call.get("q") == "" for call in fixture.trace_calls)


if __name__ == "__main__":
    assert os.environ.get("WIKI_UI_DIST"), "必须指定独立构建目录"
    assert os.environ.get("WIKI_UI_OUTPUT"), "必须指定独立截图目录"
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        try:
            for width in (1440, 390):
                trace_views(browser, width)
            trace_fallback(browser)
            trace_large(browser)
        finally:
            browser.close()
