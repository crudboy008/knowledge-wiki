"""以合成连接和临时库验证专用网页实例的并发和传输故障。"""

import asyncio
import json
import sqlite3
import sys
from contextlib import ExitStack, closing, redirect_stderr
from io import StringIO
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch
from uuid import uuid4

import httpx
from fastapi.testclient import TestClient

from backend.tests.test_c42_isolation import _API, _HEADERS, _guard_temporary_sqlite, _offline_guards, _role, _sse, _submit
from backend.tests.test_kw25_delivery import NoFactModel
from backend.wiki import main
from backend.wiki.application.build_ports import StageTask
from backend.wiki.model_route import Connection, MODEL
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime import transport_worker
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.gateway import ApplicationModel, _parse_generic, _Stream
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.protocol import Json, JsonObject, ModelReply, ModelRequest, NonRetryableTransport, RetryableTransport, ToolCall
from scripts import private_web


async def _quarantine(model: ApplicationModel) -> None:
    worker = transport_worker.WorkerTransport()
    async with model.admit_transport() as permit:
        permit.worker = worker
    assert worker._exit_watch is not None
    await worker._exit_watch


async def _reply(model: NoFactModel, request: httpx.Request) -> httpx.Response:
    body = json.loads(request.content)
    messages = tuple(body["messages"])
    role = _role(json.loads(messages[1]["content"]))
    scripted = ModelRequest(role, messages, tuple(body.get("tools", ())))
    reply, = [frame async for frame in model.receive(scripted)]
    return _sse(reply, complete=True)


