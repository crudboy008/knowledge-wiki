"""撤回补查使用合成原件、本地四函数及隔离执行图。"""
import asyncio
from dataclasses import replace
import tempfile
import unittest
from pathlib import Path

from backend.tests.test_build_graph import _Events, _Planner, _raw, _steps
from backend.tests.test_withdrawal_prep import _fixture, _snapshot
from backend.wiki.application.withdrawal import prepare_withdrawal
from backend.wiki.application.build_records import recording
from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.application.build_trail import BuildTrail
from backend.wiki.application.withdrawal_plan import discover, plan_withdrawal
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.files import PageInfo
from backend.wiki.runtime.loop import ToolLoop


class LateTests(unittest.IsolatedAsyncioTestCase):
    def test_supplement_uses_exact_page_id_across_renamed_and_similar_pages(self) -> None:
        base, _ = _fixture()
        joint = _snapshot(PageInfo("joint", "entities", "共同贡献"), "共同依据 [d0001-c0001] [d0002-c0001]")
        third = _snapshot(PageInfo("Case_Review", "entities", "审查甲", file_name="renamed"),
                          "甲项 [d0003-c0001]")
        fourth = _snapshot(PageInfo("casereview", "entities", "审查乙"), "乙项 [d0004-c0001]")
        base = replace(base, pages=(*base.pages, joint, third, fourth))
        original = tuple(page.info.id for page in base.pages)
        plan = plan_withdrawal(base, "d0001")
        self.assertEqual(plan.affected_doc_ids, ("d0002",))
        for key, expected in (("Case_Review", ("d0003",)), ("casereview", ("d0004",)),
                              ("CASE_REVIEW", ()), ("renamed", ())):
            with self.subTest(page_id=key):
                current = _snapshot(PageInfo(key, "entities", "改名后"), "新关联 [d0002-c0001]")
                result = discover(base, plan, [current])
                self.assertEqual(result.late_doc_ids, expected)
                self.assertEqual(discover(base, result, [current]), result)
        self.assertEqual(tuple(page.info.id for page in base.pages), original)

    async def test_two_rounds_mixed_batch_and_stop_before_extra_dispatch(self) -> None:
        base, _ = _fixture()
        shared = _snapshot(PageInfo("shared", "entities", "共享"),
                           "共同贡献 [d0001-c0001] [d0002-c0001]")
        third = _snapshot(PageInfo("Third_Page", "entities", "第三份"), "独立贡献 [d0003-c0001]")
        base = replace(base, pages=(*base.pages, shared, third))
        run = prepare_withdrawal("candidate", base, plan_withdrawal(base, "d0001"))
        initial = tuple(batch.batch_id for batch in run.batches)
        for cancel in (True, False):
            stop = asyncio.Event()
            loop = ToolLoop(_Planner(_raw(_steps(initial))))
            events = _Events()
            trail = BuildTrail(lambda kind, data: None)
            seen: list[str] = []

            async def emit(event: Progress) -> None:
                events.append(event)
                if cancel and event.late_doc_ids:
                    stop.set()

            class Worker(KnowledgeWorker):
                async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                    if stage.agent != "extractor":
                        return
                    batch = next(b for b in self._run.batches if b.batch_id == stage.batch)
                    seen.extend(part.doc_id for part in batch.fragments)
                    if not self._pages:
                        assert run.derived_base
                        self._pages = {p.info.id: p for p in run.derived_base.pages}
                        self._pages[third.info.id] = _snapshot(third.info, "新关联 [d0002-c0001] [d0003-c0001]")
                    elif len(seen) == 2:
                        self._pages["kept"] = _snapshot(self._pages["kept"].info, "再关联 [d0003-c0001] [d0004-c0001]")

            with tempfile.TemporaryDirectory() as folder, recording(trail):
                root = Path(folder)
                worker = Worker(loop, run, root / "raw", root / "wiki", emit)
                result = await BuildGraph(loop).run(run, worker, emit, stop)
                if cancel:
                    self.assertEqual(result.status, "cancelled")
                    self.assertEqual(seen, ["d0002"])
                    continue
                self.assertEqual(result.status, "candidate")
                self.assertEqual(seen, ["d0002", "d0003", "d0004"])
                self.assertEqual(len(set(result.analyzed)), 3)
                self.assertTrue(trail.matches(worker._run, events, result.analyzed))
                self.assertEqual([e.late_doc_ids for e in events if e.late_doc_ids], [("d0003",), ("d0004",)])
                self.assertNotIn("d0001", worker._source_names)

    async def test_changed_contribution_promotes_only_surviving_owner_then_joins(self) -> None:
        base, _ = _fixture(shared=True)
        run = prepare_withdrawal("candidate", base, plan_withdrawal(base, "d0001"))
        initial = tuple(batch.batch_id for batch in run.batches)
        loop = ToolLoop(_Planner(_raw(_steps(initial))))
        events = _Events()
        calls = []

        class Worker(KnowledgeWorker):
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                calls.append((stage.agent, stage.batch))
                if not self._pages:
                    assert run.derived_base
                    self._pages = {page.info.id: page for page in run.derived_base.pages}
                    self._pages["kept"] = _snapshot(self._pages["kept"].info, "新关联 [d0002-c0001] [d0004-c0001]")

        with tempfile.TemporaryDirectory() as folder:
            root = Path(folder)
            worker = Worker(loop, run, root / "raw", root / "wiki", events.emit)
            trail = BuildTrail(lambda kind, data: None)
            with recording(trail):
                result = await BuildGraph(loop).run(run, worker, events.emit, asyncio.Event())
            self.assertEqual(result.status, "candidate")
            self.assertTrue(trail.matches(worker._run, events, result.analyzed))
            self.assertFalse(trail.matches(worker._run, [e for e in events if not e.late_doc_ids], result.analyzed))
            self.assertFalse(trail.matches(worker._run, [
                replace(e, late_doc_ids=("d0001",)) if e.late_doc_ids else e for e in events
            ], result.analyzed))
            self.assertEqual([a for a, _ in calls],
                             ["extractor", "extractor", "resolver", "analyzer", "analyzer", "organizer"])
            self.assertEqual(calls[:2], [("extractor", key) for key in result.analyzed])
            assert worker._run.withdrawal and worker._run.derived_base and run.withdrawal
            self.assertEqual(worker._run.withdrawal.late_doc_ids, ("d0004",))
            self.assertEqual(worker._run.inherited_batches, ())
            self.assertEqual(worker._run.derived_base.unchecked, ())
            self.assertEqual(worker._expected, frozenset({"f0002", "f0003", "f0004"}))
            self.assertNotIn("d0001", worker._source_names)
            self.assertEqual(len([e for e in events if e.plan]), 2)
            self.assertEqual(len(run.batches), 1)
            self.assertEqual(run.withdrawal.late_doc_ids, ())
            self.assertEqual(len(base.documents), 4)
