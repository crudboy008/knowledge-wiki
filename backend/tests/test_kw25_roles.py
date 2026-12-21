"""建库角色变更的离线反例，使用正式文件工具和合成资料。"""

import json
from asyncio import Event
from collections.abc import AsyncIterator
from contextlib import closing
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import IsolatedAsyncioTestCase, TestCase

from backend.tests import test_knowledge_shared as fixtures
from backend.tests.test_public_build import _directory, _Model
from backend.tests.release_fixture import prepare_release
from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.application.reader import ReadingService
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, SourceInput, digest
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.domain.wiki_layout import QUESTION_READ_BODY, QUESTION_READ_PAGE
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.material_files import SourceManifest
from backend.wiki.infrastructure.page_manifest import validate_pages
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.runtime import schema
from backend.wiki.runtime.build_files import execute_file, finish_build
from backend.wiki.runtime.files import FileTools, FinishFailure, Issue, PageInfo, RuntimeContext
from backend.wiki.runtime.knowledge import KnowledgeWorker, _SharedAttempt
from backend.wiki.runtime.knowledge_editor import KnowledgeEditor
from backend.wiki.runtime.knowledge_pages import (
    _MAX_PAGE_BYTES, _page, candidate_bytes, initial_pages, manifest, observed_splits, render_pages, snapshot_bytes,
)
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.markdown_edit import PageTextError
from backend.wiki.runtime.prompts.product import SYSTEM
from backend.wiki.runtime.protocol import JsonObject, ModelReply, ModelRequest, Role, RuntimeFailure, ToolCall, Usage
from backend.wiki.runtime.restore_resolved import _load_page


RAW_PATH = "batches/b0001/d1.txt"
PAGE_PATH = "wiki/entities/shared-topic.md"


def checkpoint() -> None:
    pass


def command(tools: FileTools, args: schema.Strict) -> JsonObject:
    return execute_file(tools, args, checkpoint).data


