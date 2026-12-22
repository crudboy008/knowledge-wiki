"""仅用临时库和合成原件核验撤回登记、终态、历史和读回。"""

import json
from dataclasses import asdict, replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, Callable, cast
from unittest import TestCase
from unittest.mock import Mock, patch

from backend.tests.release_fixture import prepare_release
from backend.wiki.application.append_intake import prepare_append
from backend.wiki.application.build_ports import ReleaseEvidence
from backend.wiki.application.build_service import BuildFailure, BuildReport
from backend.wiki.domain.materials import BuildError, BuildSelection, PreparedRun, RunRecord, SourceInput, UncheckedRange, digest
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.library_repository import LibraryRepository
from backend.wiki.infrastructure.maintenance import require_chat_version
from backend.wiki.infrastructure.material_files import json_bytes
from backend.wiki.infrastructure.page_history import ancestry, heads, model_write
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.runtime.files import Evidence, PageInfo, PageSnapshot, Span
from backend.wiki.runtime.knowledge_pages import snapshot_bytes

_BASE = "r-base"
_FIRST = "d0001"
_MIDDLE = "d0002"
_LAST = "d0003"


class WithdrawalStoreTests(TestCase):
    def setUp(self) -> None:
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name)
        self.store = KnowledgeStore(self.root)
        self.addCleanup(lambda: self.store.close())
        self.repository = BuildRepository(self.store)
        self.reader = VersionReader(self.store)
        self.libraries = LibraryRepository(self.store)
        docs = tuple(
            prepare_document(doc, SourceInput(name, f"合成事项 {doc}。\n".encode(), original_bytes=doc.encode()))
            for doc, name in ((_FIRST, "首件.txt"), (_MIDDLE, "公告.txt"), (_LAST, "公告.txt"))
        )
        separate = tuple(
            replace(batch, batch_id=batch_id,
                    fragments=tuple(replace(part, fragment_id=f"f{number:04d}") for part in batch.fragments))
            for number, (doc, batch_id) in enumerate(zip(docs, ("b0001", "b0003", "b0007"), strict=True), 1)
            for batch in prepare_batches(_BASE, (doc,)).batches
        )
        run = PreparedRun(_BASE, docs, separate)
        self.store.reserve(_BASE, "基础版", lambda _: run)
        self.store.begin(run)
        proof = self.candidate(run, {"first": (_FIRST,), "middle": (_MIDDLE,), "shared": (_FIRST, _LAST)},
                               analyzed=("b0001",))
        with self.store.transaction() as db:
            db.execute("UPDATE citations SET as_of=? WHERE run_id=? AND cid=?", ("2026-01-05", _BASE, f"{_LAST}-c0001"))
        self.store.publish(_BASE, proof)
        self.original = self.reader.read_inquiry_pages(_BASE)

    def candidate(self, run: PreparedRun, facts: dict[str, tuple[str, ...]], *,
                  analyzed: tuple[str, ...] | None = None, inherited: dict[str, Any] | None = None,
                  fixture_root: Path | None = None) -> ReleaseEvidence:
        root = fixture_root or self.store.path(run.run_id)
        proof = prepare_release(root, run)
        page_info = json.loads((root / "pages.json").read_bytes())
        page_info["pages"] = page_info["pages"][:4]
        for entry, category in zip(page_info["pages"], ("知识规范", "知识索引", "阅读指南", "风险清单"), strict=True):
            entry["category"] = category
        page_info["pages"][2]["page_id"] = "skill"
        page_info["pages"][1]["links"] = list(facts)
        (root / "wiki/entities/example.md").unlink()
        proof.digests.pop("wiki/entities/example.md")
        contents = {"wiki/_index.md": ("# 索引\n" + "\n".join(f"[[{name}]]" for name in facts) + "\n").encode()}
        docs = {doc.doc_id: doc for doc in run.documents}
        for page, sources in facts.items():
            citations = [docs[doc].citations[0].cid for doc in sources]
            path = f"wiki/entities/{page}.md"
            contents[path] = (f"# {page}\n" + "\n".join(f"有据事项 [{cid}]" for cid in citations) + "\n").encode()
            page_info["pages"].append({
                "page_id": page, "path": path, "title": page, "category": "实体", "aliases": [],
                "source_doc_id": None, "links": [],
                "evidence": [{"cid": cid, "start": line, "end": line} for line, cid in enumerate(citations, 2)],
            })
        contents["pages.json"] = json_bytes(page_info)
        reviewed = proof.analyzed if analyzed is None else analyzed
        checked = frozenset(part.fragment_id for batch in run.batches if batch.batch_id in reviewed for part in batch.fragments)
        unchecked = [
            asdict(UncheckedRange(part.doc_id, docs[part.doc_id].source.display_name, batch.batch_id, part.fragment_id,
                                  part.start, part.end))
            for batch in run.batches if batch.batch_id not in reviewed for part in batch.fragments
        ]
        report = {"expected": len(proof.extracted), "covered": len(checked), "checks": ["合成复核"],
                  "issues": [], "failures": [], "unchecked": unchecked}
        if inherited is not None:
            report.update(inherited)
        contents["report.json"] = json_bytes(report)
        for file, raw in contents.items():
            (root / file).write_bytes(raw)
            proof.digests[file] = digest(raw)
        return replace(proof, checked=checked, analyzed=reviewed)

    def reserve(self, run: str, doc: str, *, key: str | None = None, base: str = _BASE,
                check_manifest: Callable[[PreparedRun], None] | None = None,
                library: str = "default") -> tuple[RunRecord, PreparedRun | None]:
        return self.store.reserve_withdrawal(
            run, library_id=library, base_run_id=base, doc_id=doc, action_key=key or run,
            fingerprint=digest(json_bytes([base, doc])), check_manifest=check_manifest,
        )

    def current(self) -> str | None:
        return next(item.current_run_id for item in self.libraries.list() if item.library_id == "default")

    def switch(self, old: str, new: str, *, confirm: bool = False) -> None:
        self.libraries.update("default", {"current_run_id": new, "expected_current_run_id": old,
                                          "confirm_unresolved": confirm})

    def test_withdraw_after_two_human_edits_preserves_history_and_exposes_unlinked_claim(self) -> None:
        from backend.wiki.infrastructure.page_maintenance import change_page, history

        base = _BASE
        drafts: dict[str, str] = {}
        for page, fact in (("middle", "周六开放"), ("middle", "上午开放"), ("first", "开放情况")):
            before = history(self.store, "default", base, page)[0]["revision_id"]
            # 首件的最后一句只有转述，无可计算的来源关系。不能据此宣称已清干净。
            body = (f"# middle\n{fact} [d0002-c0001]\n" if page == "middle"
                    else "# first\n有据事项 [d0001-c0001]\n周六上午开放。\n")
            candidate = change_page(self.store, "default", page, fact, {
                "base_run_id": base, "action": "edit", "content": body, "expected_revision_id": before,
            })
            self.switch(base, candidate)
            base = candidate
            if page == "middle":
                drafts[history(self.store, "default", base, page)[0]["revision_id"]] = body
        _, run = self.reserve("r-human-withdraw", _MIDDLE, base=base)
        assert run is not None and not run.batches
        self.store.begin(run)
        self.repository.publish_maintained(run)
        self.assertEqual(self.current(), base)
        self.switch(base, run.run_id)
        pages = {item.page.page_id: item.page for item in self.reader.read_inquiry_pages(run.run_id)}
        self.assertNotIn("middle", pages)
        self.assertIn("周六上午开放", pages["first"].markdown)
        self.assertNotIn(_MIDDLE, {d.doc_id for d in self.reader.read_inquiry_documents(run.run_id)})
        self.assertIn(_MIDDLE, {d.doc_id for d in self.reader.read_inquiry_documents(base)})
        rows = history(self.store, "default", run.run_id, "middle")
        self.assertTrue(rows[0]["deleted"])
        self.assertEqual({row["revision_id"] for row in rows if row["actor"] == "human"}, set(drafts))
        for revision, text in drafts.items():
            detail = history(self.store, "default", run.run_id, "middle", revision)
            self.assertEqual(detail["content"], text)
            self.assertEqual(detail["evidence"][0]["cid"], "d0002-c0001")
        self.switch(run.run_id, base)
        self.assertIn("middle", {item.page.page_id for item in self.reader.read_inquiry_pages(base)})

    def test_local_publish_retains_gaps_and_old_version_then_appends_without_reuse(self) -> None:
        check = Mock()
        record, run = self.reserve("r-local", _MIDDLE, check_manifest=check)
        check.assert_not_called()
        self.assertIsNotNone(run)
        assert run is not None and run.derived_base
        self.assertEqual(record.status, "queued")
        self.assertEqual(self.reserve("r-replay", _MIDDLE, key="r-local"), (record, None))
        with self.assertRaises(BuildError) as mismatch:
            self.reserve("r-conflict", _FIRST, key="r-local")
        self.assertEqual(mismatch.exception.code, "KEY_CONFLICT")

        self.store.begin(run)
        self.repository.publish_maintained(run)
        detail = cast(dict[str, Any], self.repository.detail(run.run_id))
        self.assertIsNone(detail["plan"])
        self.assertFalse((self.store.path(run.run_id) / f"source/{_MIDDLE}").exists())
        self.assertEqual(detail["run"]["doc_id"], _MIDDLE)
        self.assertEqual(detail["run"]["affected_doc_ids"], [])
        self.assertEqual(detail["run"]["retired_page_ids"], ["middle"])
        self.assertEqual(detail["report"]["expected"], 0)
        self.assertEqual(detail["report"]["covered"], 0)
        self.assertEqual([item["doc_id"] for item in detail["report"]["withdrawal"]["inherited_unchecked"]], [_LAST])
        self.assertEqual(self.current(), _BASE)
        with self.store.transaction() as db, self.assertRaises(BuildError):
            require_chat_version(db, run.run_id)
        self.switch(_BASE, run.run_id)

        self.store.close()
        self.store = KnowledgeStore(self.root)
        self.repository = BuildRepository(self.store)
        self.reader = VersionReader(self.store)
        self.libraries = LibraryRepository(self.store)
        self.assertEqual(self.current(), run.run_id)
        self.assertEqual([part.doc_id for part in self.store.get_run(run.run_id).unchecked], [_LAST])
        self.assertEqual(self.reader.read_inquiry_pages(_BASE), self.original)
        self.assertEqual([doc.doc_id for doc in self.reader.read_inquiry_documents(run.run_id)], [_FIRST, _LAST])
        self.assertEqual(self.reader.read_citation(_BASE, f"{_MIDDLE}-c0001")["doc_id"], _MIDDLE)
        self.assertEqual(self.reader.read_citation(run.run_id, f"{_LAST}-c0001")["as_of"], "2026-01-05")
        with self.assertRaises(BuildError):
            self.reader.read_citation(run.run_id, f"{_MIDDLE}-c0001")
        with self.assertRaises(BuildError):
            self.reader.read_document(run.run_id, _MIDDLE, "zh")
        with self.store.transaction() as db:
            self.assertIsNone(heads(db, run.run_id)["middle"]["sha256"])
            self.assertIsNotNone(heads(db, _BASE)["middle"]["sha256"])

        source = SourceInput("新增.txt", "新合成原件。\n".encode())
        selection = BuildSelection(True, files=(source,), operation="append", base_run_id=run.run_id)
        _, append = self.store.reserve_append(
            None,
            lambda base: prepare_append(selection, base, lambda number: prepare_batches(
                "r-append", (prepare_document(f"d{number:04d}", source),),
            )),
            library_id="default", base_run_id=run.run_id, action_key="append", fingerprint="append",
        )
        self.assertIsNotNone(append)
        assert append is not None and append.derived_base
        self.assertEqual([doc.doc_id for doc in append.documents], [_FIRST, _LAST, "d0004"])
        self.store.begin(append)
        evidence = {"append": {
            "base_run_id": run.run_id, "inherited_doc_ids": [_FIRST, _LAST], "new_doc_ids": ["d0004"],
            "inherited_unchecked": [asdict(part) for part in append.derived_base.unchecked],
            "organizer_available_pages": [page.info.id for page in append.derived_base.pages],
            "organizer_read_pages": ["_index"], "organizer_written_pages": ["_index", "new"],
        }}
        proof = self.candidate(append, {"first": (_FIRST,), "shared": (_FIRST, _LAST), "new": ("d0004",)},
                               inherited=evidence)
        self.store.publish(append.run_id, proof)
        self.assertEqual(self.current(), run.run_id)
        self.assertEqual([doc.doc_id for doc in self.reader.read_inquiry_documents(append.run_id)],
                         [_FIRST, _LAST, "d0004"])
        self.switch(run.run_id, append.run_id)
        _, remove_highest = self.reserve("r-remove-highest", "d0004", base=append.run_id)
        self.assertIsNotNone(remove_highest)
        assert remove_highest is not None
        self.store.begin(remove_highest)
        self.repository.publish_maintained(remove_highest)
        self.switch(append.run_id, remove_highest.run_id)
        _, next_append = self.store.reserve_append(
            None,
            lambda base: prepare_append(selection, base, lambda number: prepare_batches(
                "r-next-append", (prepare_document(f"d{number:04d}", source),),
            )),
            library_id="default", base_run_id=remove_highest.run_id, action_key="next", fingerprint="next",
        )
        self.assertIsNotNone(next_append)
        assert next_append is not None
        self.assertEqual([doc.doc_id for doc in next_append.documents], [_FIRST, _LAST, "d0005"])

    def test_late_dispatch_keeps_original_plan_and_records_actual_batches(self) -> None:
        from backend.tests.test_build_graph import _steps
        from backend.wiki.application.withdrawal import promote_withdrawal
        from backend.wiki.application.build_ports import Progress
        from backend.wiki.infrastructure.material_files import preparation_bytes

        _, run = self.reserve("r-late", _FIRST)
        assert run is not None
        self.store.begin(run)
        first: dict[str, object] = {"steps": _steps(("b0007",))}
        self.repository.progress(run, Progress("规划", "首轮", "builder", plan=first))
        expanded = promote_withdrawal(run, (_MIDDLE,))
        actual: dict[str, object] = {"steps": _steps(("b0007", "b0003"))}
        event = Progress("提取", "补查共同贡献者", "extractor", plan=actual, late_doc_ids=(_MIDDLE,))
        sha = self.repository.progress(expanded, event)
        self.assertEqual(sha, digest(json_bytes(actual)))
        self.assertEqual((self.store.derivation(run.run_id) or {})["late_doc_ids"], [_MIDDLE])
        root = self.store.path(run.run_id)
        self.assertEqual(json.loads((root / "plan-before-1.json").read_bytes()), first)
        self.assertEqual((root / "batches.json").read_bytes(), preparation_bytes(expanded)[1])
        self.assertEqual(self.repository.detail(run.run_id)["plan"], actual)
        self.assertEqual(self.current(), _BASE)
        assert expanded.derived_base
        self.assertFalse(expanded.derived_base.unchecked)
        with self.assertRaises(ValueError):
            promote_withdrawal(expanded, (_MIDDLE,))
        with self.assertRaises(ValueError):
            promote_withdrawal(expanded, (_FIRST,))

    def test_supplemented_graph_service_and_publication_share_the_same_scope(self) -> None:
        import asyncio
        from backend.tests.test_build_graph import _Planner, _raw, _steps
        from backend.tests.test_withdrawal_prep import _snapshot
        from backend.wiki.application.build_ports import CandidateAudit, StageTask
        from backend.wiki.application.build_records import recording
        from backend.wiki.application.build_service import BuildService, _ActiveBuild
        from backend.wiki.application.build_trail import BuildTrail
        from backend.wiki.runtime.build_graph import BuildGraph
        from backend.wiki.runtime.knowledge import KnowledgeWorker
        from backend.wiki.runtime.loop import ToolLoop

        _, run = self.reserve("r-flow", _FIRST)
        assert run is not None
        intake = Mock()
        intake.pending_fragments.return_value = 1
        intake.start.return_value = run
        self.store.begin(run)
        root = self.store.path(run.run_id)
        loop = ToolLoop(_Planner(_raw(_steps(("b0007",)))))
        case = self

        class Worker(KnowledgeWorker):
            async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
                if stage.agent == "extractor" and not self._pages:
                    assert self._run.derived_base
                    self._pages = {p.info.id: p for p in self._run.derived_base.pages}
                    self._pages["middle"] = _snapshot(self._pages["middle"].info,
                                                      "新关联 [d0002-c0001] [d0003-c0001]")

            def audit(self) -> CandidateAudit:
                # 仅在另一个临时目录合成模型页和清单，不改执行图实际登记的计划或批次。
                with TemporaryDirectory() as temp:
                    staging = Path(temp)
                    material = case.candidate(self._run, {"middle": (_MIDDLE, _LAST), "shared": (_LAST,)},
                                              fixture_root=staging)
                    files = {k: v for k, v in material.digests.items() if k.startswith("wiki/")}
                    for name in files:
                        (root / name).parent.mkdir(parents=True, exist_ok=True)
                        (root / name).write_bytes((staging / name).read_bytes())
                    cid = f"{_LAST}-c0001"
                    shared = PageSnapshot(PageInfo("shared", "entities", "shared"),
                                          ("# shared", f"有据事项 [{cid}]"), (Evidence(cid, Span(2, 2)),))
                    model_write(case.store, self._run.run_id, {"shared": (None, shared)}, "存续来源重写", "shared")
                    return CandidateAudit(material.extracted, material.checked, (), ("合成核查",), (),
                                          (staging / "pages.json").read_bytes(), files)

        service = BuildService(intake, self.repository, BuildGraph(loop),
                               lambda job, emit: Worker(loop, job, root / "text", root / "wiki", emit))
        trail = BuildTrail(lambda kind, data: None)
        active = _ActiveBuild()
        with recording(trail):
            asyncio.run(service._execute(run.run_id, active, trail))
        self.assertEqual(self.store.get_run(run.run_id).status, "ready", active.report)
        self.assertEqual((active.report.expected, active.report.covered), (2, 2))
        self.assertEqual((self.store.derivation(run.run_id) or {})["late_doc_ids"], [_MIDDLE])
        self.assertEqual(self.current(), _BASE)
        self.assertEqual(self.reader.read_inquiry_pages(_BASE), self.original)

    def test_model_rewrite_requires_fresh_revision_and_keeps_parent(self) -> None:
        check = Mock()
        _, run = self.reserve("r-model", _FIRST, check_manifest=check)
        self.assertIsNotNone(run)
        assert run is not None and run.derived_base
        check.assert_called_once_with(run)
        self.assertEqual([part.doc_id for batch in run.batches for part in batch.fragments], [_LAST])
        self.assertEqual([part.doc_id for batch in run.inherited_batches for part in batch.fragments], [_MIDDLE])
        self.assertNotIn("shared", {page.info.id for page in run.derived_base.pages})
        self.store.begin(run)
        index = next(page for page in run.derived_base.pages if page.info.id == "_index")
        with self.store.transaction() as db:
            prepared_heads = heads(db, run.run_id)
            base_heads = heads(db, _BASE)
            self.assertEqual(prepared_heads["_index"]["sha256"], digest(snapshot_bytes(index)))
            self.assertEqual(prepared_heads["_index"]["parent_revision_id"], base_heads["_index"]["revision_id"])
            self.assertEqual(prepared_heads["shared"]["revision_id"], base_heads["shared"]["revision_id"])
        proof = self.candidate(
            run, {"middle": (_MIDDLE,), "shared": (_LAST,)},
            inherited={"withdrawal": {"inherited_unchecked": [asdict(part) for part in run.derived_base.unchecked]}},
        )
        with self.assertRaisesRegex(BuildError, "共享页缺少本轮重写"):
            self.store.publish(run.run_id, proof)
        self.assertEqual(self.current(), _BASE)
        cid = f"{_LAST}-c0001"
        snapshot = PageSnapshot(PageInfo("shared", "entities", "shared"), ("# shared", f"有据事项 [{cid}]"),
                                (Evidence(cid, Span(2, 2)),))
        model_write(self.store, run.run_id, {"shared": (None, snapshot)}, "从存续原件写入合成页", "write-shared")
        self.assertEqual(self.store.publish(run.run_id, proof).status, "ready")
        self.assertEqual(self.current(), _BASE)
        self.assertEqual([part.doc_id for part in self.store.get_run(run.run_id).unchecked], [_MIDDLE])
        with self.store.transaction() as db:
            old = heads(db, _BASE)["shared"]
            history = ancestry(db, heads(db, run.run_id)["shared"])
            self.assertEqual(history[-1]["revision_id"], old["revision_id"])
            self.assertTrue(any(part["actor"] == "model" for part in history))
        self.switch(_BASE, run.run_id)
        refs = {page.page.page_id: {item.cid for item in page.evidence}
                for page in self.reader.read_inquiry_pages(run.run_id)}
        self.assertNotIn("first", refs)
        self.assertEqual(refs["shared"], {cid})
        self.switch(run.run_id, _BASE)
        with self.store.transaction() as db:
            require_chat_version(db, run.run_id)

    def test_preflight_failure_cancellation_and_scope_rejections_keep_base(self) -> None:
        other = self.libraries.create("合成其他库", "")
        with self.assertRaises(BuildError) as cross:
            self.reserve("r-other", _MIDDLE, library=other.library_id)
        self.assertEqual(cross.exception.status, 404)
        with self.assertRaises(BuildError) as missing:
            self.reserve("r-missing", "d0009")
        self.assertEqual(missing.exception.status, 404)

        with patch("backend.wiki.application.withdrawal_plan.plan_withdrawal", side_effect=ValueError("合成故障")):
            state, run = self.reserve("r-failed", _MIDDLE)
        self.assertIsNone(run)
        self.assertEqual(state.status, "failed")
        failed = cast(dict[str, Any], self.repository.detail(state.run_id))
        self.assertTrue(failed["report"]["failures"])
        self.assertIsNone(failed["run"]["retired_page_ids"])
        self.assertEqual(self.reserve("r-same", _MIDDLE, key="r-failed"), (state, None))

        _, cancelled = self.reserve("r-cancel", _MIDDLE)
        self.assertIsNotNone(cancelled)
        assert cancelled is not None
        self.store.begin(cancelled)
        self.repository.request_cancel(cancelled.run_id)
        with self.assertRaises(BuildError):
            self.repository.publish_maintained(cancelled)
        result = self.repository.finish(
            cancelled.run_id, "failed", BuildReport(failures=(BuildFailure("发布检查", None, "合成失败"),)),
        )
        self.assertEqual(result.status, "cancelled")
        self.assertEqual(self.current(), _BASE)
        self.assertEqual(self.reader.read_inquiry_pages(_BASE), self.original)

    def test_no_evidenced_content_refuses_local_publish_and_last_source_refuses_receipt(self) -> None:
        _, local = self.reserve("r-dead", _MIDDLE)
        self.assertIsNotNone(local)
        assert local is not None
        self.store.begin(local)
        from backend.wiki.application.withdrawal import maintained_pages, _Pages
        from backend.wiki.application.withdrawal_plan import WithdrawalPlan
        from backend.wiki.infrastructure.append_base import DerivedBase

        def without_facts(base: DerivedBase, plan: WithdrawalPlan, pages: _Pages) -> _Pages:
            result = maintained_pages(base, plan, pages)
            return {key: item for key, item in result.items() if key in ("_index", "_schema", "skill", "escalations")}

        with patch("backend.wiki.application.withdrawal.maintained_pages", side_effect=without_facts):
            with self.assertRaises(BuildError):
                self.repository.publish_maintained(local)
        self.assertEqual(self.current(), _BASE)
        self.repository.finish(local.run_id, "incomplete", BuildReport())
        single = self.libraries.create("仅剩单件的合成库", "")
        doc = prepare_document(_FIRST, SourceInput("末件.txt", "只有一件。".encode()))
        run = prepare_batches("r-single", (doc,))
        self.store.reserve(run.run_id, None, lambda _: run, library_id=single.library_id)
        self.store.begin(run)
        self.store.publish(run.run_id, prepare_release(self.store.path(run.run_id), run))
        with self.assertRaisesRegex(BuildError, "最后一份原件不能撤回"):
            self.reserve("r-last", _FIRST, base=run.run_id, library=single.library_id)
        self.assertNotIn("r-last", [item.run_id for item in self.store.list_runs()])
        self.assertTrue(self.libraries.update(single.library_id, {"archived": True}).archived)
        with self.store.transaction() as db, self.assertRaises(BuildError):
            require_chat_version(db, run.run_id)
        opened = self.libraries.update(single.library_id, {"archived": False})
        self.assertEqual(opened.current_run_id, run.run_id)
        self.assertEqual([d.doc_id for d in self.reader.read_inquiry_documents(run.run_id)], [_FIRST])
