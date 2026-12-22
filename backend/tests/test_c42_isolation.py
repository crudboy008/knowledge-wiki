"""通过桌面应用入口和内存 HTTP 传输核验通用恢复，所有资料均为合成。"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import sqlite3
from contextlib import ExitStack, closing
from multiprocessing.queues import Queue
from multiprocessing.synchronize import Event
from pathlib import Path
from tempfile import TemporaryDirectory
from traceback import format_exc
from types import SimpleNamespace
from typing import Any, IO, cast
from unittest import TestCase
from unittest.mock import patch

import httpx
import httpx2
from fastapi.testclient import TestClient

from backend.tests.test_kw25_delivery import NoFactModel
from backend.tests.test_one_entry import create_fixture_app
from backend.wiki import main, model_route
from backend.wiki.domain.materials import BuildError
from backend.wiki.model_route import Connection
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, Role
from scripts import bank_channel


_RUN_HEX = "a" * 32
_RUN_ID = f"r-{_RUN_HEX}"
_API = "/api/v1/runs"
_RUN = f"{_API}/{_RUN_ID}"
_HEADERS = {"X-Library-Id": "default", "Idempotency-Key": "same-action"}


def _sse(reply: ModelReply, *, complete: bool) -> httpx.Response:
    delta = reply.tool_message()
    delta.pop("role")
    delta["tool_calls"] = [{**call.message(), "index": index} for index, call in enumerate(reply.calls)]
    frame = {"choices": [{"index": 0, "delta": delta, "finish_reason": "tool_calls" if reply.calls else "stop"}]}
    content = f"data: {json.dumps(frame)}\n\n"
    if complete:
        content += "data: [DONE]\n\n"
    return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=content)


def _role(task: dict[str, object]) -> Role:
    if "batches" in task:
        return "builder"
    if "核查总数" in task:
        return "organizer"
    if "解疑状态" in task:
        return "analyzer"
    if "实际冻结疑问数" in task:
        raise AssertionError("零疑问不应调用解疑模型")
    return "extractor"


def _submit(client: TestClient, marker: str, headers: dict[str, str] = _HEADERS) -> httpx2.Response:
    return client.post(_API, headers=headers, files={"files": ("合成.md", marker.encode(), "text/markdown")},
                       data={"confirmed": "true"})


def _offline_guards(stack: ExitStack, connection: Connection, audit: Path) -> None:
    denied = AssertionError("离线验收禁止访问真实模型、连接配置或代理日志")
    for module, name in (
        (main, "project_key"), (model_route, "_local_values"), (bank_channel, "PrivateWebChannel"),
        (bank_channel, "audit_provider"), (bank_channel, "cli"),
        (httpx.AsyncHTTPTransport, "handle_async_request"),
    ):
        stack.enter_context(patch.object(module, name, side_effect=denied))
    stack.enter_context(patch("backend.wiki.runtime.gateway.WorkerTransport", side_effect=denied))
    stack.enter_context(patch.object(main, "application_connection", return_value=connection))
    stack.enter_context(patch("backend.wiki.application.material_intake.uuid4", return_value=SimpleNamespace(hex=_RUN_HEX)))
    path_open = Path.open
    os_open = os.open
    protected = tuple(
        os.path.abspath(path).casefold() for path in (bank_channel.CONFIG, audit, model_route.ROOT / ".env")
    )

    def check(path: str | bytes | os.PathLike[str] | os.PathLike[bytes]) -> None:
        name = os.path.abspath(os.fsdecode(path)).casefold()
        if any(name == prefix or name.startswith(prefix + os.sep) for prefix in protected):
            raise denied

    def open_path(path: Path, *args: Any, **kwargs: Any) -> IO[Any]:
        check(path)
        return cast(IO[Any], path_open(path, *args, **kwargs))

    def open_fd(path: str | bytes | os.PathLike[str] | os.PathLike[bytes], *args: Any, **kwargs: Any) -> int:
        check(path)
        return os_open(path, *args, **kwargs)

    stack.enter_context(patch.object(Path, "open", open_path))
    stack.enter_context(patch.object(os, "open", open_fd))


def _guard_temporary_sqlite(stack: ExitStack, root: Path, data: Path) -> None:
    root = root.resolve()
    funds = data / "build-funds.sqlite"
    knowledge = data / "knowledge.sqlite"
    uri_targets = {
        f"{funds.as_uri()}?mode=rw": funds,
        f"{funds.as_uri()}?mode=rwc": funds,
        f"{knowledge.as_uri()}?mode=ro": knowledge,
    }
    connect = sqlite3.connect

    def fast_temporary_connection(path: str | bytes | os.PathLike[str] | os.PathLike[bytes],
                                  *args: Any, **kwargs: Any) -> sqlite3.Connection:
        name = os.fsdecode(path)
        uri = kwargs.get("uri", False)
        if uri or name.startswith("file:"):
            target = uri_targets.get(name) if uri else None
        else:
            target = Path(name) if name != ":memory:" else None
        if (uri or name != ":memory:") and (target is None or not target.resolve().is_relative_to(root)):
            raise AssertionError("离线联验只能打开本次合成数据库")

        database = cast(sqlite3.Connection, connect(path, *args, **kwargs))
        # 故障只在传输侧注入。保留事务与磁盘隔离，跳过刷盘等待。
        database.execute("PRAGMA synchronous=OFF")
        return database

    stack.enter_context(patch.object(sqlite3, "connect", fast_temporary_connection))


def _run_web(
    root: Path, private: bool, fault: str, marker: str, first_send: Event, peer_send: Event, result: Queue[dict[str, Any]],
) -> None:
    """子进程各自装配应用、数据库和 HTTP 替身。两边第一笔均到达后才释放故障响应。"""
    try:
        endpoint = "https://direct.invalid/v1/chat/completions" if private else "http://127.0.0.1:1/v1/chat/completions"
        if fault == "unavailable":
            endpoint = "https://shared.invalid/v1/chat/completions"
        key = "fixture-private" if private else "fixture-ordinary"
        connection = Connection(endpoint, model_route.MODEL, key)
        web = PrivateWebRoot(root) if private else None
        data = web.data if web is not None else root
        audit = root / "audit"
        fixture = NoFactModel()
        planning_requests: list[dict[str, Any]] = []
        calls: list[str] = []

        async def transfer(request: httpx.Request) -> httpx.Response:
            assert str(request.url) == endpoint
            assert request.headers.get("Authorization") == f"Bearer {key}"
            assert "x-opencode-session" not in request.headers
            body = json.loads(request.content)
            assert body["stream"] is True and body["model"] == connection.model
            assert "reasoning_effort" not in body
            messages = tuple(body["messages"])
            role = _role(json.loads(messages[1]["content"]))
            calls.append(role)
            if role == "builder":
                planning_requests.append(body)
                if len(planning_requests) == 1:
                    first_send.set()
                    assert await asyncio.to_thread(peer_send.wait, 20), "另一隔离进程未进入发送"
                    if fault == "cancel":
                        # 留在传输里，等待网页取消。若错误地没有取消，限定等待并显式失败。
                        await asyncio.sleep(20)
                        raise AssertionError("取消没有回收旧传输")
                if fault == "rate" and len(planning_requests) == 1:
                    return httpx.Response(429, headers={"Retry-After": "0"}, json={"error": {"code": "rate_limit_exceeded"}})
                if fault == "unavailable":
                    return httpx.Response(503, headers={"Retry-After": "0"})
            scripted = ModelRequest(role, messages, tuple(body.get("tools", ())))
            responses = [reply async for reply in fixture.receive(scripted)]
            assert len(responses) == 1
            truncate = role == "builder" and (fault == "cut" or (fault == "cut-once" and len(planning_requests) == 1))
            return _sse(responses[0], complete=not truncate)

        transport = httpx.MockTransport(transfer)
        with ExitStack() as stack:
            _offline_guards(stack, connection, audit)
            _guard_temporary_sqlite(stack, root, data)
            app = (main.create_app(private_web=web, model_transport=transport) if web is not None
                   else create_fixture_app(data_dir=data, sample_root=root / "unused", model_transport=transport))
            client = stack.enter_context(TestClient(app, base_url="http://127.0.0.1"))
            response = _submit(client, marker)
            assert response.status_code == 202 and response.json()["run_id"] == _RUN_ID, response.text
            if fault == "cancel":
                assert first_send.wait(20) and peer_send.wait(20)
                duplicate = _submit(client, marker)
                assert duplicate.status_code == 202 and duplicate.json()["run_id"] == _RUN_ID, duplicate.text
                competitor = _submit(client, "同库竞争资料", {**_HEADERS, "Idempotency-Key": "another-action"})
                assert competitor.status_code == 409 and competitor.json()["code"] == "BUSY", competitor.text
                try:
                    with TestClient(create_fixture_app(data_dir=data, sample_root=root / "unused", model_transport=transport)):
                        raise AssertionError("同库第二个应用不应取得运行租约")
                except BuildError as exc:
                    assert exc.code == "BUSY", exc
                cancelled = client.post(_RUN + "/cancel", headers={"Idempotency-Key": "cancel-same-id"})
                assert cancelled.status_code == 202, cancelled.text
            assert client.get(_RUN + "/events").status_code == 200
            status_response = client.get(_RUN)
            assert status_response.status_code == 200, status_response.text
            status = status_response.json()
            library, = client.get("/api/v1/libraries").json()
            with closing(sqlite3.connect(data / "knowledge.sqlite")) as db:
                runs = db.execute("SELECT run_id,status,cancel_requested FROM runs").fetchall()
                protocol = db.execute("SELECT task_id,chain_id,destination,version FROM build_recovery_protocols").fetchall()
                rounds = db.execute(
                    "SELECT round_id,send_count,selected_request IS NOT NULL FROM model_rounds "
                    "WHERE json_extract(step,'$[0]')='builder'"
                ).fetchall()
                attempts = db.execute(
                    "SELECT ordinal,state FROM model_attempts JOIN model_rounds USING(round_id) "
                    "WHERE json_extract(step,'$[0]')='builder' ORDER BY ordinal"
                ).fetchall()
            materials = sorted(path.read_text(encoding="utf-8") for path in (data / "runs" / _RUN_ID / "text").glob("*.txt"))
        result.put({"status": status["run"]["status"], "report": status["report"], "runs": runs, "protocol": protocol,
                    "rounds": rounds, "attempts": attempts, "calls": calls, "planning_requests": planning_requests,
                    "current": library["current_run_id"], "audit": list(audit.iterdir()) if audit.exists() else [],
                    "materials": materials})
    except BaseException:
        result.put({"error": format_exc()})
        raise


class OfflineGuardTests(TestCase):
    def test_sqlite_rejects_parent_escape_links_and_unlisted_uris_before_open(self) -> None:
        with TemporaryDirectory() as directory, ExitStack() as stack:
            parent = Path(directory).resolve()
            root = parent / "test-root"
            outside = parent / "outside.sqlite"
            funds = root / "build-funds.sqlite"
            funds_uri = funds.as_uri()
            connect = stack.enter_context(patch.object(sqlite3, "connect"))
            _guard_temporary_sqlite(stack, root, root)

            for path, uri in (
                (root / ".." / outside.name, False),
                (outside.as_uri() + "?mode=rw", True),
                (funds_uri + "?mode=anything", True),
                (funds_uri + "?mode=rw&vfs=other", True),
                (funds_uri + "?mode=rw", False),
            ):
                with self.subTest(path=path, uri=uri), self.assertRaisesRegex(AssertionError, "本次合成数据库"):
                    sqlite3.connect(path, uri=uri)

            resolve = Path.resolve

            def resolve_fixture(path: Path) -> Path:
                return outside if path == funds else resolve(path)

            # 模拟符号链接的解析结果，无需在 Windows 上申请创建链接的权限。
            with patch.object(Path, "resolve", resolve_fixture):
                with self.assertRaisesRegex(AssertionError, "本次合成数据库"):
                    sqlite3.connect(funds)
                with self.assertRaisesRegex(AssertionError, "本次合成数据库"):
                    sqlite3.connect(funds_uri + "?mode=rw", uri=True)

            connect.assert_not_called()
            sqlite3.connect(funds_uri + "?mode=rwc", uri=True)
            connect.assert_called_once_with(funds_uri + "?mode=rwc", uri=True)
            connect.return_value.execute.assert_called_once_with("PRAGMA synchronous=OFF")

    def test_file_guard_rejects_protected_bytes_before_open(self) -> None:
        with TemporaryDirectory() as directory, ExitStack() as stack:
            root = Path(directory)
            config, audit = root / "config.json", root / "audit"
            stack.enter_context(patch.object(bank_channel, "CONFIG", config))
            stack.enter_context(patch.object(model_route, "ROOT", root))
            original_open = stack.enter_context(patch.object(os, "open"))
            _offline_guards(stack, Connection("https://offline.invalid", "fixture", "fixture"), audit)

            for protected in (config, audit / "proxy.jsonl", root / ".env"):
                for path in (protected, os.fsencode(protected)):
                    with self.subTest(path=path), self.assertRaisesRegex(AssertionError, "禁止访问真实模型"):
                        os.open(path, os.O_RDONLY)

            original_open.assert_not_called()
            allowed = os.fsencode(root / "fixture.txt")
            os.open(allowed, os.O_RDONLY)
            original_open.assert_called_once_with(allowed, os.O_RDONLY)


class IsolationTests(TestCase):
    def _pair(self, private_fault: str, ordinary_fault: str) -> tuple[dict[str, Any], dict[str, Any]]:
        context = multiprocessing.get_context("spawn")
        with TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            first, second = context.Event(), context.Event()
            processes = []
            results = []
            try:
                for private, fault, signal, peer, marker in (
                    (True, private_fault, first, second, "甲库独有合成资料。"),
                    (False, ordinary_fault, second, first, "乙库独有合成资料。"),
                ):
                    queue = context.Queue()
                    process = context.Process(target=_run_web, args=(root / marker, private, fault, marker, signal, peer, queue))
                    process.start()
                    processes.append(process)
                    results.append(queue)
                left, right = (queue.get(timeout=65) for queue in results)
                for process in processes:
                    process.join(timeout=5)
                for observation in (left, right):
                    self.assertNotIn("error", observation, observation.get("error"))
                self.assertEqual([process.exitcode for process in processes], [0, 0])
            finally:
                for process in processes:
                    if process.is_alive():
                        process.terminate()
                    process.join(timeout=5)
                    process.close()
                for queue in results:
                    queue.close()
                    queue.join_thread()
        self.assertEqual(left["materials"], ["甲库独有合成资料。"])
        self.assertEqual(right["materials"], ["乙库独有合成资料。"])
        for observation in (left, right):
            self.assertEqual(len(observation["runs"]), 1)
            self.assertEqual(observation["runs"][0][:2], (_RUN_ID, observation["status"]))
            self.assertEqual(len(observation["protocol"]), 1)
            self.assertEqual(observation["protocol"][0][:2], (_RUN_ID, _RUN_ID))
            self.assertEqual(observation["audit"], [])
        if private_fault == ordinary_fault == "unavailable":
            self.assertEqual(left["protocol"][0][2], right["protocol"][0][2])
        else:
            self.assertNotEqual(left["protocol"][0][2], right["protocol"][0][2])
        return left, right

    def _check_retry(self, observation: dict[str, Any], *, selected: bool) -> None:
        self.assertEqual(len(observation["rounds"]), 1)
        self.assertEqual(observation["rounds"][0][1:], (2, int(selected)))
        self.assertEqual(observation["attempts"], [(1, "revoked"), (2, "selected" if selected else "revoked")])
        first, second = observation["planning_requests"]
        self.assertEqual(first, second)

    def test_rate_limit_retries_and_publishes_while_other_library_exhausts_disconnects(self) -> None:
        left, right = self._pair("rate", "cut")
        self.assertEqual(left["status"], "ready", left["report"])
        self.assertEqual(left["current"], _RUN_ID)
        self.assertEqual(right["status"], "failed", right["report"])
        self.assertIsNone(right["current"])
        self.assertEqual(right["calls"], ["builder", "builder"])
        self._check_retry(left, selected=True)
        self._check_retry(right, selected=False)
        self.assertEqual(left["rounds"][0][0], right["rounds"][0][0])

    def test_cancel_and_same_library_competition_do_not_stop_peer_recovery(self) -> None:
        left, right = self._pair("cut-once", "cancel")
        self.assertEqual(left["status"], "ready", left["report"])
        self.assertEqual(left["current"], _RUN_ID)
        self._check_retry(left, selected=True)
        self.assertEqual(right["status"], "cancelled", right["report"])
        self.assertEqual(right["runs"], [(_RUN_ID, "cancelled", 1)])
        self.assertEqual(right["calls"], ["builder"])
        self.assertEqual(right["rounds"][0][1:], (1, 0))
        self.assertEqual(right["attempts"], [(1, "revoked")])
        self.assertIsNone(right["current"])

    def test_shared_service_unavailable_is_reported_without_publication(self) -> None:
        left, right = self._pair("unavailable", "unavailable")
        for observation in (left, right):
            self.assertEqual(observation["status"], "failed", observation["report"])
            self.assertTrue(observation["report"]["failures"])
            self.assertIsNone(observation["current"])
            self._check_retry(observation, selected=False)
