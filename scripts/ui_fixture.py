"""P6 独立浏览器夹具。只装配合成资料与事件，不导入生产服务、网关或持久库。"""

import asyncio
import json
import os
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from threading import Event
from typing import Any

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles

ROOT = Path(__file__).resolve().parents[1]
SAMPLES = json.loads((ROOT / "contracts/examples/接口契约样例.json").read_bytes())


def sample(key: str) -> dict[str, Any]:
    result: dict[str, Any] = SAMPLES[key]["payload"]
    return result.copy()


def event_body(key: str, **changes: object) -> str:
    item = {**sample(key), **changes}
    return f"id: {item['seq']}\ndata: {json.dumps(item, ensure_ascii=False)}\n\n"


class DemoFixture:
    """每个验收场景重建夹具，所有写入都只影响当前内存。"""

    def __init__(self, *, published: bool) -> None:
        self.calls: Counter[str] = Counter()  # 按方法与路径记录请求次数
        self.errors: list[str] = []  # 请求与场景不符时的检查记录
        self.published = published  # 初始是否有版本
        self.started = False  # 是否已提交样例构建
        self.failed = False  # 模拟断线时服务端已记录失败
        self.turn: dict[str, Any] | None = None  # 问答的当前轮快照
        self.chat_created = False  # 是否已有本版会话
        self.stall = False  # 是否暂缓发送终态，以验证停止
        self.history: list[dict[str, Any]] = []  # 当前会话已有的离线历史轮次
        self.broken_receipt = False  # 已受理写入，故意截短返回的受理回执
        self.refuse_snapshot = False  # 断线后首次读取快照返回拒绝，验证手工重读
        self.cancel_demo = False  # 让事件流等待显式取消
        self.cancelled = False  # 已到达安全取消边界
        self.document = {
            "doc_id": "d1", "name": "合成修订公告.md", "date": "2026-12-01",
            "synthetic": True, "has_original": False, "sha256": "1" * 64,
        }
        self.issue = {"page_id": "p2", "title": "合成修订公告疑问", "category": "构建疑问", "snippet": None}
        self.page = {"page_id": "p1", "title": "合成交易条款", "category": "条款", "snippet": None}

    def run(self) -> dict[str, Any]:
        run = sample("build_accepted")
        if self.published or self.failed:
            run.update(status="ready" if self.published else "failed", finished_at="2026-12-14T09:01:00+08:00")
        if self.cancelled:
            run.update(status="cancelled", cancel_requested=True, finished_at="2026-12-14T09:01:00+08:00")
        return run

    def detail(self) -> dict[str, Any]:
        events, report = [], None
        if self.published or self.failed:
            terminal = sample("build_published_event" if self.published else "build_failed_event")
            events = [{**terminal, "seq": 1, "status": "running", "phase": "构建规划",
                       "message": "正在规划", "elapsed_ms": 10, "at": self.run()["created_at"]},
                      {**terminal, "seq": 2}]
            report = {"expected": 1, "covered": int(self.published), "issues": [], "checks": [],
                      "failures": ["规划校验失败"] if self.failed else []}
        if self.cancelled:
            events = [sample("build_cancelled_event")]
        return {"run": self.run(), "documents": [self.document], "plan": None, "report": report,
                "events": events, "last_seq": len(events)}

    async def answer(self, stream: str) -> AsyncIterator[str]:
        # 单独发送首段和终态，并注入一次重放，观察重复正文与串流。
        assert self.turn is not None
        if stream == "a1":
            yield event_body("comparison_delta", stream_id="a1", delta="每股八")
            await asyncio.sleep(0.6)
            self.turn = sample("comparison_done")
            yield event_body("comparison_done_event", seq=2)
            return
        yield event_body("answer_first_delta")
        yield event_body("answer_first_delta")
        await asyncio.sleep(0.35)
        if self.stall:
            while self.turn["wiki"]["status"] == "running":
                await asyncio.sleep(0.05)
            yield event_body("answer_stopped")
            return
        yield event_body("answer_next_delta")
        self.turn = sample("turn_supported")
        yield event_body("answer_done")

    async def wait_cancel(self) -> AsyncIterator[str]:
        yield ": 心跳\n\n"
        while not self.cancelled:
            await asyncio.sleep(0.05)
        yield event_body("build_cancelled_event")

    async def respond(self, path: str, request: Request) -> Any:
        key = f"{request.method} {path}"
        self.calls[key] += 1
        if request.method == "POST" and not request.headers.get("Idempotency-Key"):
            self.errors.append(f"未传去重键 {key}")
        if key == "GET samples":
            return [{"sample_id": "demo", "name": "合成测试样例", "documents": [self.document]}]
        if key == "GET runs":
            return [self.run()] if self.published or self.started else []
        if key in {"GET runs/r1/trace", "GET runs/r2/trace"}:
            # 本组只合成进度事件，验证缺少可追溯档案时仍可查看进度和用量。
            return {"available": False, "reason": "本次构建未保留追溯档案。",
                    "page": 1, "size": int(request.query_params.get("size", 5)), "total": 0, "items": []}
        if key == "POST runs":
            form = await request.form()
            if form.get("confirmed") != "true" or form.get("sample_id") != "demo":
                self.errors.append("外发确认或样例编号错误")
            self.started = True
            if self.broken_receipt:
                return StreamingResponse(iter(["{"]), status_code=202, media_type="application/json")
            return JSONResponse(self.run(), status_code=202)
        if key == "GET runs/r1":
            if self.refuse_snapshot and self.calls[key] == 2:
                return JSONResponse({"code": "ACCESS_DENIED", "message": "任务快照不可访问", "request_id": "r",
                                     "retryable": False, "items": []}, status_code=403)
            return self.detail()
        if key == "GET runs/r1/events":
            if self.cancel_demo:
                return StreamingResponse(self.wait_cancel(), media_type="text/event-stream")
            self.failed = True
            return StreamingResponse(iter([": 心跳\n\n"]), media_type="text/event-stream")
        if key == "POST runs/r1/cancel" and self.cancel_demo:
            receipt = {**self.run(), "cancel_requested": True}
            self.cancelled = True
            return JSONResponse(receipt, status_code=202)
        if key == "GET runs/r1/pages":
            return [self.page, self.issue]
        if key == "GET runs/r1/pages/p2":
            return {"page": self.issue, "links": [self.page], "citations": ["e1"],
                    "markdown": "## 价格核验\n\n已解决 · [[p1]] [1]，其他版本 [[p99]] 无登记。"}
        if key == "GET runs/r1/pages/p1":
            return {"page": self.page, "links": [], "citations": ["e1"],
                    "markdown": '## 合同核查\n\n**修订后的条款**\n\n<img src="/forbidden.png" onerror="alert(1)">'}
        if key == "GET archives":
            return [{"title": "合成演示记录", "recorded_at": "2026-12-12T11:30:00+08:00",
                     "markdown": "此为预先准备的演示文本。"}]
        if key == "GET runs/r1/gaps":
            return []
        if key == "GET chats":
            return [sample("chat_created")] if self.chat_created else []
        if key == "POST chats":
            self.chat_created = True
            return JSONResponse(sample("chat_created"), status_code=201)
        if key == "GET chats/c1":
            return sample("chat_created")
        if key == "POST chats/c1/turns":
            if await request.json() != sample("ask_question"):
                self.errors.append("未保持原始问题")
            self.turn = sample("turn_running")
            return JSONResponse(self.turn, status_code=202)
        if key == "GET chats/c1/turns":
            return [self.turn] if self.turn else self.history
        if key == "GET chats/c1/turns/1":
            return self.turn
        if key == "GET chats/c1/turns/1/events":
            stream = request.query_params["stream_id"]
            if stream not in ("w1", "a1"):
                self.errors.append("未知流编号")
            return StreamingResponse(self.answer(stream), media_type="text/event-stream")
        if key == "POST chats/c1/turns/1/compare":
            self.turn = sample("turn_supported")
            self.turn["raw"] = {**sample("turn_running")["wiki"], "mode": "raw", "stream_id": "a1"}
            return JSONResponse(self.turn, status_code=202)
        if key == "POST chats/c1/turns/1/stop":
            if request.query_params.get("stream_id") != "w1":
                self.errors.append("停止目标与当前流不一致")
            self.turn = sample("turn_stopped")
            return JSONResponse(self.turn, status_code=202)
        if key == "GET chats/c1/sources":
            return sample("chat_sources_incomplete")
        if key == "GET runs/r1/citations/e1":
            return sample("turn_supported")["wiki"]["citations"][0]
        if key == "GET runs/r1/documents/d1":
            return {"doc_id": "d1", "lang": "zh", "lines": ["收购价为每股八美元。"], "url": None}
        self.errors.append(f"夹具未定义 {key}")
        return JSONResponse({}, status_code=404)

    def app(self) -> FastAPI:
        app = FastAPI(openapi_url=None)
        app.add_api_route("/api/v1/{path:path}", self.respond, methods=["GET", "POST", "PATCH", "DELETE"])
        app.mount("/", StaticFiles(directory=os.getenv("WIKI_UI_DIST") or ROOT / "frontend/dist", html=True))
        return app


