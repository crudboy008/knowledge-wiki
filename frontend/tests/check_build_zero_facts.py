from __future__ import annotations

import os
import re
from typing import Any

from fastapi import Request
from playwright.sync_api import Browser, expect, sync_playwright

from scripts.check_phase2_ui import navigation
from scripts.check_ui import scenario
from scripts.ui_fixture import DemoFixture

DESKTOP_WIDTH = 1440
LIBRARY_ID = "lib-zero-facts"
LIBRARY_NAME = "制度测试库"
ZERO_FACTS_NOTICE = "本次未形成可查证的业务事实"
REQUIRED_ENV_VARS = ("WIKI_UI_DIST", "WIKI_UI_OUTPUT")
RUN_BUTTON_PATTERN = re.compile(r"(?:第\s*1\s*次构建|构建\s*#r1)")


class ZeroFactsBuildFixture(DemoFixture):
    def __init__(self, *, checks: list[str]) -> None:
        super().__init__(published=True)
        self._checks = list(checks)

    def library(self) -> dict[str, Any]:
        return {
            "library_id": LIBRARY_ID,
            "name": LIBRARY_NAME,
            "description": "合成演示资料",
            "favorite": False,
            "archived": False,
            "current_run_id": "r1",
            "run_ids": ["r1"],
            "evaluation": False,
            "evaluation_run_id": None,
        }

    def detail(self) -> dict[str, Any]:
        payload = dict(super().detail())
        report = dict(payload.get("report") or {})
        report["checks"] = list(self._checks)
        payload["report"] = report
        return payload

    async def respond(self, path: str, request: Request) -> Any:
        normalized = path.strip("/")
        if request.method == "GET" and normalized == f"libraries/{LIBRARY_ID}/chats":
            key = f"{request.method} {path}"
            self.calls[key] += 1
            return {"library_id": LIBRARY_ID, "chats": [], "failed_run_ids": []}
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
        if request.method == "GET" and path.strip("/") == "libraries":
            key = f"{request.method} {path}"
            self.calls[key] += 1
            return [self.library()]
        return await super().respond(path, request)


def _require_env() -> None:
    missing = [name for name in REQUIRED_ENV_VARS if not os.environ.get(name, "").strip()]
    if missing:
        raise RuntimeError(f"缺少必需环境变量: {', '.join(missing)}")


def _run_build_report_case(
    browser: Browser,
    fixture: DemoFixture,
    *,
    title: str,
    expect_notice: bool,
) -> None:
    with scenario(browser, fixture, title, DESKTOP_WIDTH) as page:
        expect(page.get_by_role("heading", name="我的知识库")).to_be_visible()
        page.get_by_role("button", name=LIBRARY_NAME, exact=True).click()

        navigation(page, "构建记录")
        page.get_by_role("button", name=RUN_BUTTON_PATTERN).click()

        expect(page.get_by_role("heading", name="构建报告")).to_be_visible()

        checks_label = page.get_by_text("检查结果")
        notice_text = page.get_by_text(ZERO_FACTS_NOTICE)
        open_version_button = page.get_by_role("button", name="查看新版本")

        if expect_notice:
            expect(checks_label).to_be_visible()
            expect(notice_text).to_be_visible()

        expect(open_version_button).to_be_visible()
        expect(open_version_button).to_be_enabled()

        if not expect_notice:
            expect(notice_text).to_have_count(0)
            expect(checks_label).to_have_count(0)


def main() -> None:
    _require_env()
    with sync_playwright() as playwright:
        browser = playwright.chromium.launch(channel="chrome")
        try:
            _run_build_report_case(
                browser,
                ZeroFactsBuildFixture(checks=[ZERO_FACTS_NOTICE]),
                title="建库无业务事实提示",
                expect_notice=True,
            )
            _run_build_report_case(
                browser,
                ZeroFactsBuildFixture(checks=[]),
                title="建库正常无提示对照",
                expect_notice=False,
            )
        finally:
            browser.close()


if __name__ == "__main__":
    main()
