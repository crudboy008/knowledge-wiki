"""专用建库接口离线演练。只使用合成材料与进程内模型。"""

import asyncio
import json
import sqlite3
import threading
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, closing
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.tests.test_extraction_reuse import _hashes
from backend.tests.test_public_build import _Model, _directory
from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.application.build_records import record
from backend.wiki.infrastructure.request_journal import verify_dispatches
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.main import create_app
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.archive import current_request, record_transport
from backend.wiki.runtime.protocol import DeliveryStopped, ModelReply, ModelRequest, RuntimeFailure, ToolCall, Usage


class Offline(_Model):
    def __init__(self) -> None:
        super().__init__("review")
        self.stop = True
        self.stop_organizing = False
        self.stop_after_tools = 0
        self.resumed_index = False
        self.after_submission = False
        self.uncertain_analyzer = False
        self.analyzed: set[str] = set()
        self.roles: list[str] = []
        self.organizer_inputs: list[dict[str, Any]] = []
        self.change_fact = False

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        self.roles.append(request.role)
        history = [json.loads(str(m["content"])) for m in request.messages if m["role"] == "tool"]
        if request.role == "organizer" and not history:
            self.organizer_inputs.append(json.loads(str(request.messages[1]["content"])))
        if request.role == "organizer" and self.change_fact:
            path = "wiki/entities/star.md"
            commands = [("read", {"file_path": path}),
                        ("edit", {"file_path": path, "old_string": self.fact,
                                  "new_string": self.fact.replace("已实施登记", "已经实施登记")}),
                        ("read", {"file_path": path}), *_directory(), ("finish", {"result": {"index_entries": 3}})]
            assert not history or history[-1]["ok"], history[-1]
            name, args = commands[len(history)]
            yield ModelReply(calls=(ToolCall(f"edit-fact-{len(history)}", name, json.dumps(args)),),
                             usage=Usage(120, 28, None))
            return
        if request.role == "organizer" and not self.stop_organizing and self.stop_after_tools == 2:
            task = json.loads(str(request.messages[1]["content"]))
            assert "_index" in task["同一整理尝试接续"]["已提交编辑的页面"]
            if not history:
                yield ModelReply(calls=(ToolCall("confirm-index", "read", '{"file_path":"wiki/_index.md"}'),),
                                 usage=Usage(120, 28, None))
            else:
                assert "办理事项" in "\n".join(history[-1]["data"]["lines"])
                self.resumed_index = True
                yield ModelReply(calls=(ToolCall("final-index", "finish", '{"result":{"index_entries":4}}'),),
                                 usage=Usage(120, 28, None))
            return
        if (self.stop_organizing and request.role == "organizer" and len(history) == self.stop_after_tools
                or self.stop and request.role == "resolver" and (
            not self.after_submission or sum(m["role"] == "tool" for m in request.messages) == 6
        )):
            physical = current_request.get()
            assert physical is not None
            record_transport("渠道确认回执", state="上游终态已核实", channel_request=physical.request_key,
                             receipt={"route_id": 701, "status": 503, "in": 0, "out": 0})
            raise RuntimeFailure("CHANNEL_STOPPED")
        if self.uncertain_analyzer and request.role == "analyzer":
            raise DeliveryStopped()
        if request.role == "analyzer":
            directory = json.loads(str(request.messages[1]["content"]))["原文目录"]
            self.analyzed.add(directory)
            if directory.endswith("b0002/"):
                replies = [json.loads(str(m["content"])) for m in request.messages if m["role"] == "tool"]
                assert not replies or replies[-1]["ok"], replies[-1]
                name, params = [
                    ("read", {"file_path": "wiki/_schema.md"}),
                    ("glob", {"pattern": "*.txt", "path": directory}),
                    ("read", {"file_path": directory + "d0002.txt"}),
                    ("finish", {"result": {}}),
                ][len(replies)]
                self.calls += 1
                yield ModelReply(calls=(ToolCall(f"check-{self.calls}", name, json.dumps(params)),),
                                 usage=Usage(120, 28, None))
                return
        async for reply in super().receive(request):
            yield reply


