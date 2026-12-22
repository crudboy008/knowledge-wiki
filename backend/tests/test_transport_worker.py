"""仅用本机合成数据验证隔离进程的 IPC、取消和并发许可。"""

import asyncio
import json
import os
import sys
from collections.abc import AsyncGenerator
from contextlib import aclosing, suppress
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

import httpx

from backend.wiki.model_route import Connection
from backend.wiki.runtime import transport_worker
from backend.wiki.runtime.gateway import ApplicationModel
from backend.wiki.runtime.protocol import MODEL, ModelReply, ModelRequest, NonRetryableTransport, TextDelta

_FAKE_WORKER = r"""
import json
import sys
from time import sleep


def frame(kind, data=b""):
    sys.stdout.buffer.write(kind + len(data).to_bytes(4, "big") + data)
    sys.stdout.buffer.flush()


command = json.loads(sys.stdin.buffer.readline())
body = json.loads(command["body"])
text = body["messages"][0]["content"]
frame(b"R", b"[200,null]")
data = {"choices": [{"delta": {"content": text}, "finish_reason": "stop"}]}
frame(b"B", b"data: " + json.dumps(data).encode() + b"\n\n")
if text == "blocked":
    # 忽略标准输入关闭，强制父进程走系统终止与退出核对。
    sleep(120)
else:
    frame(b"B", b"data: [DONE]\n\n")
    frame(b"E")
"""


