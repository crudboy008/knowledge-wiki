"""在正常应用入口注入合成传输，验证问答恢复和旧流隔离。"""

import asyncio
import json
import sqlite3
from collections.abc import AsyncGenerator, AsyncIterator, Mapping
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest import TestCase
from unittest.mock import patch

import httpx
from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.tests.release_fixture import prepare_release
from backend.tests.test_one_entry import create_fixture_app
from backend.wiki import main
from backend.wiki.application.chat_service import AnswerEvent, ChatService
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, SourceInput
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.model_route import MODEL, Connection


_CONNECTION = Connection("https://answer.example.invalid/v1/chat/completions", MODEL, "test-key")
_QUESTION = "合成主体如何登记？"
_FAILED_WIKI_DRAFT = "首笔未完成正文"
_READ = {"tool_calls": [{
    "index": 0, "id": "read", "type": "function",
    "function": {"name": "read_lines",
                 "arguments": '{"scope":"raw","target":"d0001","start":1,"end":1}'},
}]}


class _InterruptedStream(httpx.AsyncByteStream):
    def __init__(self, body: bytes, subscribed: asyncio.Event) -> None:
        self.body = body
        self.subscribed = subscribed

    async def __aiter__(self) -> AsyncIterator[bytes]:
        yield self.body
        await asyncio.wait_for(self.subscribed.wait(), timeout=5)


def _response(
    delta: dict[str, Any], *, interrupted: bool = False, subscribed: asyncio.Event | None = None,
) -> httpx.Response:
    frames: list[dict[str, object]] = [{"choices": [{"index": 0, "delta": delta, "finish_reason": None}]}]
    if not interrupted:
        reason = "tool_calls" if "tool_calls" in delta else "stop"
        frames.append({"choices": [{"index": 0, "delta": {}, "finish_reason": reason}]})
        frames.append({"choices": [], "usage": {"prompt_tokens": 5, "completion_tokens": 4}})
    sse = "".join(f"data: {json.dumps(frame, ensure_ascii=False)}\n\n" for frame in frames)
    if subscribed is not None:
        assert interrupted
        return httpx.Response(200, stream=_InterruptedStream(sse.encode(), subscribed),
                              headers={"Content-Type": "text/event-stream"})
    return httpx.Response(200, text=sse + ("" if interrupted else "data: [DONE]\n\n"),
                          headers={"Content-Type": "text/event-stream"})


