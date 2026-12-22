"""通过正式文件工具验证模型正文与依据，全部使用本机合成夹具。"""

import json
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from backend.tests import test_knowledge_shared as fixtures
from backend.wiki.domain.materials import digest
from backend.wiki.infrastructure.material_files import SourceManifest, write_preparation
from backend.wiki.infrastructure.page_manifest import validate_pages
from backend.wiki.runtime.build_files import execute_file
from backend.wiki.runtime.extraction_reuse import _page
from backend.wiki.runtime.files import FileTools, LookupDenied, Span
from backend.wiki.runtime.knowledge_pages import _MAX_PAGE_BYTES, candidate_bytes, initial_pages, manifest, snapshot_bytes
from backend.wiki.runtime.markdown_edit import DraftTextError, PageTextError
from backend.wiki.runtime.protocol import JsonObject
from backend.wiki.runtime.schema import BuildEdit, BuildGlob, BuildGrep, BuildRead, BuildWrite, Strict


class KnowledgeAuthorTests(TestCase):
    def setUp(self) -> None:
        scenario = fixtures.SharedKnowledgeTest()
        self.addCleanup(scenario.doCleanups)
        scenario.setUp()
        self.worker = scenario.worker
        self.open = scenario.open
        self.prepared = scenario.prepared

    @staticmethod
    def call(files: FileTools, args: Strict) -> JsonObject:
        return execute_file(files, args, lambda: None).data

    def source(self, files: FileTools) -> tuple[str, str]:
        self.call(files, BuildGlob(pattern="**/*.md", path="wiki"))
        catalog = self.call(files, BuildGlob(pattern="*.txt", path="batches/b0003"))
        assert isinstance(catalog["file_paths"], list)
        path = catalog["file_paths"][0]
        assert isinstance(path, str)
        result = self.call(files, BuildRead(file_path=path))
        assert isinstance(result["citations"], list)
        proof, source = result["citations"][0], result["source_key"]
        assert isinstance(proof, str) and isinstance(source, str)
        files.begin_response()
        return proof, source

    def read(self, files: FileTools, path: str) -> JsonObject:
        result = self.call(files, BuildRead(file_path=path))
        files.begin_response()
        return result

    def test_multiline_yaml_title_description_body_and_archive(self) -> None:
        _, writer = self.open("extractor", "b0003")
        proof, _ = self.source(writer)
        path = "wiki/entities/registration.md"
        aliases = "aliases:\n" + "\n".join(f"  - 登记别名{n}" for n in range(14))
        heading = "# 主体登记与交易时间"
        lines = ["---", aliases, "description: >-", "  包含登记和交割资料。", f"  页首示例 [{proof}]。",
                 "metadata:", "  type: company", "  自定义用途: 业务核对", "name: registration", "---", heading,
                 "", "## 交易事项", "", f"1. 星桥交易完成于十月十七日。[{proof}]",
                 f"   - 登记编号为 ZZ-001。[{proof}]"]
        self.call(writer, BuildWrite(file_path=path, content="\n".join(lines)))
        saved = self.worker._pages["registration"]
        self.assertEqual(saved.lines, tuple("\n".join(lines).splitlines()))
        self.assertEqual(saved.info.title, heading[2:])
        self.assertEqual(saved.info.description, f"包含登记和交割资料。 页首示例 [{proof}]。")
        self.assertEqual(len(saved.info.aliases), 14)
        self.assertEqual([item.span for item in saved.evidence], [Span(29, 29), Span(30, 30)])
        self.assertEqual(_page(snapshot_bytes(saved).decode(), initial_pages(), path), saved)

        _, organizer = self.open("organizer")
        self.read(organizer, path)
        for old, new in (("包含登记和交割资料。", "汇总登记资料。"), ("company", "event"),
                         (heading[2:], "登记与交割档案"), ("登记别名13", "历史页面名")):
            self.call(organizer, BuildEdit(file_path=path, old_string=old, new_string=new))
            self.read(organizer, path)
        updated = self.worker._pages["registration"]
        self.assertEqual(updated.info.title, "登记与交割档案")
        self.assertEqual(updated.info.description, f"汇总登记资料。 页首示例 [{proof}]。")
        self.assertEqual(updated.info.entity_type, "event")
        self.assertIn("历史页面名", updated.info.aliases)
        self.assertEqual(saved.evidence, updated.evidence)
        self.assertEqual(_page(snapshot_bytes(updated).decode(), initial_pages(), path), updated)
        with self.assertRaises(PageTextError):
            self.call(organizer, BuildEdit(file_path=path, old_string="name: registration", new_string="name: other"))
        self.assertEqual(self.worker._pages["registration"], updated)

    def test_split_requires_same_fact_on_delivered_target(self) -> None:
        _, writer = self.open("extractor", "b0003")
        proof, _ = self.source(writer)
        path = "wiki/entities/summary.md"
        old = f"- 星桥交易完成于十月十七日。[{proof}]"
        kept = f"- 登记编号为 ZZ-001。[{proof}]"
        self.call(writer, BuildWrite(file_path=path, content=f"# 主体摘要\n{old}\n{kept}"))
        _, organizer = self.open("organizer")
        self.call(organizer, BuildGlob(pattern="**/*.md", path="wiki"))
        self.read(organizer, path)
        moved = "wiki/entities/transaction.md"
        self.call(organizer, BuildWrite(file_path=moved, content=f"# 另页\n{kept}"))
        self.read(organizer, moved)
        delete = BuildEdit(file_path=path, old_string=old, new_string="")
        with self.assertRaises(PageTextError):
            self.call(organizer, delete)
        self.call(organizer, BuildEdit(file_path=moved, old_string=kept, new_string=f"{kept}\n1. {old[2:]}"))
        with self.assertRaises(PageTextError):
            self.call(organizer, delete)
        self.read(organizer, moved)
        self.call(organizer, delete)
        self.read(organizer, path)
        self.assertEqual(self.worker._pages["summary"].lines, ("# 主体摘要", kept))
        self.assertEqual([item.span for item in self.worker._pages["summary"].evidence], [Span(2, 2)])

    def test_source_section_keeps_raw_segment_and_rehydrates(self) -> None:
        _, writer = self.open("extractor", "b0003")
        proof, _ = self.source(writer)
        fact = f"- 星桥交易完成于十月十七日。[{proof}]"
        for category in ("metrics", "relations"):
            owner = f"wiki/{category}/{category}-d3.md"
            self.call(writer, BuildWrite(file_path=owner, content=f"# 现有页\n{fact}"))
            self.read(writer, owner)
            with self.assertRaises(LookupDenied):
                self.call(writer, BuildWrite(file_path=owner.removesuffix(".md") + "-section-closing.md", content=fact))
        _, organizer = self.open("organizer")
        self.call(organizer, BuildGlob(pattern="**/*.md", path="wiki"))
        for category in ("metrics", "relations"):
            self.read(organizer, f"wiki/{category}/{category}-d3.md")
            key = f"{category}-d3-section-closing"
            path = f"wiki/{category}/{key}.md"
            self.call(organizer, BuildWrite(file_path=path, content=f"# 交割主题\n{fact}"))
            saved = self.worker._pages[key]
            self.assertEqual(saved.source_doc_id, "d3")
            self.assertIsNone(saved.info.source_segment)
            self.assertEqual(_page(snapshot_bytes(saved).decode(), initial_pages(), path), saved)
            with self.assertRaises(LookupDenied):
                self.call(organizer, BuildWrite(file_path=f"wiki/{category}/{category}-d3-part-2-section-closing.md", content=fact))
            part = _page(f"# 交割主题\n{fact}\n", initial_pages(), f"wiki/{category}/{category}-d3-part-2-section-closing.md")
            self.assertEqual((part.source_doc_id, part.info.source_segment), ("d3", 2))

    def test_oversized_risk_page_is_split_and_verified_for_publication(self) -> None:
        _, analyzer = self.open("analyzer", "b0003")
        proof, _ = self.source(analyzer)
        origin = "wiki/escalations.md"
        self.read(analyzer, origin)
        facts = [f"- 合成风险 {number}，{'甲' * 1700}。[{proof}]" for number in range(22)]
        content = "# 风险清单\n" + "\n".join(facts)
        self.call(analyzer, BuildEdit(file_path=origin, old_string="# 风险清单", new_string=content))
        self.assertGreater(len(snapshot_bytes(self.worker._pages["escalations"])), _MAX_PAGE_BYTES)
        path = "wiki/escalations-section-controls.md"
        with self.assertRaises(LookupDenied):
            self.call(analyzer, BuildWrite(file_path=path, content=f"# 复核风险\n{facts[0]}"))

        _, organizer = self.open("organizer")
        self.call(organizer, BuildGlob(pattern="**/*.md", path="wiki"))
        self.read(organizer, origin)
        moved = "\n".join(facts[:11])
        self.call(organizer, BuildWrite(file_path=path, content="# 复核风险\n" + moved))
        self.read(organizer, path)
        self.call(organizer, BuildEdit(file_path=origin, old_string=moved, new_string=""))
        self.read(organizer, origin)
        self.read(organizer, "wiki/_index.md")
        self.call(organizer, BuildEdit(file_path="wiki/_index.md", old_string="# 知识索引", new_string=(
            "# 知识索引\n## 业务资料\n- [[_schema]] 知识规范\n"
            "- [[escalations]] 风险总览\n- [[escalations-section-controls]] 复核风险"
        )))
        split = self.worker._pages["escalations-section-controls"]
        self.assertEqual(_page(snapshot_bytes(split).decode(), initial_pages(), path), split)
        self.assertEqual(split.info.category, "risks")
        self.assertEqual(self.worker._pages["escalations"].lines[-11:], tuple(facts[11:]))
        self.assertLessEqual(len(snapshot_bytes(self.worker._pages["escalations"])), _MAX_PAGE_BYTES)
        self.assertLessEqual(len(snapshot_bytes(split)), _MAX_PAGE_BYTES)

        root = Path(self.enterContext(TemporaryDirectory()))
        write_preparation(root, self.prepared)
        sources = SourceManifest.model_validate_json((root / "sources.json").read_bytes())
        evidence = {item.cid: doc.doc_id for doc in sources.documents for item in doc.citations}
        digests = {}
        for name, payload in candidate_bytes(self.worker._pages).items():
            out = root / "wiki" / name
            out.parent.mkdir(parents=True, exist_ok=True)
            out.write_bytes(payload)
            digests[f"wiki/{name.as_posix()}"] = digest(payload)
        manifest_bytes = manifest(self.worker._pages, self.prepared.run_id, evidence, model_catalog=True)
        verified = validate_pages(root, sources, manifest_bytes, digests, publishing=True)
        self.assertIn(path, {page.path for page in verified.pages})
        modified = json.loads(manifest_bytes)
        next(page for page in modified["pages"] if page["path"] == path)["category"] = "实体"
        with self.assertRaisesRegex(ValueError, "位置未获授权"):
            validate_pages(root, sources, json.dumps(modified, ensure_ascii=False).encode(), digests, publishing=True)

    def test_list_parent_preserves_structure_and_children_require_evidence(self) -> None:
        _, writer = self.open("extractor", "b0003")
        proof, _ = self.source(writer)
        path = "wiki/entities/nested.md"
        rows = ("# 登记情况", "- 主题", "  1. 交割事项", f"     - 星桥交易完成于十月十七日。[{proof}]")
        self.call(writer, BuildWrite(file_path=path, content="\n".join(rows)))
        self.read(writer, path)
        self.call(writer, BuildEdit(file_path=path, old_string="- 主题", new_string="- 核对主题"))
        self.read(writer, path)
        saved = self.worker._pages["nested"]
        self.assertEqual(saved.lines, (rows[0], "- 核对主题", *rows[2:]))
        self.assertEqual([item.span for item in saved.evidence], [Span(4, 4)])
        for text in ("- 无证据的正文", f"- 无证据的并列项\n- 有据事项 [{proof}]",
                     "- 主题\n  - 没有引证的子项", f"- 主题\n  - 未读资料 [d1-c0001]"):
            with self.subTest(text=text), self.assertRaises(DraftTextError):
                self.call(writer, BuildWrite(file_path="wiki/entities/invalid-nested.md", content=text))

    def test_batch_questions_keep_number_and_new_evidence(self) -> None:
        _, writer = self.open("extractor", "b0003")
        proof, source = self.source(writer)
        path = f"wiki/open_questions/questions-{source}.md"
        with self.assertRaises(LookupDenied):
            self.call(writer, BuildWrite(file_path=path, content="支付条款在哪里？\n其他批次？ [d1-c0001]"))
        self.assertFalse(self.worker._issues)
        first = self.call(writer, BuildWrite(file_path=path, content="支付条款在哪里？\n结算账户属于谁？"))
        shown = self.read(writer, path)["lines"]
        assert isinstance(shown, list) and isinstance(shown[-1], str)
        self.assertEqual(len(shown), 2)
        self.assertNotIn('"resolution_calls"', shown[-1])
        update = BuildEdit(file_path=path, old_string=shown[-1], new_string=(
            f"{shown[-1]}\n支付条款在哪里？ | 需要付款通知 | [{proof}]\n付款是否需要复核？"
        ))
        self.call(writer, update)
        current = self.read(writer, path)["lines"]
        assert isinstance(first["issue_ids"], list) and isinstance(current, list)
        replaced = self.worker._issues[str(first["issue_ids"][0])]
        self.assertEqual(replaced.citations, (proof,))
        self.assertEqual(replaced.needed, "需要付款通知")
        self.assertEqual(len(current), 3)
        repeated = self.call(writer, update)
        self.assertFalse(repeated.get("registered", False))
        self.assertEqual(self.worker._issues[replaced.id], replaced)
        self.assertEqual(len(self.worker._issues), 3)

    def test_grep_literal_pagination_and_match_excerpt(self) -> None:
        _, writer = self.open("extractor", "b0003")
        proof, _ = self.source(writer)
        pattern = "核对(登记)+"
        for key, count in (("first", 38), ("second", 3)):
            content = "\n".join(f"- {'甲' * 600}{pattern}第 {n} 条。[{proof}]" for n in range(count))
            self.call(writer, BuildWrite(file_path=f"wiki/entities/{key}.md", content=content))
        args = BuildGrep(pattern=pattern, path="wiki", literal=True)
        page = self.call(writer, args)
        assert isinstance(page["hits"], list) and isinstance(page["hits"][0], dict)
        first = page["hits"][0]
        self.assertEqual(first["match_column"], 603)
        self.assertTrue(first["truncated"])
        self.assertIn(pattern, str(first["text"]))
        matches = list(page["hits"])
        while page["cursor"] is not None:
            page = self.call(writer, args.model_copy(update={"cursor": page["cursor"]}))
            assert isinstance(page["hits"], list)
            matches.extend(page["hits"])
        self.assertEqual(len(matches), 41)
        self.assertTrue(any(isinstance(item, dict) and item["file_path"] == "wiki/entities/second.md" for item in matches))
        other = self.call(writer, BuildGrep(pattern="甲", path="batches/b0001", literal=True))
        self.assertIn("batches/b0001/d1.txt", str(other["hits"]))
