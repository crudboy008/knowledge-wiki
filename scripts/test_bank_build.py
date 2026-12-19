"""离线核对单次构建授权、正文指纹及等用量回执归属。"""

import asyncio
import json
import tempfile
import unittest
from collections.abc import AsyncIterator, Callable
from hashlib import sha256
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from backend.wiki.application.build_ports import StageTask
from backend.wiki.runtime.build_graph import _GraphProgress, _initial_state, _stage_node
from backend.wiki.runtime.limits import BuildLimits, BuildMeter

import httpx

from backend.wiki.model_route import BANK_MODEL
from backend.wiki.runtime.gateway import ApplicationModel, _opencode_session
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, RuntimeFailure, TextDelta, Usage
from scripts import bank_build as bb
from scripts import bank_channel as bc


class IsolatedBuildTests(unittest.IsolatedAsyncioTestCase):
    async def test_build_allows_four_concurrent_requests(self) -> None:
        channel, _ = self.channel_fixture()
        slots = channel.request_slots
        for _ in range(4):
            self.assertFalse(slots.locked())
            await slots.acquire()
        self.assertTrue(slots.locked())
        slots.release()
        self.assertFalse(slots.locked())

    async def test_reverse_receipts_and_no_questions(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = root / "fake"
        log.touch()
        self.enterContext(patch.object(bc, "LOG", log))
        self.enterContext(patch.object(bc, "MODEL", BANK_MODEL))
        self.enterContext(patch.object(bc, "audit_provider", lambda: b"local"))
        channel = bb.BuildChannel(root)
        with log.open("w", encoding="utf8") as out:
            for key in ("second", "first"):
                out.write(json.dumps({"req": BANK_MODEL, "model": bc.SHORT, "status": 200,
                                      "served": bc.SHORT, "effort": "high", "provider": "opencode-go",
                                      "host": "opencode.ai", "route_id": "route-" + key, "response_id": key,
                                      "in": 200, "out": 40}) + "\n")
        for key in ("first", "second"):
            req = ModelRequest("extractor", ())
            receipt = await channel.receipt(ModelReply(usage=Usage(200, 40), response_id=key), req)
            self.assertEqual(receipt["route_id"], "route-" + key)
            self.assertNotIn("_response", receipt)
        with self.assertRaises(RuntimeFailure):
            await anext(channel.receive_with_send(ModelRequest("analyst", ()), None))

    def channel_fixture(self) -> tuple[bb.BuildChannel, Path]:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        log = root / "proxy"
        log.touch()
        self.enterContext(patch.object(bc, "LOG", log))
        self.enterContext(patch.object(bc, "MODEL", BANK_MODEL))
        self.enterContext(patch.object(bc, "BANK_EVAL", True))
        self.enterContext(patch.object(bc, "audit_provider", lambda: b"local"))
        return bb.BuildChannel(root), log

    @staticmethod
    def proxy_row(route: int, **fields: Any) -> dict[str, Any]:
        return {"req": BANK_MODEL, "route_id": route, "model": bc.SHORT, "served": bc.SHORT,
                "status": 200, "provider": "opencode-go", "host": "opencode.ai", "effort": "high",
                "in": 78, "out": 91, "cache_read": 68480, **fields}

    async def test_delayed_same_route_502_recovers_and_unblocks_next_send(self) -> None:
        channel, log = self.channel_fixture()
        organizer = ModelRequest("organizer", ())
        extractor = ModelRequest("extractor", ())
        provisional = asyncio.Event()
        waiting = asyncio.Event()
        finish = asyncio.Event()
        sent = []

        async def simulate(
            _model: ApplicationModel, request: ModelRequest, on_send: Callable[[], None],
        ) -> AsyncIterator[ModelReply]:
            on_send()
            sent.append(request.role)
            session = _opencode_session(request)
            if request is organizer:
                bc.append(log, self.proxy_row(11, status=502, served=None, handed_on=True,
                                              native_session=session, err="private"))
                channel.collect()
                provisional.set()
                await finish.wait()
                bc.append(log, self.proxy_row(11, native_session=session, response_id="one", tries=2))
                yield ModelReply(usage=Usage(68558, 91), response_id="one")
            else:
                bc.append(log, self.proxy_row(12, native_session=session, response_id="two"))
                yield ModelReply(usage=Usage(68558, 91), response_id="two")

        async def consume(request: ModelRequest) -> list[ModelReply | TextDelta | None]:
            return [item async for item in channel.receive_with_send(request, None)]

        wait_for_recovery = channel._wait_for_recovery

        async def observe_wait() -> None:
            if channel.pending_retries:
                waiting.set()
            await wait_for_recovery()

        with patch.object(ApplicationModel, "receive_with_send", simulate), patch.object(
            channel, "_wait_for_recovery", observe_wait,
        ):
            async with asyncio.timeout(2), asyncio.TaskGroup() as tasks:
                first = tasks.create_task(consume(organizer))
                await provisional.wait()
                second = tasks.create_task(consume(extractor))
                await waiting.wait()
                self.assertEqual(sent, ["organizer"])
                self.assertFalse(channel.stop_file.exists())
                finish.set()
        replies = [cast(ModelReply, task.result()[0]) for task in (first, second)]
        self.assertEqual([reply.response_id for reply in replies], ["one", "two"])
        self.assertEqual(sent, ["organizer", "extractor"])
        receipts = [json.loads(line) for line in (log.parent / "模型回执.jsonl").read_text("utf8").splitlines()]
        self.assertEqual([item["代理"]["route_id"] for item in receipts], [11, 12])
        self.assertEqual(receipts[0]["代理"]["tries"], 2)
        self.assertNotIn("private", (log.parent / "代理暂态.jsonl").read_text("utf8"))
        self.assertFalse((log.parent / "代理失败.jsonl").exists())

    async def test_same_channel_transient_waits_while_the_request_is_live(self) -> None:
        for status in (502, 503, 504):
            with self.subTest(status=status):
                channel, log = self.channel_fixture()
                request = ModelRequest("extractor", ())
                calls: list[str] = []

                async def simulate(
                    _model: ApplicationModel, ask: ModelRequest, on_send: Callable[[], None],
                ) -> AsyncIterator[ModelReply]:
                    on_send()
                    calls.append(ask.role)
                    session = _opencode_session(ask)
                    bc.append(log, self.proxy_row(11, status=status, served=None, handed_on=True,
                                                  native_session=session))
                    channel.collect()
                    await asyncio.sleep(0.02)
                    channel.collect()
                    self.assertFalse(channel.stop_file.exists())
                    bc.append(log, self.proxy_row(11, native_session=session, response_id="one", tries=2))
                    yield ModelReply(usage=Usage(68558, 91), response_id="one")

                with patch.object(ApplicationModel, "receive_with_send", simulate), patch.object(
                    bc, "PROXY_RETRY_COOLDOWN", 0.005,
                ):
                    parts = [part async for part in channel.receive_with_send(request, None)]
                self.assertEqual(calls, ["extractor"])
                self.assertEqual(cast(ModelReply, parts[0]).response_id, "one")

    async def test_confirmed_retry_exhaustion_only_fails_the_request(self) -> None:
        channel, log = self.channel_fixture()
        calls: list[str] = []
        request = ModelRequest("extractor", ())

        async def simulate(
            _model: ApplicationModel, ask: ModelRequest, on_send: Callable[[], None],
        ) -> AsyncIterator[ModelReply]:
            on_send()
            calls.append(ask.role)
            session = _opencode_session(ask)
            if len(calls) == 1:
                bc.append(log, self.proxy_row(11, status=502, served=None, handed_on=True,
                                              native_session=session))
                bc.append(log, self.proxy_row(11, status=502, served=None, tries=2,
                                              native_session=session))
                raise RuntimeFailure("UPSTREAM_ERROR")
            bc.append(log, self.proxy_row(12, native_session=session, response_id="two"))
            yield ModelReply(usage=Usage(68558, 91), response_id="two")

        with patch.object(ApplicationModel, "receive_with_send", simulate), patch.object(
            bc, "PROXY_RETRY_COOLDOWN", 0.01,
        ), patch.object(bc, "quota"):
            with self.assertRaises(RuntimeFailure) as failed:
                await anext(channel.receive_with_send(request, None))
            self.assertEqual(failed.exception.code, "UPSTREAM_ERROR")
            self.assertFalse(channel.stop_file.exists())
            self.assertEqual(calls, ["extractor"])
            parts = [part async for part in channel.receive_with_send(request, None)]
        self.assertEqual(cast(ModelReply, parts[0]).response_id, "two")
        self.assertEqual(calls, ["extractor", "extractor"])

    async def test_completed_transport_still_bounds_wait_for_missing_receipt(self) -> None:
        channel, log = self.channel_fixture()
        request = ModelRequest("extractor", ())

        async def simulate(
            _model: ApplicationModel, ask: ModelRequest, on_send: Callable[[], None],
        ) -> AsyncIterator[ModelReply]:
            on_send()
            bc.append(log, self.proxy_row(11, status=502, served=None, handed_on=True,
                                          native_session=_opencode_session(ask)))
            channel.collect()
            yield ModelReply(usage=Usage(68558, 91), response_id="one")

        with patch.object(ApplicationModel, "receive_with_send", simulate), patch.object(
            bc, "RECEIPT_TIMEOUT", 0.01,
        ):
            with self.assertRaises(RuntimeFailure) as failed:
                await asyncio.wait_for(anext(channel.receive_with_send(request, None)), timeout=2)
        self.assertEqual(failed.exception.code, "CHANNEL_STOPPED")
        self.assertIn("代理回执未能关联", channel.stop_file.read_text("utf8"))

    async def test_502_does_not_reuse_equal_usage_from_another_route_or_session(self) -> None:
        channel, log = self.channel_fixture()
        one = ModelRequest("extractor", ({"role": "user", "content": "一"},))
        two = ModelRequest("extractor", ({"role": "user", "content": "二"},))
        session_one, session_two = (_opencode_session(request) for request in (one, two))
        channel.sessions.update((session_one, session_two))
        bc.append(log, self.proxy_row(11, status=502, served=None, handed_on=True, native_session=session_one))
        bc.append(log, self.proxy_row(12, native_session=session_two))
        bc.append(log, self.proxy_row(11, native_session=session_one, response_id="one", tries=2))
        other = await channel.receipt(ModelReply(usage=Usage(68558, 91)), two)
        self.assertEqual(other["route_id"], 12)
        self.assertIn(11, channel.pending_retries)
        recovered = await channel.receipt(ModelReply(usage=Usage(68558, 91), response_id="one"), one)
        self.assertEqual(recovered["route_id"], 11)
        self.assertFalse(channel.pending_retries)

    async def test_terminal_502_cools_down_and_stops_without_resending(self) -> None:
        channel, log = self.channel_fixture()
        request = ModelRequest("organizer", ())
        attempt_count = 0

        async def simulate(
            _model: ApplicationModel, request: ModelRequest, on_send: Callable[[], None],
        ) -> AsyncIterator[None]:
            nonlocal attempt_count
            on_send()
            attempt_count += 1
            bc.append(log, self.proxy_row(11, status=502, served=None, handed_on=True,
                                          native_session=_opencode_session(request)))
            yield None
            raise RuntimeFailure("UPSTREAM_ERROR")

        with patch.object(ApplicationModel, "receive_with_send", simulate), patch.object(
            bc, "PROXY_RETRY_COOLDOWN", 0.01,
        ):
            parts = channel.receive_with_send(request, None)
            self.assertIsNone(await anext(parts))
            channel.collect()
            self.assertFalse(channel.stop_file.exists())
            with self.assertRaises(RuntimeFailure) as failure:
                await anext(parts)
        self.assertEqual(failure.exception.code, "CHANNEL_STOPPED")
        self.assertEqual(attempt_count, 1)
        self.assertIn("冷却结束", channel.stop_file.read_text("utf8"))
        self.assertEqual(json.loads((log.parent / "代理失败.jsonl").read_text("utf8"))["route_id"], 11)

    async def test_502_followed_by_unapproved_final_receipt_stops(self) -> None:
        request = ModelRequest("organizer", ())
        session = _opencode_session(request)
        for mismatch in (
            {"host": "other.test"}, {"provider": "fallback"}, {"model": "other-model"},
            {"served": "other-model"}, {"req": "other-model"}, {"effort": "low"}, {"swapped": True},
            {"handed_on": True}, {"native_session": "other"}, {"response_id": "other"},
            {"ep": "/other"}, {"providerKeyId": "other"},
        ):
            with self.subTest(mismatch=mismatch):
                channel, log = self.channel_fixture()
                channel.sessions.add(session)
                bc.append(log, self.proxy_row(11, status=502, served=None, handed_on=True,
                                              native_session=session, response_id="one",
                                              ep="/chat/completions", providerKeyId="synthetic"))
                fields = {"native_session": session, "response_id": "one", "tries": 2,
                          "ep": "/chat/completions", "providerKeyId": "synthetic", **mismatch}
                bc.append(log, self.proxy_row(11, **fields))
                with self.assertRaises(RuntimeFailure) as failure:
                    await channel.receipt(ModelReply(usage=Usage(68558, 91), response_id="one"), request)
                self.assertEqual(failure.exception.code, "CHANNEL_STOPPED")

    async def test_502_never_exempts_explicit_authorization_or_quota_refusal(self) -> None:
        request = ModelRequest("organizer", ())
        for status in (401, 402, 403, 429):
            with self.subTest(status=status):
                channel, log = self.channel_fixture()
                session = _opencode_session(request)
                channel.sessions.add(session)
                bc.append(log, self.proxy_row(11, status=502, served=None, handed_on=True, native_session=session))
                bc.append(log, self.proxy_row(11, status=status, served=None, native_session=session))
                with self.assertRaises(RuntimeFailure) as failure:
                    await channel.receipt(ModelReply(usage=Usage(68558, 91)), request)
                self.assertEqual(failure.exception.code, "CHANNEL_STOPPED")
                self.assertNotIn("冷却结束", channel.stop_file.read_text("utf8"))

    async def test_proxy_handoff_closes_graph_without_retry(self) -> None:
        channel, log = self.channel_fixture()
        channel.sessions.add("mine")
        row = {"req": BANK_MODEL, "handed_on": True, "status": 503, "err": "private"}
        log.write_text(json.dumps(dict(row, native_session="other")) + "\n", encoding="utf8")
        channel.collect()
        self.assertFalse(channel.stop_file.exists())
        with log.open("a", encoding="utf8") as stream:
            stream.write(json.dumps(dict(row, native_session="mine")) + "\n")
        with self.assertRaises(RuntimeFailure) as failure:
            await channel.receipt(ModelReply(usage=Usage(1, 1)))
        self.assertEqual(failure.exception.code, "CHANNEL_STOPPED")
        self.assertIn("503", channel.stop_file.read_text("utf8"))
        self.assertNotIn("private", (log.parent / "代理失败.jsonl").read_text("utf8"))
        calls: list[int] = []

        class Worker:
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                calls.append(stage.attempt)
                await channel.gate()

        async def emit(event: Any) -> None:
            pass

        meter = BuildMeter(BuildLimits())
        pg = _GraphProgress(meter)
        for batch in ("a", "b"):
            node = _stage_node(StageTask("extractor", "提取", batch, 1), Worker(), emit, asyncio.Event(), meter, pg)
            await node(_initial_state())
        self.assertEqual(calls, [1])
        self.assertEqual(pg.state["status"], "failed")
        self.assertIn("模型渠道已停止", pg.state["failures"][0])
        self.assertNotIn("预算", pg.state["failures"][0])

    async def test_only_zero_quota_counts_as_subscription_exhaustion(self) -> None:
        for remaining, expected in ((0, "SUBSCRIPTION_EXHAUSTED"), (50, "CHANNEL_STOPPED")):
            channel, _ = self.channel_fixture()
            channel.last -= 65
            view = [{"provider": "opencode-go", "readAt": "now", "windows": [
                {"name": name, "remaining": remaining} for name in ("5 hours", "7 days", "Month")]}]
            with patch.object(bc, "cli", return_value=json.dumps(view)):
                if remaining:
                    await channel.gate()
                    channel.last -= 65
                    view[0]["provider"] = "unknown"
                with patch.object(bc, "cli", return_value=json.dumps(view)):
                    for _ in range(2):
                        with self.assertRaises(RuntimeFailure) as failure:
                            await channel.gate()
                        self.assertEqual(failure.exception.code, expected)

    async def test_existing_directory_never_reused_or_auto_incremented(self) -> None:
        parent = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.enterContext(patch.object(bb, "OUTPUT", parent / "first"))
        self.enterContext(patch.object(bb, "BANK_EVAL", True))
        with self.assertRaises(ValueError):
            bb.destination(0)
        self.assertEqual(bb.destination(1), bb.OUTPUT)
        self.assertNotEqual(bb.destination(2), bb.OUTPUT)
        self.assertEqual(bb.destination(2).parent, parent)
        with patch.object(bb, "verify") as verify:
            for n in (1, 2):
                bb.destination(n).mkdir()
                with self.assertRaises(FileExistsError):
                    await bb.execute([], attempt=n)
            verify.assert_not_called()

    def test_integrity_and_extra_files(self) -> None:
        root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        manifest = root / "manifest.json"
        self.enterContext(patch.object(bb, "MANIFEST", manifest))
        folder = root / "docs"
        folder.mkdir()
        for n in range(50):
            (folder / f"A{n:02}_test.md").write_bytes(str(n).encode())
        manifest.write_text(json.dumps({f.name: sha256(f.read_bytes()).hexdigest() for f in folder.iterdir()}))
        self.assertEqual(len(bb.documents(folder)), 50)
        (folder / "A01_test.md").write_bytes(b"changed")
        with self.assertRaises(ValueError):
            bb.documents(folder)
        (folder / "extra").touch()
        with self.assertRaises(ValueError):
            bb.documents(folder)

    def test_read_recovery_never_reposts(self) -> None:
        methods: list[str] = []

        def respond(request: httpx.Request) -> httpx.Response:
            methods.append(request.method)
            if methods.count(request.method) == 1:
                raise httpx.ReadTimeout("synthetic")
            return httpx.Response(200)

        with bb._LocalClient(transport=httpx.MockTransport(respond)) as client, patch.object(bb, "sleep"):
            with self.assertRaises(httpx.ReadTimeout):
                client.post("http://127.0.0.1/runs")
            self.assertEqual(client.get("http://127.0.0.1/runs").status_code, 200)
        self.assertEqual(methods, ["POST", "GET", "GET"])
