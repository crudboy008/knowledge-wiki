"""在临时 SQLite 和合成传输中验证逻辑轮名额及唯一回执。"""

from __future__ import annotations

import asyncio
import json
import sqlite3
from collections.abc import AsyncIterator
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import IsolatedAsyncioTestCase
from unittest.mock import patch

from backend.wiki.application.build_records import attempt_scope, recording
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildError, BuildSelection, PreparedRun, SourceInput
from backend.wiki.infrastructure import retry_ledger
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore, now
from backend.wiki.infrastructure.resolver_resume import ResolverResume
from backend.wiki.runtime.archive import RoundStart
from backend.wiki.runtime.files import RuntimeContext
from backend.wiki.runtime.limits import BuildLimits, BuildMeter, build_scope
from backend.wiki.runtime.loop import Budget, InquiryCheckpoint, ToolLoop, _Control, initial_messages
from backend.wiki.runtime.protocol import (
    PRODUCTION_STREAM, DeliveryStopped, ModelReply, ModelRequest, NonRetryableTransport, RetryableTransport,
    RuntimeFailure, TextDelta, Usage, request_body,
)

_DESTINATION = "9" * 64
_CLAIM: dict[str, object] = {"agent": "builder", "batch": None, "attempt": 1}
_SOURCE = SourceInput("合成.md", "合成材料。".encode())


class _SyntheticModel:
    destination_digest = _DESTINATION

    def __init__(self, *results: ModelReply | TextDelta | Exception) -> None:
        self.results = list(results)
        self.requests: list[ModelRequest] = []

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply | TextDelta]:
        self.requests.append(request)
        while self.results:
            result = self.results.pop(0)
            if isinstance(result, Exception):
                raise result
            yield result
            if isinstance(result, ModelReply):
                return
        raise AssertionError("合成输入没有指定下一条传输结果。")