class TransportWorkerTests(IsolatedAsyncioTestCase):
    async def _start_local_worker(
        self, body: bytes, *, incomplete: bool = False,
    ) -> tuple[asyncio.subprocess.Process, httpx.Request, asyncio.Event]:
        disconnected = asyncio.Event()

        async def respond(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
            try:
                await reader.readuntil(b"\r\n\r\n")
                await reader.readexactly(2)  # 合成请求正文是 {}。
                length = len(body) + int(incomplete)
                writer.write(f"HTTP/1.1 200 OK\r\nContent-Length: {length}\r\n\r\n".encode("ascii") + body)
                await writer.drain()
                try:
                    if not await reader.read(1):
                        disconnected.set()
                except ConnectionResetError:
                    # Windows 进程直接退出时，本机服务端也可能收到连接重置。
                    disconnected.set()
            finally:
                writer.close()
                with suppress(ConnectionResetError):
                    await writer.wait_closed()

        server = await asyncio.start_server(respond, "127.0.0.1", 0)
        await self.enterAsyncContext(server)
        port = server.sockets[0].getsockname()[1]
        request = httpx.Request("POST", f"http://127.0.0.1:{port}/", content=b"{}")
        process = await asyncio.create_subprocess_exec(
            sys.executable, "-IBu", transport_worker.__file__, str(os.getpid()),
            stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        stdin = process.stdin
        assert stdin is not None

        async def reap() -> None:
            stdin.close()
            if process.returncode is None:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
            await process.communicate()

        self.addAsyncCleanup(reap)
        command = {"url": str(request.url), "authorization": None, "session": None, "body": "{}"}
        stdin.write(json.dumps(command).encode("ascii") + b"\n")
        await stdin.drain()
        return process, request, disconnected

    async def test_real_worker_exits_cleanly_after_delivering_complete_body(self) -> None:
        expected = "合成响应".encode("utf-8") * 16_384
        async with asyncio.timeout(10):
            process, request, disconnected = await self._start_local_worker(expected)
            assert process.stdout is not None and process.stderr is not None
            self.assertEqual(await transport_worker._read_frame(process.stdout, request), (b"R", b"[200, null]"))
            delivered = b"".join([chunk async for chunk in transport_worker._PipeBody(process.stdout, request)])
            self.assertEqual(delivered, expected)
            await disconnected.wait()
            self.assertEqual(await process.stdout.read(), b"")
            self.assertEqual(await process.stderr.read(), b"")
            self.assertEqual(await process.wait(), 0)

    async def test_real_worker_exits_when_parent_closes_pipe_during_response(self) -> None:
        async with asyncio.timeout(10):
            process, request, disconnected = await self._start_local_worker(b"partial", incomplete=True)
            assert process.stdin is not None and process.stdout is not None and process.stderr is not None
            self.assertEqual(await transport_worker._read_frame(process.stdout, request), (b"R", b"[200, null]"))
            self.assertEqual(await transport_worker._read_frame(process.stdout, request), (b"B", b"partial"))
            self.assertIsNone(process.returncode)
            process.stdin.close()
            self.assertEqual(await process.wait(), 0)
            self.assertEqual(await process.stdout.read(), b"")
            self.assertEqual(await process.stderr.read(), b"")
            await disconnected.wait()

    async def test_stalled_child_is_killed_before_queued_request_can_send(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        fake = directory / "fake_transport.py"
        fake.write_text(_FAKE_WORKER, encoding="utf-8")
        self.enterContext(patch.object(transport_worker, "__file__", str(fake)))
        self.enterContext(patch.object(transport_worker, "_CLOSE_SECONDS", 0.10))
        workers: list[transport_worker.WorkerTransport] = []

        def capture_worker() -> transport_worker.WorkerTransport:
            worker = transport_worker.WorkerTransport()
            workers.append(worker)
            return worker

        self.enterContext(patch("backend.wiki.runtime.gateway.WorkerTransport", side_effect=capture_worker))
        model = ApplicationModel(
            connection=Connection("http://127.0.0.1:1/v1/chat/completions", MODEL, None, require_key=False),
            concurrency=1,
        )
        sends: list[str] = []
        blocked = ModelRequest("analyst", ({"role": "user", "content": "blocked"},), stream_text=True)
        next_request = ModelRequest("analyst", ({"role": "user", "content": "next"},), stream_text=True)

        def send_next() -> None:
            self.assertTrue(workers[0].exit_confirmed)
            sends.append("next")

        async def consume() -> list[ModelReply | TextDelta | None]:
            async with model.admit_transport():
                return [event async for event in model.receive_with_send(next_request, send_next)]

        async with asyncio.timeout(10):
            first = model.receive_with_send(blocked, lambda: sends.append("blocked"))
            assert isinstance(first, AsyncGenerator)
            waiting: asyncio.Task[list[ModelReply | TextDelta | None]] | None = None
            try:
                self.assertEqual(await anext(first), TextDelta("blocked"))
                waiting = asyncio.create_task(consume())
                await asyncio.sleep(0)
                self.assertEqual(sends, ["blocked"])
                self.assertFalse(workers[0].exit_confirmed)
                await first.aclose()
                self.assertEqual(await waiting, [TextDelta("next"), ModelReply(content="next")])
            finally:
                await first.aclose()
                if waiting is not None:
                    waiting.cancel()
                    await asyncio.gather(waiting, return_exceptions=True)
        self.assertEqual(sends, ["blocked", "next"])
        self.assertTrue(all(worker.exit_confirmed for worker in workers))

    async def test_failed_local_send_registration_leaves_worker_without_request(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        fake = directory / "fake_transport.py"
        checked = directory / "sent"
        fake.write_text(
            "from pathlib import Path\nimport sys\n"
            f"if sys.stdin.buffer.readline(): Path({str(checked)!r}).touch()\n",
            encoding="utf-8",
        )
        self.enterContext(patch.object(transport_worker, "__file__", str(fake)))
        model = ApplicationModel(
            connection=Connection("http://127.0.0.1:1/v1/chat/completions", MODEL, None, require_key=False),
            concurrency=1,
        )

        def refuse_send() -> None:
            raise ValueError("合成登记失败")

        request = ModelRequest("builder", ({"role": "user", "content": "合成"},))
        async with asyncio.timeout(10):
            stream = model.receive_with_send(request, refuse_send)
            assert isinstance(stream, AsyncGenerator)
            async with aclosing(stream):
                with self.assertRaisesRegex(ValueError, "合成登记失败"):
                    await anext(stream)
        self.assertFalse(checked.exists())


    async def test_close_fault_frame_preserves_complete_sse_reply(self) -> None:
        directory = Path(self.enterContext(TemporaryDirectory()))
        fake = directory / "fake_transport.py"
        fake.write_text(_FAKE_WORKER, encoding="utf-8")
        self.enterContext(patch.object(transport_worker, "__file__", str(fake)))
        model = ApplicationModel(
            connection=Connection("http://127.0.0.1:1/v1/chat/completions", MODEL, None, require_key=False),
            concurrency=1,
        )
        request = ModelRequest("analyst", ({"role": "user", "content": "close_error"},), stream_text=True)
        async with asyncio.timeout(10):
            result = [frame async for frame in model.receive(request)]
        self.assertEqual(result, [TextDelta("close_error"), ModelReply(content="close_error")])

    async def test_stuck_start_quarantines_slot_without_releasing_it_late(self) -> None:
        self.enterContext(patch.object(transport_worker, "_EXIT_WATCH_SECONDS", 0.05))
        model = ApplicationModel(
            connection=Connection("http://127.0.0.1:1/v1/chat/completions", MODEL, None, require_key=False),
            concurrency=1,
        )
        worker = transport_worker.WorkerTransport()
        unblock = asyncio.Event()

        async def stuck_launch() -> None:
            await unblock.wait()

        worker._starting = asyncio.create_task(stuck_launch())

        async def wait_for_permit() -> None:
            async with model.admit_transport():
                self.fail("隔离槽不可再用")

        async with asyncio.timeout(2):
            try:
                async with model.admit_transport() as permit:
                    permit.worker = worker
                    queued = [asyncio.create_task(wait_for_permit()) for _ in range(2)]
                    await asyncio.sleep(0)
                for waiter in queued:
                    with self.assertRaises(NonRetryableTransport) as failure:
                        await waiter
                    self.assertTrue(failure.exception.cleanup_unconfirmed)
                self.assertFalse(worker.exit_confirmed)
                self.assertFalse(model.ready)
            finally:
                unblock.set()
                await worker._starting
        assert worker._exit_watch is not None
        self.assertTrue(worker._exit_watch.done())
        with self.assertRaises(NonRetryableTransport):
            await wait_for_permit()
        assert model._slots is not None
        self.assertTrue(model._slots.locked())

    async def test_stuck_exit_keeps_other_slot_available(self) -> None:
        self.enterContext(patch.object(transport_worker, "_EXIT_WATCH_SECONDS", 0.05))
        model = ApplicationModel(
            connection=Connection("http://127.0.0.1:1/v1/chat/completions", MODEL, None, require_key=False),
            concurrency=2,
        )
        worker = transport_worker.WorkerTransport()
        with patch.object(transport_worker.WorkerTransport, "exit_confirmed", False):
            async with model.admit_transport() as permit:
                permit.worker = worker
            assert worker._exit_watch is not None
            async with asyncio.timeout(2):
                await worker._exit_watch
                async with model.admit_transport():
                    self.assertTrue(model.ready)
                    assert model._slots is not None
                    self.assertTrue(model._slots.locked())
