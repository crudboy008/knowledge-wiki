"""在两个专用网页进程中并行验收合成建库，HTTP 由内存替身处理。"""

from __future__ import annotations

import asyncio
import json
import multiprocessing
import os
import sqlite3
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
from hashlib import sha256
from multiprocessing.connection import Connection as PipeEnd
from multiprocessing.synchronize import Barrier
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from traceback import format_exc
from typing import Any
from unittest import TestCase
from unittest.mock import patch
from uuid import UUID, uuid4

import httpx
from fastapi.testclient import TestClient

from backend.tests.test_c42_isolation import _role, _sse
from backend.tests.test_kw25_delivery import NoFactModel
from backend.wiki import main, model_route
from backend.wiki.model_route import Connection
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.gateway import ApplicationModel
from backend.wiki.runtime.protocol import ModelRequest
from scripts import bank_channel


_API = "/api/v1/runs"
_ENDPOINT = "https://dual-web.invalid/v1/chat/completions"
_INITIAL = "r-" + "4" * 32
_HEADERS = {"X-Library-Id": "default", "Idempotency-Key": "same-intake"}
_FILENAME = "同名合成资料.md"
_SHARED = "双库共同合成段"
_LEFT = "甲库专属合成标记"
_RIGHT = "乙库专属合成标记"
_TIMEOUT = 75
_BUILD_TIMEOUT = 240


def _content(marker: str) -> str:
    return f"{_SHARED}，{marker}。"


def _offline_access(web: PrivateWebRoot, violations: list[str]) -> None:
    """在子进程安装审计钩子，涵盖 builtins.open、io.open 和 os.open。"""
    project = main.PROJECT_DIR.resolve()
    code_dirs = tuple(project / name for name in ("backend", "config", "contracts", "frontend", "scripts"))
    runtime_dirs = (Path(sys.base_prefix).resolve(), Path(sys.prefix).resolve())
    magpie = bank_channel.CONFIG.resolve()
    databases = {web.data / "knowledge.sqlite"}
    read_only_uris = {f"{database.as_uri()}?mode=ro" for database in databases}

    def deny(reason: str) -> None:
        violations.append(reason)
        raise AssertionError(reason)

    def guard(event: str, args: tuple[Any, ...]) -> None:
        if event == "sqlite3.connect":
            database = os.fsdecode(args[0])
            if database == ":memory:" or database in read_only_uris:
                return
            if Path(database).resolve() not in databases:
                deny("只能打开本专用库的 SQLite 文件")
        elif event == "open" and not isinstance(args[0], int):
            path = Path(os.fsdecode(args[0])).resolve()
            if path.name.casefold().startswith(".env") or path.is_relative_to(magpie) or path.is_relative_to(web.audit):
                deny("禁止读取真实模型配置或代理档案")
            writes = args[2] & (os.O_WRONLY | os.O_RDWR | os.O_CREAT | os.O_TRUNC | os.O_APPEND)
            if not path.is_relative_to(web.root) and (
                writes or not any(path.is_relative_to(folder) for folder in (*code_dirs, *runtime_dirs))
            ):
                deny("禁止在本专用库以外读写运行资料")
        elif event in ("subprocess.Popen", "socket.getaddrinfo"):
            deny("离线专用网页禁止启动外部命令或解析模型地址")

    sys.addaudithook(guard)


def _submit(client: TestClient, marker: str, *, action: str = "same-intake") -> Any:
    return client.post(_API, headers={**_HEADERS, "Idempotency-Key": action}, data={"confirmed": "true"},
                       files={"files": (_FILENAME, _content(marker).encode(), "text/markdown")})


