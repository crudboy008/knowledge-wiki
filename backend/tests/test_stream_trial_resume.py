"""只使用合成增量、模拟时钟窗口和本地隔离运行目录。"""
import asyncio
import json
import tempfile
import unittest
from collections.abc import AsyncIterator
from pathlib import Path

from backend.wiki.runtime.gateway import _Stream
from backend.wiki.runtime.loop import Budget, ToolLoop, _Control
from backend.wiki.runtime.protocol import MODEL, ModelRequest, ModelReply, JsonObject
from scripts.trial_guard import TrialGuard, TrialStop


def event(name: str, value: object) -> JsonObject:
    return {"model": MODEL, "choices": [{"delta": {name: value}}]}  # type: ignore[dict-item]


class FrameProgressTests(unittest.IsolatedAsyncioTestCase):
    def test_only_progress_no_replay_or_duplicate(self) -> None:
        stream = _Stream(compatible_tools=True)
        self.assertTrue(stream.add(event("role", "assistant")))
        self.assertEqual(sum(stream.add(event("reasoning", "x")) for _ in range(3699)), 3699)
        self.assertFalse(stream.reasoning or stream.content or stream.calls)
        for empty in (None, "", "   "):
            self.assertFalse(stream.add(event("reasoning", empty)))
        with self.assertRaises(ValueError):
            stream.add(event("reasoning", 5))
        self.assertTrue(stream.add({"choices": [{"delta": {"reasoning_content": "y", "reasoning": "x"}}]}))
        self.assertEqual(stream.reasoning, ["y"])
        self.assertFalse(_Stream().add(event("reasoning", "x")))

    async def test_idle_clock_only_refreshes_on_real_progress(self) -> None:
        async def receive(text: str) -> ModelReply:
            async def stream() -> AsyncIterator[ModelReply | None]:
                state = _Stream(compatible_tools=True)
                for _ in range(10):
                    await asyncio.sleep(.035)
                    if state.add(event("reasoning", text)):
                        yield None
                yield ModelReply(content="结束")
            return await ToolLoop._receive_reply(stream(), ModelRequest("resolver", ()),
                                                  _Control("resolver", Budget(request_timeout=.22), None), None)
        self.assertEqual((await receive("x")).content, "结束")
        with self.assertRaises(TimeoutError):
            await receive("")


class CarryTests(unittest.TestCase):
    def setUp(self) -> None:
        folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.folder = folder
        self.audit = folder / "audit"
        self.audit.mkdir()
        (folder / "监控心跳.txt").touch()
        self.source = "r-" + "1" * 32
        self.prev = self.audit / "前段"
        self.prev.mkdir()
    def test_resume_without_quota_baseline_preserves_source_and_single_use(self) -> None:
        g = TrialGuard(self.folder, self.audit, resume=self.source)
        self.assertEqual(g.resume, self.source)
        marker = json.loads((self.audit / "试跑登记.json").read_text(encoding="utf8"))
        self.assertEqual(marker, {"续接来源": self.source})
        with self.assertRaises(TrialStop):
            TrialGuard(self.folder, self.audit, resume=self.source)

    def test_invalid_source_or_reset_blocked(self) -> None:
        with self.assertRaises(TrialStop):
            TrialGuard(self.folder, self.audit, resume="bad")
        with self.assertRaises(TrialStop):
            TrialGuard(self.folder, self.audit)
        (self.audit / "试跑起点.json").write_text("{}", encoding="utf8")
        with self.assertRaises(TrialStop):
            TrialGuard(self.folder, self.audit, resume=self.source)

    def test_resume_requires_bound_old_interruption_and_holds_one_slot(self) -> None:
        from backend.wiki.infrastructure.trial_interruption import verify_interruption
        with self.assertRaises((OSError, ValueError)):
            verify_interruption(self.folder, self.prev, self.folder / "missing")
        from scripts.bank_channel import _PrivateSlots
        slots = _PrivateSlots(5, carried=1)
        self.assertEqual(slots.capacity, 4)
        with self.assertRaises(ValueError):
            _PrivateSlots(5, carried=5)
