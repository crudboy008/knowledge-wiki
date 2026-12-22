"""建库 25 的调度、封存续接和零事实发布反例，仅使用合成资料。"""

import asyncio
import json
import sqlite3
import unittest
from collections.abc import AsyncIterator
from itertools import groupby
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from fastapi.testclient import TestClient

from backend.tests.test_one_entry import create_fixture_app
from backend.tests.test_extraction_reuse import _hashes
from backend.tests.test_public_build import _Model
from backend.tests.test_resolver_resume import Offline, _ResumeCase
from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.domain.materials import PreparedRun, SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.candidate_journal import CandidateState
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.review_resume import _organizing, review_source
from backend.wiki.main import create_app
from backend.wiki.private_web import PrivateWebRoot
from backend.wiki.runtime.build_graph import _GraphProgress, _initial_state, _stage_node
from backend.wiki.runtime.extraction_reuse import EMPTY_RESOLUTION_COMPLETE
from backend.wiki.runtime.files import Evidence, PageInfo, PageSnapshot, Span
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.limits import BuildLimitReached, BuildLimits, BuildMeter
from backend.wiki.runtime.operation_journal import _pack
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, ToolCall, Usage
from backend.wiki.runtime.review_checkpoint import ReviewProof, ReviewRead
from backend.wiki.runtime.schema import AnalyzerResult


def _role_sequence(roles: list[str]) -> list[str]:
    return [role for role, _ in groupby(roles)]


class SharedEditModel(Offline):
    def __init__(self, first: str) -> None:
        super().__init__()
        self.mode = "ordinary"
        self.stop = False
        self.first = first
        self.first_confirmed = Event()
        self.analyzer_starts: list[str] = []
        self.updated_fact = self.fact.replace("已实施登记", "已经实施登记")

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        task = json.loads(str(request.messages[1]["content"]))
        directory = task.get("原文目录", "")
        batch = directory.rstrip("/").split("/")[-1]
        if request.role != "analyzer" and not (request.role == "extractor" and batch == "b0002"):
            async for reply in super().receive(request):
                yield reply
            return
        self.roles.append(request.role)
        history = [json.loads(str(row["content"])) for row in request.messages if row["role"] == "tool"]
        name = "d0001.txt" if batch == "b0001" else "d0002.txt"
        schema = ("read", {"file_path": "wiki/_schema.md"})
        raw = ("read", {"file_path": directory + name})
        page = "wiki/entities/star.md"
        view = ("read", {"file_path": page})
        if request.role == "extractor":
            commands = [schema, raw, ("finish", {"result": {"documents_filed": [name]}})]
        else:
            if not history:
                if batch != self.first and not await asyncio.to_thread(self.first_confirmed.wait, 40):
                    raise AssertionError("首批的成功进度未持久化")
                self.analyzer_starts.append(batch)
            commands = [schema, raw, view]
            if batch != self.first:
                if batch == "b0002":
                    commands.append(("read", {"file_path": "batches/b0001/d0001.txt"}))
                commands.extend([("edit", {"file_path": page, "old_string": self.fact, "new_string": self.updated_fact}), view])
            commands.append(("finish", {"result": {}}))
        if history:
            assert history[-1]["ok"], history[-1]
        tool, arguments = commands[len(history)]
        self.calls += 1
        yield ModelReply(calls=(ToolCall(f"shared-edit-{self.calls}", tool, json.dumps(arguments)),), usage=Usage(21, 12, None))


