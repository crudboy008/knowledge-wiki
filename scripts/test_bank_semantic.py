"""八项语义指标的定向故障与独立小包回归。"""
import hashlib
import tempfile
import unittest
from pathlib import Path

from scripts.bank_evidence import question_digest
from scripts.bank_pack import load_pack
from scripts.bank_semantic import Build, METRICS, Review, Row, evaluate, summarize
from scripts.bank_semantic_eval import execute, read_rows, write
from scripts.bank_semantic_offline import simulate


class MetricsTest(unittest.TestCase):
    def setUp(self) -> None:
        self.gold: Row = {"案例编号": "QA", "测试问题": "付款要求", "问题类型": "自定义",
                          "必要知识点": [{"编号": k, "陈述": k, "用途": "必要结论"} for k in ("a", "b", "c", "d")],
                          "预期行为": "直接回答", "行为检查": []}
        self.task: Row = {"案例编号": "QA", "输入摘要": "hash", "回答": "限额两百元，另开账户。",
                          "答题状态": "已回答", "查读状态": "完整",
                          "送达段落": {"x": {"正文": "限额两百元"}, "y": {"正文": "其他内容"}}}
        self.build = Build.model_validate({"案例编号": "QA", "输入摘要": "hash", "知识点": {
            k: {"收录": state, "已查全库": True, "原因": "模拟偏差",
                "证据": [{"页面": "p", "行号": i, "摘录": k}] if i < 4 else []}
            for i, (k, state) in enumerate(zip("abcd", ["正确", "正确", "错误", "遗漏"]), 1)
        }})
        self.review = Review.model_validate({
            "案例编号": "QA", "输入摘要": "hash", "相关段落": ["x"],
            "读取依据": {"a": {"x": "限额"}, "b": {}, "c": {}, "d": {}},
            "答中依据": {"a": ["F1"], "b": [], "c": [], "d": []},
            "行为符合": True, "行为检查": {}, "说明": "",
            "回答事实": [
                {"陈述": "有限额", "回答原句": "限额", "相关": True, "正确": True,
                 "制度依据": ["A:1"], "支持段落": {"x": "限额"}, "原因": ""},
                {"陈述": "限额两百元", "回答原句": "限额两百元", "相关": True, "正确": False,
                 "制度依据": ["A:1"], "支持段落": {"x": "限额两百元"}, "原因": "错误复述"},
                {"陈述": "另开账户", "回答原句": "另开账户", "相关": False, "正确": False,
                 "制度依据": ["A:1"], "支持段落": {}, "原因": "无关且无据"}]})

    def score(self) -> Row:
        return evaluate(self.gold, {"p": ["a", "b", "c"]}, {"A:1": "限额一百元"},
                        self.task, self.task, self.build, self.review)

    def test_mixed_defects_and_denominators(self) -> None:
        row = self.score()
        self.assertEqual([(m["分子"], m["分母"]) for m in row["指标"].values()],
                         [(3, 4), (2, 3), (1, 2), (1, 2), (2, 3), (1, 3), (1, 4), (2, 3)])
        tags = {x["问题"] for x in row["问题"]}
        self.assertTrue({"检索遗漏", "构建遗漏", "构建错误", "事实错误", "无依据生成", "回答越界"} <= tags)

    def test_no_receipt_only_affects_three_metrics(self) -> None:
        self.task["查读状态"] = "无回执"
        self.review.相关段落 = None
        self.review.读取依据 = dict.fromkeys("abcd")
        for f in self.review.回答事实 or []:
            f.支持段落 = None
        row = self.score()
        self.assertEqual({k for k, m in row["指标"].items() if m["状态"] == "不可算"},
                         {"知识召回率", "检索精确率", "忠实度"})
        self.assertNotIn("检索遗漏", [x["问题"] for x in row["问题"]])
        self.review.答中依据 = {k: [] for k in "abcd"}
        self.review.回答事实 = []
        self.assertEqual(self.score()["指标"]["忠实度"]["状态"], "不适用")
        self.review.回答事实 = None
        self.assertEqual(self.score()["指标"]["忠实度"]["状态"], "不可算")

    def test_unknown_is_not_a_miss(self) -> None:
        first = self.score()
        self.review.读取依据["b"] = None
        self.build.知识点["b"].收录 = "待核"
        second = self.score()
        summary = summarize([first, second])["指标"]["知识召回率"]
        self.assertEqual((summary["逐题均值"], summary["不可算"]), (0.5, 1))
        self.assertEqual(summary["未计入"][0]["原因"], "收录状态待核")

    def test_wrong_or_missing_fact_cannot_count_as_correct(self) -> None:
        self.review.答中依据["a"] = ["F2"]
        with self.assertRaisesRegex(ValueError, "错误或无关"):
            self.score()
        self.review.回答事实 = []
        with self.assertRaises(ValueError):
            self.score()

    def test_bad_evidence(self) -> None:
        for which in ("指纹", "假引", "未查", "假段", "漏点", "矛盾", "假句"):
            self.setUp()
            if which == "指纹":
                self.review.输入摘要 = "其他版本"
            elif which == "假引":
                self.build.知识点["a"].证据[0].摘录 = "别处"
            elif which == "未查":
                self.build.知识点["d"].已查全库 = False
            elif which == "假段":
                self.review.读取依据["a"] = {"y": "限额"}
            elif which == "漏点":
                del self.review.读取依据["b"]
            elif which == "矛盾":
                self.review.读取依据["d"] = {"x": "限额"}
            else:
                assert self.review.回答事实
                self.review.回答事实[0].回答原句 = "不存在"
            with self.subTest(which=which), self.assertRaises(ValueError):
                self.score()

    def test_clarification_or_refusal_with_invented_facts(self) -> None:
        self.review.答中依据.clear()
        self.gold["行为检查"] = [{"编号": "追问", "陈述": "核实用途"}]
        self.review.行为检查 = {"追问": False}
        self.review.说明 = "抢答"
        for p in self.gold["必要知识点"]:
            p["用途"] = "知识依据"
        for act in ("要求补充信息", "拒绝回答"):
            self.gold["预期行为"] = act
            row = self.score()
            self.assertEqual(row["行为结果"], "不符合")
            self.assertEqual(row["指标"]["答案完整性"]["状态"], "不适用")
            self.assertEqual(row["指标"]["答案正确性"]["值"], 1 / 3)
            self.assertEqual(row["指标"]["忠实度"]["值"], 2 / 3)

    def test_no_reads_no_correct_knowledge(self) -> None:
        self.task["送达段落"] = {}
        self.review.相关段落 = []
        self.review.读取依据 = {k: {} for k in "abcd"}
        for f in self.review.回答事实 or []:
            f.支持段落 = {}
            f.原因 = "空上下文"
        self.assertEqual(self.score()["指标"]["知识召回率"]["值"], 0)
        for item in self.build.知识点.values():
            item.收录, item.证据 = "遗漏", []
        row = self.score()["指标"]
        self.assertEqual(row["知识覆盖率"]["值"], 0)
        self.assertEqual(row["忠实度"]["值"], 0)
        for k in ("知识准确率", "知识召回率", "检索精确率"):
            self.assertEqual(row[k]["状态"], "不适用")


