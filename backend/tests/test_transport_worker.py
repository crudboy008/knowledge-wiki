"""不联网验证隔离进程的 IPC、取消和并发许可。"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import aclosing
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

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