class _ResumeCase(unittest.TestCase):
    count = 1
    api = "/api/v1/runs"
    headers = {"X-Library-Id": "default"}

    def setUp(self) -> None:
        self.root = PrivateWebRoot(Path(self.enterContext(TemporaryDirectory())).resolve() / "合成",
                                   batch_chars=14, trace_max_gib=12)
        if getattr(self, "interrupt_at_limit", False):
            original = KnowledgeWorker.execute

            async def interrupt(worker: KnowledgeWorker, stage: StageTask, stop: asyncio.Event) -> None:
                await original(worker, stage, stop)
                if stage.agent == getattr(self, "limit_stage", "resolver"):
                    from backend.wiki.runtime.limits import BuildLimitReached
                    raise BuildLimitReached("时间")
            self.boundary = patch.object(KnowledgeWorker, "execute", interrupt)
            self.boundary.start()
            self.addCleanup(self.boundary.stop)
        self.script = Offline()
        self.script.mode = getattr(self, "mode", self.script.mode)
        self.script.stop_after_tools = getattr(self, "stop_after_tools", 0)
        self.script.stop_organizing = getattr(self, "start_organizing", False)
        self.script.stop = not (getattr(self, "start_review", False) or self.script.stop_organizing or getattr(self, "interrupt_at_limit", False))
        if getattr(self, "change_fact", False):
            self.script.stop = False
            self.script.change_fact = True
        self.script.after_submission = getattr(self, "after_submission", False)
        # 保留旧档回执规则，测试替身不提供新协议的目标标识。
        self.enterContext(patch("backend.wiki.main.application_connection", return_value=None))
        self.enterContext(patch("backend.wiki.main.ApplicationModel", return_value=self.script))
        self.open()
        response = self.client.post(self.api, headers={"Idempotency-Key": "original"}, data={"confirmed": "true"},
                                    files=[("files", (f"声明{i:04d}.md", f"星桥已实施登记{i:04d}。".encode(),
                                                      "text/markdown")) for i in range(1, self.count + 1)])
        self.assertEqual(response.status_code, 202, response.text)
        self.source = response.json()["run_id"]
        self.path = self.root.data / "runs" / self.source
        self.detail(self.source, getattr(self, "terminal", "failed"))
        expected = "analyzer" if getattr(self, "start_review", False) else "resolver"
        if self.script.stop_organizing or getattr(self, "limit_stage", "") == "organizer":
            expected = "organizer"
        self.assertEqual(self.script.roles[-1], getattr(self, "expected_role", expected))
        self.script.stop_organizing = False
        self.script.roles.clear()
        self.script.stop = False
        self.before = _hashes(self.path)

    def open(self) -> None:
        self.session = self.enterContext(ExitStack())
        self.client = self.session.enter_context(TestClient(create_app(private_web=self.root), base_url="http://127.0.0.1"))

    def detail(self, task: str, status: str) -> dict[str, Any]:
        url = self.api + "/" + task
        self.assertEqual(self.client.get(url + "/events").status_code, 200)
        data: dict[str, Any] = self.client.get(url).json()
        self.assertEqual(data["run"]["status"], status, data["report"])
        return data

    def preview(self) -> dict[str, Any]:
        response = self.client.get(f"{self.api}/{self.source}/resume-preview", headers=self.headers)
        self.assertEqual(response.status_code, 200, response.text)
        data: dict[str, Any] = response.json()
        return data

    def submit(self, token: str, key: str = "confirm", status: int = 202, *, stage: str = "resolver") -> str:
        response = self.client.post(self.api, headers={**self.headers, "Idempotency-Key": key},
                                    files={"resume_run_id": (None, self.source)},
                                    data={"confirmed": "true", "resume_stage": stage, "preview_digest": token})
        self.assertEqual(response.status_code, status, response.text)
        return str(response.json().get("run_id", ""))