class SharedEditDispatchTests(unittest.TestCase):
    def test_later_batch_actually_edits_shared_fact_without_reopening_the_earlier_batch(self) -> None:
        persist = BuildRepository.progress
        for order in (["b0001", "b0002"], ["b0002", "b0001"]):
            with self.subTest(order=order), TemporaryDirectory() as directory:
                model = SharedEditModel(order[0])

                def signal(repo: BuildRepository, run: PreparedRun, progress: Progress) -> str | None:
                    receipt = persist(repo, run, progress)
                    if progress.agent == "analyzer" and progress.batch == model.first and progress.batch_state == "succeeded":
                        model.first_confirmed.set()
                    return receipt

                root = PrivateWebRoot(Path(directory).resolve() / "合成跨批", batch_chars=14, trace_max_gib=12)
                with (patch("backend.wiki.main.application_connection", return_value=None),
                      patch("backend.wiki.main.ApplicationModel", return_value=model),
                      patch.object(BuildRepository, "progress", signal),
                      TestClient(create_app(private_web=root), base_url="http://127.0.0.1") as client):
                    response = client.post("/api/v1/runs", headers={"Idempotency-Key": "shared-edit"},
                                           data={"confirmed": "true"}, files=[
                                               ("files", ("合成甲.md", "星桥已实施登记0001。".encode())),
                                               ("files", ("合成乙.md", "星桥已实施登记0002。".encode())),
                                           ])
                    self.assertEqual(response.status_code, 202, response.text)
                    run = response.json()["run_id"]
                    url = f"/api/v1/runs/{run}"
                    self.assertEqual(client.get(url + "/events").status_code, 200)
                    detail = client.get(url).json()
                    self.assertEqual(detail["run"]["status"], "ready", detail["report"])
                    self.assertEqual(detail["report"]["covered"], 2)
                    self.assertEqual(model.analyzer_starts, order)
                    self.assertEqual(_role_sequence(model.roles), ["builder", "extractor", "analyzer", "organizer"])
                    self.assertIn(model.updated_fact,
                                  (root.data / "runs" / run / "wiki/entities/star.md").read_text(encoding="utf-8"))


class ReviewJoinTests(unittest.IsolatedAsyncioTestCase):
    async def test_recovery_reuses_an_exhausted_batch_and_only_dispatches_the_available_retry(self) -> None:
        for previous in [("首轮失败",), ("首轮失败", "第二轮失败")]:
            with self.subTest(previous=previous):
                worker = object.__new__(KnowledgeWorker)
                meter = BuildMeter(BuildLimits())
                progress = _GraphProgress(meter)
                stage = StageTask("analyzer", "核查", "b0002", 1)
                worker.saved = None
                overlay = SimpleNamespace(failures={"b0002": previous}, checks={}, stamp="stamp")
                with (patch.object(worker, "review_overlay", overlay, create=True),
                      patch.object(worker, "saved", SimpleNamespace(source="prior")),
                      patch.object(worker, "execute", AsyncMock()) as execute):
                    await _stage_node(stage, worker, AsyncMock(), asyncio.Event(), meter, progress)(_initial_state())
                self.assertEqual([call.args[0].attempt for call in execute.await_args_list], [2] if len(previous) == 1 else [])
                if len(previous) == 2:
                    self.assertEqual(progress.exhausted["analyzer"], {"b0002": previous[-1]})
                else:
                    self.assertEqual(progress.completed["analyzer"], ["b0002"])


class SealedEditTests(_ResumeCase):
    change_fact = True
    expected_role = "organizer"
    mode = "ordinary"
    terminal = "incomplete"
    interrupt_at_limit = True
    limit_stage = "organizer"

    def test_reworded_fact_is_published_from_sealed_candidate_without_new_requests(self) -> None:
        self.boundary.stop()
        self.session.close()
        self.open()
        info = self.preview()
        self.assertTrue(info["eligible"], info)
        self.assertEqual(info["pending_checks"], 0)
        self.assertEqual(info["restart_stages"], [])
        self.assertTrue(info["local_publish"])
        task = self.submit(info["preview_digest"])
        self.detail(task, "ready")
        self.assertEqual(self.submit(info["preview_digest"]), task)
        self.assertEqual(self.script.roles, [])
        self.assertEqual(_hashes(self.path), self.before)

    def test_sealed_page_replacement_blocks_recovery_without_requests(self) -> None:
        self.boundary.stop()
        file = self.path / "wiki/entities/star.md"
        file.write_text(file.read_text(encoding="utf-8").replace("已经实施", "篡改后"), encoding="utf-8")
        self.assertFalse(self.preview()["eligible"])
        self.assertEqual(self.script.roles, [])


