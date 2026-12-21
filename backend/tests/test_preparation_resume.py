"""在规划步骤两侧真实中断隔离网页，复验预览和持久去重。"""
from collections.abc import AsyncIterator
from unittest.mock import patch
from typing import Any

from backend.tests.test_resolver_resume import _ResumeCase, Offline
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.protocol import ModelReply, ModelRequest
from backend.wiki.runtime.limits import BuildLimitReached


class PreparationTests(_ResumeCase):
    mode = "ordinary"
    expected_role = "builder"
    missing = False

    def setUp(self) -> None:
        receive = Offline.receive

        async def intervene(model: Offline, request: ModelRequest) -> AsyncIterator[ModelReply]:
            if request.role == "builder":
                model.roles.append("builder")
                yield ModelReply(content="{}")
                return
            async for part in receive(model, request):
                yield part

        async def stop(*args: Any, **kwargs: Any) -> None:
            raise BuildLimitReached("时间")

        boundary = patch.object(Offline, "receive", intervene) if self.missing else patch.object(BuildGraph, "_run_plan", stop)
        with boundary:
            super().setUp()

    def test_plan_boundary_survives_restart_and_changed_key(self) -> None:
        self.session.close()
        self.open()
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertEqual(info["resume_stage"], "extractor")
        self.assertEqual(info["planning_required"], self.missing)
        self.assertFalse(self.script.roles)
        self.assertTrue(info["preview_digest"])
        first = self.submit(info["preview_digest"], stage="extractor")
        self.detail(first, "ready")
        self.assertEqual(self.script.roles.count("builder"), int(info["planning_required"]))
        self.assertIn("extractor", self.script.roles)
        self.script.roles.clear()
        self.session.close()
        self.open()
        self.assertEqual(self.submit(info["preview_digest"], "another", stage="extractor"), first)
        self.assertFalse(self.script.roles)
        self.assertFalse(self.preview()["eligible"])


class MissingPlanTests(PreparationTests):
    missing = True

class RepeatedStopTests(PreparationTests):
    mode = "review"

    def test_stop_again_at_resolution_uses_extractions_from_immediate_parent_only(self) -> None:
        initial = self.preview()
        self.script.stop = True
        self.source = self.submit(initial["preview_digest"], "after-plan", stage="extractor")
        self.detail(self.source, "failed")
        self.assertEqual(self.script.roles[-1], "resolver")
        self.script.roles.clear()
        self.script.stop = False
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertEqual(info["reused_batches"], 1)
        ready = self.submit(info["preview_digest"], "after-extract")
        self.detail(ready, "ready")
        self.assertNotIn("builder", self.script.roles)
        self.assertNotIn("extractor", self.script.roles)


class RepeatedMissingPlanTests(RepeatedStopTests):
    missing = True
