"""只用离线回执和临时目录，禁止提交新构建。"""

import asyncio
import json
from pathlib import Path

import unittest, tempfile
from typing import Any
from unittest.mock import patch
from scripts import bank_channel as bc
from backend.wiki.model_route import BANK_MODEL
from backend.wiki.runtime.protocol import ModelReply, RuntimeFailure, Usage
from backend.wiki.runtime.build_graph import _GraphProgress, _stage_node, _initial_state
from backend.wiki.application.build_ports import StageTask
from backend.wiki.runtime.limits import BuildLimits, BuildMeter


def rejection(self: unittest.TestCase, tmp_path: Path, local: bool) -> None:
    log = tmp_path / "logs"
    log.touch()
    self.enterContext(patch.object(bc, "LOG", log))
    self.enterContext(patch.object(bc, "MODEL", BANK_MODEL))
    self.enterContext(patch.object(bc, "audit_provider", lambda: b"local"))
    channel = bc.Channel(tmp_path)
    data = {
        "req": BANK_MODEL,
        "model": BANK_MODEL,
        "rejected": True,
        "provider": "magpie",
        "in": 0,
        "out": 0,
        "status": 200,
        "route_id": 123,
        "err": "tool loop: the same tool call got the same result 9 turns in a row (finish {}); answered by magpie, sent nowhere",
    }
    if not local:
        data["served"] = "wrong"
    log.write_text(json.dumps(data) + "\n", encoding="utf8")
    with self.assertRaises(RuntimeFailure) as failure:
        asyncio.run(channel.receipt(ModelReply(usage=Usage(0, 0))))
    assert failure.exception.code == ("UPSTREAM_ERROR" if local else "FORBIDDEN")
    assert channel.stop_file.exists() == (not local)
    if local:
        assert json.loads((tmp_path / "代理本地拒绝.jsonl").read_text("utf8"))["route_id"] == 123


def interrupted() -> None:
    events, tasks = [], []

    async def emit(event: Any) -> None:
        events.append(event)

    class Worker:
        async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
            tasks.append((stage.batch, stage.attempt))

    async def check() -> None:
        meter = BuildMeter(BuildLimits())
        pg = _GraphProgress(meter)
        pg.resume_attempts.update({("analyzer", "a"): 2, ("analyzer", "b"): 1})
        for batch in ("a", "b"):
            node = _stage_node(StageTask("analyzer", "核查", batch, 1), Worker(), emit, asyncio.Event(), meter, pg)
            await node(_initial_state())

    asyncio.run(check())
    assert tasks == [("a", 2), ("b", 1)]
    assert [e.batch_state for e in events] == ["started", "succeeded", None, "succeeded"]


def projection(tmp_path: Path) -> None:
    from scripts import bank_continue as cont

    summary = cont.offline(tmp_path / "核查接续")
    assert summary["源状态"] == "failed" and summary["原始序号"] == 1788
    assert summary["保留提取"] == 6 and summary["核查覆盖"] == 0
    assert summary["轨迹预检"]


class BankContinuation(unittest.TestCase):
    def setUp(self) -> None:
        self.temp = Path(self.enterContext(tempfile.TemporaryDirectory()))

    def test_reject_only_local(self) -> None:
        rejection(self, self.temp, True)

    def test_reject_mismatch(self) -> None:
        rejection(self, self.temp, False)

    def test_retry(self) -> None:
        interrupted()

    @unittest.skipUnless((bc.RUN / "中断证据.sha256").exists(), "本机无真实首段档案")
    def test_projection(self) -> None:
        projection(self.temp)

    @unittest.skipUnless((bc.RUN / "核查接续/整理中断证据.sha256").exists(), "本机无整理中断证据")
    def test_only_organizer_remains(self) -> None:
        from scripts import bank_continue as cont

        output = self.temp / "整理接续"
        summary = cont.offline(output, organizing=True)
        self.assertEqual(summary["源状态"], "incomplete")
        self.assertEqual(summary["原始序号"], 3123)
        self.assertEqual(summary["核查覆盖"], 14)
        self.assertTrue(summary["轨迹预检"])
        trace = (output / "data/runs" / cont.RID / "records/trace.jsonl").read_text("utf8").splitlines()
        tail = [json.loads(x) for x in trace[3123:]]
        self.assertFalse(any(x["kind"] == "实际派发" for x in tail))
        self.assertEqual([x["data"]["agent"] for x in tail if x["kind"] == "接续派发"], ["organizer"])