class PrivateCapacityTests(TestCase):
    def test_slot_exhaustion_is_reported_as_local_preflight_failure(self) -> None:
        with ExitStack() as stack:
            root = Path(stack.enter_context(TemporaryDirectory())).resolve()
            web = PrivateWebRoot(root / "合成")
            connection = Connection("https://offline.invalid/v1/chat/completions", MODEL, "fixture")
            _offline_guards(stack, connection, web.audit)
            _guard_temporary_sqlite(stack, root, web.data)
            stack.enter_context(patch.object(transport_worker, "_EXIT_WATCH_SECONDS", 0.01))
            stack.enter_context(patch.object(transport_worker.WorkerTransport, "exit_confirmed", False))
            transport = httpx.MockTransport(self.no_send)
            model = ApplicationModel(connection=connection, transport=transport)
            stack.enter_context(patch.object(main, "ApplicationModel", return_value=model))
            app = main.create_app(private_web=web, model_transport=transport)
            client = stack.enter_context(TestClient(app, base_url="http://127.0.0.1"))

            async def quarantine_slots() -> None:
                async with asyncio.timeout(2):
                    for _ in range(5):
                        await _quarantine(model)

            assert client.portal is not None
            client.portal.call(quarantine_slots)
            response = _submit(client, "# 合成资料\n\n专用网页传输槽现场。")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["code"], "UPSTREAM_ERROR")
            self.assertIn("本地传输进程", response.json()["message"])

    @staticmethod
    def no_send(request: httpx.Request) -> httpx.Response:
        raise AssertionError("本地传输槽耗尽时不能发送模型请求")

    def test_cli_and_root_validate_concurrency(self) -> None:
        root = Path("合成")
        argv = ["private_web", "--private-web", "--root", str(root), "--port", "18000"]
        self.assertEqual(PrivateWebRoot(root).concurrency, 5)
        with patch.object(sys, "argv", argv):
            self.assertEqual(private_web._arguments().concurrency, 5)
        for limit in (4, 6):
            with self.subTest(limit=limit), patch.object(sys, "argv", [*argv, "--concurrency", str(limit)]):
                self.assertEqual(PrivateWebRoot(root, concurrency=limit).concurrency, limit)
                self.assertEqual(private_web._arguments().concurrency, limit)
        for value in (False, 0, -2, 3.5, "6"):
            with self.subTest(value=value), self.assertRaisesRegex(ValueError, "正整数"):
                PrivateWebRoot(root, concurrency=cast(int, value))
        for value in ("0", "-2", "3.5", "1_000", "true"):
            with (self.subTest(value=value), patch.object(sys, "argv", [*argv, "--concurrency", value]),
                  redirect_stderr(StringIO()) as error, self.assertRaises(SystemExit)):
                private_web._arguments()
            self.assertIn("正整数", error.getvalue())

    def test_six_and_four_cap_active_batch_nodes_and_model_sends(self) -> None:
        for limit in (6, 4):
            with self.subTest(limit=limit), ExitStack() as stack:
                root = Path(stack.enter_context(TemporaryDirectory())).resolve()
                web = PrivateWebRoot(root / "合成", batch_chars=12, concurrency=limit)
                connection = Connection("https://offline.invalid/v1/chat/completions", MODEL, "fixture")
                _offline_guards(stack, connection, web.audit)
                _guard_temporary_sqlite(stack, root, web.data)
                models: list[ApplicationModel] = []
                script = NoFactModel()
                sends = asyncio.Event()
                release = asyncio.Event()
                batch_wave = asyncio.Event()
                sending = peak_sends = active = peak_batches = 0
                batches: list[str | None] = []
                main_reply = ModelReply(content="合成")

                def capture_model(**kwargs: Any) -> ApplicationModel:
                    model = ApplicationModel(**kwargs)
                    models.append(model)
                    return model

                async def transfer(request: httpx.Request) -> httpx.Response:
                    nonlocal sending, peak_sends
                    first = json.loads(request.content)["messages"][0]["content"]
                    if first != "合成发送计数":
                        return await _reply(script, request)
                    sending += 1
                    peak_sends = max(peak_sends, sending)
                    if sending == limit:
                        sends.set()
                    try:
                        await release.wait()
                        return _sse(main_reply, complete=True)
                    finally:
                        sending -= 1

                async def batch_probe(worker: KnowledgeWorker, stage: StageTask, stop: asyncio.Event) -> None:
                    nonlocal active, peak_batches
                    if stage.agent == "extractor":
                        active += 1
                        peak_batches = max(peak_batches, active)
                        batches.append(stage.batch)
                        if active == limit:
                            batch_wave.set()
                        try:
                            async with asyncio.timeout(10):
                                await batch_wave.wait()
                        finally:
                            active -= 1
                        # 只观察调度，让本批不发生任何模型调用或知识写入。
                        raise NonRetryableTransport(cleanup_unconfirmed=True)

                stack.enter_context(patch.object(main, "ApplicationModel", side_effect=capture_model))
                stack.enter_context(patch.object(KnowledgeWorker, "execute", batch_probe))
                graph = stack.enter_context(patch.object(main, "BuildGraph", wraps=BuildGraph))
                app = main.create_app(private_web=web, model_transport=httpx.MockTransport(transfer))
                client = stack.enter_context(TestClient(app, base_url="http://127.0.0.1"))
                self.assertEqual(graph.call_args.kwargs["batch_parallelism"], limit)
                probe = ModelRequest("builder", ({"role": "user", "content": "合成发送计数"},))

                async def drive_sends() -> None:
                    async def receive() -> None:
                        replies = [event async for event in models[0].receive(probe) if isinstance(event, ModelReply)]
                        self.assertEqual(replies, [main_reply])

                    async with asyncio.timeout(3), asyncio.TaskGroup() as group:
                        for _ in range(8):
                            group.create_task(receive())
                        await sends.wait()
                        await asyncio.sleep(0)
                        self.assertEqual(sending, limit)
                        release.set()

                assert client.portal is not None
                client.portal.call(drive_sends)
                self.assertEqual(peak_sends, limit)
                documents = [("files", (f"合成{number}.md", f"合成材料编号{number}，仅用于分批。".encode()))
                             for number in range(8)]
                submitted = client.post(_API, headers=_HEADERS, files=documents, data={"confirmed": "true"})
                self.assertEqual(submitted.status_code, 202, submitted.text)
                detail = f'{_API}/{submitted.json()["run_id"]}'
                self.assertEqual(client.get(detail + "/events").status_code, 200)
                self.assertEqual(len(set(batches)), 8, client.get(detail).json()["report"])
                self.assertEqual(peak_batches, limit)

    def test_local_queue_exits_only_after_the_usable_slots_are_exhausted(self) -> None:
        async def check() -> None:
            connection = Connection("https://offline.invalid/v1/chat/completions", MODEL, "fixture")
            model = ApplicationModel(connection=connection, concurrency=2, transport=httpx.MockTransport(self.no_send))
            async with asyncio.timeout(2):
                await _quarantine(model)
                self.assertTrue(model.ready)
                self.assertFalse(model.transport_slots_exhausted)
                queued = asyncio.Event()

                async def wait_for_slot() -> None:
                    queued.set()
                    async with model.admit_transport():
                        self.fail("已隔离的并发槽不能再发放")

                worker = transport_worker.WorkerTransport()
                async with model.admit_transport() as permit:
                    permit.worker = worker
                    waiter = asyncio.create_task(wait_for_slot())
                    await queued.wait()
                    self.assertFalse(waiter.done())
                with self.assertRaises(NonRetryableTransport) as error:
                    await waiter
                self.assertTrue(error.exception.cleanup_unconfirmed)
                self.assertFalse(error.exception.connection_invalid)
                self.assertTrue(model.transport_slots_exhausted)

        with (patch.object(transport_worker, "_EXIT_WATCH_SECONDS", 0.01),
              patch.object(transport_worker.WorkerTransport, "exit_confirmed", False)):
            asyncio.run(check())

    def test_zero_send_failure_keeps_prepared_round_for_explicit_resume(self) -> None:
        with ExitStack() as stack:
            root = Path(stack.enter_context(TemporaryDirectory())).resolve()
            web = PrivateWebRoot(root / "合成", concurrency=1)
            connection = Connection("https://offline.invalid/v1/chat/completions", MODEL, "fixture")
            _offline_guards(stack, connection, web.audit)
            _guard_temporary_sqlite(stack, root, web.data)
            stack.enter_context(patch("backend.wiki.application.material_intake.uuid4", side_effect=uuid4))
            stack.enter_context(patch.object(transport_worker, "_EXIT_WATCH_SECONDS", 0.01))
            stack.enter_context(patch.object(transport_worker.WorkerTransport, "exit_confirmed", False))
            instances: list[ApplicationModel] = []
            script = NoFactModel()

            def capture_model(**kwargs: Any) -> ApplicationModel:
                model = ApplicationModel(**kwargs)
                instances.append(model)
                return model

            stack.enter_context(patch.object(main, "ApplicationModel", side_effect=capture_model))
            execute = KnowledgeWorker.execute

            async def inject(worker: KnowledgeWorker, stage: StageTask, stop: asyncio.Event) -> None:
                if stage.agent == "extractor":
                    async with asyncio.timeout(2):
                        await _quarantine(instances[0])
                await execute(worker, stage, stop)

            async def reply(request: httpx.Request) -> httpx.Response:
                return await _reply(script, request)

            app = main.create_app(private_web=web, model_transport=httpx.MockTransport(reply))
            with (patch.object(KnowledgeWorker, "execute", inject),
                  TestClient(app, base_url="http://127.0.0.1") as client):
                accepted = _submit(client, "（合成空白提示页）")
                self.assertEqual(accepted.status_code, 202, accepted.text)
                run_id = accepted.json()["run_id"]
                detail = f"{_API}/{run_id}"
                self.assertEqual(client.get(detail + "/events").status_code, 200)
                failure = client.get(detail).json()
                self.assertEqual(failure["run"]["status"], "failed", failure)
                self.assertIn("本地传输进程", json.dumps(failure, ensure_ascii=False))
                self.assertEqual(script.roles, ["builder"])
                with closing(sqlite3.connect(web.data / "knowledge.sqlite")) as db:
                    self.assertEqual(db.execute(
                        "SELECT send_count, state FROM model_rounds JOIN model_attempts USING(round_id) "
                        "WHERE json_extract(step,'$[0]')='extractor'"
                    ).fetchall(), [(0, "prepared")])
                preview = client.get(detail + "/resume-preview", headers=_HEADERS).json()
                self.assertTrue(preview["eligible"], preview)
                self.assertFalse(preview["planning_required"], preview)

            # 关闭合成应用验证由独立实例读回原任务，不接触运行服务。
            with TestClient(app, base_url="http://127.0.0.1") as client:
                preview = client.get(detail + "/resume-preview", headers=_HEADERS).json()
                self.assertEqual(script.roles, ["builder"])
                accepted = client.post(
                    _API, headers={**_HEADERS, "Idempotency-Key": "resume"},
                    files={"resume_run_id": (None, run_id)},
                    data={"confirmed": "true", "resume_stage": preview["resume_stage"],
                          "preview_digest": preview["preview_digest"]},
                )
                self.assertEqual(accepted.status_code, 202, accepted.text)
                successor = f'{_API}/{accepted.json()["run_id"]}'
                self.assertEqual(client.get(successor + "/events").status_code, 200)
                result = client.get(successor).json()
                self.assertEqual(result["run"]["status"], "ready", result["report"])
                self.assertEqual(script.roles.count("builder"), 1)

    def test_nested_private_roots_leave_no_files_and_outer_root_can_reopen(self) -> None:
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            outer = PrivateWebRoot(root / "Primary")
            with outer.hold(main.PROJECT_DIR):
                before = set(outer.root.rglob("*"))
                for area in (outer.data, outer.audit, outer.samples):
                    with self.subTest(area=area):
                        nested = PrivateWebRoot(area / "child")
                        with self.assertRaisesRegex(ValueError, "已有专用网页根目录"):
                            with nested.hold(main.PROJECT_DIR):
                                self.fail("专用网页不能在另一专用根内部初始化")
                        self.assertFalse(nested.root.exists())
                if sys.platform == "win32":
                    case_variant = PrivateWebRoot(root / "pRIMARY" / "data" / "child")
                    with self.assertRaisesRegex(ValueError, "已有专用网页根目录"), case_variant.hold(main.PROJECT_DIR):
                        self.fail("修改路径字母大小写不能绕过专用根检查")
                self.assertEqual(set(outer.root.rglob("*")), before)
                with PrivateWebRoot(root / "sibling").hold(main.PROJECT_DIR):
                    self.assertTrue((root / "sibling" / ".private-web").is_file())
            with outer.hold(main.PROJECT_DIR):
                self.assertEqual(set(outer.root.rglob("*")), before)

    def test_upstream_authentication_still_reports_access_denied(self) -> None:
        with ExitStack() as stack:
            root = Path(stack.enter_context(TemporaryDirectory())).resolve()
            web = PrivateWebRoot(root / "合成")
            connection = Connection("https://offline.invalid/v1/chat/completions", MODEL, "fixture")
            _offline_guards(stack, connection, web.audit)
            _guard_temporary_sqlite(stack, root, web.data)
            transport = httpx.MockTransport(
                lambda request: httpx.Response(401, json={"error": {"code": "invalid_api_key"}}),
            )
            model = ApplicationModel(connection=connection, transport=transport)
            stack.enter_context(patch.object(main, "ApplicationModel", return_value=model))
            app = main.create_app(private_web=web, model_transport=transport)
            client = stack.enter_context(TestClient(app, base_url="http://127.0.0.1"))

            async def reject() -> None:
                request = ModelRequest("builder", ({"role": "user", "content": "合成鉴权回执"},))
                with self.assertRaises(NonRetryableTransport) as error:
                    async for _ in model.receive(request):
                        self.fail("鉴权拒绝没有可用响应")
                self.assertTrue(error.exception.connection_invalid)
                self.assertFalse(error.exception.cleanup_unconfirmed)

            assert client.portal is not None
            client.portal.call(reject)
            response = _submit(client, "# 合成资料\n\n专用网页鉴权分类测试。")
            self.assertEqual(response.status_code, 503)
            self.assertEqual(response.json()["code"], "ACCESS_DENIED")