class ResolverResumeTests(_ResumeCase):
    def test_missing_empty_wiki_directory_blocks_reusing_checkpoint(self) -> None:
        preview = self.preview()
        self.assertTrue(preview["eligible"], preview)
        (self.path / "wiki" / "metrics").rmdir()
        blocked = self.preview()
        self.assertFalse(blocked["eligible"], blocked)
        self.assertIn("目录", str(blocked["reasons"]))
        self.submit(preview["preview_digest"], "after-directory-loss", 409)
        self.assertFalse(self.script.roles)

    def test_first_dispatch_is_resolver_and_replays_are_durable(self) -> None:
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertEqual((info["frozen_issues"], info["reused_batches"], info["pending_checks"]), (1, 1, 1))
        token = info["preview_digest"]
        self.submit("0" * 64, "stale", 409)
        self.assertFalse(self.script.roles)
        with ThreadPoolExecutor(2) as pool:
            first, second = list(pool.map(lambda name: self.submit(token, name), ("confirm", "double")))
        task = first
        self.assertEqual(task, second)
        detail = self.detail(task, "ready")
        self.assertEqual(list(dict.fromkeys(self.script.roles)), ["resolver", "analyzer", "organizer"])
        self.assertEqual(detail["report"]["covered"], 1)
        self.assertEqual(self.preview()["successor_run_id"], task)
        self.assertFalse(self.preview()["eligible"])
        self.assertEqual(_hashes(self.path), self.before)
        self.assertEqual(len(detail["history"]["segments"]), 2)
        self.assertEqual(detail["history"]["active_ms"] + detail["history"]["gap_ms"], detail["history"]["elapsed_ms"])
        self.assertIsNotNone(detail["history"]["model_ms"], detail["history"])
        self.script.roles.clear()
        self.session.close()
        self.open()
        self.assertEqual(self.submit(token), task)
        self.assertEqual(self.submit(token, "third"), task)
        self.assertEqual(_hashes(self.path), self.before)
        with TestClient(create_app(private_web=PrivateWebRoot(
                self.root.data.parent.parent / "另一应用", batch_chars=6000, trace_max_gib=12)),
                base_url="http://127.0.0.1") as other:
            self.assertEqual(other.get(f"{self.api}/{self.source}/resume-preview", headers=self.headers).status_code, 404)
        self.assertFalse(self.script.roles)

    def test_preflight_then_confirmed_resolver_failure_requires_fresh_confirmation(self) -> None:
        original = self.preview()["preview_digest"]
        with patch("backend.wiki.runtime.knowledge.KnowledgeWorker.restore_extraction", side_effect=ValueError):
            failed = self.submit(original)
            self.detail(failed, "failed")
        self.assertFalse(self.script.roles)
        preview = self.preview()
        self.assertTrue(preview["eligible"], preview)
        self.assertNotEqual(preview["preview_digest"], original)
        self.assertEqual(failed, self.submit(original, "late"))
        self.script.stop = True
        other = self.submit(preview["preview_digest"], "fresh")
        self.assertNotEqual(other, failed)
        self.detail(other, "failed")
        self.assertEqual(self.script.roles, ["resolver"])
        latest = self.preview()
        self.assertTrue(latest["eligible"], latest)
        self.assertEqual(latest["successor_run_id"], other)
        self.assertEqual(latest["executed_stages"], ["resolver"])
        self.assertNotEqual(latest["preview_digest"], preview["preview_digest"])
        self.submit(preview["preview_digest"], "expired", 409)
        self.assertEqual(self.script.roles, ["resolver"])

    def test_corrupt_receipt_rejected_before_scheduling(self) -> None:
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        manifest = self.path / "records/restricted-manifest.json"
        saved = manifest.read_bytes()
        manifest.unlink()
        blocked = self.preview()
        self.assertFalse(blocked["eligible"])
        self.assertIn("新版", str(blocked["reasons"]))
        manifest.write_bytes(saved)
        trace = self.path / "records/trace.jsonl"
        rows = [json.loads(line) for line in trace.read_bytes().splitlines()]
        next(r for r in rows if r["kind"] == "尝试完成")["data"]["batch"] = "b9999"
        trace.write_bytes(b"".join(json.dumps(r, ensure_ascii=False).encode() + b"\n" for r in rows))
        self.assertFalse(self.preview()["eligible"])
        self.submit(info["preview_digest"], "old", 409)
        self.assertEqual(self.script.roles, [])