class LegacyReviewTests(unittest.TestCase):
    def test_old_invalidation_before_additional_dispatch_retains_original_delivery(self) -> None:
        run = prepare_batches("resume-target", (prepare_document("d0001", SourceInput(
            "合成.txt", "合成事项已经登记".encode(), simulated=True,
        )),))
        batch = run.batches[0]
        info = PageInfo("item", "entities", "合成事项")
        citation = Evidence(run.documents[0].citations[0].cid, Span(1, 1))
        original = ReviewRead.capture("item", 1, Span(1, 1), ("已经登记",), (citation,), None)
        later = PageSnapshot(info, ("登记已办妥",), (citation,))
        result = AnalyzerResult(fragments=[part.fragment_id for part in batch.fragments], issues=[])
        proof = ReviewProof(result, (original,))
        scope = {"agent": "analyzer", "batch": batch.batch_id, "attempt": 1}
        trace = [{"kind": "解疑冻结清单", "data": {"issue_ids": []}},
                 {"kind": "阶段汇合", "data": {"agent": "resolver", "status": "candidate"}},
                 {"kind": "尝试完成", "data": scope}, {"kind": "核查依据失效", "data": scope}]
        state = CandidateState({"page:item": _pack(later, 2)}, "original-receipt", None)
        module = "backend.wiki.infrastructure.review_resume"
        db = sqlite3.connect(":memory:")
        try:
            schema = Path(__file__).resolve().parents[1] / "wiki/infrastructure/knowledge_schema.sql"
            db.executescript(schema.read_text(encoding="utf-8"))
            with (patch(f"{module}.replay", return_value=state), patch(f"{module}._same_inputs"),
                  patch(f"{module}.interruption", return_value=None),
                  patch(f"{module}.read_restricted_archive", return_value=SimpleNamespace(status="ready")),
                  patch(f"{module}.load_reviews", return_value={(batch.batch_id, 1): proof.payload()}),
                  patch(f"{module}._rows", side_effect=lambda _, name: iter(trace if name.startswith("records/")
                                                                    else [{**scope, "batch_state": "succeeded"}]))):
                restored = review_source(db, Path("r-old"), run)
        finally:
            db.close()
        assert restored is not None
        self.assertEqual(restored.checks, {batch.batch_id: proof})
        self.assertEqual(restored.pages, {"item": later})

    def test_abandoned_migration_group_does_not_undo_an_unrelated_committed_edit(self) -> None:
        run = prepare_batches("resume-target", (prepare_document("d0001", SourceInput(
            "合成.txt", "测试恢复范围。".encode(), simulated=True,
        )),))
        origin = PageSnapshot(PageInfo("origin", "entities", "旧入口"), ("原内容",), ())
        marker = PageSnapshot(origin.info, ("MOVED TO [[target]]",), ())
        target = PageSnapshot(PageInfo("target", "entities", "迁移目标"), ("迁移前内容",), ())
        copied = PageSnapshot(target.info, ("迁移前内容", "原内容"), ())
        other = PageSnapshot(PageInfo("other", "entities", "独立主题"), ("旧内容",), ())
        committed = PageSnapshot(other.info, ("已提交的独立编辑",), ())
        groups = [("写入已核验的迁移标记", origin, marker), ("通用文件局部编辑", target, copied),
                  ("通用文件局部编辑", other, committed)]
        with sqlite3.connect(":memory:") as db:
            db.execute("CREATE TABLE candidate_groups(run_id, committed, ordinal, payload)")
            for number, (operation, before, after) in enumerate(groups, 1):
                key = "page:" + before.info.id
                payload = {"agent": "organizer", "operation": operation,
                           "before": {key: _pack(before, 1)}, "after": {key: _pack(after, 2)}}
                db.execute("INSERT INTO candidate_groups VALUES ('prior', 1, ?, ?)", (number, json.dumps(payload)))
            entries = {"page:" + page.info.id: _pack(page, 2) for page in (marker, copied, committed)}
            restored = _organizing(db, "prior", run, entries)
        assert restored is not None
        self.assertTrue(restored.interrupted_move)
        self.assertEqual(restored.pages, {"origin": origin, "target": target, "other": committed})