class PartialReviewFixture(DemoFixture):
    """同份资料跨批，最后两个片段未核查。另给一个无新字段的旧版本。"""

    def run(self) -> dict[str, Any]:
        return {**super().run(), "version_name": "核查演练", "unchecked": [
            {"doc_id": "d1", "name": self.document["name"], "batch_id": "b0002",
             "fragment_id": "f0002", "start": 14, "end": 18},
            {"doc_id": "d1", "name": self.document["name"], "batch_id": "b0003",
             "fragment_id": "f0003", "start": 24, "end": 24},
        ]}

    def detail(self) -> dict[str, Any]:
        detail = super().detail()
        detail["report"].update(expected=3, covered=1, unchecked=self.run()["unchecked"])
        return detail

    async def respond(self, path: str, request: Request) -> Any:
        if request.method == "GET" and path in ("runs", "runs/r2"):
            self.calls[f"GET {path}"] += 1
            legacy = DemoFixture(published=True).detail()
            legacy["run"].update(run_id="r2", version_name="历史版本", created_at="2026-01-01T00:00:00+08:00",
                                 finished_at="2026-01-01T00:01:00+08:00")
            for event in legacy["events"]:
                event["run_id"] = "r2"
            return [self.run(), legacy["run"]] if path == "runs" else legacy
        if request.method == "GET" and path in ("runs/r2/pages", "runs/r2/gaps"):
            return []
        return await super().respond(path, request)