class _TwoBatchCase(_ResumeCase):
    count = 2

    def setUp(self) -> None:
        self.fail_second_check: bool | None = False if getattr(self, "start_review", False) else None
        checked = asyncio.Event()
        case = self

        class TwoBatchFixture(KnowledgeWorker):
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                if stage.batch != "b0002" or stage.agent == "extractor" and self.saved is not None:
                    try:
                        await super().execute(stage, stop)
                    finally:
                        if stage.agent == "analyzer" and stage.batch == "b0001":
                            checked.set()
                    return
                if stage.agent == "analyzer" and case.fail_second_check is not None:
                    # 必须等前批返回，不能因机器落盘慢而错过故障注入。
                    await checked.wait()
                    if getattr(case, "time_limit", False):
                        from backend.wiki.runtime.limits import BuildLimitReached
                        raise BuildLimitReached("时间")
                    if not case.fail_second_check:
                        raise RuntimeFailure("CHANNEL_STOPPED")
                    case.script.uncertain_analyzer = True
                    await super().execute(stage, stop)
                    return
                if stage.agent == "analyzer":
                    await super().execute(stage, stop)
                    return
                expected = self._authorize(stage)
                self._extracted.update(expected)
                record("工具回执", tool="finish", result={"ok": True, "data": {
                    "fragments": sorted(expected), "pages": [], "issues": [],
                }})

        self.enterContext(patch("backend.wiki.main.KnowledgeWorker", TwoBatchFixture))
        super().setUp()

    def fail_after_first_check(self, *, uncertain: bool) -> tuple[str, str]:
        original = self.preview()["preview_digest"]
        self.fail_second_check = uncertain
        failed = self.submit(original)
        detail = self.detail(failed, "failed")
        self.fail_second_check = None
        self.assertTrue(any(e["agent"] == "analyzer" and e["batch"] == "b0001"
                            and e.get("batch_state") == "succeeded" for e in detail["events"]))
        self.script.uncertain_analyzer = False
        self.script.roles.clear()
        self.script.analyzed.clear()
        return failed, original



class ResolutionBoundaryTests(_ResumeCase):
    interrupt_at_limit = True

    def test_completed_resolution_before_graph_receipt(self) -> None:
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertIn("核实", str(info["reasons"]))
        self.boundary.stop()
        task = self.submit(info["preview_digest"])
        self.detail(task, "ready")
        self.assertNotIn("resolver", self.script.roles)
        self.assertEqual(_hashes(self.path), self.before)


class OrganizerStartTests(_ResumeCase):
    start_organizing = True

    def test_stop_at_organizer_does_not_repeat_resolution_or_analysis(self) -> None:
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertEqual(info["pending_checks"], 0)
        self.assertEqual(info["restart_stages"], ["organizer"])
        task = self.submit(info["preview_digest"])
        self.detail(task, "ready")
        self.assertEqual(set(self.script.roles), {"organizer"})
        self.assertEqual(_hashes(self.path), self.before)


class OrganizerEditTests(_ResumeCase):
    start_organizing = True
    stop_after_tools = 2

    def test_reopen_after_index_edit_reads_committed_change_without_duplicate_edit(self) -> None:
        self.session.close()
        self.open()
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertEqual(info["restart_stages"], ["organizer"])
        task = self.submit(info["preview_digest"])
        self.detail(task, "ready")
        self.assertEqual(self.script.roles, ["organizer", "organizer"])
        self.assertTrue(self.script.resumed_index)
        self.assertEqual(_hashes(self.path), self.before)


class InterruptedMoveTests(_ResumeCase):
    start_organizing = True
    stop_after_tools = 3
    mode = "merge"

    def test_restart_after_marker_restores_source_and_target_before_retrying_migration(self) -> None:
        self.assertEqual((self.path / "wiki/entities/star-old.md").read_text(encoding="utf8").strip(),
                         "MOVED TO [[star]]")
        self.session.close()
        self.open()
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertEqual(info["restart_stages"], ["organizer"])
        task = self.submit(info["preview_digest"])
        self.detail(task, "ready")
        self.assertEqual(set(self.script.roles), {"organizer"})
        self.assertEqual(_hashes(self.path), self.before)


class LocalPublishTests(_ResumeCase):
    interrupt_at_limit = True
    limit_stage = "organizer"
    terminal = "incomplete"

    def test_finished_organizer_before_publication_does_not_require_new_model_calls(self) -> None:
        self.boundary.stop()
        self.session.close()
        self.open()
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertEqual(info["restart_stages"], [])
        self.assertTrue(info["local_publish"])
        task = self.submit(info["preview_digest"])
        self.detail(task, "ready")
        self.assertFalse(self.script.roles)
        self.assertEqual(self.submit(info["preview_digest"]), task)
        self.assertEqual(_hashes(self.path), self.before)


