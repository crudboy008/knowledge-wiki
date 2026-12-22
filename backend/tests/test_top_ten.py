"""核对集中解疑冻结边界及技术中断时的实际进度。"""

import json
from asyncio import Event
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import IsolatedAsyncioTestCase

from backend.tests.test_public_build import _Model
from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.domain.materials import SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, RuntimeFailure, ToolCall, Usage

_QUESTIONS = "wiki/open_questions/questions-d0001.md"
_PAGE = "wiki/entities/star.md"


class _BoundaryModel(_Model):
    def __init__(self, total: int, stop_after: int | None) -> None:
        super().__init__()
        self.total = total
        self.stop_after = stop_after

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        self.assert_schema(request)
        results = [json.loads(str(message["content"])) for message in request.messages if message["role"] == "tool"]
        assert all(result["ok"] for result in results), results
        index = len(results)
        if request.role == "extractor":
            commands: list[tuple[str, dict[str, Any]]] = [
                ("read", {"file_path": "wiki/_schema.md"}),
                ("read", {"file_path": "batches/b0001/d0001.txt"}),
                ("glob", {"path": "wiki", "pattern": "**/*.md"}),
                ("write", {"file_path": _PAGE, "content": f"# 星桥\n{self.fact}"}),
                ("write", {"file_path": _QUESTIONS,
                           "content": "\n".join(f"第 {n} 项登记有依据吗？" for n in range(1, self.total + 1))}),
                ("finish", {"result": {"documents_filed": ["d0001.txt"]}}),
            ]
            name, args = commands[index]
        else:
            assert request.role == "resolver", request.role
            name, args = self.resolve_turn(results)
        call = ToolCall(f"{request.role}-{index}", name, json.dumps(args, ensure_ascii=False))
        yield ModelReply(calls=(call,), usage=Usage(120, 28, None))

    def resolve_turn(self, results: list[dict[str, Any]]) -> tuple[str, dict[str, Any]]:
        count = min(10, self.total)
        index = len(results)
        if self.stop_after == 0 or (self.stop_after is not None and index == self.stop_after + 2):
            raise RuntimeFailure("NO_PROGRESS")
        if index == 0:
            return "read", {"file_path": _QUESTIONS, "view_range": [self.total - count + 1, self.total]}
        if index == 1:
            return "read", {"file_path": _PAGE}
        if index == count + 2:
            return "finish", {"result": {"resolved": count, "unresolvable": 0, "still_open": self.total - count}}
        rows = results[0]["data"]["lines"]
        lookup = results[1]["data"]["lookup_id"]
        row = rows[index - 2]
        update = row.replace("状态：待解决", "状态：已解决", 1) + (
            f" | 说明：已核对登记记录 | 回链：[[star]] | 依据行：2 | 处置依据：[d0001-c0001] | 查读：{lookup}"
        )
        return "edit", {"file_path": _QUESTIONS, "old_string": row, "new_string": update}


class TopTenTests(IsolatedAsyncioTestCase):
    async def make_worker(self, total: int, stop_after: int | None) -> tuple[KnowledgeWorker, list[Progress]]:
        root = Path(self.enterContext(TemporaryDirectory()))
        raw = root / "text"
        raw.mkdir()
        source = prepare_document("d0001", SourceInput("合成登记.txt", "星桥已实施登记。".encode(), simulated=True))
        (raw / "d0001.txt").write_bytes(source.text.encode())
        events: list[Progress] = []

        async def emit(event: Progress) -> None:
            if event.agent == "resolver" and event.tool is None and event.message.startswith("解疑进度："):
                events.append(event)

        worker = KnowledgeWorker(ToolLoop(_BoundaryModel(total, stop_after)), prepare_batches("synthetic", (source,)),
                                 raw, root / "wiki", emit)
        await worker.execute(StageTask("extractor", "提取 {批次目录}", "b0001", 1), Event())
        self.assertEqual(len(worker._issues), total)
        return worker, events

    async def test_target_at_nine_ten_and_eleven_without_model_dispositions(self) -> None:
        for total, target in ((9, 9), (10, 10), (11, 10)):
            with self.subTest(total=total):
                worker, progress = await self.make_worker(total, stop_after=0)
                frozen = worker._issues.copy()
                with self.assertRaises(RuntimeFailure) as interrupted:
                    await worker.execute(StageTask("resolver", "集中解疑", None, 1), Event())
                self.assertEqual(interrupted.exception.code, "NO_PROGRESS")
                self.assertEqual(worker._issues, frozen)
                self.assertEqual(worker._resolver_frozen, frozen.keys())
                self.assertFalse(worker._selected)
                self.assertEqual([event.message for event in progress], [
                    f"解疑进度：已查 0 / {target} 项，待查名额 {target} 项，未处理 {total} 项（全清单 {total} 项）。"
                ])
                self.assertTrue(all("保留待解决，当前无查证结论" in item for item in worker.audit().issues))

    async def test_completed_goal_is_not_a_success_signal_until_delivery(self) -> None:
        for stop_after in (10, None):
            with self.subTest(stop_after=stop_after):
                worker, progress = await self.make_worker(81, stop_after)
                before = list(worker._issues.values())
                resolver = StageTask("resolver", "集中解疑", None, 1)
                if stop_after is None:
                    await worker.execute(resolver, Event())
                else:
                    with self.assertRaises(RuntimeFailure) as interrupted:
                        await worker.execute(resolver, Event())
                    self.assertEqual(interrupted.exception.code, "NO_PROGRESS")
                    with self.assertRaises(RuntimeFailure) as denied:
                        await worker.execute(StageTask("analyzer", "逐批核查", "b0001", 1), Event())
                    self.assertEqual(denied.exception.code, "INVALID_RESULT")
                self.assertEqual(worker._resolver_finished, stop_after is None)
                self.assertEqual(list(worker._issues.values())[:71], before[:71])
                self.assertEqual(worker._selected, {item.id for item in before[71:]})
                self.assertEqual(worker._resolution_groups()["unresolvable"], [])
                self.assertTrue(all(item.resolution_needed is None for item in worker._issues.values()))
                expected = "解疑进度：已查 10 / 10 项，待查名额 0 项，未处理 71 项（全清单 81 项）。"
                if stop_after is None:
                    expected += "其中未入选 71 项。"
                self.assertEqual(progress[-1].message, expected)

    async def test_interruption_after_six_items_keeps_unchecked_issues_pending(self) -> None:
        worker, progress = await self.make_worker(81, stop_after=6)
        before = list(worker._issues.values())
        with self.assertRaises(RuntimeFailure) as interrupted:
            await worker.execute(StageTask("resolver", "集中解疑", None, 1), Event())
        self.assertEqual(interrupted.exception.code, "NO_PROGRESS")
        self.assertFalse(worker._resolver_finished)
        self.assertEqual(worker._selected, {item.id for item in before[71:77]})
        pending = before[:71] + before[77:]
        self.assertEqual([worker._issues[item.id] for item in pending], pending)
        self.assertEqual([event.message for event in progress], [
            f"解疑进度：已查 {checked} / 10 项，待查名额 {10 - checked} 项，"
            f"未处理 {81 - checked} 项（全清单 81 项）。"
            for checked in range(7)
        ])
        summaries = worker.audit().issues
        self.assertEqual(len(summaries), 81)
        for item, summary in zip(pending, summaries[:71] + summaries[77:], strict=True):
            self.assertTrue(summary.startswith(f"未处理 · {item.id} · "), summary)
            self.assertTrue(summary.endswith(" · 保留待解决，当前无查证结论"), summary)
