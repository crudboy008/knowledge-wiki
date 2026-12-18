"""第六组离线验收。只验证基准与取证通道，不用标准答案冒充模型实测。"""

import json
import unittest
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.wiki.application.build_records import record, recording
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.build_records import LocalRecords
from backend.wiki.infrastructure.builtin_materials import load_builtin_samples
from backend.wiki.infrastructure.version_reader import InquiryDocument
from backend.wiki.runtime.files import RuntimeContext
from backend.wiki.runtime.inquiry import _InquiryTools
from backend.wiki.runtime.schema import ReadLines, Search

_ROOT = Path(__file__).resolve().parents[2]


class VerificationTest(unittest.TestCase):
    def test_private_fields_in_nested_tool_protocol_and_chat_are_not_archived(self) -> None:
        with TemporaryDirectory() as temp:
            path = Path(temp)
            with recording(LocalRecords(path)):
                argument = json.dumps({"private_reasoning": "私有推理甲", "正文": "可回查",
                                       "nested": [{"chain_of_thought": "私有推理乙", "password": "不可保存"}]})
                record("模型请求", payload={"tool": json.dumps({"arguments": argument}),
                                        "authorization": "凭据甲", "description": "Bearer synthetic-token"})
                record("工具回执", content="私有字段 private_reasoning='私有推理丙'")
                record("工具回执", content="Authorization: Basic secret-test-A\nCookie: test=a; second=secret-test-B\n"
                                      "https://name:secret-test-C@example.invalid/path?token=secret-test-D")
            record("模型请求", payload="普通聊天不得进入档案")
            trace = (path / "records/trace.jsonl").read_text(encoding="utf-8")
            self.assertEqual(len(trace.splitlines()), 3)
            self.assertIn("可回查", trace)
            for protected in ("私有推理", "凭据甲", "不可保存", "synthetic-token", "普通聊天",
                              "private_reasoning", "chain_of_thought", "secret-test-"):
                self.assertNotIn(protected, trace)

    def test_malformed_tool_arguments_are_preserved_unless_they_expose_private_content(self) -> None:
        from backend.wiki.domain.record_privacy import safe_to_echo

        safe = '{"pattern":"离线筛选", "pattern":"重复字段",'
        malformed_header = r'{"nested":"{\"\\u0061uthorization\":\"Bearer private-header-marker\"}",'
        duplicate = '{"body":{"private_reasoning":"private-duplicate-marker"},"body":"正常稿"}'
        assigned_key = '{"Bearer private-key-marker":"正常稿"}'
        private = (malformed_header, duplicate, assigned_key,
                   '{"content":"GATEWAY_API_KEY=private-value"}',
                   '{"content":"session_token=private-session"}',
                   '{"content":"MY_AUTHORIZATION=Bearer private-auth"}',
                   '{"content":"MY_COOKIE=a=one; b=private-rest"}',
                   '{"content":"资料 https://example.invalid/?access_t%6Fken=private-token"}',
                   '{"nested":{"GATEWAY_API_KEY":"private-nested"}}')
        self.assertTrue(safe_to_echo('{"content":"参考 https://example.invalid/?q=%E5%90%88%E5%90%8C"}'))
        with TemporaryDirectory() as temp:
            root = Path(temp)
            with recording(LocalRecords(root)):
                for arguments in (safe, *private):
                    record("工具拒绝", arguments=arguments)
            rows = [json.loads(line) for line in (root / "records/trace.jsonl").read_text(encoding="utf-8").splitlines()]
            self.assertEqual(rows[0]["data"]["arguments"], safe)
            self.assertTrue(safe_to_echo(safe))
            for argument, row in zip(private, rows[1:], strict=True):
                self.assertFalse(safe_to_echo(argument))
                self.assertNotIn("private-", row["data"]["arguments"])

    def test_published_legacy_source_uses_original_evidence_ranges_without_regrouping(self) -> None:
        from backend.wiki.domain.materials import SourceInput
        from backend.wiki.infrastructure.material_files import (
            CitationEntry, SourceManifest, read_source, write_preparation, write_snapshots,
        )
        source = SourceInput("合成合同.txt", "第一条 允许出售资产。\n\n但要得到书面同意。".encode())
        run = prepare_batches("v1", (prepare_document("d0001", source),))
        with TemporaryDirectory() as tmp:
            root = Path(tmp)
            write_snapshots(root, run)
            write_preparation(root, run)
            manifest = json.loads((root / "sources.json").read_bytes())
            legacy = manifest["documents"][0]
            legacy.pop("line_origins")
            legacy["citations"] = [
                {"cid": "d0001-c0001", "zh": [1, 1], "en": None},
                {"cid": "d0001-c0002", "zh": [3, 3], "en": None},
            ]
            doc = SourceManifest.model_validate_json(json.dumps(manifest)).documents[0]
            self.assertEqual(read_source(root, doc).zh_bytes, source.zh_bytes)
            damaged = CitationEntry(cid="d0001-c0001", zh=(1, 4), en=None)
            with self.assertRaises(ValueError):
                read_source(root, doc.model_copy(update={"citations": (damaged,)}))
            with self.assertRaisesRegex(ValueError, "正文行缺少证据"):
                read_source(root, doc.model_copy(update={"citations": doc.citations[:1]}))
            with self.assertRaisesRegex(ValueError, "原文行映射"):
                read_source(root, doc.model_copy(update={"line_origins": ((1, 0, 1),)}))

    def test_frozen_six_question_references_are_readable_with_bilingual_evidence(self) -> None:
        spec = json.loads((_ROOT / "benchmarks/并购尽调/未见题基准.json").read_bytes())
        samples = _ROOT / "samples"
        manifest = samples / "扩展案例/十份短版审阅/中英定位.json"
        self.assertEqual(sha256(manifest.read_bytes()).hexdigest(), spec["中英定位清单摘要"])
        sources = load_builtin_samples(samples)["review10"].documents
        documents = tuple(prepare_document(f"d{i:04d}", source) for i, source in enumerate(sources, 1))
        run = prepare_batches("offline", documents)
        snapshot = tuple(InquiryDocument(
            doc.doc_id, tuple(doc.text.splitlines()),
            tuple(f for batch in run.batches for f in batch.fragments if f.doc_id == doc.doc_id),
            tuple((c.cid, c.zh) for c in doc.citations),
        ) for doc in documents)
        self.assertEqual(len({q["问题"] for q in spec["题目"]}), 6)
        counts = []
        for item in spec["题目"]:
            counts.append(len({r["资料"] for r in item["引证"]}))
            tools = _InquiryTools(RuntimeContext("baseline", run.run_id, True), documents=snapshot)
            self.assertTrue(item["评分点"])
            for ref in item["引证"]:
                with self.subTest(question=item["编号"], source=ref["资料"]):
                    doc = documents[int(ref["资料"]) - 1]
                    start, end, text = ref["起行"], ref["末行"], ref["核对文字"]
                    # 核对的是原文坐标及原文侧工具权限。检索词取自基准，不代表模型能自主选中。
                    hits = tools.execute(Search(scope="raw", query=text), lambda: None).data["hits"]
                    assert isinstance(hits, list)
                    self.assertTrue(any(isinstance(hit, dict) and hit["target"] == doc.doc_id
                                        and start <= hit["start"] <= end for hit in hits))
                    spans = [c for c in doc.citations if c.zh[0] <= end and c.zh[1] >= start]
                    self.assertTrue(spans and all(c.en for c in spans))
                    result = tools.execute(ReadLines(
                        scope="raw", target=doc.doc_id, start=spans[0].zh[0], end=spans[-1].zh[1],
                    ), lambda: None).data
                    self.assertIn(text, "\n".join(doc.text.splitlines()[start - 1:end]))
                    self.assertEqual(result["lines"], doc.text.splitlines()[spans[0].zh[0] - 1:spans[-1].zh[1]])
                    self.assertEqual(result["citations"], [c.cid for c in spans])
        self.assertEqual(sorted(counts), [1, 1, 1, 2, 2, 2])


