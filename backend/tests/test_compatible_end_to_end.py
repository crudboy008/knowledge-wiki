"""通过双应用入口，用合成模型回执验证兼容路由、建库及两侧问答。"""

from __future__ import annotations

import asyncio
import json
import os
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import TYPE_CHECKING, Any, cast
from unittest.mock import patch

import httpx
from fastapi.testclient import TestClient

if TYPE_CHECKING:
    from backend.tests.test_public_build import _Model
    from backend.wiki.runtime.protocol import ModelReply, Role

_BASE_URL = "https://models.example.invalid/compatible/v1"
_MODEL = "qwen-plus"
_KEY = "synthetic-end-to-end-key"
_SOURCE = "星桥已实施登记，登记期限为三年。"


def _deny(*args: object, **kwargs: object) -> None:
    raise AssertionError("离线联验禁止实际网络与 Magpie 进程")


async def _load_fixture(fixture: _Model, role: Role, body: dict[str, Any]) -> ModelReply:
    from backend.wiki.runtime.protocol import ModelRequest

    request = ModelRequest(role, tuple(body["messages"]), tuple(body.get("tools", ())))
    reply, = [item async for item in fixture.receive(request)]
    return reply


class _CompatibleTransport:
    def __init__(self) -> None:
        from backend.tests.test_public_build import _Model

        self.fixture = _Model()
        self.roles: list[str] = []
        self.reads: dict[str, str] = {}
        self.errors: list[Exception] = []

    async def __call__(self, request: httpx.Request) -> httpx.Response:
        try:
            assert request.method == "POST", request.method
            assert str(request.url) == f"{_BASE_URL}/chat/completions", request.url
            assert request.headers.get("authorization") == f"Bearer {_KEY}"
            assert "x-opencode-session" not in request.headers
            body = json.loads(request.content)
            assert body["model"] == _MODEL
            assert body["stream"] is True
            assert "reasoning_effort" not in body
            task = json.loads(body["messages"][1]["content"])
            role: Role
            if "本轮用户问题" in task:
                role = "analyst"
            elif "完整问题" in task:
                role = "baseline"
            elif "batches" in task:
                role = "builder"
            elif "实际冻结疑问数" in task:
                role = "resolver"
            elif "核查总数" in task:
                role = "organizer"
            elif "解疑状态" in task:
                role = "analyzer"
            else:
                role = "extractor"
            self.roles.append(role)
            delta: dict[str, Any]
            if role in ("analyst", "baseline"):
                delta = self._answer(role, task, body["messages"])
            else:
                reply = await _load_fixture(self.fixture, role, body)
                delta = reply.tool_message()
                if not reply.calls:
                    delta.pop("tool_calls")

            calls = delta.get("tool_calls")
            if isinstance(calls, list):
                for index, call in enumerate(calls):
                    assert isinstance(call, dict)
                    call["index"] = index
            finish = "tool_calls" if calls else "stop"
            frames = (
                {"model": _MODEL, "choices": [{"delta": delta, "finish_reason": None}]},
                {"choices": [{"delta": {}, "finish_reason": finish}]},
                {"choices": [], "usage": {"prompt_tokens": 120, "completion_tokens": 28}},
            )
            sse = "".join(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n" for frame in frames)
            return httpx.Response(200, text=sse + "data: [DONE]\n\n",
                                  headers={"Content-Type": "text/event-stream"})
        except Exception as error:
            self.errors.append(error)
            raise

    def _answer(self, role: Role, task: dict[str, Any], messages: list[dict[str, Any]]) -> dict[str, Any]:
        assert task.get("本轮用户问题", task.get("完整问题")) == "星桥是否已实施登记？"
        outputs = [json.loads(item["content"]) for item in messages if item["role"] == "tool"]
        assert all(item["ok"] for item in outputs), outputs
        if role == "analyst":
            index = task["本版目录入口"]["页面编号"]
            stages = [
                ("read_lines", {"scope": "wiki", "target": index, "start": 1, "end": 60}),
                ("read_lines", {"scope": "wiki", "target": "star", "start": 1, "end": 60}),
            ]
        else:
            stages = [
                ("search", {"scope": "raw", "query": "星桥", "cursor": None}),
                ("read_lines", {"scope": "raw", "target": "d0001", "start": 1, "end": 1}),
            ]
        if len(outputs) < len(stages):
            tool, arguments = stages[len(outputs)]
            return {"role": "assistant", "tool_calls": [{
                "id": f"{role}-{len(outputs)}", "type": "function",
                "function": {"name": tool, "arguments": json.dumps(arguments, ensure_ascii=False)},
            }]}
        assert len(outputs) == len(stages), outputs
        if role == "analyst":
            assert any("[[star]]" in line for line in outputs[0]["data"]["lines"]), outputs[0]
        else:
            assert {item["target"] for item in outputs[0]["data"]["hits"]} == {"d0001"}, outputs[0]
        result = outputs[-1]["data"]
        assert any("已实施登记" in line for line in result["lines"]), result
        citation, = result["citations"]
        self.reads[role] = citation
        return {"role": "assistant", "content": f"星桥已实施登记 [{citation}]。"}


def _check_answer(
    client: TestClient, url: str, side: dict[str, Any], transport: _CompatibleTransport,
) -> dict[str, Any]:
    response = client.get(url + "/events", params={"stream_id": side["stream_id"]})
    assert response.status_code == 200, response.text
    assert not transport.errors, transport.errors
    events = [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]
    terminal, = (event for event in events if event["result"] is not None)
    assert terminal == events[-1] and terminal["kind"] == "done", events
    expected = "星桥已实施登记 [1]。"
    deltas = [event["delta"] for event in events if event["kind"] == "delta"]
    if deltas:
        assert "".join(deltas) == expected
    answer = terminal["result"]
    assert answer["status"] == "done" and answer["evidence"] == "cited", answer
    assert answer["answer"] == expected, answer
    citation, = answer["citations"]
    return cast(dict[str, Any], citation)


def _check_app(client: TestClient, transport: _CompatibleTransport) -> str:
    receipt = client.post("/api/v1/runs", headers={"Idempotency-Key": "offline-build"},
                          files={"files": ("合成材料.txt", _SOURCE.encode("utf-8"))},
                          data={"confirmed": "true"})
    assert receipt.status_code == 202, receipt.text
    run_id = cast(str, receipt.json()["run_id"])
    run_url = f"/api/v1/runs/{run_id}"
    assert client.get(run_url + "/events").status_code == 200
    assert not transport.errors, transport.errors
    detail = client.get(run_url).json()
    assert detail["run"]["status"] == "ready", detail["report"]
    assert set(transport.roles) >= {"builder", "extractor", "analyzer", "organizer"}
    assert client.get(run_url + "/citations/d0001-c0001").status_code == 200

    chat = client.post("/api/v1/chats", json={"run_id": run_id}, headers={"Idempotency-Key": "offline-chat"})
    assert chat.status_code == 201, chat.text
    turns = f"/api/v1/chats/{chat.json()['chat_id']}/turns"
    asked = client.post(turns, json={"question": "星桥是否已实施登记？"},
                        headers={"Idempotency-Key": "offline-question"})
    assert asked.status_code == 202, asked.text
    turn = asked.json()
    turn_url = f"{turns}/{turn['turn_no']}"
    wiki_citation = _check_answer(client, turn_url, turn["wiki"], transport)

    compared = client.post(turn_url + "/compare", headers={"Idempotency-Key": "offline-compare"})
    assert compared.status_code == 202, compared.text
    raw_citation = _check_answer(client, turn_url, compared.json()["raw"], transport)
    assert wiki_citation["cid"] == raw_citation["cid"] == "d0001-c0001"
    assert transport.reads == {"analyst": "d0001-c0001", "baseline": "d0001-c0001"}
    return run_id


def _exercise_apps() -> None:
    # 进程环境来自本测试。应用导入时也不探测工作区的本机配置。
    exists = Path.exists
    is_symlink = Path.is_symlink

    def entry_exists(path: Path) -> bool:
        return path.name != ".env" and exists(path)

    def entry_is_symlink(path: Path) -> bool:
        return path.name != ".env" and is_symlink(path)

    read_text = Path.read_text

    def public_text(path: Path, encoding: str | None = None, errors: str | None = None) -> str:
        assert path.name != ".env", "禁止读取工作区本机配置"
        return read_text(path, encoding=encoding, errors=errors)

    with (
        TemporaryDirectory() as directory,
        patch.object(Path, "exists", entry_exists),
        patch.object(Path, "is_symlink", entry_is_symlink),
        patch.object(Path, "read_text", public_text),
        patch.object(httpx.AsyncHTTPTransport, "handle_async_request", _deny),
        patch.object(httpx.HTTPTransport, "handle_request", _deny),
        patch.object(asyncio, "create_subprocess_exec", _deny),
        patch.object(subprocess, "Popen", _deny),
    ):
        from backend.tests.test_one_entry import create_fixture_app
        from backend.wiki import main, model_route
        from backend.wiki.private_web import PrivateWebRoot
        root = Path(directory).resolve()
        connect = sqlite3.connect

        def connect_temp(database: Path | str, *args: Any, **kwargs: Any) -> sqlite3.Connection:
            on_disk = database != ":memory:"
            if on_disk:
                assert Path(database).resolve().is_relative_to(root), database
            connection: sqlite3.Connection = connect(database, *args, **kwargs)
            if on_disk:
                # 保留事务和磁盘读取，临时数据库无需等待每次提交的物理刷盘。
                connection.execute("PRAGMA synchronous=OFF")
            return connection
        assert model_route.COMPAT_MODE and not model_route.BANK_EVAL and not model_route.MAGPIE_MODE
        with (
            patch.object(sqlite3, "connect", side_effect=connect_temp),
            patch("backend.tests.test_one_entry._open_fixture_funds", side_effect=_deny),
        ):
            for mode in ("历史合成装配", "桌面产品入口"):
                handler = _CompatibleTransport()
                transport = httpx.MockTransport(handler)
                if mode == "历史合成装配":
                    app = create_fixture_app(data_dir=root / mode, sample_root=root / "无样例", model_transport=transport)
                else:
                    app = main.create_app(private_web=PrivateWebRoot(root / mode), model_transport=transport)
                with TestClient(app, base_url="http://127.0.0.1") as client:
                    client.headers["X-Wiki-Instance"] = app.state.wiki_instance
                    try:
                        run_id = _check_app(client, handler)
                        assert "scripts.bank_channel" not in sys.modules
                        assert app.state.destination_digest == model_route.application_connection().destination_digest
                    except AssertionError as error:
                        raise AssertionError(f"{mode}失败：{error}") from error

            other_root = PrivateWebRoot(root / "另一个桌面数据根")
            offline_transport = httpx.MockTransport(_deny)
            other_app = main.create_app(private_web=other_root, model_transport=offline_transport)
            with TestClient(other_app, base_url="http://127.0.0.1") as client:
                assert client.get("/api/v1/runs").json() == []
                assert client.get(f"/api/v1/runs/{run_id}").status_code == 404
                headers = {"Idempotency-Key": "other-root", "X-Wiki-Instance": other_app.state.wiki_instance}
                chat = client.post("/api/v1/chats", json={"run_id": run_id}, headers=headers)
                assert chat.status_code == 404, chat.text


class CompatibleEndToEndTests(unittest.TestCase):
    def test_normal_and_private_build_and_both_answers_use_compatible_route(self) -> None:
        # 仅继承 Python 和系统临时目录所需的路径，避免复用任何本机运行配置。
        environment = {name: os.environ[name] for name in ("SystemRoot", "TEMP", "TMP", "TMPDIR") if name in os.environ}
        environment.update({"LLM_BASE_URL": _BASE_URL, "LLM_MODEL": _MODEL, "LLM_API_KEY": _KEY})
        result = subprocess.run(
            [sys.executable, "-B", "-X", "utf8", "-c",
             "from backend.tests.test_compatible_end_to_end import _exercise_apps; _exercise_apps()"],
            cwd=Path(__file__).resolve().parents[2], env=environment, capture_output=True,
            encoding="utf-8", check=False, timeout=90,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
