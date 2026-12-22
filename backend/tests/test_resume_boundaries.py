"""全量续接的派发、档案落盘及分段计时反例，只读合成数据。"""

import asyncio
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.tests.test_build_graph import _Events, _Planner, _Worker, _prepared, _raw, _steps
from backend.wiki.application.build_ports import StageTask
from backend.wiki.infrastructure.build_records import LocalRecords, read_restricted_archive
from backend.wiki.infrastructure.dispatch_proof import _terminal_proof
from backend.wiki.infrastructure.resume_history import _union
from backend.wiki.runtime.archive import ArchiveFailure, RESTRICTED_EVENT
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import DeliveryStopped


class BoundaryTests(unittest.IsolatedAsyncioTestCase):
    async def test_delivery_uncertain_stops_even_after_analyzer_success(self) -> None:
        run = _prepared()
        batches = tuple(b.batch_id for b in run.batches)
        for uncertain in (True, False):
            class Worker(_Worker):
                async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                    if stage.agent == "analyzer" and stage.batch == batches[1]:
                        self.calls.append(stage)
                        raise DeliveryStopped(uncertain=uncertain)
                    await super().execute(stage, stop)

            worker = Worker()
            graph = BuildGraph(ToolLoop(_Planner(_raw(_steps(batches)))), batch_parallelism=1)
            result = await graph.run(run, worker, _Events().emit, asyncio.Event())
            self.assertEqual(result.status, "failed" if uncertain else "candidate")
            self.assertIn(batches[0], result.analyzed)
            self.assertEqual(any(t.agent == "organizer" for t in worker.calls), not uncertain)
            self.assertEqual(any(t.agent == "analyzer" and t.batch == batches[2] for t in worker.calls), not uncertain)

    def test_ordinary_append_error_is_fatal_and_partial_restricted_log_is_detected(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        sink = LocalRecords(root)
        sink("构建请求", {"archive_version": 2})
        with patch.object(sink, "_write_ordinary", side_effect=OSError):
            for kind in ("工具回执", "传输结束"):
                with self.assertRaises(ArchiveFailure):
                    sink(kind, {})
        self.assertEqual(read_restricted_archive(root, expected_version=2).status, "incomplete")
        sink(RESTRICTED_EVENT, {"action": "拟交传输报文", "request_key": "synthetic", "serialized": "{}"})
        sink("构建终态", {"status": "failed"})
        self.assertEqual(read_restricted_archive(root, expected_version=2).status, "incomplete")

    def test_out_of_order_overlap_and_backwards_clock(self) -> None:
        t = datetime.now(timezone.utc)
        def at(number: int) -> datetime:
            return t + timedelta(seconds=number)
        self.assertEqual(_union([(at(8), at(10)), (at(4), at(9)), (at(5), at(6)), (t, at(2))]), 8000)
        self.assertEqual(_union([]), 0)
        with self.assertRaises(ValueError):
            _union([(at(1), t)])

    def test_only_matching_restricted_local_rejection_closes_failed_transport(self) -> None:
        root = Path(self.enterContext(TemporaryDirectory())).resolve()
        sink = LocalRecords(root)
        sink("构建请求", {"archive_version": 2})
        sink(RESTRICTED_EVENT, {"action": "渠道确认回执", "agent": "analyzer", "request_key": "synthetic",
                                "charge_id": "sample", "channel_request": "synthetic", "input_tokens": 0,
                                "output_tokens": 0, "state": "代理本机拒绝，未外发"})
        sink("构建终态", {"status": "failed"})
        self.assertIsNotNone(_terminal_proof(root, None, {"sample"}, {"sample": ("analyzer", "synthetic")}))
        self.assertIsNone(_terminal_proof(root, None, {"sample"}, {"sample": ("resolver", "synthetic")}))
        self.assertIsNone(_terminal_proof(root, None, {"sample"}, {"sample": ("analyzer", "different")}))