class ClosedMoveTests(LocalPublishTests):
    mode = "merge"


class ClosedMoveDirectoryTests(_ResumeCase):
    mode = "merge"
    expected_role = "organizer"
    terminal = "incomplete"
    interrupt_at_limit = True
    limit_stage = "organizer"

    def setUp(self) -> None:
        original = Offline.receive
        directory = _directory()
        directory[1][1]["new_string"] = directory[1][1]["new_string"].replace("知识索引", "登记索引")
        self.enterContext(patch("backend.tests.test_public_build._directory", return_value=directory))

        async def check(model: Offline, req: ModelRequest) -> AsyncIterator[ModelReply]:
            if req.role != "analyzer":
                async for response in original(model, req):
                    yield response
                return
            history = [json.loads(str(m["content"])) for m in req.messages if m["role"] == "tool"]
            model.roles.append(req.role)
            assert not history or history[-1]["ok"], history[-1]
            commands = [_directory()[0]]
            commands += [("read", {"file_path": name}) for name in
                         ("wiki/_schema.md", "batches/b0001/d0001.txt", "wiki/entities/star.md", "wiki/entities/star-old.md")]
            commands.append(("finish", {"result": {}}))
            name, args = commands[len(history)]
            call = ToolCall(f"{req.role}-verify-{len(history)}", name, json.dumps(args))
            yield ModelReply(calls=(call,), usage=Usage(120, 28, None))

        self.enterContext(patch.object(Offline, "receive", check))
        super().setUp()

    def test_closed_move_stays_closed_after_directory_edit(self) -> None:
        self.boundary.stop()
        self.session.close()
        self.open()
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertEqual(info["restart_stages"], [])
        self.assertTrue(info["local_publish"])
        task = self.submit(info["preview_digest"])
        self.detail(task, "ready")
        self.assertEqual(list(dict.fromkeys(self.script.roles)), [])
        self.assertFalse((self.root.data / "runs" / task / "wiki/entities/star-old.md").exists())
        self.assertEqual(_hashes(self.path), self.before)


class InitialReviewTests(_TwoBatchCase):
    start_review = True

    def test_initial_failure_recovers_after_restart_only_dispatches_the_unchecked_batch(self) -> None:
        self.session.close()
        self.open()
        self.fail_second_check = None
        self.script.analyzed.clear()
        preview = self.preview()
        self.assertTrue(preview["eligible"], preview)
        self.assertEqual(preview["pending_checks"], 1)
        self.assertEqual(preview["restart_stages"], ["analyzer", "organizer"])
        resumed = self.submit(preview["preview_digest"])
        detail = self.detail(resumed, "ready")
        self.assertEqual(detail["report"]["covered"], 2)
        self.assertNotIn("local_finish", detail)
        self.assertNotIn("only_organize", detail)
        self.assertEqual(detail["pending_checks"], 1)
        self.assertEqual(self.script.analyzed, {"batches/b0002/"})
        self.assertEqual(set(self.script.roles), {"analyzer", "organizer"})
        self.assertEqual(_hashes(self.path), self.before)


class TimeLimitReviewTests(InitialReviewTests):
    time_limit = True
    terminal = "incomplete"


class EmptyInitialReviewTests(InitialReviewTests):
    mode = "ordinary"  # 提取未产生疑问，集中解疑在本地收尾。


