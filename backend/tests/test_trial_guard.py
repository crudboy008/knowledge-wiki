"""五批专用网页的监控与缓存保护，禁止主动查额度。"""
import asyncio
import os
import unittest
import tempfile
from pathlib import Path
from unittest.mock import patch

from backend.tests import test_private_web as fixtures
from backend.wiki.runtime.protocol import RuntimeFailure
from scripts import bank_channel as bank


class TrialGuardTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.folder = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        log = self.folder / "usage.jsonl"
        log.touch()
        self.enterContext(patch.object(bank, "LOG", log))
        self.enterContext(patch.object(bank, "audit_provider", return_value=b"synthetic"))
        audit = self.folder / "audit"
        audit.mkdir()
        self.beat = self.folder / "监控心跳.txt"
        self.beat.touch()
        self.cli = self.enterContext(patch.object(bank, "cli", side_effect=fixtures._no_cli))
        self.model = bank.PrivateWebChannel(audit, trial=self.folder)

    async def test_trial_gates_neither_invoke_cli_nor_store_quota(self) -> None:
        await asyncio.gather(*(self.model.gate() for _ in range(12)))
        self.cli.assert_not_called()
        self.assertFalse((self.model.path / "订阅额度.jsonl").exists())
        self.assertFalse((self.model.path / "试跑起点.json").exists())
        with self.assertRaises(ValueError):
            bank.PrivateWebChannel(self.model.path, trial=self.folder)

    async def test_dead_observer_fails_closed(self) -> None:
        os.utime(self.beat, (1, 1))
        with self.assertRaises(RuntimeFailure):
            await self.model.gate()

    async def test_final_check_even_after_gate(self) -> None:
        await self.model.gate()
        (self.folder / "紧急停止.txt").touch()
        with self.assertRaises(RuntimeFailure):
            self.model.trial_check()

    async def test_cold_start_is_excluded_and_low_followups_stop(self) -> None:
        for i in range(1, 6):
            self.model.trial_receipt("a", i, 100, 30)
            self.model.trial_receipt("b", i, 100, 95)
        self.model.check_running()
        self.model.trial_receipt("a", 6, 100, 30)
        with self.assertRaises(RuntimeFailure):
            self.model.check_running()

    def test_old_trial_entry_is_rejected_before_dispatch(self) -> None:
        from backend.wiki import main
        from backend.wiki.private_web import PrivateWebRoot
        from backend.wiki.runtime.build_graph import BuildGraph

        root = PrivateWebRoot(self.folder / "isolated", trial=self.folder)
        with (
            patch.object(main, "_product_model", side_effect=AssertionError("禁止装配模型")) as model,
            patch.object(BuildGraph, "run", side_effect=AssertionError("禁止真实派发")) as execute,
            self.assertRaisesRegex(ValueError, "历史五批试跑仅支持离线查证"),
        ):
            main.create_app(private_web=root)
        model.assert_not_called()
        execute.assert_not_called()
        self.assertFalse(root.root.exists())

    async def test_first_dispatch_restriction_ends_after_resolver_not_after_each_call(self) -> None:
        import httpx
        from backend.wiki.runtime.loop import ToolLoop, Budget, _Control
        from backend.wiki.runtime.protocol import ModelRequest, Role

        sent: list[str] = []

        async def send(request: httpx.Request) -> httpx.Response:
            sent.append(request.headers["x-opencode-session"])
            fixtures._record(bank.LOG, request, len(sent))
            return fixtures._response(len(sent))

        assert self.model.trial is not None
        self.model.trial.resume = "r-" + "2" * 32
        self.model._transport = httpx.MockTransport(send)
        loop = ToolLoop(self.model, general_materials=True, private_build=True)

        async def ask(role: Role) -> None:
            await loop._ask(ModelRequest(role, ()), _Control(role, Budget(), None))

        for role in ("resolver", "analyzer", "organizer"):
            await ask(role)
        with self.assertRaises(RuntimeFailure):
            await ask("extractor")
        self.assertEqual(len(sent), 3)
        self.cli.assert_not_called()