def _resume(client: TestClient, calls: list[str]) -> str:
    preview = client.get(f"{_API}/{_INITIAL}/resume-preview", headers=_HEADERS).json()
    assert preview["eligible"] and preview["resume_stage"] == "extractor", preview
    rounds = preview["extra_rounds"]
    assert len(rounds) == 1 and not calls, preview
    fields = [("confirmed", (None, "true")), ("resume_run_id", (None, _INITIAL)),
              ("resume_stage", (None, "extractor")), ("preview_digest", (None, preview["preview_digest"]))]

    def confirm(action: str, *, authorize: bool) -> Any:
        body = [*fields, ("extra_rounds", (None, rounds[0]))] if authorize else fields
        return client.post(_API, headers={**_HEADERS, "Idempotency-Key": action}, files=body)

    unconfirmed = confirm("no-extra", authorize=False)
    assert unconfirmed.status_code == 422 and not calls, unconfirmed.text
    with ThreadPoolExecutor(max_workers=2) as pool:
        futures = [pool.submit(confirm, action, authorize=True) for action in ("same-resume", "other-resume")]
        responses = [future.result(timeout=_TIMEOUT) for future in futures]
    replay = confirm("same-resume", authorize=True)
    for response in (*responses, replay):
        assert response.status_code == 202, response.text
    successor = replay.json()["run_id"]
    assert successor != _INITIAL and all(response.json()["run_id"] == successor for response in responses)
    return str(successor)


def _verify_published_wiki(root: Path, registered: dict[str, str], other: str) -> None:
    assert "wiki/_index.md" in registered, registered
    expected = {path for path in registered if path.startswith("wiki/")}
    actual = {file.relative_to(root).as_posix() for file in (root / "wiki").rglob("*") if file.is_file()}
    assert actual == expected, (f"知识页与发布登记不一致，未登记：{sorted(actual - expected)}，"
                                f"缺少：{sorted(expected - actual)}")
    foreign_marker = other.encode("utf-8")
    for relative_path, digest in registered.items():
        body = (root / relative_path).read_bytes()
        assert sha256(body).hexdigest() == digest, relative_path
        if relative_path in expected:
            assert foreign_marker not in body, f"发布知识页含对侧库标记：{relative_path}"


def _snapshot(web: PrivateWebRoot, client: TestClient, run_id: str, own: str, other: str) -> dict[str, Any]:
    run_url = f"{_API}/{run_id}"
    deadline = monotonic() + _BUILD_TIMEOUT
    while True:
        response = client.get(run_url, params={"view": "progress"})
        assert response.status_code == 200, response.text
        progress = response.json()
        if progress["run"]["status"] not in ("queued", "running"):
            break
        assert monotonic() < deadline, progress
        sleep(1)
    detail = client.get(run_url).json()
    library, = client.get("/api/v1/libraries").json()
    current = library["current_run_id"]
    page = client.get(run_url + "/pages/_index")
    if current is None:
        assert page.status_code != 200, page.text
    else:
        assert current == run_id and page.status_code == 200, page.text
    with closing(sqlite3.connect(web.data / "knowledge.sqlite")) as db:
        runs = db.execute("SELECT run_id,status,cancel_requested FROM runs ORDER BY run_id").fetchall()
        assert db.execute("SELECT current_run_id FROM libraries").fetchall() == [(current,)]
        documents = db.execute("SELECT run_id,display_name,sha256 FROM documents ORDER BY run_id").fetchall()
        memberships = db.execute("SELECT run_id,library_id FROM library_run_index ORDER BY run_id").fetchall()
        protocols = db.execute("SELECT task_id,chain_id,destination FROM build_recovery_protocols ORDER BY task_id").fetchall()
        planner = db.execute(
            "SELECT a.task_id,a.ordinal,a.state,r.round_id FROM model_attempts a JOIN model_rounds r USING(round_id)"
            " WHERE json_extract(r.step,'$[0]')='builder' ORDER BY a.ordinal"
        ).fetchall()
        successors = db.execute("SELECT source_id,run_id,library_id FROM extraction_resumes").fetchall()
        grants = db.execute("SELECT task_id,consumed_by IS NOT NULL FROM model_extra_authorizations").fetchall()
        published = db.execute("SELECT run_id,relative_path,sha256 FROM published_files").fetchall()
    assert memberships == [(run, "default") for run, _, _ in runs], memberships
    assert {item[0] for item in protocols} == {run for run, _, _ in runs}, protocols
    assert all(chain == _INITIAL for _, chain, _ in protocols), protocols
    assert documents == [(run, _FILENAME, sha256(_content(own).encode()).hexdigest()) for run, _, _ in runs], documents
    assert {path.name for path in (web.data / "runs").iterdir()} == {run for run, _, _ in runs}
    for run, _, _ in runs:
        files = list((web.data / "runs" / run / "text").glob("*.txt"))
        assert [file.read_text(encoding="utf-8") for file in files] == [_content(own)]
        assert other not in files[0].read_text(encoding="utf-8")
    assert {run for run, _, _ in published} == ({current} if current else set()), published
    if current is not None:
        _verify_published_wiki(web.data / "runs" / current, {path: digest for _, path, digest in published}, other)
    assert not list(web.audit.iterdir())
    return {"runs": runs, "planner": planner, "successors": successors, "grants": grants, "current": current,
            "protocols": protocols, "failures": detail["report"]["failures"]}