class ResolverRestartTests(_TwoBatchCase):
    def test_uncertain_prior_delivery_keeps_reuse_preview_but_blocks_confirmation(self) -> None:
        failed, original = self.fail_after_first_check(uncertain=True)
        before = _hashes(self.path.parent / failed)
        info = self.preview()
        self.assertEqual(info["mode"], "resolver_restart", info)
        self.assertEqual(info["executed_stages"], ["resolver", "analyzer"])
        self.assertEqual(info["restart_stages"], ["resolver", "analyzer", "organizer"])
        self.assertEqual(info["successor_run_id"], failed)
        self.assertEqual(info["delivery_status"], "uncertain")
        self.assertFalse(info["eligible"])
        self.assertIsNone(info["preview_digest"])
        self.assertEqual((info["reused_batches"], info["pending_checks"]), (2, 2))
        self.assertIn("未明", str(info["reasons"]))
        history = self.detail(failed, "failed")["history"]
        self.assertIsNone(history["model_ms"])
        self.assertIn("未明", str(history["gaps"]))
        self.assertEqual([s["run_id"] for s in history["segments"]], [self.source, failed])
        self.assertEqual(self.submit(original), failed)
        self.submit(original, "new-key-old-preview", 409)
        self.assertEqual(_hashes(self.path.parent / failed), before)
        self.assertEqual(_hashes(self.path), self.before)
        self.assertFalse(self.script.roles)

        trace = self.path.parent / failed / "records" / "trace.jsonl"
        events = [json.loads(raw) for raw in trace.read_bytes().splitlines()]
        charge, = (e["data"]["charge_id"] for e in events if e["kind"] == "传输结束" and not e["data"]["complete"])
        request, = (e["data"]["request_key"] for e in events if e["kind"] == "进入发送" and e["data"]["charge_id"] == charge)
        audit = self.root.audit / "代理终态.jsonl"
        late = {"编号": request, "route_id": 901, "status": 200, "已核实终态": True}

        def audit_rows(*rows: dict[str, Any]) -> None:
            audit.write_bytes(b"".join(json.dumps(row, ensure_ascii=False).encode() + b"\n" for row in rows))

        # 旧代理回执只在显式离线查证时读取。网页仍以本地档案判断是否允许续接。
        def offline_proof() -> str | None:
            database = (self.root.data / "knowledge.sqlite").as_uri() + "?mode=ro"
            with closing(sqlite3.connect(database, uri=True)) as db:
                db.row_factory = sqlite3.Row
                return verify_dispatches(db, failed, trace.parent.parent, self.root.audit)

        def assert_preview_blocked(key: str) -> None:
            blocked = self.preview()
            self.assertEqual(blocked["delivery_status"], "uncertain")
            self.assertFalse(blocked["eligible"])
            self.assertIsNone(blocked["preview_digest"])
            self.submit(original, key, 409)

        audit_rows({**late, "编号": "另一个请求"}, {**late, "已核实终态": False})
        self.assertIsNone(offline_proof())
        assert_preview_blocked("unmatched-terminal")

        audit_rows(late, late)
        proof = offline_proof()
        self.assertRegex(proof or "", r"^[0-9a-f]{64}$")
        assert_preview_blocked("offline-terminal")
        self.submit(proof or "", "evidence-is-not-confirmation", 409)

        conflicts = self.root.audit / "代理冲突.jsonl"
        conflicts.write_bytes(json.dumps({"编号": request}, ensure_ascii=False).encode() + b"\n")
        self.assertIsNone(offline_proof())
        assert_preview_blocked("conflict-audit")
        conflicts.unlink()
        audit_rows(late, {**late, "route_id": 902})
        self.assertIsNone(offline_proof())
        assert_preview_blocked("conflicting-terminal")
        self.assertFalse(self.script.roles)
        self.assertEqual(_hashes(self.path.parent / failed), before)

    def test_known_prior_delivery_only_checks_missing_batch_after_reconfirmation(self) -> None:
        failed, original = self.fail_after_first_check(uncertain=False)
        failed_path = self.path.parent / failed
        before = _hashes(failed_path)
        redirect = self.client.get(f"{self.api}/{failed}/resume-preview", headers=self.headers).json()
        self.assertFalse(redirect["eligible"])
        self.assertEqual(redirect["resume_run_id"], self.source)
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertEqual(info["mode"], "resolver_restart")
        self.assertEqual(info["delivery_status"], "confirmed")
        self.assertIn("新增", str(info["reasons"]))
        self.assertEqual(info["pending_checks"], 1)
        self.assertEqual(info["restart_stages"], ["analyzer", "organizer"])
        token = info["preview_digest"]
        self.assertNotEqual(original, token)
        self.assertEqual(self.submit(original), failed)
        self.submit(original, "new-key-old-preview", 409)
        self.assertFalse(self.script.roles)
        with patch.object(KnowledgeWorker, "restore_extraction", side_effect=ValueError):
            preflight = self.submit(token, "restart-preflight")
            self.detail(preflight, "failed")
        self.assertFalse(self.script.roles)
        preview = self.preview()
        self.assertEqual(preview["successor_run_id"], preflight)
        self.assertEqual(preview["mode"], "resolver_restart")
        self.assertEqual(preview["executed_stages"], ["resolver", "analyzer"])
        self.assertEqual(preview["delivery_status"], "confirmed")
        self.assertIn("最新后继在首次发送前失败", str(preview["reasons"]))
        self.assertNotEqual(token, preview["preview_digest"])
        self.assertEqual(self.submit(token, "restart-preflight"), preflight)
        self.submit(token, "expired-first-restart-confirmation", 409)
        token = preview["preview_digest"]
        with ThreadPoolExecutor(2) as pool:
            run, duplicate = list(pool.map(lambda name: self.submit(token, name), ("restart", "parallel")))
        self.assertEqual(run, duplicate)
        self.assertNotEqual(run, failed)
        detail = self.detail(run, "ready")
        self.assertNotIn("resolver", self.script.roles)
        self.assertEqual(self.script.analyzed, {"batches/b0002/"})
        self.assertNotIn("builder", self.script.roles)
        self.assertNotIn("extractor", self.script.roles)
        self.assertCountEqual([e["batch"] for e in detail["events"] if e["agent"] == "analyzer"
                               and e.get("batch_state") == "succeeded"], ["b0001", "b0002"])
        self.assertEqual([s["run_id"] for s in detail["history"]["segments"]], [self.source, failed, preflight, run])
        self.assertIsNotNone(detail["history"]["model_ms"], detail["history"])
        self.assertEqual(_hashes(self.path), self.before)
        self.assertEqual(_hashes(failed_path), before)
        self.assertEqual(self.submit(original), failed)
        self.submit(original, "stale-after-restart", 409)