class InterleavedFixture(DemoFixture):
    """只用于回放已完成的合成构建，不向浏览器伪造实时调度。"""

    def detail(self) -> dict[str, Any]:
        detail = super().detail()
        first, terminal = detail["events"]
        events = [{**first, "agent": "builder", "phase": "规划"}]
        for role, phase in (("extractor", "提取"), ("analyzer", "核查")):
            changes = [(1, 1, "started"), (2, 1, "started"), (2, 1, "succeeded")]
            if role == "analyzer":
                changes.extend([(1, 1, "failed"), (1, 2, "started"), (1, 2, "succeeded")])
            else:
                changes.append((1, 1, "succeeded"))
            for batch, attempt, state in changes:
                events.append({**first, "phase": phase, "agent": role, "seq": len(events) + 1,
                               "batch": f"b{batch:04d}", "attempt": attempt, "batch_state": state,
                               "message": "合成交错进度"})
            follow, label = ("resolver", "解疑") if role == "extractor" else ("organizer", "整理")
            events.append({**first, "phase": label, "agent": follow, "seq": len(events) + 1, "message": label})
        events.append({**terminal, "seq": len(events) + 1})
        detail.update(events=events, last_seq=len(events))
        detail["report"].update(expected=2, covered=2)
        return detail


class UsageFixture(DemoFixture):
    """用独立的合成任务验证历史详情和进度订阅，不连接应用模型。"""

    def __init__(self, *, published: bool) -> None:
        super().__init__(published=published)
        self.cancel_demo = not published
        self.advance = Event()  # 浏览器已读到首次用量，允许回放与发送无更新的进度。
        self.resumed = Event()  # 第二次订阅已连接，重连时必须使用已消费序号。
        self.usage = sample("build_usage_complete") if published else None  # 合成历史与运行场景分开。

    async def respond(self, path: str, request: Request) -> Any:
        if self.published and request.method == "GET" and path in ("runs", "runs/r2"):
            self.calls[f"GET {path}"] += 1
            legacy = DemoFixture(published=False)
            legacy.failed = True
            detail = legacy.detail()
            detail["run"].update(run_id="r2", version_name="无历史用量的旧任务")
            for event in detail["events"]:
                event["run_id"] = "r2"
            return [self.run(), detail["run"]] if path == "runs" else detail
        if path == "runs/r1/events" and self.advance.is_set() and request.query_params.get("after") != "2":
            self.errors.append("重连未从最新连续进度继续")
        return await super().respond(path, request)

    def run(self) -> dict[str, Any]:
        run = super().run()
        run["version_name"] = "合成演示 · 并购资料核查"
        if self.published or self.failed:
            run["finished_at"] = "2026-12-14T09:02:30+08:00"
        if self.usage and not self.published and not self.failed and not self.cancelled:
            run.update(status="running", phase="提取")
        return run

    def detail(self) -> dict[str, Any]:
        detail = super().detail()
        detail["usage"] = self.usage
        if self.published or self.failed:
            detail["events"][-1].update(at=self.run()["finished_at"], elapsed_ms=150000, usage=self.usage)
            if self.failed:
                detail["events"][-1].update(phase="整理", agent="organizer", message="词元预算已耗尽，构建失败。")
                detail["report"]["failures"] = ["词元预算已耗尽，构建失败。"]
        elif self.usage:
            first = sample("build_usage_partial")
            events = [first]
            if self.advance.is_set():
                events.append(self._second())
            if self.cancelled:
                events.append({**sample("build_cancelled_event"), "seq": len(events) + 1, "usage": self.usage})
            detail.update(events=events, last_seq=len(events))
        return detail

    @staticmethod
    def _second() -> dict[str, Any]:
        event = sample("build_usage_partial")
        event.pop("usage")
        return {**event, "seq": 2, "message": "合成工具已回读，未产生新调用。"}

    async def wait_cancel(self) -> AsyncIterator[str]:
        if not self.advance.is_set():
            self.usage = sample("build_usage_partial")["usage"]
            yield event_body("build_usage_partial")
            while not self.advance.is_set() and not self.cancelled:
                await asyncio.sleep(0.05)
            # 旧序号即使携带不同数字也不能覆盖当前记录，随后断流以验证恢复。
            yield event_body("build_usage_partial", usage=sample("build_usage_complete"))
            yield f"id: 2\ndata: {json.dumps(self._second(), ensure_ascii=False)}\n\n"
            return
        self.resumed.set()
        yield ": 心跳\n\n"
        while not self.cancelled:
            await asyncio.sleep(0.05)
        yield event_body("build_cancelled_event", seq=3, usage=self.usage)