class CompatibleToolFrameTests(IsolatedAsyncioTestCase):
    @staticmethod
    def frame(calls: list[Json], finish: str | None = None) -> JsonObject:
        return {"choices": [{"delta": {"tool_calls": calls}, "finish_reason": finish}]}

    @staticmethod
    def declaration(arguments: str = "{") -> JsonObject:
        return {"index": 0, "id": "call-read", "type": "function",
                "function": {"name": "read", "arguments": arguments}}

    @staticmethod
    def fragment(arguments: str, index: Json = 0) -> JsonObject:
        return {"index": index, "function": {"arguments": arguments}}

    async def parse(self, *frames: JsonObject) -> ModelReply:
        connection = Connection("https://offline.invalid/v1/chat/completions", MODEL, "fixture")
        request = ModelRequest("analyzer", (), ({"type": "function", "function": {"name": "read"}},))
        events = "".join(f"data: {json.dumps(frame)}\n\n" for frame in frames)
        response = httpx.Response(200, text=events + "data: [DONE]\n\n")
        replies = [event async for event in _parse_generic(response, request, connection, stream=True)
                   if isinstance(event, ModelReply)]
        reply, = replies
        return reply

    async def test_same_frame_argument_fragments_join_in_received_order(self) -> None:
        head = self.declaration()
        middle = self.fragment('"value":')
        tail = self.fragment("42}")
        expected = (ToolCall("call-read", "read", '{"value":42}'),)
        with self.subTest(declaration="前一帧"):
            reply = await self.parse(self.frame([head]), self.frame([middle, tail], "tool_calls"))
            self.assertEqual(reply.calls, expected)
        with self.subTest(declaration="同一帧"):
            reply = await self.parse(self.frame([head, middle, tail], "tool_calls"))
            self.assertEqual(reply.calls, expected)

    async def test_same_frame_conflicts_and_invalid_arguments_still_fail(self) -> None:
        head = self.declaration()
        middle = self.fragment('"value":')
        tail = self.fragment("42}")
        bad_id = {**middle, "id": "call-other"}
        bad_name = {**middle, "function": {"name": "write", "arguments": '"value":'}}
        cases: dict[str, list[Json]] = {
            "编号冲突在先": [bad_id, tail],
            "编号冲突在后": [middle, {**tail, "id": "call-other"}],
            "函数名冲突在先": [bad_name, tail],
            "函数名冲突在后": [middle, {**tail, "function": {"name": "write", "arguments": "42}"}}],
            "用编号猜测同帧续片": [middle, {"id": "call-read", "function": {"arguments": "42}"}}],
            "空调用": [middle, {}],
            "空函数": [middle, {"index": 0, "function": {}}],
            "错误序号": [middle, self.fragment("42}", 2)],
            "布尔序号": [middle, self.fragment("42}", False)],
            "缺失序号": [middle, {"function": {"arguments": "42}"}}],
            "列表序号": [middle, self.fragment("42}", [])],
            "未声明调用": [self.fragment("{", 1), self.fragment("}", 1)],
            "非法参数": [middle, self.fragment("不合法}")],
        }
        for case, parts in cases.items():
            with self.subTest(case=case), self.assertRaises(RetryableTransport):
                await self.parse(self.frame([head]), self.frame(parts, "tool_calls"))

    def test_strict_route_still_rejects_same_frame_argument_fragments(self) -> None:
        for compatible_tools in (False, True):
            with self.subTest(compatible_tools=compatible_tools):
                state = _Stream(compatible_tools=compatible_tools)
                frames = (self.frame([self.declaration()]), self.frame([self.fragment('"value":'), self.fragment("42}")]))
                state.add({"model": MODEL, **frames[0]})
                with self.assertRaisesRegex(ValueError, "工具调用序号无效"):
                    state.add({"model": MODEL, **frames[1]})