class NoFactModel(_Model):
    def __init__(self) -> None:
        super().__init__("no_fact")
        self.roles: list[str] = []

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        self.roles.append(request.role)
        if request.role in ("builder", "extractor"):
            async for reply in super().receive(request):
                yield reply
            return
        results = [json.loads(str(row["content"])) for row in request.messages if row["role"] == "tool"]
        if request.role == "analyzer":
            operations = [("read", {"file_path": "wiki/_schema.md"}),
                          ("read", {"file_path": "batches/b0001/d0001.txt"}), ("finish", {"result": {}})]
        elif request.role == "organizer":
            path = "wiki/_index.md"
            operations = [("read", {"file_path": path}),
                          ("edit", {"file_path": path, "old_string": "# 知识索引",
                                    "new_string": "# 知识索引\n\n## 参考\n- [[_schema]] — 规范\n- [[escalations]] — 风险"}),
                          ("read", {"file_path": path}), ("finish", {"result": {"index_entries": 2}})]
        else:
            raise AssertionError(request.role)
        if results:
            assert results[-1]["ok"], results[-1]
        tool, arguments = operations[len(results)]
        self.calls += 1
        yield ModelReply(calls=(ToolCall(f"no-fact-{self.calls}", tool, json.dumps(arguments)),), usage=Usage(21, 12, None))