class BuildRoleTest(TestCase):
    def setUp(self) -> None:
        self.fixture = fixtures.SharedKnowledgeTest()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.worker = self.fixture.worker

    def batch(self, role: Role) -> FileTools:
        return self.fixture.open(role, "b0001", public_build=True)[1]

    def organizer(self, *, authorized: bool = True) -> FileTools:
        attempt = _SharedAttempt(self.worker)
        pages = attempt.pages()
        docs = self.worker._documents
        tools = FileTools(
            RuntimeContext("organizer", "fixture", True),
            raw_root=self.fixture.raw if authorized else None,
            wiki_root=self.worker._files.root, pages=pages,
            documents=docs if authorized else tuple(replace(doc, version_id="other") for doc in docs),
            editor=KnowledgeEditor([page.info for page in pages], self.worker._source_names,
                                   self.worker._evidence_text), shared=attempt, public_build=True,
        )
        tools.begin()
        return tools

    def complete_catalog(self, tools: FileTools) -> None:
        index = "wiki/_index.md"
        command(tools, schema.BuildRead(file_path=index))
        command(tools, schema.BuildEdit(
            file_path=index, old_string="# 知识索引", new_string=(
                "# 知识索引\n\n## 资料入口\n- [[_schema]] — 组织规范\n- [[escalations]] — 风险清单"
            ),
        ))

    def test_only_extraction_requires_complete_normative_read(self) -> None:
        for role in ("extractor", "analyzer"):
            with self.subTest(role=role):
                tools = self.batch(role)
                supplied: dict[str, object] = {"documents_filed": ["d1.txt"]} if role == "extractor" else {}
                command(tools, schema.BuildRead(file_path="wiki/_schema.md", view_range=[2, 0]))
                command(tools, schema.BuildRead(file_path=RAW_PATH, view_range=[1, 2]))
                with self.assertRaises(FinishFailure) as missing:
                    finish_build(tools, supplied, checkpoint)
                self.assertIn("待补读文件", missing.exception.missing)
                command(tools, schema.BuildRead(file_path=RAW_PATH, view_range=[3, 3]))
                if role == "extractor":
                    with self.assertRaises(FinishFailure) as missing:
                        finish_build(tools, supplied, checkpoint)
                    schema_gap = missing.exception.missing["知识规范"]
                    assert isinstance(schema_gap, dict)
                    self.assertEqual(schema_gap["未读行"], [1])
                    command(tools, schema.BuildRead(file_path="wiki/_schema.md", view_range=[1, 1]))
                self.assertTrue(finish_build(tools, supplied, checkpoint))
                self.assertTrue(any(read.target == "_schema" for read in tools._reads))

    def test_organizer_can_read_optional_source_and_cannot_read_after_unmount(self) -> None:
        tools = self.organizer()
        paths = command(tools, schema.BuildGlob(pattern="*.txt", path="batches/b0001"))["file_paths"]
        assert isinstance(paths, list)
        self.assertIn(RAW_PATH, paths)
        self.assertEqual(command(tools, schema.BuildGrep(pattern="出售"))["search_path"], "wiki")
        hits = command(tools, schema.BuildGrep(pattern="出售", path=RAW_PATH))["hits"]
        assert isinstance(hits, list) and hits and isinstance(hits[0], dict)
        self.assertEqual(hits[0]["file_path"], RAW_PATH)
        receipt = command(tools, schema.BuildRead(file_path=RAW_PATH, view_range=[1, 1]))
        lines = receipt["lines"]
        assert isinstance(lines, list) and lines and isinstance(lines[0], str)
        self.assertIn("出售", lines[0])
        self.assertTrue(any(read.scope == "raw" for read in tools._reads))
        for operation in (schema.BuildRead(file_path="other/batches/b0001/d1.txt"),
                          schema.BuildWrite(file_path=RAW_PATH, content="不可覆盖"),
                          schema.BuildEdit(file_path=RAW_PATH, old_string="出售", new_string="撤销")):
            with self.assertRaises(RuntimeFailure):
                command(tools, operation)
        resumed = self.organizer(authorized=False)
        with self.assertRaises(RuntimeFailure) as denied:
            command(resumed, schema.BuildRead(file_path=RAW_PATH, view_range=[2, 3]))
        self.assertNotIn("书面同意", str(denied.exception))
        listing = command(resumed, schema.BuildGlob(pattern="**/*.txt", path="batches"))
        self.assertEqual(listing["file_paths"], [])
        self.assertIn("按需", SYSTEM["organizer"])

    def seed_facts(self, *, two: bool = True) -> tuple[str, str, list[str]]:
        first, other, concurrent = (self.batch("extractor") for _ in range(3))
        citations = command(first, schema.BuildRead(file_path=RAW_PATH))["citations"]
        assert isinstance(citations, list)
        proof = [item for item in citations if isinstance(item, str)]
        self.assertEqual(proof, citations)
        self.assertGreaterEqual(len(proof), 2)
        initial = f"- 合成示例可出售资产。 [{proof[0]}]"
        second = f"- 出售须获得书面同意。 [{proof[1]}]"
        body = "# 合成主题\n" + initial + ("\n" + second if two else "")
        command(first, schema.BuildWrite(file_path=PAGE_PATH, content=body))
        before = self.worker._pages["shared-topic"]
        with self.assertRaises(PageTextError):
            command(concurrent, schema.BuildWrite(file_path=PAGE_PATH, content="# 并发拟写"))
        command(other, schema.BuildGrep(pattern="无关检索", path="wiki"))
        with self.assertRaises(PageTextError):
            command(other, schema.BuildWrite(file_path=PAGE_PATH, content="# 不得覆盖"))
        self.assertEqual(self.worker._pages["shared-topic"], before)
        return initial, second, proof

    def test_unsearched_create_and_combined_rewrite_keep_independent_citations(self) -> None:
        first, second, proof = self.seed_facts()
        organizer = self.organizer()
        command(organizer, schema.BuildRead(file_path=PAGE_PATH))
        original = first + "\n" + second
        with self.assertRaises(PageTextError):
            command(organizer, schema.BuildEdit(file_path=PAGE_PATH, old_string=original, new_string=first))
        combined = f"- 可出售资产，须取得书面同意。 [{proof[0]}] [{proof[1]}]"
        command(organizer, schema.BuildEdit(file_path=PAGE_PATH, old_string=original, new_string=combined))
        self.assertEqual(self.worker._pages["shared-topic"].lines[-1], combined)
        self.assertIn("新建前查找已有文件", SYSTEM["extractor"])
        self.assertIn("保留两者并明确标出冲突", SYSTEM["organizer"])

    def test_combined_frontmatter_and_body_rewrite_keeps_conflicting_sides(self) -> None:
        first, second, proof = self.seed_facts()
        organizer = self.organizer()
        command(organizer, schema.BuildRead(file_path=PAGE_PATH))
        lines = self.worker._pages["shared-topic"].lines
        conflict = f"- CONFLICT: 甲称可直接出售；乙称出售须取得书面同意。 [{proof[0]}] [{proof[1]}]"
        rewritten = "\n".join((*lines[:-3], "# 出售条件与冲突", conflict))
        command(organizer, schema.BuildEdit(file_path=PAGE_PATH, old_string="\n".join(lines), new_string=rewritten))
        page = self.worker._pages["shared-topic"]
        self.assertEqual(page.lines[-1], conflict)
        self.assertNotIn(first, page.lines)
        self.assertNotIn(second, page.lines)
        self.assertEqual([item.id for item in page.evidence], proof[:2])

    def test_reading_one_source_does_not_authorize_dropping_another_batch_evidence(self) -> None:
        first, _, proof = self.seed_facts(two=False)
        _, second_author = self.fixture.open("extractor", "b0002", public_build=True)
        second_proofs = command(second_author, schema.BuildRead(file_path="batches/b0002/d2.txt"))["citations"]
        assert isinstance(second_proofs, list) and second_proofs and isinstance(second_proofs[0], str)
        second_proof = second_proofs[0]
        second = f"- 主体登记编号为 ZZ-002。 [{second_proof}]"
        both = first + "\n" + second
        command(second_author, schema.BuildRead(file_path=PAGE_PATH))
        command(second_author, schema.BuildEdit(file_path=PAGE_PATH, old_string=first, new_string=both))
        saved = self.worker._pages["shared-topic"]

        for role in ("extractor", "analyzer"):
            with self.subTest(role=role):
                reviewer = self.batch(role)
                command(reviewer, schema.BuildRead(file_path=PAGE_PATH))
                command(reviewer, schema.BuildRead(file_path=RAW_PATH))
                with self.assertRaises(PageTextError) as rejected:
                    command(reviewer, schema.BuildEdit(
                        file_path=PAGE_PATH, old_string=both, new_string=f"- 甲可处置资产。 [{proof[0]}]",
                    ))
                self.assertIn("先核实每条将被撤下的原始依据", rejected.exception.detail or "")
                self.assertEqual(self.worker._pages["shared-topic"], saved)

        _, reviewer = self.fixture.open("analyzer", "b0002", public_build=True)
        command(reviewer, schema.BuildRead(file_path=PAGE_PATH))
        command(reviewer, schema.BuildRead(file_path=RAW_PATH))
        corrected = f"- 出售资产须获书面同意，主体登记编号为 ZZ-002。 [{proof[1]}] [{second_proof}]"
        with self.assertRaises(PageTextError) as unread:
            command(reviewer, schema.BuildEdit(file_path=PAGE_PATH, old_string=both,
                                               new_string=corrected + " [d3-c0001]"))
        self.assertIn("引证不在本次已读集合", unread.exception.detail or "")
        self.assertEqual(self.worker._pages["shared-topic"], saved)
        command(reviewer, schema.BuildEdit(file_path=PAGE_PATH, old_string=both, new_string=corrected))
        current = self.worker._pages["shared-topic"]
        self.assertEqual(current.lines[-1], corrected)
        self.assertEqual([(item.id, item.span.start, item.span.end) for item in current.evidence],
                         [(proof[1], len(current.lines), len(current.lines)),
                          (second_proof, len(current.lines), len(current.lines))])
        self.assertEqual(command(reviewer, schema.BuildRead(file_path=PAGE_PATH))["citations"], [proof[1], second_proof])

    def test_analyzer_can_withdraw_the_only_erroneous_fact_after_raw_verification(self) -> None:
        first, _, _ = self.seed_facts(two=False)
        tools = self.batch("analyzer")
        command(tools, schema.BuildRead(file_path=PAGE_PATH))
        correction = schema.BuildEdit(file_path=PAGE_PATH, old_string=first, new_string="")
        with self.assertRaises(PageTextError):
            command(tools, correction)
        command(tools, schema.BuildRead(file_path=RAW_PATH))
        command(tools, correction)
        self.assertFalse(self.worker._pages["shared-topic"].evidence)

    def test_zero_fact_organization_without_raw_and_byte_boundaries(self) -> None:
        for delta in (-1, 0, 1):
            with self.subTest(delta=delta):
                page = self.worker._pages["escalations"]
                base = replace(page, lines=(*page.lines[:6], "## "))
                budget = _MAX_PAGE_BYTES - len(snapshot_bytes(base)) + delta
                long = replace(base, lines=(*base.lines[:-1], "## " + "史" * (budget // 3) + "x" * (budget % 3)))
                self.worker._commit({"escalations": long}, {}, "隔离文件边界")
                self.assertEqual(len(snapshot_bytes(long)), _MAX_PAGE_BYTES + delta)
                tools = self.organizer()
                if delta == -1:
                    self.complete_catalog(tools)
                if delta > 0:
                    with self.assertRaises(FinishFailure) as oversized:
                        finish_build(tools, {"index_entries": 2}, checkpoint)
                    problem = oversized.exception.missing["文件超限"]
                    assert isinstance(problem, dict)
                    sizes = problem["当前字节数"]
                    assert isinstance(sizes, dict)
                    self.assertEqual(sizes["escalations"], _MAX_PAGE_BYTES + delta)
                    with self.assertRaises(RuntimeFailure):
                        manifest(self.worker._pages, "fixture", {}, model_catalog=True)
                else:
                    self.assertTrue(finish_build(tools, {"index_entries": 2}, checkpoint))
                    self.assertTrue(manifest(self.worker._pages, "fixture", {}, model_catalog=True))
                self.assertFalse(any(read.scope == "raw" for read in tools._reads))

    def test_topic_split_keeps_conditions_versions_and_index(self) -> None:
        extractor = self.batch("extractor")
        proof = command(extractor, schema.BuildRead(file_path=RAW_PATH))["citations"]
        assert isinstance(proof, list)
        asset = f"- 甲可出售资产，须获得书面同意。 [{proof[0]}] [{proof[1]}]"
        history = f"- 曾要求先取得书面同意，有效截止时间为 2025 年 6 月底。 [{proof[1]}]"
        page = "# 事项汇总\n\n## 资产出售\n" + asset + "\n\n## 历史程序\n" + history
        command(extractor, schema.BuildWrite(file_path=PAGE_PATH, content=page))
        before = self.worker._pages.copy()
        organizer = self.organizer()
        command(organizer, schema.BuildRead(file_path=PAGE_PATH))
        history_path = "wiki/entities/history-approval.md"
        command(organizer, schema.BuildWrite(file_path=history_path, content="# 历史程序\n" + history))
        command(organizer, schema.BuildRead(file_path=history_path))
        command(organizer, schema.BuildEdit(file_path=PAGE_PATH, old_string="## 历史程序\n" + history, new_string=""))
        self.complete_catalog(organizer)
        index = "wiki/_index.md"
        command(organizer, schema.BuildRead(file_path=index))
        command(organizer, schema.BuildEdit(file_path=index, old_string="## 资料入口", new_string=(
            "## 业务资料\n- [[shared-topic]] — 出售及前置条件\n- [[history-approval]] — 历史程序\n\n## 资料入口"
        )))
        self.assertTrue(finish_build(organizer, {"index_entries": 4}, checkpoint))
        final = self.worker._pages
        self.assertIn(asset, final["shared-topic"].lines)
        self.assertNotIn(history, final["shared-topic"].lines)
        self.assertIn(history, final["history-approval"].lines)
        self.assertEqual({item.id for item in final["shared-topic"].evidence}, set(proof[:2]))
        self.assertEqual([item.id for item in final["history-approval"].evidence], [proof[1]])
        self.assertEqual(observed_splits(before, final)["shared-topic"], {"history-approval"})
        for key in ("shared-topic", "history-approval"):
            self.assertLessEqual(len(snapshot_bytes(final[key])), _MAX_PAGE_BYTES)

    def test_long_single_issue_renders_to_read_only_parts_and_organizer_can_finish(self) -> None:
        first, _, proof = self.seed_facts(two=False)
        issue = Issue("a" * 32, "fixture", "f0001", "d1", "b0001", "extractor", "条款" * 18_000, (proof[0],),
                      "核实适用条件", outcome="resolved", target="shared-topic", reason="复核无误",
                      resolution_citations=(proof[0],), resolution_facts=(first,))
        self.worker._commit({}, {issue.id: issue}, "合成超长疑问")
        tools = self.organizer()
        self.complete_catalog(tools)
        index = "wiki/_index.md"
        command(tools, schema.BuildRead(file_path=index))
        command(tools, schema.BuildEdit(file_path=index, old_string="## 资料入口", new_string=(
            "## 业务\n- [[shared-topic]] — 主题\n- [[questions-d1]] — 待查事项\n\n## 资料入口"
        )))
        finish_build(tools, {"index_entries": 4}, checkpoint)
        self.assertEqual(self.worker._issues[issue.id], issue)


class LongQuestionDeliveryTests(TestCase):
    def test_published_question_detail_access_and_restore_verify_exact_record(self) -> None:
        with TemporaryDirectory() as folder, closing(KnowledgeStore(Path(folder))) as store:
            sample = BuiltinSample("合成资料", (SourceInput("合成.txt", "出售须书面同意。".encode()),))
            intake = MaterialIntake(store, {"long": sample})
            accepted = intake.accept(BuildSelection(True, sample_id="long"), "合成超长疑问")
            prepared = intake.start(accepted.run.run_id)
            root = store.path(prepared.run_id)
            release = prepare_release(root, prepared)
            doc = prepared.documents[0]
            doc_id, cid = doc.doc_id, doc.citations[0].cid
            names = {doc_id: doc.source.display_name}
            part = prepared.batches[0].fragments[0]
            fact = f"- 出售须书面同意。 [{cid}]"
            issue = Issue("b" * 32, prepared.run_id, part.fragment_id, doc_id, prepared.batches[0].batch_id, "extractor",
                          "界" * 38_000 + "问题尾", (cid,), "说明" * 19_000 + "待补尾", outcome="resolved",
                          target="example", reason="保留结论", resolution_citations=(cid,), resolution_facts=(fact,))
            sections = initial_pages()
            sections["example"] = _page(PageInfo("example", "entities", "合成主体"), (fact,))
            base = f"questions-{doc_id}"
            sections["_index"] = _page(sections["_index"].info, (
                "## 检索入口", "- [[_schema]] — 规范", "- [[escalations]] — 风险", "- [[example]] — 主体", f"- [[{base}]] — 疑问",
            ))
            record = {issue.id: issue}
            pages = render_pages(sections, record, frozenset(record), names, organized=True)
            original_view = render_pages(sections, record, frozenset(record), names, organized=True,
                                         question_details=False)[base]
            payload = "\n".join(original_view.lines[6:])
            self.assertGreater(len(payload.encode()), _MAX_PAGE_BYTES)
            ordered = {key: page for key, page in pages.items() if QUESTION_READ_PAGE.fullmatch(key)}
            self.assertGreaterEqual(len(ordered), 3)
            self.assertEqual("".join("\n".join(page.lines[page.lines.index(QUESTION_READ_BODY) + 1:])
                                     for page in ordered.values()), payload)
            self.assertTrue(all(len(snapshot_bytes(page)) <= _MAX_PAGE_BYTES for page in pages.values()))

            digests: dict[str, str] = {}
            restored = {}
            for relative, data in candidate_bytes(pages).items():
                name = f"wiki/{relative.as_posix()}"
                dst = root / name
                dst.parent.mkdir(parents=True, exist_ok=True)
                dst.write_bytes(data)
                digests[name] = digest(data)
                recovered = _load_page(name, data, sections, names)
                restored[recovered.info.id] = recovered
            self.assertEqual(candidate_bytes(render_pages(restored, record, frozenset(record), names, organized=True)),
                             candidate_bytes(pages))
            content = manifest(pages, prepared.run_id, {cid: doc_id}, model_catalog=True)
            sources = SourceManifest.model_validate_json((root / "sources.json").read_bytes())
            validate_pages(root, sources, content, digests, publishing=True)
            first, last = next(iter(ordered)), next(reversed(ordered))
            fake = f"questions-read-{doc_id}-{'c' * 32}-1"
            ordinary = _page(PageInfo(fake, "entities", "形似续页的普通知识文件"), (fact,))
            ordinary_manifest = manifest(pages | {fake: ordinary}, prepared.run_id, {cid: doc_id}, model_catalog=True)
            with self.assertRaisesRegex(ValueError, "索引中缺少实际知识节点"):
                validate_pages(root, sources, ordinary_manifest, digests | {
                    f"wiki/entities/{fake}.md": digest(snapshot_bytes(ordinary)),
                }, publishing=True)
            removed_digest = {name: value for name, value in digests.items() if not name.endswith(f"/{last}.md")}
            with self.assertRaisesRegex(ValueError, "缺失"):
                validate_pages(root, sources, content, removed_digest, publishing=True)
            detail_page = pages[first]
            wrong_link = tuple(f"- 下一段：[[{first}]]" if line.startswith("- 下一段：") else line
                               for line in detail_page.lines)
            changed_text = (*detail_page.lines[:-1], detail_page.lines[-1] + "篡改")
            detail_path = f"wiki/open_questions/{first}.md"
            for edits, failure in ((wrong_link, "接续链"), (changed_text, "正文摘要")):
                replaced = replace(detail_page, lines=edits)
                data = snapshot_bytes(replaced)
                (root / detail_path).write_bytes(data)
                reshaped = manifest(pages | {first: replaced}, prepared.run_id, {cid: doc_id}, model_catalog=True)
                with self.assertRaisesRegex(ValueError, failure):
                    validate_pages(root, sources, reshaped, digests | {detail_path: digest(data)}, publishing=True)
            (root / detail_path).write_bytes(snapshot_bytes(detail_page))
            (root / "pages.json").write_bytes(content)
            release.digests.update(digests | {"pages.json": digest(content)})
            self.assertEqual(store.publish(prepared.run_id, release).status, "ready")
            reader = ReadingService(VersionReader(store))
            self.assertIn(first, reader.page(prepared.run_id, base)["markdown"])
            self.assertIn("问题尾", "".join(reader.page(prepared.run_id, key)["markdown"] for key in ordered))
            self.assertIn("待补尾", reader.page(prepared.run_id, last)["markdown"])
            self.assertIn(cid, reader.page(prepared.run_id, last)["citations"])


class _OrganizerReadsModel(_Model):
    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        if request.role != "organizer":
            async for reply in super().receive(request):
                yield reply
            return
        task = json.loads(str(request.messages[1]["content"]))
        assert task["原文目录"].rstrip("/") == "batches"
        outputs = [json.loads(str(message["content"])) for message in request.messages if message["role"] == "tool"]
        if outputs:
            assert all(output["ok"] for output in outputs), outputs
        source = "batches/b0001/d0001.txt"
        if len(outputs) >= 3:
            assert source in outputs[0]["data"]["file_paths"]
            assert outputs[1]["data"]["hits"][0]["file_path"] == source
            assert outputs[2]["data"]["citations"] == ["d0001-c0001"]
            self.organizer_proof = outputs[2]["data"]["citations"][0]
        commands = [
            ("glob", {"pattern": "**/*.txt", "path": "batches"}),
            ("grep", {"pattern": "登记", "path": source}),
            ("read", {"file_path": source}),
            *_directory(),
            ("finish", {"result": {"index_entries": 3}}),
        ]
        name, args = commands[len(outputs)]
        self.calls += 1
        yield ModelReply(calls=(ToolCall(f"upstream-{self.calls}", name, json.dumps(args, ensure_ascii=False)),),
                         usage=Usage(120, 28, None))


class OrganizerEntryTest(IsolatedAsyncioTestCase):
    async def test_both_worker_policies_provide_organizer_optional_sources(self) -> None:
        run = prepare_batches("role-fixture", (prepare_document("d0001", SourceInput(
            "合成材料.txt", "星桥已实施登记。".encode(), simulated=True,
        )),))

        async def emit(_: Progress) -> None:
            pass

        for private in (False, True):
            with self.subTest(private=private), TemporaryDirectory() as directory:
                root = Path(directory)
                raw = root / "raw"
                raw.mkdir()
                (raw / "d0001.txt").write_bytes(run.documents[0].text.encode())
                model = _OrganizerReadsModel()
                worker = KnowledgeWorker(ToolLoop(model, private_build=private), run, raw, root / "wiki", emit)
                for role in ("extractor", "resolver", "analyzer", "organizer"):
                    batch = "b0001" if role in ("extractor", "analyzer") else None
                    await worker.execute(StageTask(role, "处理 {批次目录}，使用 {知识库目录}。", batch, 1), Event())
                self.assertEqual(model.organizer_proof, "d0001-c0001")
                self.assertEqual(worker.audit().failures, ())