class FullPlanTests(_ResumeCase):
    """真实受理、复用、调度、解疑及发布检查。额外批的旧提取和新核查由合成执行器交付。"""

    count = 106

    def setUp(self) -> None:
        self.active = self.peak = 0
        self.checked: list[str] = []
        self.extracted: list[str] = []
        first_group = asyncio.Event()
        case = self

        class BatchFixture(KnowledgeWorker):
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                if stage.agent == "analyzer" and stage.batch:
                    case.checked.append(stage.batch)
                    # 让第一组在核查入口相互等待，避免把数据库写入速度误当成调度并发度。
                    if len(case.checked) == 5:
                        first_group.set()
                    if not first_group.is_set():
                        await asyncio.wait_for(first_group.wait(), timeout=60)
                if stage.agent == "extractor" and self.saved is None and stage.batch:
                    case.extracted.append(stage.batch)
                if (stage.batch in (None, "b0001") or (stage.agent == "extractor" and self.saved is not None)):
                    await super().execute(stage, stop)
                    return
                expected = self._authorize(stage)
                if stage.agent == "analyzer":
                    case.active += 1
                    case.peak = max(case.peak, case.active)
                    await asyncio.sleep(0.01)
                    case.active -= 1
                    self._checked.update(expected)
                else:
                    self._extracted.update(expected)
                record("工具回执", tool="finish", result={"ok": True, "data": {
                    "fragments": sorted(expected), "pages": [], "issues": [],
                }})

        self.enterContext(patch("backend.wiki.main.KnowledgeWorker", BatchFixture))
        super().setUp()

    def test_web_restores_full_plan_before_any_check(self) -> None:
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertEqual(info["reused_batches"], 106)
        self.assertEqual(info["pending_checks"], 106)
        self.assertFalse(self.checked)
        self.assertFalse(self.script.roles)
        task = self.submit(info["preview_digest"])
        detail = self.detail(task, "ready")
        expected = [f"b{i:04d}" for i in range(1, self.count + 1)]
        self.assertCountEqual(self.checked, expected)
        self.assertCountEqual(self.extracted, expected)
        self.assertLessEqual(self.peak, 5)
        # 按已启动且尚未完成的图节点测实际并发。落盘速度不能决定测试替身的睡眠是否重叠。
        active: set[str] = set()
        peak = 0
        for event in detail["events"]:
            if event["agent"] != "analyzer":
                continue
            if event.get("batch_state") == "started":
                active.add(event["batch"])
                peak = max(peak, len(active))
            elif event.get("batch_state") == "succeeded":
                active.remove(event["batch"])
        self.assertEqual(peak, 5)
        self.assertFalse(active)
        self.assertEqual(detail["report"]["covered"], 106)
        self.assertEqual(list(dict.fromkeys(self.script.roles)), ["resolver", "analyzer", "organizer"])
        rows = [json.loads(line) for line in (self.path.parent / task / "records/trace.jsonl").read_bytes().splitlines()]
        dispatched = [row["data"] for row in rows if row["kind"] == "实际派发"]
        self.assertEqual(dispatched[0]["agent"], "resolver")
        self.assertEqual(sum(d["agent"] == "resolver" for d in dispatched), 1)
        self.assertEqual(len(dispatched), 108)
        self.assertCountEqual([row["data"]["batch"] for row in rows if row["kind"] == "复用核对"], expected)
        self.assertEqual(_hashes(self.path), self.before)