class OwnershipTest(unittest.IsolatedAsyncioTestCase):
    async def test_short_review_holding_levels_and_merger_direction_using_read_only_originals(self) -> None:
        """只在内存查读公开摘录。答案由测试脚本提供，不能用于语义质量评分。"""
        import asyncio
        from unittest.mock import Mock
        from backend.tests.test_inquiry_runtime import _Script, _call, _frames
        from backend.wiki.application.inquiry_port import InquiryRequest
        from backend.wiki.application.reader import Evidence
        from backend.wiki.infrastructure.version_reader import VersionReader
        from backend.wiki.runtime.inquiry import InquiryEngine
        from backend.wiki.runtime.loop import ToolLoop
        from backend.wiki.runtime.protocol import ModelReply

        sources = load_builtin_samples(_ROOT / "samples")["review10"].documents
        documents = tuple(prepare_document(f"d{i:04d}", sources[i - 1]) for i in (6, 8))
        run = prepare_batches("offline", documents)
        proof: dict[str, Evidence] = {}
        snapshots = []
        for doc in documents:
            lines = tuple(doc.text.splitlines())
            fragments = tuple(f for b in run.batches for f in b.fragments if f.doc_id == doc.doc_id)
            snapshots.append(InquiryDocument(doc.doc_id, lines, fragments, tuple((c.cid, c.zh) for c in doc.citations)))
            for c in doc.citations:
                a, b = c.zh
                proof[c.cid] = {"cid": c.cid, "doc_id": doc.doc_id, "as_of": None, "basis": None, "original": None,
                                "zh": {"start": a, "end": b, "excerpt": "\n".join(lines[a - 1:b])}}
        left, right = (item.lines for item in snapshots)
        self.assertIn("经济权益由两家机构直接持有", left[52])
        self.assertIn("专门持有三家机构的权益", left[54])
        self.assertNotIn("直接持有", left[54])
        self.assertIn("直接持有这家管理公司", left[56])
        self.assertIn("全资子公司）并入了", right[6])
        self.assertIn("建站公司保留下来，成为买方的全资子公司", right[11])

        def citation(doc_id: str, row: int) -> str:
            return next(k for k, item in proof.items() if item["doc_id"] == doc_id
                        and item["zh"]["start"] <= row <= item["zh"]["end"])

        ownership, manager = citation("d0006", 53), citation("d0006", 57)
        self.assertEqual(ownership, citation("d0006", 55))
        merger, surviving = citation("d0008", 7), citation("d0008", 12)
        reader = Mock(spec=VersionReader)
        reader.read_inquiry_documents.return_value = tuple(snapshots)
        reader.read_inquiry_citations.side_effect = lambda run_id, ids: tuple(proof[k] for k in ids)
        script = _Script((ModelReply(calls=(
            _call(1, "read_lines", scope="raw", target="d0006", start=53, end=57),
            _call(2, "read_lines", scope="raw", target="d0008", start=5, end=14),
        )),), _frames(
            f"两家机构直接持有中间合伙企业的经济权益。卢森堡合伙企业持有共同持有方的权益，层级未明 [{ownership}]。",
            f"它直接持有管理公司 [{manager}]。合并子公司并入建站公司 [{merger}]，建站公司存续 [{surviving}]。"))
        deltas: list[str] = []

        async def emit(text: str) -> None:
            deltas.append(text)

        result = await InquiryEngine(ToolLoop(script), reader).answer(
            InquiryRequest(run.run_id, "raw", "各层持有关系和合并方向分别是什么？"), emit, asyncio.Event())
        self.assertEqual(result.evidence, "cited")
        self.assertEqual([item["cid"] for item in result.citations], [ownership, manager, merger, surviving])
        self.assertIn("层级未明 [1]", result.answer)
        self.assertIn("建站公司存续 [4]", result.answer)
        self.assertEqual("".join(deltas), result.answer)
        reader.read_inquiry_pages.assert_not_called()
