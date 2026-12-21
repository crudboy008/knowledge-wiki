"""交叉切换提示词和运行入口。只使用合成请求及临时目录。"""

import asyncio
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import Mock, patch

from fastapi.testclient import TestClient

from backend.wiki import main
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import PreparedRun
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.extraction_reuse import load_extraction, resolver_restore
from backend.wiki.runtime.files import RuntimeContext
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.limits import BuildLimits
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import DeliveryStopped, ModelReply, ModelRequest, RuntimeFailure


class Offline:
    ready = True

    def __init__(self, *, timeout: bool = False) -> None:
        self.calls = 0
        self.timeout = timeout

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        self.calls += 1
        if self.timeout:
            raise TimeoutError
        if self.calls == 1:
            raise RuntimeFailure("UPSTREAM_ERROR")
        yield ModelReply(content="合成回复")


class ProductPolicyTests(IsolatedAsyncioTestCase):
    async def test_restore_authority_is_scoped_to_one_run_even_if_inputs_match(self) -> None:
        run = PreparedRun("new", (), (), resume_run_id="prior", resume_stage="resolver", resume_baseline="digest")

        async def reaches_files(task: PreparedRun, general: bool) -> bool:
            with patch("backend.wiki.runtime.extraction_reuse._same_inputs", side_effect=ValueError) as read:
                with self.assertRaises(ValueError):
                    await asyncio.to_thread(load_extraction, Path("prior"), Path("new"), task, general_materials=general)
                return read.called

        for general in (False, True):
            with self.subTest(general=general):
                self.assertFalse(await reaches_files(run, general))
                with resolver_restore(run):
                    self.assertTrue(await reaches_files(run, general))
                    self.assertFalse(await reaches_files(replace(run), general))
                self.assertFalse(await reaches_files(run, general))

    async def test_changing_words_grants_neither_retries_nor_uncertain_delivery_policy(self) -> None:
        for private in (True, False):
            for general in (False, True):
                for timeout in (False, True):
                    with self.subTest(private=private, general=general, timeout=timeout):
                        model = Offline(timeout=timeout)
                        loop = ToolLoop(model, general_materials=general, private_build=private)
                        request = loop.generate(RuntimeContext("builder", "r", True), system="合成", task="模拟")
                        if private and not timeout:
                            await request
                            self.assertEqual(model.calls, 2)
                        else:
                            with self.assertRaises(RuntimeFailure) as err:
                                await request
                            self.assertEqual(isinstance(err.exception, DeliveryStopped), private)
                            self.assertEqual(model.calls, 1)

    async def test_generic_ordinary_graph_cannot_read_a_resolver_checkpoint(self) -> None:
        model = Offline()
        graph = BuildGraph(ToolLoop(model, general_materials=True))
        worker = Mock(spec=KnowledgeWorker, resume_root=Path("prior"))
        worker.restore_extraction.side_effect = ValueError("禁止读取旧库")
        run = PreparedRun("new", (), (), resume_run_id="prior", resume_stage="resolver", resume_baseline="digest")

        async def emit(_: object) -> None:
            pass

        result = await graph.run(run, worker, emit, asyncio.Event())
        self.assertEqual(result.status, "failed")
        worker.restore_extraction.assert_not_called()
        self.assertEqual(model.calls, 0)


class ProductAssemblyTests(TestCase):
    def test_crossed_inputs_do_not_switch_route_limits_or_access(self) -> None:
        for private in (False, True):
            for general in (False, True):
                with self.subTest(private=private, general=general), TemporaryDirectory() as tmp:
                    self.check_assembly(Path(tmp).resolve(), private, general)

    def check_assembly(self, root: Path, private: bool, general: bool) -> None:
        model = Offline()
        with (
            patch.object(main, "_general_prompts", return_value=general),
            patch.object(main, "project_key", return_value=None),
            patch.object(main, "ApplicationModel", return_value=model) as ordinary_route,
            patch("scripts.bank_channel.PrivateWebChannel", return_value=model) as dedicated_route,
            patch.object(main, "BuildGraph", wraps=BuildGraph) as graph,
            patch.object(main, "MaterialIntake", wraps=MaterialIntake) as intake,
            patch.object(main, "_build_worker_loop", wraps=main._build_worker_loop) as worker,
        ):
            app = (main.create_app(private_web=PrivateWebRoot(root / "合成")) if private
                   else main.create_app(data_dir=root, sample_root=root / "unused"))
            with TestClient(app, base_url="http://127.0.0.1"):
                self.assertEqual(ordinary_route.called, not private)
                self.assertEqual(dedicated_route.called, private)
                config = graph.call_args.kwargs
                planner = graph.call_args.args[0]
                self.assertEqual((planner.general_materials, planner.private_build), (general, private))
                self.assertEqual(worker.call_args.kwargs, {"general_materials": general, "private_build": private})
                self.assertEqual(config["subscription_metered"], private)
                self.assertEqual(config["batch_parallelism"], 5 if private else None)
                self.assertEqual(config["limits"], BuildLimits(seconds=21 * 3600, requests=25000) if private else BuildLimits())
                self.assertEqual(intake.call_args.kwargs["allow_resume"], private)
                self.assertEqual(intake.call_args.kwargs["resolver_resume"] is not None, private)
                self.assertEqual(model.calls, 0)