def _run_web(root: Path, limit: int, own: str, other: str, fault: str, overlap: Barrier, result: PipeEnd) -> None:
    try:
        web = PrivateWebRoot(root, concurrency=limit)
        model = NoFactModel()
        key = "one-shared-synthetic-key"
        connection = Connection(_ENDPOINT, model_route.MODEL, key)
        calls: list[str] = []
        planning: list[dict[str, Any]] = []
        seen_source = False
        violations: list[str] = []
        _offline_access(web, violations)

        async def transfer(request: httpx.Request) -> httpx.Response:
            nonlocal seen_source
            assert str(request.url) == _ENDPOINT and request.headers.get("Authorization") == f"Bearer {key}"
            body = json.loads(request.content)
            assert body["model"] == connection.model and body["stream"] is True
            messages = tuple(body["messages"])
            role = _role(json.loads(messages[1]["content"]))
            calls.append(role)
            seen_source |= any(own in str(message.get("content")) and _SHARED in str(message.get("content"))
                               for message in messages)
            assert all(other not in str(message.get("content")) for message in messages)
            if role == "builder":
                planning.append(body)
                if len(planning) == 1:
                    await asyncio.to_thread(overlap.wait, _TIMEOUT)
                    if fault == "cancel":
                        await asyncio.sleep(_TIMEOUT)
                        raise AssertionError("取消未回收该库的模型传输")
                    if fault == "rate":
                        return httpx.Response(429, headers={"Retry-After": "0"},
                                              json={"error": {"code": "rate_limit_exceeded"}})
                if fault == "unavailable":
                    return httpx.Response(503, headers={"Retry-After": "0"})
            scripted = ModelRequest(role, messages, tuple(body.get("tools", ())))
            reply, = [item async for item in model.receive(scripted)]
            return _sse(reply, complete=not (role == "builder" and fault == "cut" and len(planning) == 1))

        with ExitStack() as stack:
            denied = AssertionError("禁止真实模型传输或代理调用")
            for module, name in (
                (main, "project_key"), (model_route, "_local_values"), (bank_channel, "PrivateWebChannel"),
                (bank_channel, "audit_provider"), (bank_channel, "cli"),
                (httpx.AsyncHTTPTransport, "handle_async_request"),
            ):
                stack.enter_context(patch.object(module, name, side_effect=denied))
            stack.enter_context(patch("backend.wiki.runtime.gateway.WorkerTransport", side_effect=denied))
            stack.enter_context(patch.object(main, "application_connection", return_value=connection))
            identifiers = [UUID(hex=_INITIAL[2:])] if fault != "recover" else []

            def next_run_id() -> UUID:
                # 两个空库首号一致，其他受理调用各自获得不同候选号。
                return identifiers.pop() if identifiers else uuid4()

            stack.enter_context(patch("backend.wiki.application.material_intake.uuid4", side_effect=next_run_id))
            application_model = stack.enter_context(patch.object(main, "ApplicationModel", wraps=ApplicationModel))
            build_graph = stack.enter_context(patch.object(main, "BuildGraph", wraps=BuildGraph))
            transport = httpx.MockTransport(transfer)
            client = stack.enter_context(TestClient(
                main.create_app(private_web=web, model_transport=transport), base_url="http://127.0.0.1",
            ))
            assert application_model.call_args.kwargs["concurrency"] == limit
            assert build_graph.call_args.kwargs["batch_parallelism"] == limit
            if fault == "recover":
                run_id = _resume(client, calls)
            else:
                response = _submit(client, own)
                assert response.status_code == 202 and response.json()["run_id"] == _INITIAL, response.text
                run_id = _INITIAL
            if fault == "cancel":
                # 主线程作为第三方参与同一屏障，确保两笔发送均已到达且本库仍在执行。
                overlap.wait(_TIMEOUT)
                replay = _submit(client, own)
                assert replay.status_code == 202 and replay.json()["run_id"] == _INITIAL, replay.text
                competitor = _submit(client, "同库竞争请求", action="other-intake")
                assert (competitor.status_code, competitor.json()["code"]) == (409, "BUSY"), competitor.text
                try:
                    with web.hold(main.PROJECT_DIR):
                        raise AssertionError("同数据根不应接受第二个专用网页")
                except ValueError as error:
                    assert "已有运行进程" in str(error), str(error)
                stopped = client.post(f"{_API}/{run_id}/cancel", headers={"Idempotency-Key": "same-cancel"})
                assert stopped.status_code == 202, stopped.text
            observation = _snapshot(web, client, run_id, own, other)
        assert not violations, violations
        if observation["current"] is not None:
            assert seen_source, "成功建库的真实模型报文未出现本库合成原文"
        if len(planning) == 2:
            assert planning[0] == planning[1], "补试改写了规划输入"
        result.send({**observation, "calls": calls, "planning": len(planning), "limit": web.concurrency})
    except BaseException:
        result.send({"error": format_exc()})
        raise
    finally:
        result.close()


