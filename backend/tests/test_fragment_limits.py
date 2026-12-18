"""用合成资料和本地读取工具核对规划前的分片边界。"""

import json
import unittest
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import (
    BilingualMap, BuildSelection, Citation, LineMapping, PreparedDocument, SourceInput, digest,
)
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.runtime.files import Document, Evidence, FileTools, Fragment, RuntimeContext, Span
from backend.wiki.runtime.schema import ReadLines


class FragmentLimitsTest(unittest.TestCase):
    def test_intake_keeps_small_documents_in_one_batch_and_pages_do_not_split_them(self) -> None:
        files = (SourceInput("短行.txt", ("甲\n" * 485).encode()), SourceInput("下一份.txt", "乙\n".encode()))
        with TemporaryDirectory() as directory:
            store = KnowledgeStore(Path(directory))
            try:
                intake = MaterialIntake(store, {})
                receipt = intake.accept(BuildSelection(True, files=files), "短行多片")
                run = intake.start(receipt.run.run_id)
            finally:
                store.close()

        batch, = run.batches
        self.assertEqual([(item.doc_id, item.fragment_id, item.start, item.end) for item in batch.fragments], [
            ("d0001", "f0001", 1, 485), ("d0002", "f0002", 1, 1),
        ])
        self.assertEqual([key for item in batch.fragments for key in item.citation_ids],
                         [item.cid for document in run.documents for item in document.citations])

    def test_soft_target_equal_and_one_character_over(self) -> None:
        def make(key: str, value: str) -> PreparedDocument:
            return prepare_document(key, SourceInput(f"{key}.txt", value.encode()))
        docs = (make("da", "小\n"), make("db", "较长\n"))
        self.assertEqual(len(prepare_batches("r-test", docs, batch_chars=5).batches), 1)
        self.assertEqual(len(prepare_batches("r-test", docs, batch_chars=4).batches), 2)

    def test_oversized_file_isolated_and_resumes_grouping_small_neighbours(self) -> None:
        sources = ("左\n", "甲甲甲甲甲甲\n\n乙乙乙乙乙乙\n\n丙丙丙丙丙丙\n", "右\n")
        documents = tuple(prepare_document(f"d{index}", SourceInput(f"材料{index}.txt", text.encode()))
                          for index, text in enumerate(sources))
        run = prepare_batches("r-test", documents, batch_chars=10)
        first, last, pending = run.batches
        self.assertEqual([part.doc_id for part in pending.fragments], ["d0", "d2"])
        pieces = (*first.fragments, *last.fragments)
        self.assertEqual([(part.segment, part.segment_count) for part in pieces], [(1, 2), (2, 2)])
        self.assertEqual("".join(sources[1][part.char_start:part.char_end] for part in pieces), sources[1])
        self.assertEqual([(part.start, part.end) for part in pieces], [(1, 4), (5, 5)])

    def test_csv_record_with_embedded_newline_keeps_soft_boundary_and_table_header(self) -> None:
        text = '项目,备注\n乙,"合同例外\n适用规定"\n丙,单独一项\n'
        document = prepare_document("d0001", SourceInput("记录.csv", text.encode()))
        self.assertEqual([evidence.zh for evidence in document.citations], [(1, 1), (2, 3), (4, 4)])
        run = prepare_batches("r-test", (document,), batch_chars=8)
        first, second = (part for batch in run.batches for part in batch.fragments)
        self.assertEqual((first.start, first.end), (1, 3))
        self.assertEqual((second.start, second.end, second.context), (4, 4, ((1, 1),)))
        self.assertEqual(text[:first.char_end] + text[second.char_start:], text)

    def test_rename_and_industry_words_do_not_change_evidence_or_batch_layout(self) -> None:
        original = "第一条甲方记录旋翼状态；\nArticle 2 后续观测需要校准。\n\n但书：偏航计待回温。\n\n第六条独立观测。\n"
        rewritten = (original.replace("第一条", "装置名").replace("Article", "Channel")
                     .replace("但书", "说明").replace("第六条", "光谱仪"))
        reference: tuple[object, ...] | None = None
        for name, text in (("校准协议.txt", original), ("合同公告.txt", original), ("极光遥测.txt", rewritten)):
            with self.subTest(name=name):
                doc = prepare_document("d1", SourceInput(name, text.encode()), batch_chars=12)
                run = prepare_batches("r-test", (doc,), batch_chars=12)
                parts = [part for batch in run.batches for part in batch.fragments]
                self.assertEqual([citation.zh for citation in doc.citations], [(1, 2), (4, 4), (6, 6)])
                self.assertEqual([(part.start, part.end) for part in parts], [(1, 3), (4, 5), (6, 6)])
                self.assertEqual("".join(text[part.char_start:part.char_end] for part in parts), text)
                layout = (doc.citations, tuple(tuple(replace(part, source_header="") for part in batch.fragments)
                                               for batch in run.batches))
                if reference is None:
                    reference = layout
                self.assertEqual(layout, reference)

    def test_markdown_table_with_optional_outer_pipes_preserves_rows_and_supplies_headers(self) -> None:
        text = ("# 图像标定说明\n\n通道 | 备注\n--- | ---\n"
                "甲 | 边缘无反应。等待校准。\n乙 | 反馈测试。再次测量。\n丙 | 独立样本。\n")
        document = prepare_document("d1", SourceInput("指标.md", text.encode()), batch_chars=16)
        run = prepare_batches("r-test", (document,), batch_chars=16)
        self.assertEqual([c.zh for c in document.citations], [(1, 1), (3, 3), (4, 4), (5, 5), (6, 6), (7, 7)])
        parts = [part for batch in run.batches for part in batch.fragments]
        self.assertEqual(parts[0].context, ())
        self.assertGreater(len(parts), 1)
        for part in parts[1:]:
            self.assertGreaterEqual(part.start, 5)
            self.assertEqual(part.context, ((3, 4),))
        self.assertEqual("".join(text[part.char_start:part.char_end] for part in parts), text)

    def test_explicit_source_header_is_repeated_without_consuming_segment_budget(self) -> None:
        header = "[SOURCE: Synthetic astronomy handbook [revision 2]]"
        text = f"{header}\n\n甲甲甲甲甲甲\n\n乙乙乙乙乙乙\n\n丙丙丙丙丙丙\n"
        document = prepare_document("d1", SourceInput("可改名.txt", text.encode()), batch_chars=12)
        parts = [part for batch in prepare_batches("r-test", (document,), batch_chars=12).batches for part in batch.fragments]
        self.assertEqual([(part.start, part.end, part.source_header) for part in parts], [(1, 6, header), (7, 7, header)])
        self.assertEqual("".join(text[part.char_start:part.char_end] for part in parts), text)

    def test_large_inline_sentence_boundary_and_unpunctuated_file_preserve_original(self) -> None:
        punctuated = ("汉" * 60_010 + "。") * 3
        unpunctuated = "汉" * 130_000
        for text, count in ((punctuated, 2), (unpunctuated, 1)):
            with self.subTest(count=count):
                doc = prepare_document("d1", SourceInput("大文件.txt", text.encode()))
                run = prepare_batches("r-test", (doc,))
                self.assertEqual(len(run.batches), count)
                fragments = [part for batch in run.batches for part in batch.fragments]
                self.assertEqual("".join(text[part.char_start:part.char_end] for part in fragments), text)
                self.assertEqual(len(doc.line_origins), len(doc.text.splitlines()))
                self.assertEqual("".join(text[start:end] for _, start, end in doc.line_origins), text)
                if count == 2:
                    self.assertEqual(text[fragments[0].char_end - 1], "。")

    def test_intake_uses_configured_target_for_sentences_without_cutting_amounts(self) -> None:
        sentence = "段落" + "汉" * 1_500 + "每股价格为46.50元。"
        original = sentence * 3
        sources = (SourceInput("普通段落.txt", original.encode()), SourceInput("无可靠切点.txt", ("汉" * 9_000).encode()))
        for target, first_ranges in ((3_000, [(0, 2), (2, 3)]), (1_500, [(0, 1), (1, 2), (2, 3)])):
            with self.subTest(target=target), TemporaryDirectory() as directory:
                store = KnowledgeStore(Path(directory))
                try:
                    intake = MaterialIntake(store, {}, batch_chars=target)
                    receipt = intake.accept(BuildSelection(True, files=sources), "自然句末")
                    run = intake.start(receipt.run.run_id)
                finally:
                    store.close()
                self.assertEqual(len(run.batches), len(first_ranges) + 1)
                fragments = [fragment for batch in run.batches[:-1] for fragment in batch.fragments]
                self.assertEqual([(fragment.char_start, fragment.char_end) for fragment in fragments],
                                 [(start * len(sentence), end * len(sentence)) for start, end in first_ranges])
                self.assertEqual([fragment.doc_id for fragment in fragments], ["d0001"] * len(first_ranges))
                self.assertEqual([original[start:end] for _, start, end in run.documents[0].line_origins], [sentence] * 3)
                self.assertEqual([cid for fragment in fragments for cid in fragment.citation_ids],
                                 [citation.cid for citation in run.documents[0].citations])
                unbroken, = run.batches[-1].fragments
                self.assertEqual((unbroken.doc_id, unbroken.char_start, unbroken.char_end, unbroken.segment_count),
                                 ("d0002", 0, 9_000, 1))
                self.assertEqual(len(run.documents[1].line_origins), 2)

    def test_configured_target_preserves_mapped_spans_and_markdown_records(self) -> None:
        text = "甲方出资。乙方持股。\n未校译事实一。未校译事实二。\n披露完毕。\n"
        chinese = text.encode()
        english = b"A subscribed. B held shares.\nDisclosure complete.\n"
        sources = (
            SourceInput("双语材料.txt", chinese, en_bytes=english, bilingual=BilingualMap(
                digest(chinese), digest(english), (LineMapping((1, 1), (1, 1)), LineMapping((3, 3), (2, 2))),
            )),
            SourceInput("标记表格.md", "| 项目 | 说明 |\n| --- | --- |\n| 余额 | 记录未核。等待公告。 |\n".encode()),
        )
        paired, table = (prepare_document(f"d{index}", source, batch_chars=7) for index, source in enumerate(sources))
        self.assertEqual([(item.zh, item.en) for item in paired.citations], [
            ((1, 1), (1, 1)), ((2, 2), None), ((3, 3), None), ((4, 4), (2, 2)),
        ])
        self.assertEqual(paired.line_origins[3][0], 3)
        self.assertEqual([item.zh for item in table.citations], [(1, 1), (2, 2), (3, 3)])
        self.assertEqual(table.text.encode(), sources[1].zh_bytes)

    def test_bilingual_span_can_be_read_in_parts_and_citation_needs_full_span(self) -> None:
        chinese = ("甲\n" * 241).encode()
        english = b"One paired paragraph\n"
        paired = BilingualMap(digest(chinese), digest(english), (LineMapping((1, 241), (1, 1)),))
        source = SourceInput("一段校译.md", chinese, en_bytes=english, bilingual=paired)
        document = prepare_document("d1", source)
        run = prepare_batches("r-test", (document,))
        part, = run.batches[0].fragments
        with TemporaryDirectory() as directory:
            root = Path(directory)
            path = Path("标准文本.txt")
            (root / path).write_bytes(document.text.encode("utf-8"))
            fragment = Fragment(part.fragment_id, "b0001", Span(1, 241))
            authorized = Document("d1", "r-test", path, (fragment,), (Evidence("d1-c0001", Span(1, 241)),))
            tools = FileTools(RuntimeContext("extractor", "r-test", True, "b0001"), raw_root=root, documents=(authorized,))
            tools.begin()
            for start, end, evidence in ((1, 240, []), (241, 241, ["d1-c0001"])):
                data = tools.execute(ReadLines(scope="raw", target="d1", start=start, end=end), lambda: None).data
                self.assertEqual(data["citations"], evidence)

    def test_starbridge_fixture_has_four_pieces_in_one_actual_batch(self) -> None:
        samples = json.loads((Path(__file__).parents[2] / "contracts/examples/修订公告契约样例.json").read_text(encoding="utf-8"))
        documents, layouts = [], {}
        for item in samples["documents"]:
            key = item["doc_id"]
            data = "\n".join(item["lines"]).encode()
            en = "\n".join(item["original"]).encode() if item["original"] else None
            anchors = [anchor for anchor in samples["anchors"] if anchor["doc_id"] == key]
            bilingual = BilingualMap(digest(data), digest(en), tuple(LineMapping(tuple(anchor["zh"]), tuple(anchor["original"]))
                                                                    for anchor in anchors if anchor["original"])) if en else None
            source = SourceInput(item["name"] + ".txt", data, bilingual=bilingual, en_bytes=en)
            prepared = prepare_document(key, source)
            citations = tuple(Citation(anchor["cid"], key, tuple(anchor["zh"]),
                                       tuple(anchor["original"]) if anchor["original"] else None) for anchor in anchors)
            documents.append(replace(prepared, citations=citations))
            layouts[key] = tuple((fragment["start"], fragment["end"]) for fragment in samples["fragments"]
                                 if fragment["doc_id"] == key)
        run = prepare_batches("r-test", tuple(documents), fragment_layout=layouts)
        actual, = run.batches
        self.assertEqual([(part.doc_id, part.start, part.end) for part in actual.fragments],
                         [(item["doc_id"], item["start"], item["end"]) for item in samples["fragments"]])

    def test_paired_csv_keeps_wrapper_like_text_inside_unpaired_record(self) -> None:
        chinese = '项目,备注\n甲,"开头\n> 非官方中文译文 · 单元格文字\n结尾"\n乙,校译行\n'.encode()
        english = b"Beta,translated row\n"
        paired = BilingualMap(digest(chinese), digest(english), (LineMapping((5, 5), (1, 1)),))
        source = SourceInput("校译表.csv", chinese, en_bytes=english, bilingual=paired)
        document = prepare_document("d0001", source)
        self.assertEqual([(evidence.zh, evidence.en) for evidence in document.citations], [
            ((1, 1), None), ((2, 4), None), ((5, 5), (1, 1)),
        ])

    def test_file_limit_uses_normalized_utf8_bytes(self) -> None:
        with patch("backend.wiki.domain.preparation._MAX_STANDARD_TEXT_BYTES", 4):
            document = prepare_document("d0001", SourceInput("规范化.txt", "汉\r\n".encode("utf-8-sig")))
            self.assertEqual(document.text, "汉\n")
            with self.assertRaisesRegex(ValueError, "工具完整读取上限"):
                prepare_document("d0001", SourceInput("过长.txt", "汉字".encode()))
