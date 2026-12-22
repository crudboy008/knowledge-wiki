"""部分核查发布与问答。合成资料、内存响应和临时目录，不调用外部模型。"""

import json
import os
import unittest
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast
from unittest.mock import patch

from fastapi import FastAPI
from fastapi.testclient import TestClient

from backend.tests.test_one_entry import create_fixture_app
from backend.tests.release_fixture import prepare_release
from backend.tests.test_inquiry_runtime import _call, _frames, _Script
from backend.tests.test_knowledge import FIXTURE_SOURCES, KnowledgeFixtureModel, Script, LegacyKnowledgeWorker
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildError, BuildSelection, SourceInput, UncheckedRange, digest
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.material_files import json_bytes
from backend.wiki.runtime.protocol import ModelReply, RuntimeFailure


class _ReviewModel(KnowledgeFixtureModel):
    """在核查已经写过疑问和风险后模拟断线。"""

    def __init__(self, *, fail_resolver: bool = False, fail_all: bool = False) -> None:
        super().__init__()
        self.fail_resolver = fail_resolver  # 集中解疑是否中断。
        self.fail_all = fail_all  # 是否中断每一批的核查。
        self.failed_attempts: list[str] = []  # 已完成实际工具写入后触发的模拟失败。
        self.organizer_input: dict[str, Any] = {}  # 真实调度交给整理者的指令。

    def _stage(self, role: str, task: dict[str, Any]) -> Script:
        if role == "organizer":
            self.organizer_input = task
        yield from super()._stage(role, task)

    def _resolver(self) -> Script:
        if not self.fail_resolver:
            yield from super()._resolver()
            return
        issue, = yield from self._issues()
        saved, = yield (("resolve_issue", {"issue_id": issue["issue_id"], "outcome": "still_open",
                                           "target": None, "reason": "等待合成交割凭证", "needed": None,
                                           "calls": [], "citations": []}),)
        self._require_fixture(saved["ok"])
        raise RuntimeFailure("UPSTREAM_TIMEOUT")

    def _analyzer(self, parts: list[dict[str, Any]]) -> Script:
        yield from super()._analyzer(parts)
        if parts[0]["doc_id"] == "d0002" and "d0002" not in self.failed_attempts:
            # 第二批只补共享实体，不跨批改第一批的专属指标页。
            pages = yield from self._pages()
            shared = next(page for page in pages if page["page_id"] == self._entities["d0001"])
            prior, = yield (self._read_page(shared),)
            self._require_fixture(prior["ok"])
            change, = yield (self._edit(shared["page_id"], self._fact(
                "补充修订披露：2024 年 9 月改为每股九美元。", parts[0]["citations"],
            )),)
            self._require_fixture(change["ok"])
            check, = yield (self._read_changed(change["data"]),)
            self._require_fixture(check["ok"])
        if self.fail_all or parts[0]["doc_id"] == "d0002":
            self.failed_attempts.append(parts[0]["doc_id"])
            from backend.wiki.runtime.archive import current_request, record_transport
            physical = current_request.get()
            assert physical is not None
            record_transport("渠道确认回执", state="上游终态已核实", channel_request=physical.request_key,
                             receipt={"route_id": len(self.requests), "status": 503, "in": 0, "out": 0})
            raise RuntimeFailure("UPSTREAM_ERROR")


