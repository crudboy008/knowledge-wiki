"""单体入口离线联测。仅在测试进程拦截模型 HTTP，执行正式计划、图、工具及发布。"""

import asyncio
import json
import sqlite3
import unittest
from collections import Counter
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from typing import Any
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from backend.tests.test_one_entry import create_fixture_app
from backend.wiki.model_route import MAGPIE_FLASH_MODEL, OFFICIAL_MODEL
from backend.wiki.runtime.gateway import ApplicationModel
from backend.wiki.runtime.protocol import MODEL
from backend.tests.test_knowledge import FIXTURE_SOURCES, Command, KnowledgeFixtureModel, LegacyKnowledgeWorker


async def _efforts() -> frozenset[str]:
    return frozenset({"high"})


class DemoTransport:
    """用确定的合成调用验证协议，动态使用服务实际返回的页编号、行段和证据。"""

    _TOOL_STAGES = ("extractor", "analyzer", "organizer")

    def __init__(self) -> None:
        self.stage = 0  # 已完成的合成工具角色数。
        self.requests = 0  # 实际交给模拟传输的请求次数。
        self.rounds: Counter[str] = Counter()
        self.invalid = False  # 下一次规划故意缺失步骤。
        self.errors: list[Exception] = []  # 底层输入断言失败时便于定位。

    def __call__(self, request: httpx.Request) -> httpx.Response:
        try:
            if MODEL == OFFICIAL_MODEL:
                assert str(request.url) == "https://api.deepseek.com/chat/completions"
                assert request.headers["authorization"] == "Bearer synthetic-offline"
            else:
                assert str(request.url) == "http://127.0.0.1:9427/v1/chat/completions"
                assert "authorization" not in request.headers
                if MODEL == MAGPIE_FLASH_MODEL:
                    assert request.headers["User-Agent"] == "KnowledgeWiki/1.0"
                    assert len(request.headers["x-opencode-session"]) == 32
            body = json.loads(request.content)
            assert body["model"] == MODEL
            assert "reasoning_effort" not in body
            if MODEL == OFFICIAL_MODEL:
                assert body["thinking"] == {"type": "enabled"}
            else:
                assert "thinking" not in body
            assert "max_tokens" not in body
            usage = {"prompt_tokens": 101, "completion_tokens": 19, "completion_tokens_details": {"reasoning_tokens": 7}}
            self.requests += 1
            messages = body["messages"]
            message: dict[str, Any]
            if "tools" not in body:
                self.rounds["builder"] += 1
                assert body["stream"] is False
                assert "stream_options" not in body
                assert "青柠" not in str(messages)
                batches = json.loads(messages[1]["content"])["batches"]
                assert len(batches) == 1
                roles = ["extractor", "resolver", "analyzer", "organizer"]
                steps = [{"id": role, "agent": role, "inputs": [batches[0]["batch_id"]] if i in (0, 2) else [],
                          "depends_on": roles[max(0, i-1):i], "task": "核对当前公告的价格"}
                         for i, role in enumerate(roles)]
                message = {"role": "assistant", "content": json.dumps({"steps": [] if self.invalid else steps})}
                finish = "stop"
            else:
                assert body["stream"] is True
                assert body["stream_options"] == {"include_usage": True}
                assert all("\\u9752" not in m["content"] for m in messages if m["role"] == "tool")
                outputs = [json.loads(m["content"]) for m in messages if m["role"] == "tool"]
                assert all(item["ok"] for item in outputs), "合成模型产生无效工具调用"
                role = self._TOOL_STAGES[self.stage]
                self.rounds[role] += 1
                task = json.loads(messages[1]["content"])
                commands = self._tool(role, task, [item["data"] for item in outputs])
                allowed = {tool["function"]["name"] for tool in body["tools"]}
                assert all(name in allowed for name, _ in commands)
                message = {"role": "assistant", "tool_calls": [{
                    "index": index, "type": "function", "id": f"t{self.requests}-{index}",
                    "function": {"name": name, "arguments": json.dumps(args, ensure_ascii=False)},
                } for index, (name, args) in enumerate(commands)]}
                message["reasoning_content"] = "不会保存的合成推理"
                if role == "extractor":
                    usage = {"prompt_tokens": 200}
                if commands[-1][0] == "finish":
                    self.stage += 1
                # 规划仍是完整 JSON。工具按正式的流式入口接收，结束标志前不执行。
                frames = [
                    {"model": MODEL, "choices": [{"delta": message, "finish_reason": None}]},
                    {"model": MODEL, "choices": [{"delta": {}, "finish_reason": "tool_calls"}]},
                    {"model": MODEL, "choices": [], "usage": usage},
                ]
                data = "".join(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n" for frame in frames)
                return httpx.Response(200, headers={"Content-Type": "text/event-stream"},
                                      content=(data + "data: [DONE]\n\n").encode())
            return httpx.Response(200, json={"model": MODEL, "usage": usage,
                                             "choices": [{"message": message, "finish_reason": finish}]})
        except Exception as error:
            self.errors.append(error)
            raise

    @staticmethod
    def _tool(role: str, task: dict[str, Any], outputs: list[dict[str, Any]]) -> tuple[Command, ...]:
        assert "程序预读" not in task
        directory: Command = ("list_pages", {"category": None})
        if not outputs:
            return (directory, ("list_issues", {"cursor": None}) if role == "organizer" else ("list_docs", {}))
        pages = outputs[0]["pages"]

        def read_page(page: dict[str, Any]) -> Command:
            return "read_lines", {"scope": "wiki", "target": page["page_id"], "start": 1, "end": page["line_count"]}

        if role == "organizer":
            assert not outputs[1]["issues"] and task["已成功核查的不同批次数"] == 1
            if len(outputs) == 2:
                return tuple(read_page(p) for p in pages)
            return (("finish", {"result": {"pages": [p["page_id"] for p in pages], "issues": []}}),)
        doc, = outputs[1]["docs"]
        part, = doc["fragments"]
        if len(outputs) == 2:
            return (read_page(next(p for p in pages if p["page_id"] == "_schema")),
                    ("read_lines", {"scope": "raw", "target": doc["doc_id"], "start": part["start"], "end": part["end"]}),
                    ("search", {"scope": "wiki", "query": "青柠交易", "cursor": None}))
        if len(outputs) == 5:
            assert "青柠" in outputs[3]["lines"][0]
            if role == "extractor":
                citation, = outputs[3]["citations"]
                return (("write_page", {"page_id": "lime-deal", "title": "青柠交易",
                                        "content": f"- 青柠交易每股八美元。 [{citation}]"}),)
            return tuple(read_page(p) for p in pages if p["page_id"] != "_schema")
        if role == "extractor" and len(outputs) == 6:
            edit = outputs[-1]
            return (("read_lines", {"scope": "wiki", "target": edit["page_id"],
                                    "start": edit["start"], "end": edit["end"]}),)
        return (("finish", {"result": {"fragments": [part["fragment_id"]]} if role == "extractor" else {}}),)


class SingleAppTest(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("backend.wiki.main.KnowledgeWorker", LegacyKnowledgeWorker))
        key = patch("backend.wiki.main.project_key", return_value=None)
        key.start()
        self.addCleanup(key.stop)

    def test_missing_or_damaged_ledger_blocks_new_build_after_restart(self) -> None:
        for damage in ("丢失", "损坏"):
            with self.subTest(damage=damage), TemporaryDirectory() as directory:
                root = Path(directory)
                ledger = root / "build-funds.sqlite"
                with TestClient(create_fixture_app(data_dir=root, sample_root=root / "absent")):
                    self.assertTrue(ledger.is_file())
                if damage == "丢失":
                    ledger.unlink()
                else:
                    ledger.write_bytes(b"broken")
                model = KnowledgeFixtureModel()
                with patch("backend.wiki.main.ApplicationModel", return_value=model), TestClient(
                    create_fixture_app(data_dir=root, sample_root=root / "absent")
                ) as client:
                    path = "/api/v1/runs"
                    self.assertEqual(client.get(path).status_code, 200)
                    response = client.post(path, headers={"Idempotency-Key": "no-ledger"},
                                           files={"files": ("模拟.txt", "合成文本".encode())},
                                           data={"confirmed": "true"})
                    self.assertEqual(response.status_code, 500, response.text)
                    self.assertIn("账本不可用", response.text)
                    self.assertEqual(model.requests, [])
                    if damage == "丢失":
                        self.assertFalse(ledger.exists())

    def test_large_sparse_input_uses_soft_batch_limit_without_byte_rejection(self) -> None:
        from backend.wiki.domain.materials import SourceInput
        from backend.wiki.domain.preparation import prepare_document, prepare_batches
        from backend.wiki.runtime.build_graph import BuildGraph
        from backend.wiki.runtime.loop import ToolLoop

        text = ("公开事实\n" + "\n" * 240) * 3600
        doc = prepare_document("d1", SourceInput("短段落.txt", text.encode()))
        prepared = prepare_batches("v1", (doc,))
        self.assertGreater(len(prepared.batches), 1)
        self.assertLess(len(prepared.batches), 10)
        model = KnowledgeFixtureModel()
        BuildGraph(ToolLoop(model)).check_manifest(prepared)
        self.assertEqual(model.requests, [])

    def test_merged_pages_and_unresolved_issues_survive_restart(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            model = KnowledgeFixtureModel()
            with patch("backend.wiki.main.ApplicationModel", return_value=model), TestClient(
                create_fixture_app(data_dir=root, sample_root=root / "absent")
            ) as client:
                attachments = [("files", (src.display_name, src.zh_bytes)) for src in FIXTURE_SOURCES]
                receipt = client.post("/api/v1/runs", headers={"Idempotency-Key": "multi"},
                                      files=attachments, data={"confirmed": "true"})
                self.assertEqual(receipt.status_code, 202, receipt.text)
                url = "/api/v1/runs/" + receipt.json()["run_id"]
                client.get(url + "/events")
                detail = client.get(url).json()
                self.assertEqual(detail["run"]["status"], "ready", detail["report"])
                self.assertTrue(detail["report"]["issues"])
            with TestClient(create_fixture_app(data_dir=root, sample_root=root / "absent")) as client:
                pages = client.get(url + "/pages").json()
                self.assertTrue(any("星桥" in page["title"] for page in pages))
                self.assertTrue(client.get(url + "/gaps").json())
                for page in pages:
                    item = client.get(url + "/pages/" + page["page_id"]).json()
                    for cid in item["citations"]:
                        self.assertEqual(client.get(url + "/citations/" + cid).status_code, 200)

    def test_build_reload_citation_and_failed_rebuild(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory)
            transport = DemoTransport()
            model = ApplicationModel(api_key="synthetic-offline", transport=httpx.MockTransport(transport), efforts=_efforts)
            with patch("backend.wiki.main.ApplicationModel", return_value=model), TestClient(
                create_fixture_app(data_dir=root, sample_root=root / "absent")
            ) as client:
                path = "/api/v1/runs"
                form: dict[str, tuple[str | None, str | bytes]] = {
                    "confirmed": (None, "true"), "files": ("公告.txt", "青柠交易每股八美元。".encode())
                }
                with self.assertLogs("backend.wiki.runtime.build_graph", level="INFO") as logs:
                    receipt = client.post(path, headers={"Idempotency-Key": "first"}, files=form)
                    self.assertEqual(receipt.status_code, 202)
                    run = path + "/" + receipt.json()["run_id"]
                    events = client.get(run + "/events")
                self.assertFalse(transport.errors, transport.errors)
                extracts = transport.rounds["extractor"]
                others = transport.requests - extracts
                self.assertIn(f"网关报告 {others * 120 + extracts * 200}，估算及预留 {extracts * 65_536}",
                              "\n".join(logs.output))
                detail = client.get(run).json()
                self.assertEqual(detail["run"]["status"], "ready", detail.get("report"))
                self.assertEqual(transport.stage, 3)
                self.assertEqual(transport.requests, 13)
                self.assertEqual(transport.rounds, {"builder": 1, "extractor": 5, "analyzer": 4, "organizer": 3})
                self.assertEqual(events.status_code, 200)
                self.assertIn("ready", events.text)
                self.assertNotIn("青柠", events.text)
                self.assertEqual(detail["report"]["covered"], 1)
                checks = " ".join(detail["report"]["checks"])
                for label in ("自报归档 1 个", "整理者自报", "实际列入", "实派、回放"):
                    self.assertIn(label, checks)
                self.assertTrue(any(e["tool"] == "write_page" for e in detail["events"]))
                self.assertEqual([e["seq"] for e in detail["events"]], list(range(1, detail["last_seq"] + 1)))
                usage = detail["usage"]
                rows = {row["agent"]: row for row in usage["roles"]}
                self.assertEqual((rows["builder"]["input_tokens"], rows["builder"]["output_tokens"],
                                  rows["builder"]["reasoning_tokens"]), (101, 19, 7))
                self.assertEqual(rows["extractor"]["input_tokens"], 200 * extracts)
                self.assertIsNone(rows["extractor"]["output_tokens"])
                self.assertIsNone(rows["extractor"]["reasoning_tokens"])
                self.assertEqual(rows["extractor"]["estimated_tokens"], 65_536 * extracts)
                self.assertIsNone(usage["request_limit"])
                self.assertIsNone(usage["token_limit"])
                self.assertEqual(usage["time_limit_ms"], 210 * 60 * 1000)
                self.assertEqual(usage["cost_limit_micro_cny"], 20_000_000)
                self.assertEqual(usage["cost_used_micro_cny"], others * (101 * 2 + 19 * 8) + extracts * 200 * 2)
                self.assertEqual(usage["cost_reserved_micro_cny"], extracts * 65_536 * 8)
                self.assertEqual(rows["extractor"]["reported_requests"], 0)
                self.assertEqual(rows["resolver"]["requests"], 0)
                self.assertIsNone(rows["resolver"]["input_tokens"])
                self.assertEqual(sum(row["requests"] for row in rows.values()), transport.requests)
                tool_events = [e for e in detail["events"] if e["tool"]]
                sampled_tools = [e for e in tool_events if "usage" in e]
                self.assertEqual(len(sampled_tools), transport.requests - 1)
                self.assertEqual([e["batch_state"] for e in detail["events"] if "batch_state" in e],
                                 ["started", "succeeded", "started", "succeeded"])
                trace_path = root / "runs" / receipt.json()["run_id"] / "records" / "trace.jsonl"
                trace = trace_path.read_text(encoding="utf-8")
                for secret in ("不会保存的合成推理", "synthetic-offline", "reasoning_content", "Authorization"):
                    self.assertNotIn(secret, trace)
                records = [json.loads(line) for line in trace.splitlines()]
                self.assertEqual([item["seq"] for item in records], list(range(1, len(records) + 1)))
                self.assertEqual(sum(item["kind"] == "实际派发" for item in records), 4)
                self.assertEqual(sum(item["kind"] == "模型请求" for item in records), transport.requests)
                self.assertEqual(sum(item["kind"] == "阶段汇合" for item in records), 4)
                self.assertTrue(any(item["kind"] == "文件变更" and item["data"]["call_id"] for item in records))
                self.assertIn("青柠交易每股八美元。", trace)
                self.assertNotIn("不会保存的合成推理", events.text)
                sse = [json.loads(line.removeprefix("data: ")) for line in events.text.splitlines() if line.startswith("data: ")]
                self.assertEqual(sse, detail["events"])
                self.assertEqual(sse[-1]["usage"], usage)
                transport.invalid = True
                count = transport.requests
                bad = client.post(path, headers={"Idempotency-Key": "invalid"}, files=form).json()
                failed = path + "/" + bad["run_id"]
                self.assertIn("failed", client.get(failed + "/events").text)
                self.assertEqual(client.get(failed + "/pages").status_code, 409)
                failed_detail = client.get(failed).json()
                self.assertEqual(failed_detail["usage"]["roles"][0]["requests"], 1)
                self.assertEqual(failed_detail["usage"]["cost_used_micro_cny"],
                                 usage["cost_used_micro_cny"] + 101 * 2 + 19 * 8)
                self.assertEqual(failed_detail["usage"]["cost_reserved_micro_cny"], extracts * 65_536 * 8)
                self.assertEqual(failed_detail["events"][-1]["usage"], failed_detail["usage"])
                self.assertEqual(transport.requests, count + 1)
                self.assertFalse(transport.errors, transport.errors)
            with TestClient(create_fixture_app(data_dir=root, sample_root=root / "absent")) as reopened:
                reopened_detail = reopened.get(run).json()
                self.assertEqual(reopened_detail["usage"], usage)
                self.assertEqual(reopened_detail["events"], detail["events"])
                self.assertEqual(reopened.get(failed).json()["usage"], failed_detail["usage"])
                pages = reopened.get(run + "/pages", params={"q": "青柠交易"}).json()
                page_id = next(p["page_id"] for p in pages if p["title"] == "青柠交易")
                page = reopened.get(run + "/pages/" + page_id).json()
                citation = reopened.get(run + "/citations/" + page["citations"][0]).json()
                self.assertEqual(citation["zh"]["excerpt"], "青柠交易每股八美元。")
                self.assertIsNone(citation["original"])

    def test_cancel_midstream_preserves_reserved_usage_and_terminal_sse(self) -> None:
        entered = Event()
        transport = DemoTransport()

        class InterruptedStream(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                packet = {"model": MODEL, "choices": [], "usage": {"prompt_tokens": 777}}
                yield f"data: {json.dumps(packet)}\n\n".encode()
                await asyncio.sleep(0.01)
                entered.set()
                await asyncio.Event().wait()

        async def handle(request: httpx.Request) -> httpx.Response:
            if "tools" not in json.loads(request.content):
                return transport(request)
            return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=InterruptedStream())

        with TemporaryDirectory() as directory:
            root = Path(directory)
            model = ApplicationModel(api_key="synthetic-offline", transport=httpx.MockTransport(handle), efforts=_efforts)
            with patch("backend.wiki.main.ApplicationModel", return_value=model), TestClient(
                create_fixture_app(data_dir=root, sample_root=root / "absent")
            ) as client:
                receipt = client.post("/api/v1/runs", headers={"Idempotency-Key": "stop"},
                                      files={"files": ("公告.txt", "青柠交易每股八美元。".encode())},
                                      data={"confirmed": "true"})
                self.assertEqual(receipt.status_code, 202, receipt.text)
                url = "/api/v1/runs/" + receipt.json()["run_id"]
                self.assertTrue(entered.wait(30), "合成模型流未进入等待")
                active = client.get(url).json()
                self.assertEqual(active["usage"]["roles"][0]["requests"], 1)
                run_id = receipt.json()["run_id"]
                events_path = root / "runs" / run_id / "events.jsonl"
                recorded = [json.loads(line) for line in events_path.read_text(encoding="utf-8").splitlines()]
                corrupt_usage = {**active["usage"], "unknown": "不能回显的合成字段"}
                recorded[-1]["usage"] = corrupt_usage
                events_path.write_text("".join(json.dumps(item) + "\n" for item in recorded), encoding="utf-8")
                database = sqlite3.connect(root / "knowledge.sqlite")
                try:
                    with database:
                        database.execute("UPDATE build_usage SET snapshot_json=? WHERE run_id=?",
                                         (json.dumps(corrupt_usage), run_id))
                finally:
                    database.close()
                degraded = client.get(url).json()
                self.assertIsNone(degraded["usage"])
                self.assertNotIn("usage", degraded["events"][-1])
                self.assertEqual(degraded["last_seq"], active["last_seq"])
                self.assertEqual(client.post(url + "/cancel", headers={"Idempotency-Key": "cancel"}).status_code, 202)
                suffix = client.get(url + "/events", headers={"Last-Event-ID": str(active["last_seq"])}).text
                final = client.get(url).json()
                planner, extractor, *_ = final["usage"]["roles"]
                self.assertEqual(final["run"]["status"], "cancelled")
                self.assertEqual(planner["reported_requests"], 1)
                self.assertEqual(extractor["requests"], 1)
                self.assertEqual(extractor["reported_requests"], 0)
                self.assertIsNone(extractor["input_tokens"])
                self.assertIsNone(extractor["output_tokens"])
                self.assertGreater(extractor["estimated_tokens"], 65_536)
                self.assertEqual(final["usage"]["cost_reserved_micro_cny"], 1_000_000 * 2 + 65_536 * 8)
                self.assertGreater(extractor["elapsed_ms"], 0)
                self.assertGreaterEqual(final["usage"]["elapsed_ms"], extractor["elapsed_ms"])
                sse = [json.loads(line.removeprefix("data: ")) for line in suffix.splitlines() if line.startswith("data: ")]
                self.assertEqual(sse, final["events"][active["last_seq"]:])
                self.assertEqual(sse[-1]["usage"], final["usage"])
            with TestClient(create_fixture_app(data_dir=root, sample_root=root / "absent")) as reopened:
                recovered = reopened.get(url).json()
                self.assertEqual(recovered["usage"], final["usage"])
                self.assertEqual(recovered["report"], final["report"])
                self.assertNotIn("usage", recovered["events"][active["last_seq"] - 1])