class ChatRecoveryTest(TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        store = KnowledgeStore(self.root)
        try:
            intake = MaterialIntake(store, {"test": BuiltinSample("合成资料", (
                SourceInput("原文.md", "合成主体登记有效。\n".encode(), simulated=True),
            ))})
            accepted = intake.accept(BuildSelection(True, sample_id="test"), "fixture")
            prepared = intake.start(accepted.run.run_id)
            store.publish(prepared.run_id, prepare_release(store.path(prepared.run_id), prepared))
            self.run_id = prepared.run_id
        finally:
            store.close()
        self.requests: list[dict[str, Any]] = []
        self.replies: list[httpx.Response] = []
        self.enterContext(patch.object(main, "COMPAT_MODE", True))
        self.enterContext(patch.object(main, "application_connection", return_value=_CONNECTION))

    def _client(self) -> TestClient:
        async def send(request: httpx.Request) -> httpx.Response:
            self.assertEqual(str(request.url), _CONNECTION.endpoint)
            self.assertEqual(request.headers["Authorization"], "Bearer test-key")
            self.requests.append(json.loads(request.content))
            if not self.replies:
                raise AssertionError("意外模型请求")
            return self.replies.pop(0)

        return TestClient(create_fixture_app(data_dir=self.root, sample_root=self.root / "empty",
                                             model_transport=httpx.MockTransport(send)))

    @staticmethod
    def _headers(client: TestClient, key: str) -> dict[str, str]:
        return {"X-Wiki-Instance": cast(FastAPI, client.app).state.wiki_instance, "Idempotency-Key": key}

    def _chat(self, client: TestClient) -> str:
        response = client.post("/api/v1/chats", headers=self._headers(client, "chat"), json={"run_id": self.run_id})
        self.assertEqual(response.status_code, 201, response.text)
        return f"/api/v1/chats/{response.json()['chat_id']}"

    def _events(self, client: TestClient, path: str, stream_id: str, after: int = 0) -> list[dict[str, Any]]:
        response = client.get(path + "/events", params={"stream_id": stream_id},
                              headers={"Last-Event-ID": str(after)})
        self.assertEqual(response.status_code, 200, response.text)
        return [json.loads(line[6:]) for line in response.text.splitlines() if line.startswith("data: ")]

    def _wiki(self, client: TestClient, chat: str, *, failed_preview: bool = False) -> tuple[str, dict[str, Any]]:
        posted = client.post(chat + "/turns", headers=self._headers(client, "ask"), json={"question": _QUESTION})
        self.assertEqual(posted.status_code, 202, posted.text)
        path = f"{chat}/turns/1"
        stream_id = posted.json()["wiki"]["stream_id"]
        events = self._events(client, path, stream_id)
        final = events[-1]
        self.assertEqual(final["kind"], "done", events)
        self.assertEqual(len([event for event in events if event["result"] is not None]), 1)
        official = [event for event in events if event["kind"] != "preview"]
        self.assertNotIn(_FAILED_WIKI_DRAFT, json.dumps(official, ensure_ascii=False))
        if failed_preview:
            previews = [event["delta"] for event in events if event["kind"] == "preview"]
            self.assertEqual(previews, [_FAILED_WIKI_DRAFT, None, final["result"]["answer"]])
        return path, final

    def test_restarted_service_and_invalid_instance_headers_make_no_sends(self) -> None:
        with self._client() as first:
            chat = self._chat(first)
            old = self._headers(first, "old")
        with self._client() as client:
            current = cast(FastAPI, client.app).state.wiki_instance
            self.assertNotEqual(current, old["X-Wiki-Instance"])
            self.assertEqual(client.get("/api/v1/chats", params={"run_id": self.run_id}).json(), [])
            for path, body, params in (
                ("/api/v1/chats", {"run_id": self.run_id}, None),
                (chat + "/turns", {"question": _QUESTION}, None),
                (chat + "/turns/1/compare", None, None),
                (chat + "/turns/1/stop", None, {"stream_id": "old"}),
            ):
                variants: tuple[Mapping[str, str] | list[tuple[str, str]], ...] = (
                    old, {"Idempotency-Key": "missing"},
                    [("Idempotency-Key", "twice"), ("X-Wiki-Instance", current), ("X-Wiki-Instance", current)],
                )
                for headers in variants:
                    with self.subTest(path=path, headers=headers):
                        response = client.post(path, headers=headers, json=body, params=params)
                        self.assertEqual(response.status_code, 409, response.text)
                        self.assertEqual(response.json()["code"], "STATE_CHANGED")
            self.assertEqual(client.get("/api/v1/chats", params={"run_id": self.run_id}).json(), [])
        self.assertEqual(self.requests, [])

    def test_failed_attempts_reuse_input_and_manual_retry_has_one_send(self) -> None:
        subscribed = asyncio.Event()
        original_events = ChatService.events

        def subscribe(
            service: ChatService, chat_id: str, turn_no: int, stream_id: str, after: int,
        ) -> AsyncGenerator[AnswerEvent | None, None]:
            stream = original_events(service, chat_id, turn_no, stream_id, after)
            subscribed.set()
            return stream

        self.replies.extend((
            _response({"content": _FAILED_WIKI_DRAFT}, interrupted=True, subscribed=subscribed),
            _response({"content": "知识侧唯一正文"}),
            _response(_READ),
            _response({"content": "原文失败草稿甲"}, interrupted=True),
            _response({"content": "原文失败草稿乙"}, interrupted=True),
            _response({"content": "用户确认后的草稿"}, interrupted=True),
        ))
        with patch.object(ChatService, "events", subscribe), self._client() as client:
            path, wiki = self._wiki(client, self._chat(client), failed_preview=True)
            self.assertEqual(wiki["result"]["answer"], "知识侧唯一正文")
            self.assertIsNone(wiki["result"]["tokens"])
            first = client.post(path + "/compare", headers=self._headers(client, "raw"))
            self.assertEqual(first.status_code, 202, first.text)
            raw = first.json()["raw"]["stream_id"]
            failed = self._events(client, path, raw)[-1]
            self.assertEqual(failed["kind"], "failed")
            self.assertIsNone(failed["result"]["answer"])
            self.assertEqual(len(self.requests), 5)
            self.assertEqual(self.requests[0], self.requests[1])
            self.assertEqual(self.requests[3], self.requests[4])
            self.assertEqual(self._events(client, path, raw, failed["seq"]), [])
            self.assertEqual(client.post(path + "/compare", headers=self._headers(client, "no-binding")).status_code, 409)

            headers = {**self._headers(client, "retry"), "X-Wiki-Retry-Stream": raw}
            successor = client.post(path + "/compare", headers=headers)
            self.assertEqual(successor.status_code, 202, successor.text)
            new_stream = successor.json()["raw"]["stream_id"]
            retried = self._events(client, path, new_stream)[-1]
            self.assertEqual(retried["kind"], "failed")
            self.assertEqual(len(self.requests), 6)
            self.assertEqual(self.requests[4], self.requests[5])
            self.assertEqual(client.post(path + "/compare", headers=headers).json(), successor.json())
            stale = {**headers, "Idempotency-Key": "late"}
            self.assertEqual(client.post(path + "/compare", headers=stale).status_code, 409)
            self.assertEqual(self._events(client, path, raw), [failed])
            self.assertEqual(client.get(path).json()["wiki"], wiki["result"])
            self.assertEqual(len(self.requests), 6)

    def test_terminal_is_readable_when_notification_is_lost(self) -> None:
        self.replies.append(_response({"content": "已交付权威正文"}))
        with (
            patch.object(ChatService, "_publish_terminal", side_effect=RuntimeError("合成通知丢失")),
            self._client() as client,
        ):
            path, final = self._wiki(client, self._chat(client))
            self.assertEqual(final["result"]["answer"], "已交付权威正文")
            self.assertEqual(client.get(path).json()["wiki"], final["result"])
            self.assertEqual(self._events(client, path, final["stream_id"], final["seq"] - 1), [final])
            self.assertEqual(self._events(client, path, final["stream_id"], final["seq"]), [])
            replay = client.post(path.rsplit("/", 1)[0], headers=self._headers(client, "ask"),
                                 json={"question": _QUESTION})
            self.assertEqual(replay.json()["wiki"]["stream_id"], final["stream_id"])
        self.assertEqual(len(self.requests), 1)
        with closing(sqlite3.connect(self.root / "knowledge.sqlite")) as database:
            self.assertEqual(database.execute(
                "SELECT count(*) FROM sqlite_master WHERE name IN ('chats','chat_actions','answer_terminals')",
            ).fetchone()[0], 0)
