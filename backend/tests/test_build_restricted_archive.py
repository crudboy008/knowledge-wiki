"""专用构建档案、传输边界和解疑分流的离线合成验证。"""

import json
import tempfile
import unittest
from collections.abc import AsyncIterator
from hashlib import sha256
from pathlib import Path
from typing import Any
from unittest.mock import patch

import httpx

from backend.tests.test_private_web import _cli, _high, _response
from backend.tests.test_runtime import FilesFixture, ScriptedModel
from backend.wiki.application.build_records import attempt_scope, recording
from backend.wiki.application.build_ports import StageTask
from backend.wiki.infrastructure import build_records
from backend.wiki.infrastructure.build_records import LocalRecords
from backend.wiki.runtime.archive import ArchiveFailure, restricted
from backend.wiki.runtime.gateway import ApplicationModel
from backend.wiki.runtime.limits import BuildLimits, BuildMeter, build_scope
from backend.wiki.runtime.loop import BuildToolFailure, ToolLoop
from backend.wiki.runtime.files import RuntimeContext
from backend.wiki.runtime.protocol import MODEL, ModelReply, RuntimeFailure, ToolCall
from scripts import bank_channel as bank


class RestrictedArchiveTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.files = FilesFixture(str(self.root))
        self.records = LocalRecords(self.root)
        self.meter = BuildMeter(BuildLimits())

    def read(self, kind: str) -> list[tuple[dict[str, Any], dict[str, Any]]]:
        rows = []
        index = self.root / build_records.RESTRICTED_INDEX
        for line in index.read_bytes().splitlines():
            item = json.loads(line)
            if item["kind"] == kind:
                ref = item["content"]
                if "offset" in ref:
                    content = json.dumps(item["inline"], ensure_ascii=False, separators=(",", ":")).encode()
                    self.assertEqual(build_records.read_restricted_content(self.root, ref), item["inline"])
                else:
                    content = (self.root / build_records.RESTRICTED_CONTENT / f'{ref["sha256"]}.json').read_bytes()
                self.assertEqual((len(content), sha256(content).hexdigest()), (ref["bytes"], ref["sha256"]))
                rows.append((item, json.loads(content)))
        return rows

    @staticmethod
    async def generate(send: httpx.MockTransport) -> str:
        model = ApplicationModel(stream=True, transport=send, api_key="synthetic-unused-key", efforts=_high)
        result = await ToolLoop(model).generate(RuntimeContext("builder", "v1", True),
                                                system="合成指令", task="合成规划")
        return result.text

    async def test_wire_bytes_match_independent_gateway_and_cross_frame_secrets_are_absent(self) -> None:
        seen: list[bytes] = []
        body: list[dict[str, Any]] = [
            {"choices": [{"delta": {"role": "assistant", "reasoning_content": "合成私有推理", "reasoning": "替代私有字段"}}]},
            {"choices": [{"delta": {"content": "合成正文 Bear"}}]},
            {"choices": [{"delta": {"content": "er test-secret-xy"}}]},
            {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        ]
        frames = [json.dumps(dict(frame, model=MODEL), ensure_ascii=False) for frame in body]
        payload = "".join(f"data: {frame}\n\n" for frame in (*frames, "[DONE]")).encode()

        async def receive(request: httpx.Request) -> httpx.Response:
            seen.append(request.content)
            trace = (self.root / "records/trace.jsonl").read_text(encoding="utf-8")
            self.assertIn("进入发送", trace)
            return httpx.Response(200, content=payload)

        with recording(self.records), attempt_scope(None), build_scope(self.meter):
            await self.generate(httpx.MockTransport(receive))
        self.assertEqual(len(seen), 1)
        request, wire = self.read("拟交传输报文")[0]
        self.assertEqual(wire["serialized"].encode(), seen[0])
        response, stream = self.read("网关接收片段")[0]
        self.assertEqual(request["data"]["request_key"], response["data"]["request_key"])
        self.assertEqual(stream["frames"][-2]["data"], frames[-1])
        self.assertEqual(stream["frames"][-1]["data"], "[DONE]")
        self.assertTrue(stream["complete"])
        self.assertTrue(stream["frames"][2]["excluded"])
        raw = b"\n".join(path.read_bytes() for path in (self.root / "records").rglob("*.json"))
        self.assertNotIn("替代私有字段".encode(), raw)
        self.assertNotIn("合成私有推理".encode(), raw)
        self.assertNotIn(b"test-secret-xy", raw)
        self.assertNotIn(b"synthetic-unused-key", raw)
        self.assertIn("合成正文".encode(), raw)

    async def test_restricted_rejections_keep_each_raw_call_and_the_final_reply(self) -> None:
        # 合成读写对照的夹具拒绝未知路径和未获准的工具。末轮预算不应抹掉原调用。
        arguments = ('{"scope":"wiki","target":"p1","start":1,"end":9}', '{"scope":"wiki","target":"p1","start":1,"end":10}')
        cross_library = '{"file_path":"../other-library/secret.md","new_string":"未授权库的候选正文"}'
        model = ScriptedModel(ModelReply(calls=(
            *(ToolCall("same", "read_lines", raw) for raw in arguments), ToolCall("foreign", "read_lines", cross_library),
        )))
        stage = StageTask("resolver", "合成解疑", None, 1)
        with recording(self.records), attempt_scope(stage), build_scope(self.meter):
            with self.assertRaises(BuildToolFailure):
                await ToolLoop(model).run_tools(self.files.tools("resolver"), system="合成系统", task="合成解疑")
        event, output = self.read("模型响应拼接")[0]
        self.assertEqual(event["data"]["agent"], "resolver")
        calls = output["message"]["tool_calls"]
        self.assertEqual([item["id"] for item in calls], ["same", "same", "foreign"])
        self.assertEqual([item["function"]["arguments"] for item in calls[:2]], list(arguments))
        self.assertNotIn("other-library", calls[2]["function"]["arguments"])
        self.assertNotIn("未授权库的候选正文", calls[2]["function"]["arguments"])
        rejected, detail = self.read("整轮拒绝")[0]
        self.assertEqual(rejected["data"]["position"], 2)
        self.assertFalse(detail["executed"])
        self.assertFalse(self.read("工具回填"))
        self.assertEqual(len(model.requests), 1)

    async def test_reopen_archive_keeps_verified_prefix_and_detects_old_and_incomplete_versions(self) -> None:
        with recording(self.records):
            restricted("合成事件", source="合成正文")
        initial = build_records.read_restricted_archive(self.root, expected_version=2)
        self.assertEqual((initial.status, len(initial.items)), ("ready", 1))
        index = self.root / build_records.RESTRICTED_INDEX
        with index.open("ab") as file:
            file.write(b'{"seq":2')
        reread = build_records.read_restricted_archive(self.root, expected_version=2)
        self.assertEqual((reread.status, reread.items), ("incomplete", initial.items))
        legacy = self.root / "legacy"
        legacy.mkdir()
        self.assertEqual(build_records.read_restricted_archive(legacy).status, "legacy")
        self.assertEqual(build_records.read_restricted_archive(legacy, expected_version=2).status, "incomplete")
        self.assertEqual(list(legacy.iterdir()), [])

    async def test_before_send_archive_gap_leaves_zero_gateway_requests(self) -> None:
        async def receive(_: httpx.Request) -> httpx.Response:
            self.fail("写入实发报文失败后不应调用传输")

        def sink(kind: str, details: dict[str, object]) -> None:
            if details.get("action") == "拟交传输报文":
                raise OSError("模拟磁盘故障")
            self.records(kind, details)

        with recording(sink), build_scope(self.meter), self.assertRaises(ArchiveFailure):
            await self.generate(httpx.MockTransport(receive))
        self.assertEqual(self.meter.requests, 0)
        self.assertFalse((self.root / "records/trace.jsonl").exists())
        self.assertFalse(self.read("网关传输终态")[0][1]["handed_to_transport"])

    async def test_receipt_archive_gap_settles_usage_then_stops_without_resend(self) -> None:
        sent = 0

        async def receive(_: httpx.Request) -> httpx.Response:
            nonlocal sent
            sent += 1
            return _response(101)

        def sink(kind: str, details: dict[str, object]) -> None:
            if details.get("action") == "网关接收片段":
                raise OSError("模拟磁盘故障")
            self.records(kind, details)

        with recording(sink), build_scope(self.meter), self.assertRaises(ArchiveFailure):
            await self.generate(httpx.MockTransport(receive))
        self.assertEqual((sent, self.meter.requests, self.meter.reported), (1, 1, 11))
        self.assertTrue(self.read("网关传输终态")[0][1]["handed_to_transport"])
        self.assertFalse(self.read("模型响应拼接"))

    async def test_interrupted_stream_retains_complete_events_without_treating_tail_as_reply(self) -> None:
        frame = json.dumps({"model": MODEL, "choices": [{"delta": {"role": "assistant", "content": "合成前段"}}]},
                           ensure_ascii=False)

        class BrokenStream(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield f"data: {frame}\n\n".encode()
                yield b'data: {"choices":[{"delta":{"reasoning_content":"unclosed-secret'
                raise httpx.ReadError("模拟断流")

        async def receive(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=BrokenStream())

        with recording(self.records), build_scope(self.meter), self.assertRaises(RuntimeFailure):
            await self.generate(httpx.MockTransport(receive))
        received = self.read("网关接收片段")[0][1]
        self.assertFalse(received["complete"])
        self.assertGreater(received["unfinished_bytes"], 0)
        self.assertEqual(received["frames"], [{"position": 1, "data": frame}])
        self.assertFalse(self.read("模型响应拼接"))
        self.assertEqual(self.meter.requests, 1)

    async def test_confirmed_resolver_loop_is_role_failure_with_zero_metering(self) -> None:
        proxy_log = self.root / "proxy.jsonl"
        proxy_log.touch()
        audit = self.root / "audit"
        audit.mkdir()
        self.enterContext(patch.object(bank, "LOG", proxy_log))
        self.enterContext(patch.object(bank, "audit_provider", return_value=b"synthetic-provider"))
        self.enterContext(patch.object(bank, "cli", side_effect=_cli))
        channel = bank.PrivateWebChannel(audit)
        channel._efforts = _high
        sent = 0

        async def receive(request: httpx.Request) -> httpx.Response:
            nonlocal sent
            sent += 1
            bank.append(proxy_log, {
                "native_session": request.headers["x-opencode-session"], "route_id": 71, "status": 200,
                "req": MODEL, "model": MODEL, "provider": "magpie", "rejected": True,
                "in": 0, "out": 0,
                "err": "tool loop: the same tool call got the same result 9 turns in a row (read {}); "
                       "answered by magpie, sent nowhere",
            })
            return _response(71, local=True)

        channel._transport = httpx.MockTransport(receive)
        with recording(self.records), build_scope(self.meter):
            with self.assertRaises(BuildToolFailure) as raised:
                await ToolLoop(channel, general_materials=True, private_build=True).run_tools(
                    self.files.tools("resolver"), system="合成系统", task="合成解疑")
        self.assertEqual(raised.exception.code, "NO_PROGRESS")
        self.assertEqual(sent, 1)
        self.assertFalse(channel.stop_file.exists() or channel.request_slots.held)
        self.assertEqual(self.read("渠道确认回执")[0][1]["state"], "代理本机拒绝，未外发")
        trace = [json.loads(line) for line in (self.root / "records/trace.jsonl").read_bytes().splitlines()]
        charges = [row["data"] for row in trace if row["kind"] == "回执计量"]
        self.assertEqual([(row["input_tokens"], row["output_tokens"]) for row in charges], [(0, 0)])