class DualPrivateWebTests(TestCase):
    def _pair(self, temp: Path, left: str, right: str) -> tuple[dict[str, Any], dict[str, Any]]:
        context = multiprocessing.get_context("spawn")
        overlap = context.Barrier(3 if "cancel" in (left, right) else 2)
        children = []
        with ExitStack() as stack:
            try:
                for name, limit, own, other, fault in (
                    ("left", 6, _LEFT, _RIGHT, left), ("right", 4, _RIGHT, _LEFT, right),
                ):
                    receiver, sender = context.Pipe(duplex=False)
                    stack.enter_context(receiver)
                    with sender:
                        child = context.Process(target=_run_web,
                                                args=(temp / name, limit, own, other, fault, overlap, sender))
                        child.start()
                        children.append((child, receiver))
                observations = []
                for child, receiver in children:
                    self.assertTrue(receiver.poll(_BUILD_TIMEOUT + _TIMEOUT), f"子进程 {child.pid} 未交付结果")
                    observed = receiver.recv()
                    self.assertNotIn("error", observed, observed.get("error"))
                    child.join(timeout=5)
                    self.assertEqual(child.exitcode, 0)
                    observations.append(observed)
            finally:
                for child, _ in children:
                    if child.is_alive():
                        child.terminate()
                    child.join(timeout=5)
                    child.close()
        first, second = observations
        self.assertEqual((first["limit"], second["limit"]), (6, 4))
        first_original = next(row for row in first["protocols"] if row[0] == _INITIAL)
        second_original = next(row for row in second["protocols"] if row[0] == _INITIAL)
        self.assertEqual(first_original, second_original)
        self.assertEqual(first["planner"][0][3], second["planner"][0][3])
        return first, second

    def _planner(self, observation: dict[str, Any], expected: list[tuple[str, int, str]]) -> None:
        self.assertEqual([item[:3] for item in observation["planner"]], expected)
        self.assertEqual(len({item[3] for item in observation["planner"]}), 1)

    def test_published_wiki_rejects_unregistered_files_and_digest_matched_foreign_text(self) -> None:
        for own, other in ((_LEFT, _RIGHT), (_RIGHT, _LEFT)):
            with self.subTest(own=own), TemporaryDirectory(prefix="test-dual44-wiki-") as directory:
                root = Path(directory)
                index = root / "wiki" / "_index.md"
                nested = index.parent / "nested"
                nested.mkdir(parents=True)
                clean = _content(own).encode("utf-8")
                index.write_bytes(clean)
                registered = {"wiki/_index.md": sha256(clean).hexdigest()}
                _verify_published_wiki(root, registered, other)

                extra = nested / "unregistered.txt"
                extra.write_bytes(clean)
                with self.subTest(violation="未登记文件"), self.assertRaisesRegex(
                    AssertionError, "未登记.*wiki/nested/unregistered.txt",
                ):
                    _verify_published_wiki(root, registered, other)
                extra.unlink()

                foreign = _content(other).encode("utf-8")
                index.write_bytes(foreign)
                registered["wiki/_index.md"] = sha256(foreign).hexdigest()
                with self.subTest(violation="摘要一致的污染"), self.assertRaisesRegex(
                    AssertionError, "对侧库标记.*wiki/_index.md",
                ):
                    _verify_published_wiki(root, registered, other)

    def test_parallel_private_roots_recover_independent_rate_limit_and_disconnect(self) -> None:
        with TemporaryDirectory(prefix="test-dual44-") as directory:
            left, right = self._pair(Path(directory).resolve(), "rate", "cut")
        for observation in (left, right):
            self.assertEqual(observation["runs"], [(_INITIAL, "ready", 0)])
            self.assertEqual(observation["current"], _INITIAL)
            self.assertEqual(observation["planning"], 2)
            self._planner(observation, [(_INITIAL, 1, "revoked"), (_INITIAL, 2, "selected")])

    def test_same_root_competition_and_cancellation_leave_other_private_root_running(self) -> None:
        with TemporaryDirectory(prefix="test-dual44-") as directory:
            left, right = self._pair(Path(directory).resolve(), "cancel", "cut")
        self.assertEqual(left["runs"], [(_INITIAL, "cancelled", 1)])
        self.assertEqual(left["calls"], ["builder"])
        self.assertIsNone(left["current"])
        self._planner(left, [(_INITIAL, 1, "revoked")])
        self.assertEqual(right["runs"], [(_INITIAL, "ready", 0)])
        self.assertEqual(right["current"], _INITIAL)
        self._planner(right, [(_INITIAL, 1, "revoked"), (_INITIAL, 2, "selected")])

    def test_shared_outage_reports_both_failures_and_reopened_roots_publish_one_successor_each(self) -> None:
        with TemporaryDirectory(prefix="test-dual44-") as directory:
            temp = Path(directory).resolve()
            failed = self._pair(temp, "unavailable", "unavailable")
            for observation in failed:
                self.assertEqual(observation["runs"], [(_INITIAL, "failed", 0)])
                self.assertTrue(observation["failures"])
                self.assertIsNone(observation["current"])
                self.assertEqual(observation["calls"], ["builder", "builder"])
                self._planner(observation, [(_INITIAL, 1, "revoked"), (_INITIAL, 2, "revoked")])
            resumed = self._pair(temp, "recover", "recover")
        for observation in resumed:
            successor = observation["current"]
            self.assertIsNotNone(successor)
            self.assertCountEqual(observation["runs"], [(_INITIAL, "failed", 0), (successor, "ready", 0)])
            self.assertEqual(observation["successors"], [(_INITIAL, successor, "default")])
            self.assertEqual(observation["grants"], [(successor, 1)])
            self.assertEqual(observation["planning"], 1)
            self._planner(observation, [(_INITIAL, 1, "revoked"), (_INITIAL, 2, "revoked"),
                                        (successor, 3, "selected")])