def small_pack(root: Path, size: int) -> tuple[Path, str]:
    def sha(p: Path) -> str:
        return hashlib.sha256(p.read_bytes()).hexdigest()

    (root / "正文").mkdir(parents=True)
    write(root / "正文/Z_测试.md", "适用测试规则")
    write(root / "规则.md", "测试规则")
    cards, blind, golds = [], [], []
    for n in range(size):
        question = {"案例编号": f"NEW-{n}", "测试问题": f"问题{n}"}
        blind.append(question)
        record = {**question, "问题类型": "其他", "预期答案": "【预期行为】直接回答\n【标准答案】测试规则"}
        cards.append({"案例编号": question["案例编号"], "题库记录": record, "正文核对": []})
        golds.append({**question, "题目与答案摘要": question_digest(record), "问题类型": "其他",
                      "预期行为": "直接回答", "行为要求": "直接回答", "修订参考答案": "测试规则",
                      "必要知识点": [{"编号": "K1", "陈述": "测试规则", "用途": "必要结论", "依据": ["Z:1"]}],
                      "条件示例": [], "行为检查": []})
    write(root / "题.jsonl", blind)
    write(root / "分.jsonl", cards)
    write(root / "评测包.json", {"格式版本": 1, "正文目录": "正文", "盲测问题": "题.jsonl",
          "逐题评分包": "分.jsonl", "裁判手册": "规则.md",
          "文件指纹": {p.relative_to(root).as_posix(): sha(p) for p in root.rglob("*") if p.is_file()}})
    gold = root / "黄金数据集/测试版"
    gold.mkdir(parents=True)
    write(gold / "标准知识点.jsonl", golds)
    write(gold / "逐题查阅.md", "示例")
    write(gold / "冻结清单.json", {"评测包指纹": load_pack(root).fingerprint, "状态": "已冻结",
          "文件指纹": {p.name: sha(p) for p in gold.iterdir()},
          "统计": {"题数": size, "预期行为": {"直接回答": size}, "题型": {"其他": size},
                  "必要知识点": size, "必要结论": size, "仅核对知识依据": 0,
                  "行为检查": 0, "条件示例": 0, "引用原文行数（去重）": 1}})
    return gold, sha(gold / "冻结清单.json")


class PackageTest(unittest.TestCase):
    def test_different_pack_sizes_and_build_reuse(self) -> None:
        for size in (1, 7):
            with self.subTest(size=size), tempfile.TemporaryDirectory() as d:
                root = Path(d)
                gold, sha = small_pack(root / "题包", size)
                trial = root / "模拟"
                summary = simulate(gold, sha, trial)
                self.assertEqual(list(summary["指标"]), list(METRICS))
                self.assertEqual(summary["题数"], size)
                self.assertEqual(summary["指标"]["检索精确率"]["逐题均值"], 0.5)
                wiki = trial / "模拟轮次/data/runs/模拟-隔离库/wiki"
                builds = trial / "模拟构建裁定.jsonl"
                summary = execute(gold, sha, wiki, None, root / "构建", builds, mock=True)
                self.assertEqual(summary["指标"]["知识准确率"]["可算"], size)
                self.assertEqual(summary["指标"]["忠实度"]["不可算"], size)
                with self.assertRaisesRegex(ValueError, "模拟"):
                    execute(gold, sha, wiki, None, root / "错误", builds)
                with self.assertRaisesRegex(ValueError, "指纹"):
                    execute(gold, "错", wiki, None, root / "错误", builds, mock=True)
                write(root / "重复.jsonl", [{"案例编号": "a"}]*2)
                with self.assertRaisesRegex(ValueError, "重复"):
                    read_rows(root / "重复.jsonl", {"a"})
                write(wiki / "new.md", "新版本")
                with self.assertRaisesRegex(ValueError, "摘要"):
                    execute(gold, sha, wiki, None, root / "错误", builds, mock=True)


if __name__ == "__main__":
    unittest.main()