class PartialReviewTests(unittest.TestCase):
    def setUp(self) -> None:
        self.enterContext(patch("backend.wiki.main.KnowledgeWorker", LegacyKnowledgeWorker))
        self.enterContext(patch("backend.wiki.main.project_key", return_value=None))

    def _build(self, root: Path, model: _ReviewModel) -> dict[str, Any]:
        with patch.dict(os.environ, {"WIKI_BATCH_CHARS": "70"}), patch(
            "backend.wiki.main.ApplicationModel", return_value=model,
        ), TestClient(create_fixture_app(data_dir=root, sample_root=root / "absent")) as client:
            attachments = [("files", (src.display_name, src.zh_bytes)) for src in FIXTURE_SOURCES]
            receipt = client.post("/api/v1/runs", headers={"Idempotency-Key": "scope"},
                                  files=attachments, data={"confirmed": "true"})
            self.assertEqual(receipt.status_code, 202, receipt.text)
            url = "/api/v1/runs/" + receipt.json()["run_id"]
            self.assertEqual(client.get(url + "/events").status_code, 200)
            detail: dict[str, Any] = client.get(url).json()
            if detail["run"]["status"] == "ready":
                self.assertEqual(client.get("/api/v1/runs").json()[0]["unchecked"], detail["report"]["unchecked"])
                renamed = client.patch(url, json={"name": "部分核查演练"})
                self.assertEqual(renamed.json()["unchecked"], detail["report"]["unchecked"])
            else:
                chat = client.post("/api/v1/chats", headers={"Idempotency-Key": "closed", "X-Wiki-Instance": cast(FastAPI, client.app).state.wiki_instance},
                                   json={"run_id": detail["run"]["run_id"]})
                self.assertEqual(chat.status_code, 409, chat.text)
            return detail

    def test_interrupted_resolution_never_starts_analysis(self) -> None:
        with TemporaryDirectory() as folder:
            model = _ReviewModel(fail_resolver=True)
            detail = self._build(Path(folder), model)
            self.assertEqual(detail["run"]["status"], "failed")
            self.assertIn("resolver", [request.role for request in model.requests])
            self.assertFalse(any(request.role in ("analyzer", "organizer") for request in model.requests))

    def test_partial_release_survives_restart_and_both_question_paths(self) -> None:
        with TemporaryDirectory() as folder:
            root = Path(folder)
            model = _ReviewModel()
            detail = self._build(root, model)
            run, report = detail["run"], detail["report"]
            self.assertEqual(run["status"], "ready", report)
            self.assertEqual(model.failed_attempts, ["d0002", "d0002"])
            self.assertEqual(model.organizer_input["已成功核查的批次"], ["b0001"])
            self.assertEqual(model.organizer_input["未完成核查的批次"], ["b0002"])
            self.assertEqual(len(model.organizer_input["仍未恢复的执行错误"]), 1)
            self.assertEqual((report["covered"], report["expected"]), (1, 2))
            self.assertTrue(any("集中解疑完成时" in s for s in report["checks"]))
            self.assertEqual(run["unchecked"], report["unchecked"])
            missing, = run["unchecked"]
            self.assertEqual((missing["doc_id"], missing["name"], missing["batch_id"], missing["start"], missing["end"]),
                             ("d0002", FIXTURE_SOURCES[1].display_name, "b0002", 1, 1))
            url = "/api/v1/runs/" + run["run_id"]
            cid = "d0002-c0001"
            answer = _frames(f"修订后为每股九美元 [{cid}]。")
            script = _OfflineAnswers(
                (ModelReply(calls=(_call(1, "read_lines", scope="wiki", target="metrics-d0002", start=1, end=60),)),),
                answer,
                (ModelReply(calls=(_call(2, "read_lines", scope="raw", target="d0002", start=1, end=1),)),),
                answer,
            )
            with patch("backend.wiki.main.ApplicationModel", return_value=script), TestClient(
                create_fixture_app(data_dir=root, sample_root=root / "absent"),
            ) as client:
                self.assertEqual(client.get("/api/v1/runs").json()[0]["unchecked"], run["unchecked"])
                self.assertEqual(client.get(url).json()["run"]["unchecked"], run["unchecked"])
                self.assertIn("融资明细仍需核对", client.get(url + "/pages/escalations").text)
                retained = client.get(url + "/pages/" + model._entities["d0001"])
                self.assertEqual(retained.status_code, 200, retained.text)
                self.assertEqual(retained.text.count("补充修订披露"), 1)
                self.assertIn("d0001-c0001", retained.json()["citations"])
                self.assertIn(cid, retained.json()["citations"])
                excerpt = client.get(url + "/citations/" + cid).json()["zh"]["excerpt"]
                self.assertIn("改为每股九美元", excerpt)
                chat = client.post("/api/v1/chats", json={"run_id": run["run_id"]},
                                   headers={"Idempotency-Key": "chat", "X-Wiki-Instance": cast(FastAPI, client.app).state.wiki_instance})
                self.assertEqual(chat.status_code, 201, chat.text)
                turns = "/api/v1/chats/" + chat.json()["chat_id"] + "/turns"
                question = client.post(turns, json={"question": "修订后的价格？"},
                                       headers={"Idempotency-Key": "wiki", "X-Wiki-Instance": cast(FastAPI, client.app).state.wiki_instance})
                self.assertEqual(question.status_code, 202, question.text)
                for side in ("wiki", "raw"):
                    if side == "raw":
                        question = client.post(turns + "/1/compare", headers={"Idempotency-Key": "raw", "X-Wiki-Instance": cast(FastAPI, client.app).state.wiki_instance})
                        self.assertEqual(question.status_code, 202, question.text)
                    stream = question.json()[side]["stream_id"]
                    events = client.get(turns + "/1/events", params={"stream_id": stream, "after": 0})
                    final = [json.loads(row[6:]) for row in events.text.splitlines() if row.startswith("data: ")][-1]
                    self.assertEqual(final["result"]["citations"][0]["cid"], cid, final)
                self.assertEqual(client.get(url + "/citations/" + cid).status_code, 200)

    def test_all_reviews_failed_no_release_and_no_chat(self) -> None:
        with TemporaryDirectory() as folder:
            model = _ReviewModel(fail_all=True)
            detail = self._build(Path(folder), model)
            self.assertEqual(detail["run"]["status"], "failed", detail["report"])
            self.assertEqual(detail["report"]["covered"], 0)
            self.assertFalse(model.organizer_input)
            self.assertCountEqual(model.failed_attempts, ["d0001", "d0001", "d0002", "d0002"])

    def test_split_document_cannot_claim_full_or_wrong_coverage(self) -> None:
        with TemporaryDirectory() as folder:
            store = KnowledgeStore(Path(folder))
            try:
                intake = MaterialIntake(store, {}, batch_chars=12)
                source = SourceInput("同一文件.txt", "第一部分有标题。\n第二部分有说明。\n第三部分有结论。\n".encode())
                accepted = intake.accept(BuildSelection(True, files=(source,)), "split")
                run = intake.start(accepted.run.run_id)
                self.assertGreater(len(run.batches), 1)
                root = store.path(run.run_id)
                last = run.batches[-1]
                part, = last.fragments
                self.assertGreater(part.start, 1)
                original = prepare_release(root, run)
                proof = replace(original, analyzed=original.analyzed[:-1], checked=original.checked - {part.fragment_id})
                missing = UncheckedRange(part.doc_id, source.display_name, last.batch_id, part.fragment_id,
                                         part.start, part.end)
                report_path = root / "report.json"
                report = json.loads(report_path.read_bytes())
                with self.assertRaises(BuildError):
                    store.publish(run.run_id, proof)
                report["covered"] = len(proof.checked)
                for row in [replace(missing, start=1), replace(missing, doc_id="d9999"), missing]:
                    report["unchecked"] = [asdict(row)]
                    raw = json_bytes(report)
                    report_path.write_bytes(raw)
                    proof.digests["report.json"] = digest(raw)
                    if row != missing:
                        with self.assertRaises(BuildError):
                            store.publish(run.run_id, proof)
                with self.assertRaises(BuildError):
                    store.publish(run.run_id, replace(proof, checked=original.checked))
                self.assertEqual(store.publish(run.run_id, proof).unchecked, (missing,))
            finally:
                store.close()


class _OfflineAnswers(_Script):
    ready = True  # 问答仅使用固定内存帧。