class RetryLedgerTests(IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.store = KnowledgeStore(self.root, recovery_destination=_DESTINATION)
        self.addCleanup(lambda: self.store.close())
        intake = self.intake()
        self.prepared = intake.start(intake.accept(BuildSelection(True, files=(_SOURCE,)), "fixture").run.run_id)
        self.task = self.prepared.run_id

    def intake(self) -> MaterialIntake:
        return MaterialIntake(self.store, {}, resolver_resume=ResolverResume(self.store), allow_resume=True)

    def rows(self) -> list[dict[str, Any]]:
        with self.store.transaction() as db:
            return [dict(row) for row in db.execute("SELECT * FROM model_attempts ORDER BY ordinal")]

    def restart(self, destination: str = _DESTINATION) -> None:
        self.store.close()
        self.store = KnowledgeStore(self.root, recovery_destination=destination)

    async def invoke(self, model: _SyntheticModel, *, task: str | None = None) -> str:
        task = task or self.task
        sink = BuildRepository(self.store).records(task)
        with recording(sink), attempt_scope(None), build_scope(BuildMeter(BuildLimits(), generic_recovery=True)):
            result = await ToolLoop(model, generic_recovery=True).generate(
                RuntimeContext("builder", task, True), system="合成规划", task="固定输入",
            )
        return result.text

    def start_direct(self, task: str, *, purpose: str = "正文生成") -> RoundStart:
        request = ModelRequest("builder", tuple(initial_messages("合成规划", "固定输入")))
        snapshot = json.dumps(request_body(request, stream=PRODUCTION_STREAM), ensure_ascii=False,
                              separators=(",", ":"), sort_keys=True, allow_nan=False)
        start = RoundStart(1, purpose, sha256(snapshot.encode()).hexdigest(), _DESTINATION, snapshot)
        with self.store.transaction() as db:
            retry_ledger.prepare(db, task, _CLAIM, start)
        return start

    def finish(self, task: str) -> None:
        with self.store.transaction() as db:
            db.execute("UPDATE runs SET status='failed',phase=NULL,finished_at=? WHERE run_id=?", (now(), task))

    def successor(self, previous: PreparedRun, suffix: str, *, authorize: bool = False) -> PreparedRun:
        target = replace(previous, run_id="r-" + suffix * 32, resume_run_id=previous.run_id)
        with self.store.transaction() as db:
            _, extra = retry_ledger.snapshot(db, previous.run_id, _DESTINATION)
            self.store._register_prepared(db, target, "default", None)
            if authorize:
                retry_ledger.authorize(db, target.run_id, suffix, "snapshot", extra)
        self.store.begin(target)
        return target

    async def test_attempts_selected_once_and_late_reply_rejected(self) -> None:
        model = _SyntheticModel(RetryableTransport(retry_after=0), ModelReply(content="有效", usage=Usage(12, 9)))
        self.assertEqual(await self.invoke(model), "有效")
        self.assertEqual(model.requests[0], model.requests[1])
        first, second = self.rows()
        self.assertEqual((first["state"], second["state"]), ("revoked", "selected"))
        self.assertIsNone(first["input_tokens"])
        with self.store.transaction() as db:
            with self.assertRaises(BuildError):
                retry_ledger.select(db, self.task, first["request_key"], ModelReply(content="迟到"))
            self.assertTrue(retry_ledger.settle(db, self.task, first["charge_id"], 3, 1))
            self.assertTrue(retry_ledger.settle(db, self.task, first["charge_id"], 3, 1))
            self.assertFalse(retry_ledger.settle(db, self.task, first["charge_id"], 5, 1))
        self.finish(self.task)
        successor = self.successor(self.prepared, "5")
        self.assertEqual(await self.invoke(_SyntheticModel(), task=successor.run_id), "有效")

    async def test_restart_keeps_marked_attempt_and_wait(self) -> None:
        first = self.start_direct(self.task)
        with self.store.transaction() as db:
            retry_ledger.enter(db, self.task, first.request_key, "charge-first", 3, 5)
        self.restart()
        self.assertEqual(self.rows()[0]["state"], "revoked")
        with self.store.transaction() as db:
            cutoff = db.execute("SELECT ready_after FROM model_rounds").fetchone()[0]
            self.assertGreaterEqual(cutoff, db.execute("SELECT sent_at+2 FROM model_attempts").fetchone()[0])
        successor = self.successor(self.prepared, "1")
        model = _SyntheticModel(ModelReply(content="恢复"))
        with patch("backend.wiki.runtime.loop.ToolLoop._retry_wait", wraps=ToolLoop._retry_wait) as wait:
            self.assertEqual(await self.invoke(model, task=successor.run_id), "恢复")
        self.assertEqual(wait.call_args.args[1], cutoff)
        self.assertEqual([row["state"] for row in self.rows()], ["revoked", "selected"])
        self.assertEqual(len(model.requests), 1)

    async def test_restart_preserves_prepared_request_identity(self) -> None:
        first = self.start_direct(self.task)
        self.restart()
        self.assertEqual(self.rows()[0]["state"], "prepared")
        successor = self.successor(self.prepared, "2")
        self.assertEqual(await self.invoke(_SyntheticModel(ModelReply(content="有效")), task=successor.run_id), "有效")
        row, = self.rows()
        self.assertEqual((row["request_key"], row["ordinal"]), (first.request_key, 1))

    async def test_restart_cannot_reset_limit_and_extra_is_consumed_once(self) -> None:
        model = _SyntheticModel(RetryableTransport(retry_after=0), RetryableTransport(retry_after=0))
        with self.assertRaises(DeliveryStopped):
            await self.invoke(model)
        self.finish(self.task)
        self.restart()
        plain = self.successor(self.prepared, "3")
        waiting = _SyntheticModel()
        with self.assertRaises(DeliveryStopped):
            await self.invoke(waiting, task=plain.run_id)
        self.assertEqual(waiting.requests, [])
        self.finish(plain.run_id)
        paid = self.successor(plain, "4", authorize=True)
        with self.assertRaises(DeliveryStopped):
            await self.invoke(_SyntheticModel(RetryableTransport(retry_after=0)), task=paid.run_id)
        self.assertEqual(len(self.rows()), 3)
        with self.store.transaction() as db:
            row, = db.execute("SELECT consumed_by FROM model_extra_authorizations")
            sent = db.execute("SELECT request_key FROM model_attempts ORDER BY ordinal DESC LIMIT 1").fetchone()
            self.assertEqual(row[0], sent[0])

    def test_prepared_stop_refuses_old_enter_without_spending_authorization(self) -> None:
        for ordinal in (1, 2):
            sent = self.start_direct(self.task)
            with self.store.transaction() as db:
                retry_ledger.enter(db, self.task, sent.request_key, None, 3, 5)
                retry_ledger.revoke(db, self.task, sent.request_key, reason="合成断流", retryable=True, ready_after=0)
            self.assertEqual(sent.ordinal, ordinal)
        self.finish(self.task)
        paid = self.successor(self.prepared, "6", authorize=True)
        prepared = self.start_direct(paid.run_id)
        self.assertEqual(prepared.ordinal, 3)
        with self.store.transaction() as db:
            self.assertFalse(retry_ledger.revoke(
                db, paid.run_id, prepared.request_key, reason="合成取消", retryable=False, ready_after=0,
            ))
        reused = self.start_direct(paid.run_id)
        self.assertEqual(reused.request_key, prepared.request_key)
        with self.store.transaction() as db:
            self.assertTrue(retry_ledger.revoke(
                db, paid.run_id, prepared.request_key, reason="合成停发", retryable=False, ready_after=0,
                stop_automatic=True,
            ))
            with self.assertRaises(BuildError):
                retry_ledger.enter(db, paid.run_id, prepared.request_key, None, 3, 5)
            self.assertEqual(tuple(db.execute(
                "SELECT send_count,active_request,blocked_reason FROM model_rounds",
            ).fetchone()), (2, None, "合成停发"))
            self.assertIsNone(db.execute("SELECT consumed_by FROM model_extra_authorizations").fetchone()[0])
        self.assertTrue(self.start_direct(paid.run_id).blocked)
        self.assertEqual(len(self.rows()), 2)

    def test_stopped_round_successor_uses_remaining_send(self) -> None:
        first = self.start_direct(self.task)
        with self.store.transaction() as db:
            retry_ledger.enter(db, self.task, first.request_key, None, 3, 5)
            self.assertTrue(retry_ledger.revoke(
                db, self.task, first.request_key, reason="合成认证失败", retryable=False, ready_after=0,
                stop_automatic=True,
            ))
            with self.assertRaises(BuildError):
                retry_ledger.enter(db, self.task, first.request_key, None, 3, 5)
        self.assertTrue(self.start_direct(self.task).blocked)
        self.finish(self.task)
        successor = self.successor(self.prepared, "7")
        remaining = self.start_direct(successor.run_id)
        self.assertEqual((remaining.round_id, remaining.ordinal), (first.round_id, 2))
        with self.store.transaction() as db:
            retry_ledger.enter(db, successor.run_id, remaining.request_key, None, 3, 5)
            retry_ledger.revoke(db, successor.run_id, remaining.request_key, reason="合成断流", retryable=True,
                               ready_after=0)
        self.assertTrue(self.start_direct(successor.run_id).blocked)
        self.assertEqual([row["ordinal"] for row in self.rows()], [1, 2])

    async def test_failed_draft_is_not_fed_to_inquiry(self) -> None:
        seen: list[str] = []

        async def delta(text: str) -> None:
            seen.append(text)

        model = _SyntheticModel(
            TextDelta("废弃草稿"), RetryableTransport(retry_after=0), TextDelta("当前草稿"), ModelReply(content="可交付正文"),
        )
        result = await ToolLoop(model, generic_recovery=True, budget=Budget(attempt_timeout=30)).generate(
            RuntimeContext("analyst", self.task, True), system="合成回答", task="固定问题", on_delta=delta,
        )
        self.assertEqual(result.text, "可交付正文")
        self.assertEqual(seen, ["可交付正文"])
        self.assertEqual(model.requests[0], model.requests[1])

    async def test_permanent_failure_and_local_send_mark_failure_never_retry(self) -> None:
        model = _SyntheticModel(NonRetryableTransport(connection_invalid=True))
        with self.assertRaises(NonRetryableTransport):
            await self.invoke(model)
        self.assertEqual(len(model.requests), 1)
        other = self.start_direct(self.task, purpose="合成记录失败")
        with self.store.transaction() as db:
            db.execute("CREATE TRIGGER fail_send BEFORE UPDATE ON model_attempts WHEN NEW.state='sent' "
                       "BEGIN SELECT RAISE(ABORT,'合成发送标记写入失败'); END")
            with self.assertRaises(sqlite3.IntegrityError):
                retry_ledger.enter(db, self.task, other.request_key, "new", 1, 2)
        self.assertEqual(self.rows()[-1]["state"], "prepared")

    async def test_inquiry_authorization_reuses_completed_round_and_sends_only_one_extra(self) -> None:
        checkpoint = InquiryCheckpoint()
        request = ModelRequest("analyst", tuple(initial_messages("选证", "同一问题")))
        original = _SyntheticModel(
            ModelReply(content="已完成查读", reasoning_content="合成私有推理"),
            RetryableTransport(retry_after=0), RetryableTransport(retry_after=0),
        )
        control = _Control("analyst", Budget(), None, checkpoint)
        loop = ToolLoop(original, generic_recovery=True)
        selected, _ = await loop._ask(request, control, purpose="查读")
        self.assertEqual(selected.content, "已完成查读")
        with self.assertRaises(DeliveryStopped):
            await loop._ask(request, control, purpose="成文")
        self.assertTrue(checkpoint.can_retry)
        successor = checkpoint.authorize_retry()
        with self.assertRaises(RuntimeFailure):
            checkpoint.authorize_retry()
        combined = _SyntheticModel(RetryableTransport(retry_after=0))
        replacement = ToolLoop(combined, generic_recovery=True)
        replay_control = _Control("analyst", Budget(), None, successor)
        old, _ = await replacement._ask(request, replay_control, purpose="查读")
        self.assertEqual(old.content, selected.content)
        self.assertIsNone(old.reasoning_content)
        self.assertEqual(combined.requests, [])
        with self.assertRaises(DeliveryStopped):
            await replacement._ask(request, replay_control, purpose="成文")
        self.assertEqual(len(combined.requests), 1)

    async def test_inquiry_cancel_waits_for_local_transport_cleanup_before_extra(self) -> None:
        started, release = asyncio.Event(), asyncio.Event()

        class LaggingModel(_SyntheticModel):
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                started.set()
                try:
                    await asyncio.Future()
                except asyncio.CancelledError:
                    await release.wait()
                yield ModelReply(content="旧尝试迟到")

        stop = asyncio.Event()
        checkpoint = InquiryCheckpoint()
        execution = asyncio.create_task(ToolLoop(LaggingModel(), generic_recovery=True).generate(
            RuntimeContext("analyst", self.task, True), system="合成指令", task="合成问题", stop=stop,
            inquiry_checkpoint=checkpoint,
        ))
        await asyncio.wait_for(started.wait(), timeout=10)
        stop.set()
        try:
            with self.assertRaises(RuntimeFailure) as stopped:
                await execution
            self.assertEqual(stopped.exception.code, "CANCELLED")
            self.assertTrue(checkpoint.has_rounds)
            self.assertFalse(checkpoint.can_retry)
        finally:
            release.set()
        for _ in range(12):
            if checkpoint.can_retry:
                break
            await asyncio.sleep(0)
        self.assertTrue(checkpoint.can_retry)

    def test_destination_change_and_concurrent_store_refused(self) -> None:
        first = self.start_direct(self.task)
        with self.assertRaises(BuildError):
            with closing(KnowledgeStore(self.root, recovery_destination=_DESTINATION)):
                self.fail("不能接管同库在运行任务")
        with self.store.transaction() as db:
            with self.assertRaises(BuildError):
                retry_ledger.snapshot(db, self.task, "8" * 64)
        self.assertEqual(first.ordinal, 1)
