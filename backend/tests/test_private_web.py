"""仅使用合成资料、模拟回执和应用内传输的专用网页验证。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import subprocess
import sys
import tempfile
import unittest
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from threading import Event
from time import monotonic
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

from backend.tests.test_public_build import _Model
from backend.tests.test_question_handoff import _DraftModel
from backend.wiki import main
from backend.wiki.application.build_ports import GraphResult
from backend.wiki.application.chat_service import ChatService
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import PreparedRun
from backend.wiki.infrastructure.trace_reader import TraceReader
from backend.wiki.model_route import BANK_MODEL
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime import build_graph, inquiry, limits
from backend.wiki.runtime.batch_input import batch_prompt
from backend.wiki.runtime.files import RuntimeContext
from backend.wiki.runtime.gateway import ConfirmedLocalToolLoop
from backend.wiki.runtime.knowledge_pages import initial_pages
from backend.wiki.runtime.limits import BuildLimitReached, BuildLimits, BuildMeter, build_scope
from backend.wiki.runtime.loop import Budget, ToolLoop, _Control
from backend.wiki.runtime.prompts.knowledge import SCHEMA, SYSTEM, general_prompt
from backend.wiki.runtime.protocol import JsonObject, ModelReply, ModelRequest, RejectedModelReply, Role, RuntimeFailure
from scripts import bank_channel as bank


def _no_cli(*args: str) -> str:
    raise AssertionError(args)


def _response(number: int, *, include_id: bool = True, local: bool = False,
              effort: str | None = None) -> httpx.Response:
    frames = (
        {"choices": [{"delta": {"role": "assistant", "content": "合成回复"}, "finish_reason": None}]},
        {"choices": [{"delta": {}, "finish_reason": "stop"}]},
        {"choices": [], "usage": {"prompt_tokens": 0 if local else 8, "completion_tokens": 0 if local else 3}},
    )
    identity = {"id": f"local-magpie-{number}" if local else str(number)} if include_id else {}
    metadata = {**identity, **({"reasoning_effort": effort} if effort is not None else {})}
    payload = "".join(f"data: {json.dumps(dict(frame, model=BANK_MODEL, **metadata))}\n\n"
                      for frame in frames)
    return httpx.Response(200, content=(payload + "data: [DONE]\n\n").encode("ascii"))


def _record(log: Path, request: httpx.Request, number: int, *, handed_on: bool = False,
            interrupted: bool = False, effort: str | None = "high") -> None:
    bank.append(log, {
        "route_id": number, "native_session": request.headers["x-opencode-session"],
        "ep": "/v1/chat/completions", "providerKeyId": "synthetic-provider",
        "response_id": str(number), "status": 499 if interrupted else 200, "provider": "opencode-go", "host": "opencode.ai",
        "req": BANK_MODEL, "model": bank.SHORT, "served": bank.SHORT,
        **({"effort": effort} if effort is not None else {}),
        "in": 8, "out": 3, "swapped": False, "handed_on": handed_on,
        **({"err_type": "agent_canceled", "upstream_status": 200, "ttft_ms": 1261} if interrupted else {}),
    })


class PrivateWebStartupTests(unittest.TestCase):
    def setUp(self) -> None:
        self.sandbox = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.root = PrivateWebRoot(self.sandbox / "运行", batch_chars=6000, trace_max_gib=12)
        self.log = self.sandbox / "合成代理记录.jsonl"
        self.log.touch()
        self.enterContext(patch.object(bank, "LOG", self.log))
        self.enterContext(patch.object(bank, "audit_provider", return_value=b"synthetic-provider"))
        self.cli = self.enterContext(patch.object(bank, "cli", side_effect=_no_cli))

    def test_app_accepts_markdown_without_loading_gateway_channel(self) -> None:
        funds = self.enterContext(patch("backend.tests.test_one_entry._open_fixture_funds", side_effect=AssertionError("费用账本混入")))

        self.enterContext(patch.object(bank, "PrivateWebChannel", side_effect=AssertionError("构造旧网关渠道")))
        self.enterContext(patch.object(main, "load_builtin_samples", side_effect=AssertionError("读取样例")))
        self.enterContext(patch.object(main, "load_archives", side_effect=AssertionError("读取旧档")))
        started = Event()

        async def fail(_: PreparedRun, *others: object, **options: object) -> GraphResult:
            started.set()
            return GraphResult("failed")

        build = self.enterContext(patch.object(build_graph.BuildGraph, "run", side_effect=fail))
        graph = self.enterContext(patch.object(main, "BuildGraph", wraps=build_graph.BuildGraph))
        intake = self.enterContext(patch.object(main, "MaterialIntake", wraps=MaterialIntake))
        trace = self.enterContext(patch.object(main, "TraceReader", wraps=TraceReader))
        chat = self.enterContext(patch.object(main, "ChatService", wraps=ChatService))
        with TestClient(main.create_app(private_web=self.root), base_url="http://127.0.0.1") as client:
            for endpoint in ("samples", "archives", "runs"):
                self.assertEqual(client.get(f"/api/v1/{endpoint}").json(), [])
            self.assertEqual(client.get("/api/v1/samples", headers={"host": "other.invalid"}).status_code, 400)
            acceptance = client.post("/api/v1/runs", headers={"Idempotency-Key": "synthetic-acceptance"}, data={
                "confirmed": "true", "version_name": "合成资料",
            }, files=[
                ("files", ("合成甲.md", "# 甲\n这是一条合成事实。".encode(), "text/markdown")),
                ("files", ("合成乙.md", "# 乙\n这也是一条合成事实。".encode(), "text/markdown")),
            ])
            self.assertEqual(acceptance.status_code, 202, acceptance.text)
            self.assertTrue(started.wait(10), client.get("/api/v1/runs").json())
        funds.assert_not_called()
        self.cli.assert_not_called()
        self.assertTrue((self.root.data / "knowledge.sqlite").is_file())
        self.assertFalse((self.root.data / "build-funds.sqlite").exists())
        charge_limits = graph.call_args.kwargs["limits"]
        self.assertEqual(charge_limits, BuildLimits(seconds=75_600, requests=25_000))
        self.assertTrue(graph.call_args.kwargs["subscription_metered"])
        self.assertEqual(intake.call_args.kwargs["batch_chars"], 6000)
        self.assertEqual(trace.call_args.kwargs["max_file_bytes"], 12 * 1024**3)
        self.assertTrue(chat.call_args.kwargs["live_retrieval"])
        invocation = build.await_args
        assert invocation is not None
        self.assertEqual(len(invocation.args[0].documents), 2)

    def test_resume_skips_completed_extraction_via_private_web(self) -> None:
        self._resume_after_interrupt(cancel=False)

    def test_old_cancelled_extraction_rejects_external_gateway_proof(self) -> None:
        self._resume_after_interrupt(cancel=True)

    def _resume_after_interrupt(self, *, cancel: bool) -> None:
        from backend.wiki.runtime.protocol import ToolCall
        calls: list[tuple[str, str]] = []
        broken = True

        class Offline(_Model):
            async def receive(inner, request: ModelRequest) -> AsyncIterator[ModelReply]:
                batch = json.loads(str(request.messages[1]["content"])).get("原文目录", "")
                calls.append((request.role, batch))
                if batch.endswith("b0002/"):
                    if broken:
                        if cancel:
                            await asyncio.sleep(90)
                        from backend.wiki.runtime.archive import current_request, record_transport
                        physical = current_request.get()
                        assert physical is not None
                        record_transport("渠道确认回执", state="上游终态已核实", channel_request=physical.request_key,
                                         receipt={"route_id": len(calls), "status": 503, "in": 0, "out": 0})
                        raise RuntimeFailure("UPSTREAM_ERROR")
                    i = sum(m["role"] == "tool" for m in request.messages)
                    steps = [
                        ("read", {"file_path": "wiki/_schema.md"}),
                        ("read", {"file_path": batch + "d0002.txt"}),
                        ("finish", {"result": {"documents_filed": ["d0002.txt"]} if request.role == "extractor" else {}}),
                    ]
                    name, args = steps[i]
                    yield ModelReply(calls=(ToolCall(f"second-{i}", name, json.dumps(args)),))
                    return
                async for reply in super().receive(request):
                    yield reply

        root = replace(self.root, batch_chars=10)
        with patch.object(main, "ApplicationModel", return_value=Offline("ordinary")), TestClient(
            main.create_app(private_web=root), base_url="http://127.0.0.1",
        ) as client:
            def submit(key: str, source: str = "") -> str:
                data = {"confirmed": "true"}
                response = client.post("/api/v1/runs", headers={"Idempotency-Key": key}, data=data,
                                       files={"resume_run_id": (None, source)} if source else [
                                           ("files", (f"{i}.md", f"星桥已实施登记{i}。".encode(), "text/markdown"))
                                           for i in (1, 2)])
                self.assertEqual(response.status_code, 202, response.text)
                url = "/api/v1/runs/" + response.json()["run_id"]
                if cancel and not source:
                    deadline = monotonic() + 60
                    path = root.data / "runs" / response.json()["run_id"] / "events.jsonl"
                    while not path.exists() or b'"succeeded"' not in path.read_bytes():
                        self.assertLess(monotonic(), deadline)
                        Event().wait(0.1)
                    self.assertEqual(client.post(url + "/cancel", headers={"Idempotency-Key": "stop-test"}).status_code, 202)
                self.assertEqual(client.get(url + "/events").status_code, 200)
                return str(response.json()["run_id"])

            previous = submit("synthetic-interrupted")
            before = client.get("/api/v1/runs/" + previous).json()
            self.assertEqual(before["run"]["status"], "cancelled" if cancel else "failed", calls)
            if not cancel:
                self.assertEqual(calls.count(("extractor", "batches/b0002/")), 3, calls)
            self.assertIn(("extractor", "batches/b0001/"), calls)
            calls.clear()
            broken = False
            invalid_forms: list[dict[str, tuple[None, str] | tuple[str, bytes, str]]] = [
                {"resume_run_id": (None, "../bad")},
                {"resume_run_id": (None, previous), "files": ("new.md", b"abc", "text/markdown")},
            ]
            for bad in invalid_forms:
                response = client.post("/api/v1/runs", files=bad, data={"confirmed": "true"},
                                       headers={"Idempotency-Key": "mixed-" + str(len(bad))})
                self.assertEqual(response.status_code, 422)
            if cancel:
                # 原请求可能已送达。旧运行只认本库证据，网页不会复核另存的代理终态。
                denied = client.post("/api/v1/runs", files={"resume_run_id": (None, previous)},
                                     data={"confirmed": "true"}, headers={"Idempotency-Key": "still-pending"})
                self.assertEqual(denied.status_code, 409, denied.text)
                self.assertEqual(calls, [])
                trace = root.data / "runs" / previous / "records" / "trace.jsonl"
                events = [json.loads(raw) for raw in trace.read_bytes().splitlines()]
                charge, = (e["data"]["charge_id"] for e in events
                           if e["kind"] == "传输结束" and not e["data"]["complete"])
                key, = (e["data"]["request_key"] for e in events
                        if e["kind"] == "进入发送" and e["data"]["charge_id"] == charge)
                late = {"编号": key, "route_id": 702, "status": 499, "已核实终态": True}
                (root.audit / "代理终态.jsonl").write_bytes(json.dumps(late, ensure_ascii=False).encode() + b"\n")
            if cancel:
                denied = client.post("/api/v1/runs", files={"resume_run_id": (None, previous)},
                                     data={"confirmed": "true"}, headers={"Idempotency-Key": "still-pending-new"})
                self.assertEqual(denied.status_code, 409, denied.text)
                self.assertEqual(calls, [])
                return
            else:
                headers = {"X-Library-Id": "default"}
                preview = client.get(f"/api/v1/runs/{previous}/resume-preview", headers=headers).json()
                self.assertTrue(preview["eligible"], preview)
                self.assertEqual(preview["reused_batches"], 1)
                self.assertFalse(preview["planning_required"])
                response = client.post("/api/v1/runs", headers={**headers, "Idempotency-Key": "synthetic-continue"},
                                       files={"resume_run_id": (None, previous)},
                                       data={"confirmed": "true", "resume_stage": "extractor",
                                             "preview_digest": preview["preview_digest"]})
                self.assertEqual(response.status_code, 202, response.text)
                resumed = response.json()["run_id"]
                self.assertEqual(client.get(f"/api/v1/runs/{resumed}/events").status_code, 200)
                bypass = client.post("/api/v1/runs", files={"resume_run_id": (None, previous)},
                                     data={"confirmed": "true"}, headers={"Idempotency-Key": "old-entry"})
                self.assertEqual(bypass.status_code, 409)
            self.assertNotEqual(previous, resumed)
            self.assertEqual(client.get("/api/v1/runs/" + previous).json()["run"], before["run"])
            detail = client.get("/api/v1/runs/" + resumed).json()
            self.assertEqual(detail["run"]["status"], "ready", detail["report"])
            self.assertNotIn(("builder", ""), calls)
            self.assertNotIn(("extractor", "batches/b0001/"), calls)
            self.assertIn(("extractor", "batches/b0002/"), calls, detail["report"])
            for i in (1, 2):
                self.assertIn(("analyzer", f"batches/b000{i}/"), calls, detail["report"])

    def test_web_upload_runs_current_draft_tools_without_gateway_receipts(self) -> None:
        """使用模型替身验证网页的草稿工具和发布。"""
        calls: list[str] = []

        class Draft(_DraftModel):
            async def receive(inner, request: ModelRequest) -> AsyncIterator[ModelReply]:
                calls.append(request.role)
                receive = _Model.receive if request.role == "builder" else _DraftModel.receive
                async for reply in receive(inner, request):
                    yield reply

        model = Draft("delete")
        with patch.object(main, "ApplicationModel", return_value=model), TestClient(
            main.create_app(private_web=self.root), base_url="http://127.0.0.1",
        ) as client:
            accepted = client.post("/api/v1/runs", headers={"Idempotency-Key": "synthetic-draft"},
                                   files={"files": ("合成材料.md", "星桥已实施登记。".encode(), "text/markdown")},
                                   data={"confirmed": "true"})
            self.assertEqual(accepted.status_code, 202, accepted.text)
            run_id = accepted.json()["run_id"]
            url = "/api/v1/runs/" + run_id
            self.assertEqual(client.get(url + "/events").status_code, 200)
            detail = client.get(url).json()
            self.assertEqual(detail["run"]["status"], "ready", detail["report"])
            self.assertEqual(client.get(url + "/citations/d0001-c0001").status_code, 200)
        self.assertEqual(calls.count("builder"), 1)
        self.assertNotIn("resolver", calls)
        self.assertFalse(detail["report"]["issues"])
        self.assertEqual([tool for role, tool in model.commands if role == "extractor"][-6:],
                         ["write", "edit", "write", "edit", "edit", "finish"])
        archive = self.root.data / "runs" / run_id / "records/trace.jsonl"
        rows = [json.loads(line) for line in archive.read_bytes().splitlines()]
        changes = [row["data"] for row in rows if row["kind"] == "疑问草稿变更"]
        self.assertEqual([item["operation"] for item in changes], ["创建", "修订", "删除"])
        self.assertEqual([item["after"] for item in changes], ["误写的疑问？", "更正后待撤销？", None])
        self.assertEqual(changes[1]["after_sha256"], changes[2]["before_sha256"])
        self.assertFalse((self.root.audit / "停止.json").exists())
        self.assertFalse((self.root.audit / "模型回执.jsonl").exists())

    def test_same_application_assets_exclude_evaluation_files_in_private_mode(self) -> None:
        assets = self.sandbox / "assets"
        (assets / "evaluation").mkdir(parents=True)
        (assets / "evaluation/catalog.json").write_text("{}", encoding="utf-8")
        (assets / "index-fixture.js").write_text("/* 合成页面 */", encoding="utf-8")
        with patch.object(main, "ASSETS_DIR", assets), TestClient(
            main.create_app(private_web=self.root), base_url="http://127.0.0.1",
        ) as client:
            self.assertEqual(client.get("/assets/index-fixture.js").status_code, 200)
            self.assertEqual(client.get("/assets/evaluation/catalog.json").status_code, 404)
            self.assertEqual(client.get("/assets/EVALUATION/catalog.json").status_code, 404)

    def test_unsafe_or_mixed_roots_are_rejected_before_channel_access(self) -> None:
        old_root = self.sandbox / "旧目录"
        old_root.mkdir()
        (old_root / "合成旧库").touch()
        with self.assertRaisesRegex(ValueError, "空目录"):
            with PrivateWebRoot(old_root).hold(main.PROJECT_DIR):
                self.fail("旧目录被误认领")
        with self.assertRaisesRegex(ValueError, "项目目录之外"):
            with PrivateWebRoot(main.PROJECT_DIR / "data").hold(main.PROJECT_DIR):
                self.fail("项目目录被误认领")
        redirected = self.sandbox / ".." / self.sandbox.name / "新目录"
        with self.assertRaisesRegex(ValueError, "路径重定向"):
            with PrivateWebRoot(redirected).hold(main.PROJECT_DIR):
                self.fail("重定向被误认领")
        self.assertEqual({entry.name for entry in old_root.iterdir()}, {"合成旧库"})
        self.cli.assert_not_called()

    def test_root_lock_releases_and_empty_samples_remain_mandatory(self) -> None:
        with self.root.hold(main.PROJECT_DIR):
            with self.assertRaisesRegex(ValueError, "已有运行进程"):
                with self.root.hold(main.PROJECT_DIR):
                    self.fail("第二个进程取得同一根目录")
        with self.root.hold(main.PROJECT_DIR):
            (self.root.samples / "合成旧样例.md").touch()
        with self.assertRaisesRegex(ValueError, "必须始终为空"):
            with self.root.hold(main.PROJECT_DIR):
                self.fail("旧样例被允许使用")
        self.cli.assert_not_called()

    def test_second_process_cannot_enter_the_same_data_root(self) -> None:
        child = (
            "import sys; from pathlib import Path; from backend.wiki.private_web import PrivateWebRoot; "
            "from backend.wiki.model_route import ROOT; "
            "\nwith PrivateWebRoot(Path(sys.argv[1])).hold(ROOT):\n    pass"
        )
        with self.root.hold(main.PROJECT_DIR):
            result = subprocess.run([sys.executable, "-B", "-c", child, str(self.root.root)],
                                    capture_output=True, encoding="utf-8", timeout=10,
                                    env={**os.environ, "PYTHONIOENCODING": "utf-8"})
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("此专用网页数据根已有运行进程", result.stderr)
        self.cli.assert_not_called()

    def test_blocks_hardlinks_in_initialized_data_root(self) -> None:
        outside = self.sandbox / "合成外置"
        outside.touch()
        with self.root.hold(main.PROJECT_DIR):
            os.link(outside, self.root.data / "knowledge.sqlite")
        with self.assertRaises(RuntimeFailure) as forbidden:
            with self.root.hold(main.PROJECT_DIR):
                self.fail("外置硬链接被接受")
        self.assertEqual(forbidden.exception.code, "FORBIDDEN")
        self.cli.assert_not_called()

    def test_startup_only_checks_route_and_model_without_effort_or_quota_cli(self) -> None:
        with TestClient(main.create_app(private_web=self.root), base_url="http://127.0.0.1"):
            self.assertTrue((self.root.data / "knowledge.sqlite").exists())
        self.cli.assert_not_called()
        self.assertFalse((self.root.audit / "订阅额度.jsonl").exists())

    def test_refuses_bank_mode_continuation_and_default_mode_injection(self) -> None:
        with patch.object(main, "BANK_EVAL", True), self.assertRaisesRegex(ValueError, "禁止混用评测"):
            main.create_app(private_web=self.root)
        with patch.dict(os.environ, {"WIKI_BANK_EVAL": "1"}), self.assertRaisesRegex(ValueError, "禁止混用评测"):
            main.create_app(private_web=self.root)
        with self.assertRaisesRegex(ValueError, "禁止混用评测"):
            main.create_app(private_web=self.root, retry_from=self.sandbox / "合成旧运行")
        with self.root.hold(main.PROJECT_DIR):
            model = bank.PrivateWebChannel(self.root.audit)
            with self.assertRaisesRegex(ValueError, "银行评测须使用"):
                with TestClient(main.create_app(data_dir=self.sandbox / "普通入口", bank_channel=model)):
                    self.fail("普通入口误用了订阅模式")
        self.assertFalse((self.sandbox / "普通入口").exists())

    def test_private_startup_does_not_consult_old_gateway_files_or_channel(self) -> None:
        with self.root.hold(main.PROJECT_DIR):
            (self.root.audit / "停止.json").write_text("无效旧状态", encoding="utf-8")
            (self.root.audit / "代理终态.jsonl").write_bytes(b"invalid legacy data")
        app = main.create_app(private_web=self.root)
        with patch.object(bank, "PrivateWebChannel", side_effect=AssertionError("构造旧网关渠道")), TestClient(
            app, base_url="http://127.0.0.1",
        ) as client:
            self.assertEqual(client.get("/api/v1/runs").status_code, 200)
            self.assertIsNotNone(app.state.destination_digest)
        self.cli.assert_not_called()


class PrivateWebModelTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.log = root / "合成代理记录.jsonl"
        self.log.touch()
        audit = root / "audit"
        audit.mkdir()
        self.enterContext(patch.object(bank, "LOG", self.log))
        self.enterContext(patch.object(bank, "audit_provider", return_value=b"synthetic-provider"))
        self.cli = self.enterContext(patch.object(bank, "cli", side_effect=_no_cli))
        self.model = bank.PrivateWebChannel(audit)

    async def test_build_and_answer_accept_missing_or_non_high_effort_without_cli(self) -> None:
        attempts = iter(enumerate((None, "low", None, "low"), 1))

        async def send(request: httpx.Request) -> httpx.Response:
            number, effort = next(attempts)
            self.assertNotIn("reasoning_effort", json.loads(request.content))
            _record(self.log, request, number, effort=effort)
            return _response(number, effort=effort)

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model)
        roles: tuple[Role, ...] = ("builder", "analyst")
        for role in roles:
            for effort in (None, "low"):
                with self.subTest(role=role, effort=effort):
                    output = await loop.generate(RuntimeContext(role, "v1", True), system="合成", task="档位可选")
                    self.assertEqual(output.text, "合成回复")
                    self.assertEqual(output.request.reported_effort, effort)
        self.cli.assert_not_called()
        self.assertFalse(self.model.stop_file.exists())
        records = [json.loads(line) for line in
                   (self.model.path / "模型回执.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual([row["代理"]["effort"] for row in records], [None, "low", None, "low"])
        self.assertTrue(all((row["输入"], row["输出"]) == (8, 3) for row in records))

    def test_cache_breakdown_uses_distinct_complete_receipts_and_weighted_input(self) -> None:
        from scripts.build_cache_report import summarize
        rows = [{"编号": str(i), "角色": "analyzer", "轮次": i, "输入": tokens,
                 "代理": {"route_id": i, "cache_read": cached, "ttft_ms": 10 * i}}
                for i, tokens, cached in [(1, 100, 80), (2, 900, 90)]]
        result = summarize([*rows, rows[1]])["analyzer"]
        self.assertEqual(result["合计"]["缓存读取占比"], 0.17)
        self.assertEqual(result["合计"]["非缓存输入"], 830)
        self.assertEqual(result["合计"]["首词元毫秒中位数"], 15)
        self.assertEqual(result["首轮"]["缓存读取占比"], 0.8)
        self.assertEqual(result["后续轮"]["缓存读取占比"], 0.1)
        missing = summarize([{**rows[0], "代理": {"route_id": 1}}])["analyzer"]
        self.assertIsNone(missing["合计"]["缓存读取占比"])
        self.assertIsNone(summarize([{**rows[0], "输入": 0, "代理": {"route_id": 1, "cache_read": 0}}])
                          ["analyzer"]["合计"]["缓存读取占比"])
        with self.assertRaises(ValueError):
            summarize([*rows, {**rows[1], "输入": 901}])

    def test_cache_report_excludes_unverified_failures_and_separates_late_cost(self) -> None:
        from scripts.build_cache_report import report
        for i in range(3):
            bank.append(self.model.path / "模型请求.jsonl", {"角色": "resolver", "编号": str(i), "轮次": 2})
        bank.append(self.model.path / "代理失败.jsonl", {"编号": "0", "handed_on": True})
        bank.append(self.model.path / "代理本地拒绝.jsonl", {"编号": "1", "已核实终态": True, "route_id": 10,
                                                    "in": 0, "out": 0})
        late = {"编号": "2", "已核实终态": True, "route_id": 11, "in": 100, "cache_read": 80, "out": 4}
        for _ in range(2):
            bank.append(self.model.path / "代理终态.jsonl", late)
        result = report(self.model.path)
        self.assertEqual(result["未配齐终态"], 1)
        self.assertEqual(result["代理终态"], 1)
        self.assertEqual(result["阶段"]["resolver"]["后续轮"]["代理本地拒绝"], 1)
        self.assertEqual(result["阶段"]["resolver"]["合计"]["未交付输出"], 4)
        self.assertIsNone(result["阶段"]["resolver"]["合计"]["缓存读取占比"])

    async def test_interrupted_stream_cannot_settle_another_response_or_retry(self) -> None:
        seen = 0

        async def send(request: httpx.Request) -> httpx.Response:
            nonlocal seen
            seen += 1
            _record(self.log, request, 12)
            return httpx.Response(200, content=_response(13).content.split(b"\n\n")[0] + b"\n\n")

        self.model._transport = httpx.MockTransport(send)
        with self.assertRaises(RuntimeFailure):
            await ToolLoop(self.model, general_materials=True, private_build=True).generate(
                RuntimeContext("builder", "v1", True), system="合成", task="迟到错号")
        self.assertEqual(seen, 1)
        self.assertTrue(self.model.stop_file.exists())
        self.assertFalse((self.model.path / "代理终态.jsonl").exists())

    async def test_no_transport_proof_cannot_turn_local_rejection_into_zero_usage(self) -> None:
        async def send(request: httpx.Request) -> httpx.Response:
            bank.append(self.log, {
                "native_session": request.headers["x-opencode-session"], "route_id": 31, "status": 200,
                "req": BANK_MODEL, "model": BANK_MODEL, "provider": "magpie", "rejected": True,
                "in": 0, "out": 0,
                "err": "tool loop: the same tool call got the same result 9 times; answered by magpie, sent nowhere",
            })
            raise httpx.ReadError("传输未收到响应头")

        self.model._transport = httpx.MockTransport(send)
        with self.assertRaises(RuntimeFailure) as failure:
            await ToolLoop(self.model)._ask(ModelRequest("resolver", ({"role": "user", "content": "断流"},)),
                                           _Control("resolver", Budget(), None))
        self.assertEqual(failure.exception.code, "CHANNEL_STOPPED")
        self.assertNotIsInstance(failure.exception, ConfirmedLocalToolLoop)
        self.assertFalse((self.model.path / "代理本地拒绝.jsonl").exists())

    async def test_same_conversation_waiters_do_not_reserve_global_slots(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()
        loop = ToolLoop(self.model)
        shared = _Control("analyzer", Budget(), None)
        request = ModelRequest("analyzer", ({"role": "user", "content": "合成"},))
        sent = 0

        async def send(req: httpx.Request) -> httpx.Response:
            nonlocal sent
            sent += 1
            route = sent
            if route == 1:
                started.set()
                await release.wait()
            _record(self.log, req, route)
            return _response(route)

        self.model._transport = httpx.MockTransport(send)
        tasks = [asyncio.create_task(loop._ask(request, shared, round_number=i)) for i in range(1, 7)]
        try:
            await asyncio.wait_for(started.wait(), 4)
            await asyncio.wait_for(loop._ask(request, _Control("analyzer", Budget(), None)), 4)
            self.assertEqual(sent, 2)
        finally:
            release.set()
            await asyncio.wait_for(asyncio.gather(*tasks), 10)
        self.assertEqual(sent, 7)

    async def test_five_build_conversations_keep_session_but_match_each_send(self) -> None:
        loop = ToolLoop(self.model, general_materials=True, private_build=True)
        rounds: list[list[httpx.Request]] = [[], [], []]
        barriers = [asyncio.Barrier(5) for _ in rounds]
        by_name: dict[str, list[str]] = {}

        async def send(request: httpx.Request) -> httpx.Response:
            messages = json.loads(request.content)["messages"]
            name = messages[0]["content"]
            step = len(messages) - 1
            by_name.setdefault(name, []).append(request.headers["x-opencode-session"])
            group = rounds[step]
            group.append(request)
            route = 10 * step + len(group)
            if len(group) == 5:
                if step:
                    # 重复上一轮已结回执，且与本轮同样用量。
                    _record(self.log, rounds[step - 1][0], 10 * (step - 1) + 1)
                for i in reversed(range(5)):
                    _record(self.log, group[i], 10 * step + i + 1)
            await barriers[step].wait()
            return _response(route)

        async def run(name: str) -> None:
            control = _Control("analyzer", Budget(), None)
            for step in range(3):
                history: list[JsonObject] = [{"role": "user", "content": name}]
                history.extend({"role": "assistant", "content": "历史"} for _ in range(step))
                request = ModelRequest("analyzer", tuple(history))
                reply, _ = await loop._ask(request, control, round_number=step + 1)
                self.assertEqual(reply.content, "合成回复")

        self.model._transport = httpx.MockTransport(send)
        await asyncio.wait_for(asyncio.gather(*(run(str(i)) for i in range(5))), timeout=10)
        self.assertEqual([len(set(ids)) for ids in by_name.values()], [1] * 5)
        self.assertEqual(len({ids[0] for ids in by_name.values()}), 5)
        audit = [json.loads(s) for s in (self.model.path / "模型回执.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len(audit), 15)
        self.assertEqual(len({row["编号"] for row in audit}), 15)
        self.assertEqual(len({row["会话摘要"] for row in audit}), 5)
        for row in audit:
            step, index = divmod(row["代理"]["route_id"], 10)
            self.assertEqual(row["轮次"], step + 1)
            self.assertEqual(row["会话摘要"], bank.session_tag(rounds[step][index - 1].headers["x-opencode-session"]))
        self.assertFalse(self.model.request_slots.held or self.model.active_sessions)

    async def test_qa_session_question_header_stable_per_conversation_without_body_or_archive(self) -> None:
        seen: list[httpx.Request] = []

        async def send(request: httpx.Request) -> httpx.Response:
            seen.append(request)
            _record(self.log, request, len(seen))
            return _response(len(seen))

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model)
        roles: tuple[Role, ...] = ("analyst", "analyst", "baseline")
        for role in roles:
            control = _Control(role, Budget(), None)
            for step in range(3):
                # 同一原句、同样历史，只靠独立对话区分。
                history: list[JsonObject] = [{"role": "user", "content": "同一原句"}]
                history.extend({"role": "assistant", "content": "历史"} for _ in range(step))
                reply, record = await loop._ask(ModelRequest(role, tuple(history)), control, round_number=step + 1)
                self.assertEqual(reply.content, "合成回复")
                self.assertIsNone(record.physical)  # 未借用构建物理请求，不写构建档案或计量。
        sessions = [request.headers["x-opencode-session"] for request in seen]
        groups = [sessions[index:index + 3] for index in range(0, 9, 3)]
        self.assertEqual([len(set(group)) for group in groups], [1, 1, 1])
        self.assertEqual(len({group[0] for group in groups}), 3)
        for request, session in zip(seen, sessions):
            self.assertNotIn(session, request.content.decode("utf-8"))
        audit = [json.loads(s) for s in (self.model.path / "模型请求.jsonl").read_text(encoding="utf-8").splitlines()]
        self.assertEqual(len({row["编号"] for row in audit}), 9)
        self.assertEqual([row["会话摘要"] for row in audit], [bank.session_tag(item) for item in sessions])
        self.assertEqual([row["轮次"] for row in audit], [1, 2, 3] * 3)
        self.assertFalse(self.model.stop_file.exists())
        self.assertFalse(self.model.request_slots.held or self.model.active_sessions or self.model._wire_requests)

    async def test_qa_session_partial_frame_identity_decides_late_terminal_after_gateway_break(self) -> None:
        # 第二轮复用问答会话，经真实网关收到部分帧后断流；迟到终态只能凭实际读到的响应号认领。
        for with_id, late in ((True, "own"), (True, "unseen"), (False, "unseen")):
            with self.subTest(with_id=with_id, late=late):
                audit = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
                channel = bank.PrivateWebChannel(audit)
                seen: list[httpx.Request] = []

                async def send(request: httpx.Request, with_id: bool = with_id) -> httpx.Response:
                    seen.append(request)
                    if len(seen) == 1:
                        _record(self.log, request, 1)
                        return _response(1)
                    partial = _response(2, include_id=with_id).content.split(b"\n\n")[0] + b"\n\n"
                    return httpx.Response(200, content=partial)

                channel._transport = httpx.MockTransport(send)
                loop = ToolLoop(channel)
                control = _Control("analyst", Budget(), None)
                history: list[JsonObject] = [{"role": "user", "content": "部分帧后断流"}]
                await loop._ask(ModelRequest("analyst", tuple(history)), control, round_number=1)
                history.append({"role": "assistant", "content": "历史"})
                with self.assertRaises(RuntimeFailure):
                    await loop._ask(ModelRequest("analyst", tuple(history)), control, round_number=2)
                self.assertEqual(seen[0].headers["x-opencode-session"], seen[1].headers["x-opencode-session"])
                self.assertEqual(len(channel.request_slots.held), 1)
                route, response = (2, "2") if late == "own" else (19, "late-19")
                self.proxy_row(seen[1], route, 200, response_id=response)
                channel.collect()
                if with_id and late == "own":
                    self.assertFalse(channel.stop_file.exists())
                    self.assertFalse(channel.request_slots.held)
                    terminal, = [json.loads(s) for s in (audit / "代理终态.jsonl").read_text(encoding="utf-8").splitlines()]
                    self.assertEqual(terminal["route_id"], 2)
                elif with_id:
                    self.assertTrue(channel.stop_file.exists())
                    self.assertFalse((audit / "代理终态.jsonl").exists())
                else:
                    # 未读到本轮响应号，不能排除旧轮额外终态，保留待核。
                    self.assertFalse(channel.stop_file.exists())
                    self.assertEqual(len(channel.request_slots.held), 1)
                    self.assertFalse((audit / "代理终态.jsonl").exists())

    async def test_build_missing_response_identity_cannot_be_matched_by_usage(self) -> None:
        async def send(request: httpx.Request) -> httpx.Response:
            _record(self.log, request, 1)
            return _response(1, include_id=False)

        self.model._transport = httpx.MockTransport(send)
        with self.assertRaises(RuntimeFailure):
            await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True), system="合成", task="缺号")
        self.assertFalse((self.model.path / "模型回执.jsonl").exists())

    async def test_build_two_different_stream_ids_stop_before_delivery(self) -> None:
        async def send(request: httpx.Request) -> httpx.Response:
            _record(self.log, request, 3)
            return httpx.Response(200, content=_response(2).content.replace(b'"id": "2"', b'"id": "3"', 1))

        self.model._transport = httpx.MockTransport(send)
        with self.assertRaises(RuntimeFailure) as failure:
            await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True), system="合成", task="混流")
        self.assertEqual(failure.exception.code, "CHANNEL_STOPPED")
        self.assertFalse((self.model.path / "模型回执.jsonl").exists())

    def proxy_row(self, request: httpx.Request, route: int, status: int, **fields: object) -> None:
        bank.append(self.log, {
            "native_session": request.headers["x-opencode-session"], "route_id": route, "status": status,
            "req": BANK_MODEL, "model": bank.SHORT, "provider": "opencode-go", "host": "opencode.ai",
            "ep": "/v1/chat/completions", "providerKeyId": "synthetic-provider", "effort": "high",
            "served": bank.SHORT if status == 200 else None, "swapped": False, "handed_on": False,
            "in": 8, "out": 3, **fields,
        })

    async def test_magpie_retry_waits_for_same_route_without_second_client_send(self) -> None:
        sent = 0

        async def send(request: httpx.Request) -> httpx.Response:
            nonlocal sent
            sent += 1
            for status in (502, 503):
                self.proxy_row(request, 17, status, handed_on=True)
                self.model.collect()
                self.assertIsNone(self.model.pending_retries[17].deadline)
            await asyncio.sleep(0.02)
            self.model.collect()
            self.model.check_running()
            self.proxy_row(request, 17, 200, tries=3, response_id="17")
            return _response(17)

        self.model._transport = httpx.MockTransport(send)
        with patch.object(bank, "PROXY_RETRY_COOLDOWN", 0.001):
            result = await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True), system="合成", task="重试")
        self.assertEqual((sent, result.text), (1, "合成回复"))
        self.assertFalse(self.model.pending_retries or self.model.active_sessions or self.model.request_slots.held)
        self.assertFalse(self.model.stop_file.exists())
        transient = (self.model.path / "代理暂态.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("synthetic-provider", transient)
        self.assertNotIn("/v1/chat/completions", transient)

    async def test_local_tool_loop_is_not_a_channel_stop_or_a_model_reply(self) -> None:
        sent = 0

        async def send(request: httpx.Request) -> httpx.Response:
            nonlocal sent
            sent += 1
            if sent == 1:
                bank.append(self.log, {
                    "native_session": request.headers["x-opencode-session"], "route_id": 71, "status": 200,
                    "req": BANK_MODEL, "model": BANK_MODEL, "provider": "magpie", "rejected": True,
                    "in": 0, "out": 0,
                    "err": "tool loop: the same tool call got the same result 9 turns in a row (read {}); "
                           "answered by magpie, sent nowhere",
                })
            else:
                self.proxy_row(request, 72, 200, response_id="72")
            return _response(70 + sent, local=sent == 1)

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model)
        context = RuntimeContext("builder", "v1", True)
        async with self.model.request_slots:
            with self.assertRaises(RuntimeFailure) as failure:
                async for _ in self.model.receive_with_send(ModelRequest("extractor", ()), None):
                    pass
        self.assertEqual(failure.exception.code, "UPSTREAM_ERROR")
        self.assertFalse(self.model.stop_file.exists() or self.model.request_slots.held)
        self.assertTrue((self.model.path / "代理本地拒绝.jsonl").is_file())
        self.assertFalse((self.model.path / "模型回执.jsonl").exists())
        self.assertEqual((await loop.generate(context, system="合成", task="其他批")).text, "合成回复")
        self.assertEqual(sent, 2)

    async def test_local_loop_exception_is_not_applied_to_questions(self) -> None:
        async def send(request: httpx.Request) -> httpx.Response:
            bank.append(self.log, {
                "native_session": request.headers["x-opencode-session"], "route_id": 74, "status": 200,
                "req": BANK_MODEL, "model": BANK_MODEL, "provider": "magpie", "rejected": True,
                "in": 0, "out": 0,
                "err": "tool loop: the same tool call got the same result 9 turns in a row (read {}); "
                       "answered by magpie, sent nowhere",
            })
            return _response(74)

        self.model._transport = httpx.MockTransport(send)
        async with self.model.request_slots:
            with self.assertRaises(RuntimeFailure) as failure:
                async for _ in self.model.receive_with_send(ModelRequest("analyst", ()), None):
                    pass
        self.assertEqual(failure.exception.code, "CHANNEL_STOPPED")

    async def test_contradictory_local_loop_receipt_still_stops_channel(self) -> None:
        await self._check_invalid_loop_receipt({"cache_read": 10})

    async def test_invalid_meter_type_is_not_proof_of_zero_usage(self) -> None:
        await self._check_invalid_loop_receipt({"in": False})

    async def _check_invalid_loop_receipt(self, metering: dict[str, object]) -> None:
        async def send(request: httpx.Request) -> httpx.Response:
            bank.append(self.log, {
                "native_session": request.headers["x-opencode-session"], "route_id": 73, "status": 200,
                "req": BANK_MODEL, "model": BANK_MODEL, "provider": "magpie", "rejected": True,
                "in": 0, "out": 0, **metering,
                "err": "tool loop: the same tool call got the same result 9 turns in a row (read {}); "
                       "answered by magpie, sent nowhere",
            })
            return _response(73)

        self.model._transport = httpx.MockTransport(send)
        async with self.model.request_slots:
            with self.assertRaises(RuntimeFailure) as failure:
                async for _ in self.model.receive_with_send(ModelRequest("analyzer", ()), None):
                    pass
        self.assertEqual(failure.exception.code, "CHANNEL_STOPPED")
        self.assertTrue(self.model.stop_file.exists())

    async def test_confirmed_failure_releases_slot_and_does_not_stop_next_request(self) -> None:
        sent = 0
        failures = [502, 400, 413, 422, 504]

        async def send(request: httpx.Request) -> httpx.Response:
            nonlocal sent
            sent += 1
            if sent <= len(failures):
                status = failures[sent - 1]
                if status >= 500:
                    self.proxy_row(request, sent, status, handed_on=True)
                self.proxy_row(request, sent, status, tries=2 if status >= 500 else 1)
                return httpx.Response(status, json={"error": {"type": "synthetic_request_error"}})
            self.proxy_row(request, sent, 200, response_id=str(sent))
            return _response(sent)

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model)
        context = RuntimeContext("builder", "v1", True)
        for index, _ in enumerate(failures, 1):
            with self.assertRaises(RuntimeFailure) as failure:
                await loop.generate(context, system="合成", task="单笔错误")
            self.assertEqual((sent, failure.exception.code), (index, "UPSTREAM_ERROR"))
            self.assertFalse(self.model.pending_retries or self.model.request_slots.held)
            self.assertFalse(self.model.stop_file.exists())
        self.assertEqual((await loop.generate(context, system="合成", task="下一笔")).text, "合成回复")

    async def test_retry_must_not_change_endpoint_or_channel(self) -> None:
        cases: tuple[dict[str, object], ...] = (
            {"ep": "other"}, {"providerKeyId": "other"}, {"swapped": True},
            {"provider": "other"}, {"rejected": True}, {"route_id": 18},
        )
        for i, change in enumerate(cases):
            with self.subTest(change=change):
                audit = self.model.path / f"case-{i}"
                audit.mkdir()
                channel = bank.PrivateWebChannel(audit)

                async def send(request: httpx.Request) -> httpx.Response:
                    self.proxy_row(request, 17, 502, handed_on=True)
                    self.proxy_row(request, 17, 200, response_id="17", **change)
                    return _response(17)

                channel._transport = httpx.MockTransport(send)
                with self.assertRaises(RuntimeFailure) as error:
                    await ToolLoop(channel).generate(RuntimeContext("builder", "v1", True), system="合成", task="确认路由")
                self.assertEqual(error.exception.code, "CHANNEL_STOPPED")
                self.assertTrue(channel.stop_file.exists())
                self.assertFalse((audit / "模型回执.jsonl").exists())

    async def test_five_requests_enter_transport_together_across_two_tool_loops(self) -> None:
        peak = 0
        active = 0
        total = 0
        first_five = asyncio.Event()
        release = asyncio.Event()

        async def send(request: httpx.Request) -> httpx.Response:
            nonlocal peak, active, total
            self.assertEqual(str(request.url), "http://127.0.0.1:9427/v1/chat/completions")
            self.assertNotIn("Authorization", request.headers)
            self.assertNotIn("reasoning_effort", json.loads(request.content))
            total += 1
            number = total
            active += 1
            peak = max(peak, active)
            if active == 5:
                first_five.set()
            try:
                await release.wait()
                _record(self.log, request, number)
                return _response(number)
            finally:
                active -= 1

        self.model._transport = httpx.MockTransport(send)
        build, worker = ToolLoop(self.model), ToolLoop(self.model)
        roles: tuple[Role, ...] = ("builder", "analyst", "baseline")
        tasks = [
            asyncio.create_task((build if role == "builder" else worker).generate(
                RuntimeContext(role, "v1", True), system="合成", task=f"合成任务 {number}",
            ))
            for number, role in enumerate(roles * 4)
        ]
        try:
            await asyncio.wait_for(first_five.wait(), timeout=4)
            self.assertEqual((active, total), (5, 5))
        finally:
            release.set()
            results = await asyncio.gather(*tasks, return_exceptions=True)
        self.assertEqual((peak, total), (5, 12))
        self.assertEqual([getattr(result, "text", str(result)) for result in results], ["合成回复"] * 12)
        receipts = (self.model.path / "模型回执.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(receipts), 12)
        self.assertTrue(all("题号" not in json.loads(receipt) for receipt in receipts))

    async def test_same_turn_concurrency_cannot_use_another_requests_equal_usage_receipt(self) -> None:
        arrived = asyncio.Event()
        finish_first = asyncio.Event()
        reply_second = asyncio.Event()
        second_read = asyncio.Event()
        requests: list[httpx.Request] = []
        original = self.model._private_receipt

        async def observed(part: ModelReply | RejectedModelReply, request_key: str) -> dict[str, object]:
            if len(requests) == 2 and self.model._request_wires[request_key] == requests[1].headers["x-opencode-session"]:
                second_read.set()
            return await original(part, request_key)

        async def send(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            if len(requests) == 1:
                _record(self.log, request, 1)
                arrived.set()
                await finish_first.wait()
                return _response(1, include_id=False)
            reply_second.set()
            return _response(2, include_id=False)

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model)
        context = RuntimeContext("analyst", "v1", True)
        with patch.object(self.model, "_private_receipt", side_effect=observed):
            first = asyncio.create_task(loop.generate(context, system="合成", task="同一段会话"))
            await asyncio.wait_for(arrived.wait(), timeout=5)
            second = asyncio.create_task(loop.generate(context, system="合成", task="同一段会话"))
            try:
                await asyncio.wait_for(reply_second.wait(), timeout=5)
                await asyncio.wait_for(second_read.wait(), timeout=5)
                self.assertFalse(second.done())
                self.assertNotEqual(requests[0].headers["x-opencode-session"], requests[1].headers["x-opencode-session"])
                _record(self.log, requests[1], 2)
                self.assertEqual((await second).text, "合成回复")
                self.assertFalse(first.done())
            finally:
                finish_first.set()
                await asyncio.gather(first, second, return_exceptions=True)
        rows = (self.model.path / "模型回执.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual([json.loads(row)["代理"]["route_id"] for row in rows], [2, 1])

    async def test_conflicting_response_identity_with_same_session_stops_channel(self) -> None:
        async def send(request: httpx.Request) -> httpx.Response:
            _record(self.log, request, 2)
            return _response(1)

        self.model._transport = httpx.MockTransport(send)
        with self.assertRaises(RuntimeFailure) as stopped:
            await ToolLoop(self.model).generate(RuntimeContext("analyst", "v1", True), system="合成", task="错配")
        self.assertEqual(stopped.exception.code, "CHANNEL_STOPPED")
        self.assertFalse((self.model.path / "模型回执.jsonl").exists())

    async def test_two_terminal_rows_with_no_response_id_are_rejected(self) -> None:
        async def send(request: httpx.Request) -> httpx.Response:
            _record(self.log, request, 1)
            _record(self.log, request, 2)
            return _response(1, include_id=False)

        self.model._transport = httpx.MockTransport(send)
        with self.assertRaises(RuntimeFailure) as halted:
            await ToolLoop(self.model).generate(RuntimeContext("analyst", "v1", True), system="合成", task="重复")
        self.assertEqual(halted.exception.code, "CHANNEL_STOPPED")
        self.assertFalse((self.model.path / "模型回执.jsonl").exists())

    async def test_cancelled_inflight_transport_retains_its_slot(self) -> None:
        sent = asyncio.Event()
        unfinished = asyncio.Event()

        async def send(request: httpx.Request) -> httpx.Response:
            if not sent.is_set():
                sent.set()
                await unfinished.wait()
                self.fail("取消的合成代理不返回终态")
            _record(self.log, request, 2)
            return _response(2)

        stopped = asyncio.Event()
        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model)
        task = asyncio.create_task(loop.generate(RuntimeContext("builder", "v1", True), system="合成",
                                                  task="取消在途请求", stop=stopped))
        await asyncio.wait_for(sent.wait(), timeout=5)
        stopped.set()
        with self.assertRaises(RuntimeFailure) as cancelled:
            await task
        self.assertEqual(cancelled.exception.code, "CANCELLED")
        accepted = await loop.generate(RuntimeContext("analyst", "v1", True), system="合成", task="其他请求")
        self.assertEqual(accepted.text, "合成回复")
        self.assertEqual(len(self.model.request_slots.held), 1)
        self.assertFalse(self.model.stop_file.exists())

    async def test_idle_timeout_retains_its_slot(self) -> None:
        calls = 0

        async def send(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            if calls == 1:
                await asyncio.Future()
                self.fail("合成代理不返回终态")
            _record(self.log, request, 2)
            return _response(2)

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model, budget=Budget(request_timeout=1))
        with self.assertRaises(RuntimeFailure) as timed_out:
            await loop.generate(RuntimeContext("analyst", "v1", True), system="合成", task="首帧超时")
        self.assertEqual(timed_out.exception.code, "UPSTREAM_TIMEOUT")
        failure = json.loads((self.model.path / "渠道异常.jsonl").read_text(encoding="utf-8"))
        self.assertEqual((failure["分类"], failure["异常类"], failure["阶段"]),
                         ("读取超时", "CancelledError", "等待响应头"))
        answer = await loop.generate(RuntimeContext("analyst", "v1", True), system="合成", task="超时后其他请求")
        self.assertEqual(answer.text, "合成回复")
        self.assertEqual(len(self.model.request_slots.held), 1)

    async def test_499_retains_one_slot_until_later_terminal_receipt(self) -> None:
        first: list[httpx.Request] = []

        async def send(request: httpx.Request) -> httpx.Response:
            if not first:
                first.append(request)
                _record(self.log, request, 49, interrupted=True)
                raise httpx.ReadError("合成读取异常")
            _record(self.log, request, 42 if self.model.request_slots.held else 43)
            return _response(42 if self.model.request_slots.held else 43)

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model)
        context = RuntimeContext("builder", "v1", True)
        with self.assertRaises(RuntimeFailure) as interrupted:
            await loop.generate(context, system="合成", task="首轮")
        self.assertEqual(interrupted.exception.code, "UPSTREAM_ERROR")
        self.assertEqual(len(self.model.request_slots.held), 1)
        self.assertFalse(self.model.stop_file.exists())
        await loop.generate(context, system="合成", task="同批重试")
        self.assertEqual(len(self.model.request_slots.held), 1)
        _record(self.log, first[0], 49)
        await loop.generate(context, system="合成", task="晚到回执之后")
        self.assertFalse(self.model.request_slots.held)

    async def test_late_receipt_is_not_consumed_before_the_rest_of_its_scan(self) -> None:
        requests: list[httpx.Request] = []

        async def send(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            _record(self.log, request, 49, interrupted=True)
            raise httpx.ReadError("合成连接中断")

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model)
        context = RuntimeContext("builder", "v1", True)
        with self.assertRaises(RuntimeFailure) as interrupted:
            await loop.generate(context, system="合成", task="等待迟到回执")
        self.assertEqual(interrupted.exception.code, "UPSTREAM_ERROR")

        _record(self.log, requests[0], 49)
        _record(self.log, requests[0], 50, handed_on=True)
        with self.assertRaises(RuntimeFailure) as stopped:
            self.model.collect()
            self.model.check_running()
        self.assertEqual(stopped.exception.code, "CHANNEL_STOPPED")
        self.assertFalse((self.model.path / "代理终态.jsonl").exists())

    async def test_late_receipt_is_audited_even_without_a_next_request(self) -> None:
        requests: list[httpx.Request] = []

        async def send(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            _record(self.log, request, 37, interrupted=True)
            raise httpx.ReadError("中断后再未提出请求")

        self.model._transport = httpx.MockTransport(send)
        with patch.object(bank, "RECEIPT_POLL_INTERVAL", 0.01):
            with self.assertRaises(RuntimeFailure):
                await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True), system="合成", task="中断")
            _record(self.log, requests[0], 37)
            for _ in range(50):
                if not self.model.request_slots.held:
                    break
                await asyncio.sleep(0.02)
        self.assertFalse(self.model.request_slots.held)
        self.assertEqual(len(requests), 1)
        entry = json.loads((self.model.path / "代理终态.jsonl").read_text(encoding="utf-8"))
        original = json.loads((self.model.path / "模型请求.jsonl").read_text(encoding="utf-8"))
        self.assertEqual(entry["编号"], original["编号"])
        self.assertIs(entry["已核实终态"], True)
        self.assertFalse((self.model.path / "模型回执.jsonl").exists())

    async def test_identical_late_successes_release_exactly_one_permit_without_delivery(self) -> None:
        requests: list[httpx.Request] = []

        async def send(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            _record(self.log, request, 49, interrupted=True)
            raise httpx.ReadError("合成连接中断")

        self.model._transport = httpx.MockTransport(send)
        with self.assertRaises(RuntimeFailure):
            await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True),
                                                 system="合成", task="等待迟到回执")
        _record(self.log, requests[0], 49)
        _record(self.log, requests[0], 49)
        self.model.collect()
        self.model.check_running()
        self.assertFalse(self.model.request_slots.held)
        self.assertEqual(self.model.request_slots._value, 5)
        rows = (self.model.path / "代理终态.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(rows), 1)
        self.assertFalse((self.model.path / "模型回执.jsonl").exists())

    async def test_consumed_route_conflict_is_checked_before_sending_next_request(self) -> None:
        requests: list[httpx.Request] = []

        async def send(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            _record(self.log, request, len(requests))
            return _response(len(requests))

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model)
        context = RuntimeContext("analyst", "v1", True)
        await loop.generate(context, system="合成", task="先完成一笔")
        _record(self.log, requests[0], 1)
        await loop.generate(context, system="合成", task="同一回执重现不重新消费")
        consumed = (self.model.path / "模型回执.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertEqual(len(consumed), 2)
        bank.append(self.log, {
            "route_id": "1", "native_session": "unrelated-synthetic-session", "status": 200,
            "response_id": "conflict", "req": BANK_MODEL, "handed_on": True,
        })
        with self.assertRaises(RuntimeFailure) as stopped:
            await loop.generate(context, system="合成", task="冲突后禁止发送")
        self.assertEqual(stopped.exception.code, "CHANNEL_STOPPED")
        self.assertEqual(len(requests), 2)

    async def test_consumed_session_with_new_route_is_a_conflict(self) -> None:
        requests: list[httpx.Request] = []

        async def send(request: httpx.Request) -> httpx.Response:
            requests.append(request)
            _record(self.log, request, len(requests))
            return _response(len(requests))

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model)
        context = RuntimeContext("analyst", "v1", True)
        await loop.generate(context, system="合成", task="先完成一笔")
        _record(self.log, requests[0], 19)
        with self.assertRaises(RuntimeFailure) as stopped:
            await loop.generate(context, system="合成", task="同会话晚到的新路由")
        self.assertEqual(stopped.exception.code, "CHANNEL_STOPPED")
        self.assertEqual(len(requests), 1)

    async def test_all_uncertain_slots_stop_waiters_without_sixth_send(self) -> None:
        calls = 0
        ready = asyncio.Event()

        async def send(request: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            route = calls
            if calls == 5:
                ready.set()
            await ready.wait()
            _record(self.log, request, route, interrupted=True)
            raise httpx.ReadError("合成未知终态")

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model)
        results = await asyncio.wait_for(asyncio.gather(*(
            loop.generate(RuntimeContext("builder", "v1", True), system="合成", task=str(number))
            for number in range(7)
        ), return_exceptions=True), timeout=8)
        self.assertEqual(calls, 5)
        codes = [result.code for result in results if isinstance(result, RuntimeFailure)]
        self.assertCountEqual(codes, ["UPSTREAM_ERROR"] * 4 + ["CHANNEL_STOPPED"] * 3)
        self.assertTrue(self.model.stop_file.is_file())

    async def test_transport_diagnostic_survives_disabled_logger_and_excludes_private_values(self) -> None:
        async def send(_: httpx.Request) -> httpx.Response:
            raise httpx.ReadError("模拟私密原始异常")

        self.model._transport = httpx.MockTransport(send)
        with patch.object(logging.getLogger("backend.wiki.runtime.gateway"), "disabled", True):
            with self.assertRaises(RuntimeFailure):
                await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True),
                                                     system="模拟私密系统内容", task="模拟私密问题")
        recorded = (self.model.path / "渠道异常.jsonl").read_text(encoding="utf-8")
        request = json.loads((self.model.path / "模型请求.jsonl").read_text(encoding="utf-8"))
        failure, = [json.loads(line) for line in recorded.splitlines()]
        self.assertEqual((failure["编号"], failure["角色"]), (request["编号"], "builder"))
        self.assertEqual(
            (failure["分类"], failure["异常类"], failure["阶段"], failure["已读帧数"],
             failure["HTTP状态"], failure["收到完成标识"]),
            ("HTTP传输", "ReadError", "等待响应头", 0, None, False),
        )
        self.assertEqual((failure["调用文件"], failure["调用点"]), ("test_private_web.py", "send"))
        self.assertGreater(failure["代码行"], 0)
        self.assertNotIn("模拟私密", recorded)
        self.assertNotIn(str(Path(__file__).parent.name), failure["调用文件"])

    async def test_partial_stream_records_transport_cause_call_site_and_progress(self) -> None:
        def break_stream() -> None:
            raise OSError("模拟私密底层路径和内容")

        class InterruptedStream(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                first, _ = _response(1).content.split(b"\n\n", 1)
                first = first.replace(b'"content":', b'"reasoning_content":"synthetic-private-chain","content":')
                yield first + b"\n\n"
                try:
                    break_stream()
                except OSError as cause:
                    raise httpx.RemoteProtocolError("模拟私密上游正文") from cause

        async def send(_: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=InterruptedStream())

        self.model._transport = httpx.MockTransport(send)
        with patch.object(logging.getLogger("backend.wiki.runtime.gateway"), "disabled", True):
            with self.assertRaises(RuntimeFailure):
                await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True),
                                                     system="合成", task="半途关闭")
        saved = (self.model.path / "渠道异常.jsonl").read_text(encoding="utf-8")
        failure = json.loads(saved)
        self.assertEqual(
            (failure["分类"], failure["异常类"], failure["底层异常类"], failure["阶段"], failure["已读帧数"],
             failure["HTTP状态"], failure["收到完成标识"]),
            ("HTTP传输", "RemoteProtocolError", "OSError", "等待完整响应", 1, 200, False),
        )
        self.assertEqual((failure["调用文件"], failure["调用点"]), ("test_private_web.py", "break_stream"))
        self.assertNotIn("模拟私密", saved)
        self.assertNotIn("synthetic-private-chain", saved)
        self.assertEqual(len(self.model.request_slots.held), 1)

    async def test_protocol_diagnostic_preserves_precleanup_stage_and_received_marker(self) -> None:
        log = self.log

        class InvalidTail(httpx.AsyncByteStream):
            def __init__(self, request: httpx.Request) -> None:
                self.request = request

            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield _response(1).content
                yield "data: 模拟私密响应尾部\n\n".encode()
                _record(log, self.request, 1)

        async def send(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=InvalidTail(request),
                                  headers={"synthetic-header": "synthetic-secret-header-value"})

        self.model._transport = httpx.MockTransport(send)
        with patch.object(logging.getLogger("backend.wiki.runtime.gateway"), "disabled", True):
            with self.assertRaises(RuntimeFailure):
                await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True),
                                                     system="合成", task="完成后的无效数据")
        saved = (self.model.path / "渠道异常.jsonl").read_text(encoding="utf-8")
        failure = json.loads(saved)
        self.assertEqual(
            (failure["分类"], failure["异常类"], failure["阶段"], failure["已读帧数"],
             failure["HTTP状态"], failure["收到完成标识"]),
            ("SSE协议", "ValueError", "消费完成标记后的传输尾部", 5, 200, True),
        )
        self.assertEqual(failure["调用文件"], "gateway.py")
        self.assertNotIn("模拟私密", saved)
        self.assertNotIn("synthetic-header", saved)
        self.assertNotIn("synthetic-secret-header-value", saved)
        self.assertNotIn("合成回复", saved)
        self.assertFalse(self.model.request_slots.held)

    async def test_repair_only_unambiguous_function_fragments(self) -> None:
        from backend.wiki.runtime.gateway import _Stream

        def frame(*parts: JsonObject) -> JsonObject:
            return {"choices": [{"delta": {"tool_calls": list(parts)}}]}

        state = _Stream(compatible_tools=True)
        start = frame({"id": "a", "type": "function", "function": {"name": "read", "arguments": "{"}},
                      {"id": "b", "type": "function", "function": {"name": "glob", "arguments": "{"}})
        with self.assertRaises(ValueError):
            _Stream().add(start)
        state.add(start)
        state.add(frame({"id": "b", "type": None, "function": {"arguments": "}"}},
                        {"index": 0, "type": None, "function": {"arguments": "}"}}))
        self.assertEqual([v.finish().id for v in state.calls.values()], ["a", "b"])
        for invalid in (frame({"function": {"arguments": "}"}}), frame({"index": False}),
                        frame({"index": 0, "type": "unknown"}), frame({"index": 0}, {"index": 0})):
            with self.assertRaises(ValueError):
                state.add(invalid)

    async def test_private_planning_retries_only_after_verified_delivery(self) -> None:
        requests: list[bytes] = []
        sessions: list[str] = []

        async def send(request: httpx.Request) -> httpx.Response:
            requests.append(request.content)
            sessions.append(request.headers["x-opencode-session"])
            _record(self.log, request, len(requests))
            if len(requests) == 1:
                return httpx.Response(200, content=b"data: {broken}\n\n")
            return _response(2)

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model, general_materials=True, private_build=True)
        await loop.generate(RuntimeContext("builder", "v1", True), system="合成", task="核对请求")
        self.assertEqual(len(requests), 2)
        self.assertEqual(requests[0], requests[1])
        self.assertEqual(len(set(sessions)), 1)

    async def test_protocol_error_drains_remaining_response_and_allows_retry(self) -> None:
        read_tail = asyncio.Event()
        closed = asyncio.Event()
        counter = 0
        log = self.log

        class InvalidStream(httpx.AsyncByteStream):
            def __init__(self, request: httpx.Request) -> None:
                self.request = request

            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b"data: {invalid synthetic frame}\n\n"
                yield b": synthetic transfer tail\n\n"
                _record(log, self.request, 1)
                read_tail.set()

            async def aclose(self) -> None:
                closed.set()

        async def send(request: httpx.Request) -> httpx.Response:
            nonlocal counter
            counter += 1
            if counter == 1:
                return httpx.Response(200, stream=InvalidStream(request))
            _record(log, request, 2)
            return _response(2)

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model)
        context = RuntimeContext("builder", "v1", True)
        with self.assertLogs("backend.wiki.runtime.gateway", level="INFO") as logs:
            with self.assertRaises(RuntimeFailure) as failed:
                await loop.generate(context, system="合成", task="不合法的首段")
        self.assertEqual(failed.exception.code, "UPSTREAM_ERROR")
        self.assertTrue(read_tail.is_set())
        self.assertTrue(closed.is_set())
        self.assertFalse(self.model.request_slots.held)
        self.assertIn("协议异常=JSONDecodeError", "\n".join(logs.output))
        self.assertNotIn("invalid synthetic frame", "\n".join(logs.output))
        answer = await loop.generate(context, system="合成", task="同批重试")
        self.assertEqual(answer.text, "合成回复")
        self.assertFalse(self.model.stop_file.exists())

    async def test_complete_sse_consumes_proxy_tail_before_requiring_receipt(self) -> None:
        log = self.log
        consumed = asyncio.Event()

        class ValidStream(httpx.AsyncByteStream):
            def __init__(self, request: httpx.Request) -> None:
                self.request = request

            async def __aiter__(self) -> AsyncIterator[bytes]:
                yield b"extension: ignore unknown sse field\n"
                yield _response(1).content
                yield b": final proxy comment"
                _record(log, self.request, 1)
                consumed.set()

        async def send(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=ValidStream(request))

        self.model._transport = httpx.MockTransport(send)
        outcome = await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True), system="合成", task="尾部")
        self.assertEqual(outcome.text, "合成回复")
        self.assertTrue(consumed.is_set())

    async def test_http_rejection_stops_next_waiter_before_reading_error_body(self) -> None:
        body_started = asyncio.Event()
        body_release = asyncio.Event()
        calls = 0

        class ErrorBody(httpx.AsyncByteStream):
            async def __aiter__(self) -> AsyncIterator[bytes]:
                body_started.set()
                await body_release.wait()
                yield b"synthetic secret rejection text"

        async def send(_: httpx.Request) -> httpx.Response:
            nonlocal calls
            calls += 1
            self.assertEqual(calls, 1)
            return httpx.Response(429, stream=ErrorBody())

        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model)
        context = RuntimeContext("builder", "v1", True)
        first = asyncio.create_task(loop.generate(context, system="合成", task="收到限流响应头"))
        try:
            await asyncio.wait_for(body_started.wait(), timeout=5)
            with self.assertRaises(RuntimeFailure) as blocked:
                await loop.generate(context, system="合成", task="限流后的请求")
            self.assertEqual(blocked.exception.code, "CHANNEL_STOPPED")
            self.assertEqual(calls, 1)
            self.assertFalse(first.done())
        finally:
            body_release.set()
            results = await asyncio.gather(first, return_exceptions=True)
        self.assertIsInstance(results[0], RuntimeFailure)
        raw = (self.model.path / "渠道异常.jsonl").read_text(encoding="utf-8")
        self.assertEqual(json.loads(raw)["渠道拒绝"], "上游限流")
        self.assertNotIn("synthetic secret rejection text", raw)

    async def test_quota_or_auth_error_without_receipt_stops_private_channel(self) -> None:
        for index, (status, body, reason, expected) in enumerate((
            (402, b"unknown response body", "额度不足", "SUBSCRIPTION_EXHAUSTED"),
            (401, b"unknown response body", "鉴权拒绝", "CHANNEL_STOPPED"),
            (403, b"unknown response body", "鉴权拒绝", "CHANNEL_STOPPED"),
            (400, b'{"error":{"code":"insufficient_quota"}}', "额度不足", "SUBSCRIPTION_EXHAUSTED"),
            (200, b'data: {"error":{"type":"invalid_api_key"}}\n\n', "鉴权拒绝", "CHANNEL_STOPPED"),
        )):
            audit = self.model.path.parent / f"audit-{index}"
            audit.mkdir()
            model = bank.PrivateWebChannel(audit)
            sent: list[httpx.Request] = []

            async def send(request: httpx.Request) -> httpx.Response:
                sent.append(request)
                return httpx.Response(status, content=body)

            model._transport = httpx.MockTransport(send)
            loop = ToolLoop(model)
            with self.subTest(status=status, reason=reason):
                for question in ("第一个请求", "拒绝后的请求"):
                    with self.assertRaises(RuntimeFailure) as halted:
                        await loop.generate(RuntimeContext("builder", "v1", True), system="合成", task=question)
                    self.assertEqual(halted.exception.code, expected)
                self.assertEqual(len(sent), 1)
                self.assertEqual(json.loads((audit / "渠道异常.jsonl").read_text("utf-8"))["渠道拒绝"], reason)

    async def test_private_receipt_audit_drops_unsafe_values_but_keeps_metering(self) -> None:
        async def send(request: httpx.Request) -> httpx.Response:
            bank.append(self.log, {
                "route_id": 4, "native_session": request.headers["x-opencode-session"],
                "response_id": "4", "status": 200, "provider": "opencode-go", "host": "opencode.ai",
                "req": BANK_MODEL, "model": bank.SHORT, "served": bank.SHORT, "effort": "high",
                "in": 8, "out": 3, "reasoning": {"raw": "synthetic-secret-reasoning"},
                "t": "synthetic-secret-time", "ms": "synthetic-secret-duration", "stop": {"raw": "synthetic-secret-stop"},
            })
            return _response(4)

        self.model._transport = httpx.MockTransport(send)
        answer = await ToolLoop(self.model).generate(RuntimeContext("analyst", "v1", True),
                                                     system="合成", task="审核字段值")
        self.assertEqual(answer.text, "合成回复")
        saved = (self.model.path / "模型回执.jsonl").read_text(encoding="utf-8")
        self.assertNotIn("synthetic-secret", saved)
        safe = json.loads(saved)["代理"]
        self.assertEqual((safe["route_id"], safe["in"], safe["out"]), (4, 8, 3))
        self.assertTrue(all(safe[key] is None for key in ("reasoning", "t", "ms", "stop")))

    async def test_long_running_web_does_not_poll_quota(self) -> None:
        self.model.last = monotonic() - 61
        with patch.object(bank, "cli", side_effect=AssertionError("禁止主动查额度")) as cli:
            await asyncio.gather(*(self.model.gate() for _ in range(8)))
            cli.assert_not_called()
        self.assertFalse((self.model.path / "订阅额度.jsonl").exists())

    async def test_private_large_stream_is_consumed_then_verified_before_delivery(self) -> None:
        first_frame_read = asyncio.Event()
        complete = asyncio.Event()
        previews: list[str] = []

        class LongStream(httpx.AsyncByteStream):
            def __init__(self, request: httpx.Request) -> None:
                self.request = request

            async def __aiter__(self) -> AsyncIterator[bytes]:
                first, rest = _response(1).content.split(b"\n\n", 1)
                yield first + b"\n\n"
                first_frame_read.set()
                await complete.wait()
                for _ in range(5 * 256):
                    yield b":" + b"x" * (4096 - 3) + b"\n\n"
                _record(self_log, self.request, 1)
                yield rest

        self_log = self.log

        async def send(request: httpx.Request) -> httpx.Response:
            return httpx.Response(200, stream=LongStream(request))

        async def emit(text: str) -> None:
            previews.append(text)

        self.model._transport = httpx.MockTransport(send)
        answer = asyncio.create_task(ToolLoop(self.model).generate(
            RuntimeContext("analyst", "v1", True), system="合成", task="长流", on_delta=emit,
        ))
        try:
            await asyncio.wait_for(first_frame_read.wait(), timeout=5)
            self.assertEqual(previews, [])
            self.assertFalse(answer.done())
        finally:
            complete.set()
        result = await answer
        self.assertEqual(result.text, "合成回复")
        self.assertEqual(previews, [])
        self.assertTrue((self.model.path / "模型回执.jsonl").is_file())

    async def test_long_task_meter_reaches_21_hours_with_a_hard_deadline(self) -> None:
        with patch.object(limits, "monotonic", return_value=0) as clock:
            meter = BuildMeter(BuildLimits(requests=25_000, seconds=21 * 3600), subscription_metered=True)
            clock.return_value = 20 * 3600 + 59 * 60
            reservation = meter.reserve(ModelRequest("builder", ()))
            await meter.wait_for_funds(reservation, stop=None)
            meter.record_send(reservation)
            self.assertEqual((meter.remaining(), meter.requests), (60, 1))
            clock.return_value = 21 * 3600
            with self.assertRaises(BuildLimitReached) as deadline:
                meter.reserve(ModelRequest("builder", ()))
            self.assertEqual(deadline.exception.reason, "时间")

    async def test_mismatched_receipt_stops_following_requests_and_never_publishes_preview(self) -> None:
        previews: list[str] = []
        sent = 0

        async def emit(text: str) -> None:
            previews.append(text)

        async def send(request: httpx.Request) -> httpx.Response:
            nonlocal sent
            sent += 1
            _record(self.log, request, sent, handed_on=True)
            return _response(sent)

        self.model._transport = httpx.MockTransport(send)
        for role in ("analyst", "builder"):
            with self.assertRaises(RuntimeFailure) as stopped:
                await ToolLoop(self.model).generate(RuntimeContext(role, "v1", True), system="合成",
                                                     task=role, on_delta=emit if role == "analyst" else None)
            self.assertEqual(stopped.exception.code, "CHANNEL_STOPPED")
        self.assertEqual(previews, [])
        self.assertEqual(sent, 1)
        self.assertTrue(self.model.stop_file.is_file())

    async def test_local_limit_does_not_halt_subscription_and_meter_has_no_direct_cost(self) -> None:
        sent = 0

        async def send(request: httpx.Request) -> httpx.Response:
            nonlocal sent
            sent += 1
            _record(self.log, request, sent)
            return _response(sent)

        self.model._transport = httpx.MockTransport(send)
        slots = self.model.request_slots
        # 模拟预算预检通过后，另一并发请求先用完本构建最后一次发送许可。
        meter = BuildMeter(BuildLimits(requests=1), subscription_metered=True)
        with build_scope(meter), patch.object(meter, "record_send", side_effect=BuildLimitReached("请求次数")):
            with self.assertRaises(BuildLimitReached):
                await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True), system="合成", task="拒发")
        with build_scope(meter):
            await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True), system="合成", task="允许")
        self.assertEqual(self.model.request_slots, slots)
        self.assertFalse(self.model.stop_file.exists())
        self.assertEqual((sent, meter.requests, meter.reported), (1, 1, 11))
        self.assertIsNone(meter.snapshot().cost_limit_micro_cny)

    async def test_explicit_exhaustion_blocks_next_role_without_quota_probe(self) -> None:
        sent = 0

        async def depleted(_: httpx.Request) -> httpx.Response:
            nonlocal sent
            sent += 1
            return httpx.Response(402, content=b"subscription exhausted")

        self.model._transport = httpx.MockTransport(depleted)
        with patch.object(bank, "cli", side_effect=AssertionError("禁止主动查额度")) as cli:
            for role in ("builder", "analyst"):
                with self.assertRaises(RuntimeFailure) as stopped:
                    await ToolLoop(self.model).generate(RuntimeContext(role, "v1", True), system="合成", task=role)
                self.assertEqual(stopped.exception.code, "SUBSCRIPTION_EXHAUSTED")
            cli.assert_not_called()
        self.assertEqual(sent, 1)
        self.assertTrue(self.model.stop_file.is_file())


class PrivatePromptTests(unittest.TestCase):
    def test_only_general_mode_changes_static_examples_with_tools_retained(self) -> None:
        values = (
            *(general_prompt(prompt) for prompt in SYSTEM.values()),
            general_prompt(build_graph._PLANNER_SYSTEM),
            general_prompt(build_graph._PLANNING_TASK),
            general_prompt(inquiry._RAW),
            general_prompt(inquiry._RAW_MOUNT),
            batch_prompt(True, general_materials=True),
            batch_prompt(False, general_materials=True),
            "\n".join(initial_pages(general_materials=True)["_schema"].lines),
        )
        for prompt in values:
            for term in ("并购", "交易", "尽调", "尽职调查", "Permira", "Squarespace", "Pacific", "anthony-casalena"):
                self.assertNotIn(term, prompt)
        self.assertIn("待解决问题", values[1])
        self.assertIn("escalations.md", values[2])
        self.assertIn("record_batch", values[-2])
        self.assertIn("Permira", SYSTEM["extractor"])
        self.assertIn("anthony-casalena", SCHEMA)
        self.assertIn("并购", batch_prompt(True))
