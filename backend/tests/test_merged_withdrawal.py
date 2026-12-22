"""用实际合并工具生成共享页，再验证双向原件撤回的重写范围。"""

import json
from asyncio import Event
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import IsolatedAsyncioTestCase

from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.application.withdrawal import prepare_withdrawal
from backend.wiki.application.withdrawal_plan import plan_withdrawal
from backend.wiki.domain.materials import SourceInput, digest
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.append_base import load_append_base
from backend.wiki.infrastructure.material_files import SourceManifest, write_preparation
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.knowledge_editor import references
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, ToolCall

_SOURCES = (
    ("d0001", "star", "星桥", "星桥北厅负责登记。"),
    ("d0002", "star-old", "星桥旧称", "星桥南厅负责查阅。"),
    ("d0003", "hall", "云亭", "云亭东厅负责借阅。"),
)
_FACTS = {page: f"- {body} [{doc}-c0001]" for doc, page, _, body in _SOURCES}


class _MergeChannel:
    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        task = json.loads(str(request.messages[1]["content"]))
        index = sum(message["role"] == "tool" for message in request.messages)
        steps: list[tuple[str, dict[str, Any]]]
        if request.role in ("extractor", "analyzer"):
            sources = [f"{doc}.txt" for doc, _, _, _ in _SOURCES]
            steps = [("read", {"file_path": "wiki/_schema.md"})]
            steps.extend(("read", {"file_path": task["原文目录"] + name}) for name in sources)
            if request.role == "extractor":
                steps.append(("glob", {"path": "wiki", "pattern": "**/*.md"}))
                for _, page, title, _ in _SOURCES:
                    path = f"wiki/entities/{page}.md"
                    aliases = '["星桥旧称","star-old"]' if page == "star" else "[]"
                    body = (f"---\nname: {page}\ndescription: {title}\naliases: {aliases}\n---\n"
                            f"# {title}\n{_FACTS[page]}")
                    steps.extend((("write", {"file_path": path, "content": body}), ("read", {"file_path": path})))
                steps.append(("finish", {"result": {"documents_filed": sources}}))
            else:
                steps.extend(("read", {"file_path": f"wiki/entities/{page}.md"}) for _, page, _, _ in _SOURCES)
                steps.append(("finish", {"result": {}}))
        elif request.role == "organizer":
            survivor = "wiki/entities/star.md"
            former = "wiki/entities/star-old.md"
            catalog = "wiki/_index.md"
            steps = [
                ("read", {"file_path": former}),
                ("read", {"file_path": survivor}),
                ("edit", {"file_path": survivor, "old_string": _FACTS["star"],
                          "new_string": _FACTS["star"] + "\n" + _FACTS["star-old"]}),
                ("read", {"file_path": survivor}),
                ("write", {"file_path": former, "content": "MOVED TO [[star]]"}),
                ("read", {"file_path": former}),
                ("read", {"file_path": catalog}),
                ("edit", {"file_path": catalog, "old_string": "# 知识索引",
                          "new_string": ("# 知识索引\n\n## 逐文件目录\n- [[star]] — 星桥办理\n"
                                         "- [[hall]] — 云亭借阅\n- [[escalations]] — 风险\n- [[_schema]] — 规范")}),
                ("read", {"file_path": catalog}),
                ("finish", {"result": {"index_entries": 4}}),
            ]
        else:
            raise AssertionError(f"意外模型角色 {request.role}")
        if index:
            outcome = json.loads(str(request.messages[-1]["content"]))
            if not outcome["ok"]:
                raise AssertionError(outcome)
        name, arguments = steps[index]
        yield ModelReply(calls=(ToolCall(f"{request.role}-{index}", name, json.dumps(arguments, ensure_ascii=False)),))


class MergedWithdrawalTests(IsolatedAsyncioTestCase):
    async def test_each_source_rebuilds_only_the_surviving_merged_page(self) -> None:
        sources = tuple(SourceInput(f"{title}说明.md", body.encode(), simulated=True)
                        for _, _, title, body in _SOURCES)
        run = prepare_batches("merged", tuple(
            prepare_document(row[0], source) for row, source in zip(_SOURCES, sources, strict=True)
        ))
        batch, = run.batches

        async def emit(_: Progress) -> None:
            pass

        with TemporaryDirectory() as folder:
            root = Path(folder)
            _, batches_digest = write_preparation(root, run)
            wiki = root / "wiki"
            worker = KnowledgeWorker(ToolLoop(_MergeChannel()), run, root / "text", wiki, emit)
            stop = Event()
            await worker.execute(StageTask("extractor", "按 {批次目录} 提取。", batch.batch_id, 1), stop)
            for doc, page, _, _ in _SOURCES:
                lines = (wiki / "entities" / f"{page}.md").read_text(encoding="utf8").splitlines()
                self.assertEqual([item.id for item in references(lines)], [f"{doc}-c0001"])
                self.assertIn(_FACTS[page], lines)

            await worker.execute(StageTask("resolver", "处理集中疑问。", None, 1), stop)
            await worker.execute(StageTask("analyzer", "按 {批次目录} 核查。", batch.batch_id, 1), stop)
            await worker.execute(StageTask("organizer", "把旧名页并入星桥，再整理目录。", None, 1), stop)
            audit = worker.audit()
            self.assertEqual(audit.failures, (), audit.checks)
            self.assertFalse((wiki / "entities" / "star-old.md").exists())
            (root / "pages.json").write_bytes(audit.pages)
            report = b'{"unchecked":[]}'
            (root / "report.json").write_bytes(report)
            source_manifest = SourceManifest.model_validate_json((root / "sources.json").read_bytes())
            base = load_append_base(root, source_manifest, sources, {
                **audit.digests, "pages.json": digest(audit.pages),
                "report.json": digest(report), "batches.json": batches_digest,
            })

        pages = {page.info.id: page for page in base.pages}
        self.assertNotIn("star-old", pages)
        star = pages["star"]
        self.assertIsNone(star.source_doc_id)
        self.assertEqual([(item.id, star.lines[item.span.start - 1]) for item in star.evidence],
                         [("d0001-c0001", _FACTS["star"]), ("d0002-c0001", _FACTS["star-old"])])
        for removed, retained in (("d0001", "d0002"), ("d0002", "d0001")):
            with self.subTest(removed=removed):
                plan = plan_withdrawal(base, removed)
                self.assertEqual(plan.rebuild_page_ids, ("star",))
                self.assertEqual(plan.affected_doc_ids, (retained,))
                self.assertEqual((plan.retired_page_ids, plan.unresolved), ((), ()))
                candidate = prepare_withdrawal("candidate", base, plan)
                self.assertEqual([part.doc_id for item in candidate.batches for part in item.fragments], [retained])
                self.assertEqual([part.doc_id for item in candidate.inherited_batches for part in item.fragments],
                                 ["d0003"])
                assert candidate.derived_base is not None
                seed = {page.info.id: page for page in candidate.derived_base.pages}
                self.assertNotIn("star", seed)
                self.assertEqual(seed["hall"], pages["hall"])
