"""通过小评测包和合成发布库核对逐题预期、异常及 CSV。"""

import csv
import io
import json
import unittest
from contextlib import closing, redirect_stdout
from hashlib import sha256
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from backend.tests.release_fixture import prepare_release
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, SourceInput
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from scripts import bank_evidence_check as check
from scripts.bank_evidence import COLUMNS, question_digest
from scripts.bank_metrics import Row, compute
from scripts.bank_run import _InputDocument, _source_map


def _source(document: str, start: int, end: int, version: str = "V1") -> Row:
    return {"document": document, "version": version, "start": start, "end": end}


def _group(group_id: str, *sources: Row) -> Row:
    return {"id": group_id, "label": f"{group_id} 的说明", "sources": list(sources)}


class EvidenceCheckTest(unittest.TestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(TemporaryDirectory()))
        self.pack = self.root / "评测包"
        self.published = self.root / "发布库"
        self.report = self.root / "结果.csv"
        docs = [SourceInput(f"{doc}_模拟.md", f"# 制度\n制度编号 {doc} | 版本 V1\n第一条\n第二条\n".encode())
                for doc in ("A1", "A2", "A3")]
        (self.pack / "正文").mkdir(parents=True)
        for doc in docs:
            (self.pack / "正文" / doc.display_name).write_bytes(doc.zh_bytes)
        (self.pack / "手册.md").write_text("模拟裁判规则", encoding="utf8")
        with closing(KnowledgeStore(self.published)) as store:
            intake = MaterialIntake(store, {"trial": BuiltinSample("离线合成", tuple(docs))})
            accepted = intake.accept(BuildSelection(True, sample_id="trial"), "离线模拟")
            run = intake.start(accepted.run.run_id)
            store.publish(run.run_id, prepare_release(store.path(run.run_id), run))
            self.version = run.run_id

    def _write_pack(self, evidence: dict[str, Row], decisions: dict[str, tuple[str, str]] | None = None) -> None:
        blind, scores = [], []
        for case, evidence_record in evidence.items():
            question = {"案例编号": case, "测试问题": "如何适用？"}
            blind.append(question)
            scores.append({"案例编号": case, "题库记录": {**question, "预期答案": "参考制度"},
                           "正文核对": [], **evidence_record})
        for name, records in (("题单.jsonl", blind), ("评分包.jsonl", scores)):
            (self.pack / name).write_text("\n".join(json.dumps(row, ensure_ascii=False) for row in records), encoding="utf8")
        spec: Row = {"格式版本": 1, "正文目录": "正文", "盲测问题": "题单.jsonl", "逐题评分包": "评分包.jsonl", "裁判手册": "手册.md"}
        if decisions:
            spec.update(格式版本=2, 必要证据裁定="裁定.tsv")
            with (self.pack / "裁定.tsv").open("w", newline="", encoding="utf8") as target:
                writer = csv.writer(target, delimiter="\t")
                writer.writerow(COLUMNS)
                for card in scores:
                    case = card["案例编号"]
                    writer.writerow([case, question_digest(card["题库记录"]), *decisions[case]])
        spec["文件指纹"] = {file.relative_to(self.pack).as_posix(): sha256(file.read_bytes()).hexdigest()
                       for file in self.pack.rglob("*") if file.is_file() and file.name != "评测包.json"}
        (self.pack / "评测包.json").write_text(json.dumps(spec), encoding="utf8")

    def _cli(self) -> tuple[int, Row, dict[str, dict[str, str]]]:
        argv = ["bank_evidence_check", "--pack", str(self.pack), "--published-data", str(self.published),
                "--output", str(self.report)]
        with patch("sys.argv", argv), redirect_stdout(io.StringIO()) as stdout:
            status = check.main()
        with self.report.open(encoding="utf-8-sig", newline="") as report:
            rows = {row["题号"]: row for row in csv.DictReader(report)}
        return status, json.loads(stdout.getvalue()), rows

    def test_fixture_contrasts_nested_groups_equivalent_sources_and_each_stage(self) -> None:
        self._write_pack({"Q-1": {}, "Q-2": {}}, {
            "Q-1": ("A1:3-4|A2:4 A1:4 A3:4", "三个必要条文"), "Q-2": ("?", "两版答案仍有争议"),
        })
        fingerprint = sha256((self.published / "knowledge.sqlite").read_bytes()).hexdigest()
        status, summary, rows = self._cli()
        self.assertEqual(status, 0)
        self.assertEqual((summary["通过"], summary["待复核"], summary["失败"]), (1, 1, 0))
        self.assertEqual(summary["发布库版本"], self.version)
        self.assertEqual(sha256((self.published / "knowledge.sqlite").read_bytes()).hexdigest(), fingerprint)
        verified = rows["Q-1"]
        self.assertIn("A1（版本 V1，原文第 3–4 行） 或 A2（版本 V1，原文第 4 行）", verified["必要证据组与原文行段"])
        search, read, cite = (dict(line.split("：", 1) for line in verified[column].splitlines())
                              for column in check.STAGES.values())
        for stage in (search, read, cite):
            self.assertEqual(stage["全命中"], "3/3（命中组 G1、G2、G3）")
            self.assertEqual(stage["成功空搜及无阅读引用"], "0/3（命中组 无）")
            self.assertEqual(stage["同一制度非目标行"], "0/3（命中组 无）")
            self.assertEqual(stage["第 1 组第 2 个来源单独命中"], "1/3（命中组 G1）")
            self.assertEqual(stage["重复命中同组"], "2/3（命中组 G1、G2）")
            self.assertEqual(stage["区间差一行"], "0/3（命中组 无）")
            self.assertEqual(stage["相邻区间拼齐"], "2/3（命中组 G1、G2）")
        self.assertEqual([stage["分环节混合命中"] for stage in (search, read, cite)],
                         ["2/3（命中组 G1、G2）", "3/3（命中组 G1、G2、G3）", "2/3（命中组 G2、G3）"])
        self.assertEqual([stage["全部搜读且仅引用首组首条"] for stage in (search, read, cite)],
                         ["3/3（命中组 G1、G2、G3）", "3/3（命中组 G1、G2、G3）", "2/3（命中组 G1、G2）"])
        self.assertEqual(search["直接阅读未搜索"], "未搜索（分母 3）")
        self.assertEqual(search["仅搜索映射缺失"], f"不可算（{check.INCOMPLETE}）（分母 3）")
        for stage in (read, cite):
            self.assertEqual(stage["仅搜索映射缺失"], "3/3（命中组 G1、G2、G3）")
        self.assertEqual(rows["Q-2"]["原因"], "两版答案仍有争议")
        self.assertEqual([rows["Q-2"][column] for column in check.STAGES.values()], ["证据组待复核：不可算（两版答案仍有争议）"] * 3)

    def test_missing_mapping_and_undeclared_evidence_are_reported_as_failures(self) -> None:
        self._write_pack({"Q-3": {}})
        status, summary, rows = self._cli()
        self.assertEqual(status, 1)
        self.assertEqual(summary["失败"], 1)
        self.assertIn("必要证据组数组", rows["Q-3"]["原因"])
        self.report = self.root / "模拟异常结果.csv"
        self._write_pack({"Q-1": {}, "Q-2": {}}, {"Q-1": ("A2:4", "缺少标准行"), "Q-2": ("A3:3", "映射版本错")})

        def corrupt_mapping(root: Path, run_id: str, documents: dict[str, _InputDocument]) -> Row:
            mapping = _source_map(root, run_id, documents)
            by_code = {item["制度编号"]: item for item in mapping.values()}
            by_code["A2"]["标准行到原文的行列映射"] = [[i, 0, 1] for i in range(1, 4)]
            by_code["A3"]["版本"] = "V2"
            return mapping

        with patch.object(check, "_source_map", corrupt_mapping):
            status, summary, rows = self._cli()
        self.assertEqual(status, 1)
        self.assertEqual(summary["失败"], 2)
        self.assertIn("缺少第 4 行的发布库标准行映射", rows["Q-1"]["原因"])
        self.assertIn("与发布版本 V2 不符", rows["Q-2"]["原因"])

    def test_wrong_groups_with_correct_fraction_are_detected(self) -> None:
        self._write_pack({"Q-1": {}}, {"Q-1": ("A1:3-4|A2:4 A1:4 A3:4", "三个必要条文")})

        def replace_group(payload: Row) -> Row:
            result = compute(payload)
            attempt = result["questions"][0]["attempts"][2]
            attempt["metrics"]["cite"]["matched_groups"] = ["G1", "G3"]
            return result

        with patch.object(check, "compute", replace_group):
            status, summary, rows = self._cli()
        self.assertEqual(status, 1)
        self.assertEqual(summary["失败"], 1)
        self.assertIn("预期 2/3（命中组 G2、G3），实测 2/3（命中组 G1、G3）", rows["Q-1"]["原因"])

    def test_wrapped_original_lines_use_all_standard_rows(self) -> None:
        source = {"制度编号": "A1", "版本": "V1", "标准行到原文的行列映射":
                  [[1, 0, 20], [1, 20, 45], [2, 0, 12]], "原文行数": 2}
        loc = check._resolve(_source("A1", 1, 1), check._index_sources({"d0001": source}))
        self.assertEqual((loc.standard_first, loc.standard_last), (1, 2))
        groups = [_group("甲", _source("A1", 1, 2)), _group("乙", _source("A1", 2, 2))]
        result = check._check_question("Q-1", {"必要证据组": groups}, "version", {"d0001": source},
                                       check._index_sources({"d0001": source}))
        self.assertEqual(result["判定"], "通过", result["原因"])
        self.assertIn("区间差一行：0/2（命中组 无）", result["模拟阅读覆盖率"])