class NoFactPublishTests(unittest.TestCase):
    def test_role_sequence_detects_fallback_after_organizer(self) -> None:
        for prefix in (["builder", "extractor"], []):
            observed = _role_sequence([*prefix, "analyzer", "analyzer", "organizer", "analyzer", "organizer"])
            self.assertEqual(observed, [*prefix, "analyzer", "organizer", "analyzer", "organizer"])

    def test_empty_facts_publish_with_warning_and_no_resolver_request(self) -> None:
        model = NoFactModel()
        with (TemporaryDirectory() as directory,
              patch("backend.wiki.main.application_connection", return_value=None),
              patch("backend.wiki.main.ApplicationModel", return_value=model)):
            root = Path(directory)
            with TestClient(create_fixture_app(data_dir=root, sample_root=root / "unused")) as client:
                accepted = client.post("/api/v1/runs", headers={"Idempotency-Key": "kw25-empty"},
                                       files={"files": ("合成.txt", "（空白提示页）".encode())},
                                       data={"confirmed": "true"})
                self.assertEqual(accepted.status_code, 202, accepted.text)
                url = "/api/v1/runs/" + accepted.json()["run_id"]
                self.assertEqual(client.get(url + "/events").status_code, 200)
                detail = client.get(url).json()
                self.assertEqual(detail["run"]["status"], "ready", detail["report"])
                self.assertIn("本次未形成可查证的业务事实", detail["report"]["checks"])
                opened = client.get(url + "/pages/_index")
                self.assertEqual(opened.status_code, 200, opened.text)
                self.assertNotIn("resolver", model.roles)
                self.assertEqual(_role_sequence(model.roles), ["builder", "extractor", "analyzer", "organizer"])

    def test_private_empty_facts_resume_only_publication_and_replay_same_registration(self) -> None:
        self._check_private_recovery(after_seal=True)

    def test_private_interruption_after_empty_resolution_starts_recovery_at_analysis(self) -> None:
        self._check_private_recovery(after_seal=False)

    def _check_private_recovery(self, *, after_seal: bool) -> None:
        model = NoFactModel()
        execute = KnowledgeWorker.execute
        boundary_hit = Event()

        async def suspend_after_sealing(worker: KnowledgeWorker, stage: StageTask, stop: asyncio.Event) -> None:
            await execute(worker, stage, stop)
            if stage.agent == "organizer":
                self.assertTrue(worker._organized)
                boundary_hit.set()
                raise BuildLimitReached("时间")

        async def stop_after_resolution(worker: KnowledgeWorker, stage: StageTask, stop: asyncio.Event) -> None:
            emit = worker._emit

            async def stop_at_empty_progress(event: Progress) -> None:
                await emit(event)
                if event.message == EMPTY_RESOLUTION_COMPLETE:
                    self.assertEqual(stage.agent, "resolver")
                    boundary_hit.set()
                    stop.set()

            with patch.object(worker, "_emit", stop_at_empty_progress):
                await execute(worker, stage, stop)

        with (TemporaryDirectory() as directory,
              patch("backend.wiki.main.application_connection", return_value=None),
              patch("backend.wiki.main.ApplicationModel", return_value=model)):
            root = PrivateWebRoot(Path(directory).resolve() / "合成", batch_chars=6000, trace_max_gib=12)
            headers = {"X-Library-Id": "default", "Idempotency-Key": "kw25-private-empty"}
            url = "/api/v1/runs"
            with TestClient(create_app(private_web=root), base_url="http://127.0.0.1") as client:
                interrupt = patch.object(KnowledgeWorker, "execute", suspend_after_sealing if after_seal else stop_after_resolution)
                with interrupt:
                    response = client.post(url, headers=headers, files={"files": ("合成.md", "（空白提示页）".encode())},
                                           data={"confirmed": "true"})
                    self.assertEqual(response.status_code, 202, response.text)
                    source = response.json()["run_id"]
                    self.assertEqual(client.get(f"{url}/{source}/events").status_code, 200)
                    stopped = client.get(f"{url}/{source}").json()
                    self.assertTrue(boundary_hit.is_set(), "没有实际触达指定中断窗口")
                    self.assertEqual(stopped["run"]["status"], "incomplete" if after_seal else "failed", stopped["report"])
                calls = model.roles.copy()
                self.assertEqual(_role_sequence(calls), ["builder", "extractor", "analyzer", "organizer"]
                                 if after_seal else ["builder", "extractor"])
                preview = client.get(f"{url}/{source}/resume-preview", headers=headers).json()
                self.assertTrue(preview["eligible"], preview)
                self.assertEqual(preview.get("local_publish", False), after_seal)
                self.assertEqual(preview["restart_stages"], [] if after_seal else ["analyzer", "organizer"])
                submission = {"confirmed": "true", "resume_stage": "resolver", "preview_digest": preview["preview_digest"]}
                files = {"resume_run_id": (None, source)}
                headers["Idempotency-Key"] = "kw25-private-empty-resume"
                accepted = client.post(url, headers=headers, files=files, data=submission)
                self.assertEqual(accepted.status_code, 202, accepted.text)
                task = accepted.json()["run_id"]
                self.assertEqual(client.get(f"{url}/{task}/events").status_code, 200)
                detail = client.get(f"{url}/{task}").json()
                self.assertEqual(detail["run"]["status"], "ready", detail["report"])
                self.assertIn("本次未形成可查证的业务事实", detail["report"]["checks"])
                opened = client.get(f"{url}/{task}/pages/_index")
                self.assertEqual(opened.status_code, 200, opened.text)
                self.assertEqual(client.post(url, headers=headers, files=files, data=submission).json()["run_id"], task)
                resumed_roles = _role_sequence(model.roles[len(calls):])
                self.assertEqual(resumed_roles, [] if after_seal else ["analyzer", "organizer"])
                self.assertNotIn("resolver", model.roles)