class SubmittedQuestionTests(_ResumeCase):
    after_submission = True

    def test_final_question_committed_before_stop_only_finishes_locally(self) -> None:
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertEqual(info["frozen_issues"], 1)
        self.assertIn("已提交", str(info["reasons"]))
        task = self.submit(info["preview_digest"])
        self.detail(task, "ready")
        self.assertNotIn("resolver", self.script.roles)
        self.assertIn("analyzer", self.script.roles)
        self.assertEqual(_hashes(self.path), self.before)



class ReviewDirectoryTests(_ResumeCase):
    mode = "ordinary"
    expected_role = "organizer"
    terminal = "incomplete"
    start_organizing = True
    interrupt_at_limit = True
    limit_stage = "organizer"

    def setUp(self) -> None:
        original = Offline.receive
        self.read_directory: list[bool] = []

        async def verify_directory(model: Offline, req: ModelRequest) -> AsyncIterator[ModelReply]:
            if req.role not in ("analyzer", "organizer"):
                async for reply in original(model, req):
                    yield reply
                return
            model.roles.append(req.role)
            history = [json.loads(str(m["content"])) for m in req.messages if m["role"] == "tool"]
            assert not history or history[-1]["ok"], history[-1]
            if req.role == "analyzer":
                if len(history) == 1:
                    self.read_directory.append("办理事项" in str(history[0]["data"]["lines"]))
                commands = [
                    _directory()[0],
                    ("read", {"file_path": "wiki/_schema.md"}),
                    ("read", {"file_path": "batches/b0001/d0001.txt"}),
                    ("read", {"file_path": "wiki/entities/star.md"}),
                    ("finish", {"result": {}}),
                ]
                if model.stop_organizing:
                    commands.insert(-1, ("write", {"file_path": "wiki/open_questions/questions-d0001-review.md",
                                                   "content": "谁持有签收附件？"}))
                    edit, params = _directory(True)[1]
                    params["new_string"] = params["new_string"].replace("办理事项", "原有条目")
                    commands[-1:-1] = [(edit, params), _directory()[0]]
            else:
                commands = _directory() if model.stop_organizing else _directory()[:1]
                if model.stop_organizing:
                    commands[1][1].update(old_string="## 原有条目", new_string="## 办理事项")
                commands.append(("finish", {"result": {"index_entries": 3}}))
            name, params = commands[len(history)]
            model.calls += 1
            yield ModelReply(calls=(ToolCall(f"directory-{model.calls}", name, json.dumps(params)),),
                             usage=Usage(120, 28, None))

        self.enterContext(patch.object(Offline, "receive", verify_directory))
        super().setUp()

    def test_committed_directory_and_open_discovery_reuse_successful_review(self) -> None:
        self.boundary.stop()
        self.session.close()
        self.open()
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertEqual(info["restart_stages"], [])
        self.assertEqual(info["pending_checks"], 0)
        job = self.submit(info["preview_digest"])
        final = self.detail(job, "ready")
        self.assertIn("核查新增有效疑问 1 项", final["report"]["checks"])
        self.assertEqual(self.read_directory, [False])
        self.assertEqual(self.script.roles, [])
        self.assertEqual(_hashes(self.path), self.before)
