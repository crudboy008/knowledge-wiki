"""使用合成交付件验证离线报告适配。"""
from __future__ import annotations

import hashlib
import io
import json
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any, cast

from scripts.prepare_display_report import Row, main, prepare_report

_METRICS = ("知识覆盖率", "知识准确率", "知识召回率", "检索精确率",
            "答案相关性", "答案正确性", "答案完整性", "忠实度")


def _sha(obj: object) -> str:
    raw = json.dumps(obj, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def _fixture() -> dict[str, Any]:
    binding = {"版本编号": "wiki-合成", "评测包指纹": "a" * 64, "黄金清单摘要": "b" * 64,
               "知识库摘要": "c" * 64, "规则摘要": "d" * 64}
    metadata = {"契约版本": "1.0.0", "模板版本": "1.0.0", **binding, "批次编号": "demo",
                "报告名称": "合成测试", "评测集": "合成规则", "数据性质": "模拟", "生成时间": "2026-12-18T09:00:00Z",
                "问答模型": "合成模型", "裁判模型": None, "侧别": "知识库", "计划次数": 1, "计划题数": 2,
                "实际完成次数": 1, "范围说明": "使用合成内容验证单批报告。"}
    points = [{"编号": "K1", "陈述": "限额八十元", "用途": "必要结论", "依据": ["A01:20"]}]
    checks = [{"编号": "B1", "陈述": "直接回答金额", "用途": "行为核对", "依据": ["A01:20"]}]
    first = {"案例编号": "BF-001", "测试问题": "本例的限额？", "问题类型": "基础事实", "预期行为": "直接回答"}
    other = {"案例编号": "BF-002", "测试问题": "另一例的限额？", "问题类型": "缺失资料", "预期行为": "说明缺失"}
    build = {**first, **binding, "知识页数": 1,
             "黄金标准": {**first, "必要知识点": points, "行为检查": checks, "修订参考答案": "八十元"},
             "依据原文": {"A01:20": "限额八十元。"}}
    other_build = {**other, **binding, "知识页数": 1,
                   "黄金标准": {**other, "必要知识点": points, "行为检查": [], "修订参考答案": None},
                   "依据原文": {"A01:20": "限额八十元。"}}
    build["输入摘要"] = _sha(build)
    other_build["输入摘要"] = _sha(other_build)
    answer = {"案例编号": "BF-001", "批次编号": "demo", "重复序号": 1, "轮次": 1, "执行流编号": "flow-1",
              "版本编号": binding["版本编号"], "测试问题": first["测试问题"], "状态": "已回答", "应用终态": "done",
              "回答": "限额八十元。[1]", "应用耗时毫秒": 15, "应用报告词元": 100,
              "引用": [{"cid": "cite-1", "doc_id": "d0001"}],
              "引用原文定位": [{"引用编号": "cite-1", "库内资料编号": "d0001", "制度编号": "A01",
                          "文件名": "制度.txt", "原文行号": [20, 20], "标准行号": [20, 20]}],
              "原始诊断": {"token": "sk-raw-private-diagnostic"}}
    inquiry = {**build, "回答": answer["回答"], "答题状态": answer["状态"], "答卷摘要": _sha(answer),
               "查读状态": "完整", "送达段落": {
                   "P1": {"页面": "示例页", "起行": 2, "末行": 2, "正文": "限额八十元。"},
               }}
    inquiry["输入摘要"] = _sha(inquiry)
    built = {"案例编号": "BF-001", "输入摘要": build["输入摘要"],
             "知识点": {"K1": {"收录": "正确", "已查全库": False, "原因": "",
                             "证据": [{"页面": "示例.md", "行号": 2, "摘录": "限额八十元"}]}}}
    judged = {"案例编号": "BF-001", "输入摘要": inquiry["输入摘要"], "相关段落": ["P1"],
              "读取依据": {"K1": {"P1": "限额八十元"}}, "答中依据": {"K1": ["F1"]},
              "回答事实": [{"陈述": "限额八十元", "回答原句": "限额八十元", "相关": True, "正确": True,
                        "制度依据": ["A01:21"], "支持段落": {"P1": "限额八十元"}, "原因": ""}],
              "行为符合": True, "行为检查": {"B1": True}, "说明": "合成示例"}
    passed = {"状态": "可算", "分子": 1, "分母": 1, "值": 1.0, "原因": ""}
    unknown = {"状态": "不可算", "分子": None, "分母": None, "值": None, "原因": "未留存评测记录"}
    not_applicable = {"状态": "不适用", "分子": 0, "分母": 0, "值": None, "原因": "本题仅核对行为"}
    first_score = {**first, "行为结果": "符合", "答题状态": "已回答", "查读状态": "完整",
                   "指标": {key: dict(passed) for key in _METRICS},
                   "问题": [{"问题": "待人工核对", "位置": "K1", "说明": "补充核对同一条制度证据。",
                           "证据": {"原始明细": "未投影"}}]}
    other_score: Row = {**other, "行为结果": "未评", "答题状态": "缺答卷", "查读状态": "无答卷",
                        "指标": {key: dict(unknown) for key in _METRICS}, "问题": []}
    other_score["指标"]["忠实度"] = not_applicable
    complete_stats = {key: {"逐题均值": 1.0, "可算": 1, "不可算": 0, "不适用": 0, "未计入": []} for key in _METRICS}
    missing_stats = {key: {"逐题均值": None, "可算": 0, "不可算": int(key != "忠实度"), "不适用": int(key == "忠实度"),
                           "未计入": [{"案例编号": "BF-002", "状态": other_score["指标"][key]["状态"],
                                    "原因": other_score["指标"][key]["原因"]}]} for key in _METRICS}
    combined_stats = {key: {**missing_stats[key], "逐题均值": 1.0, "可算": 1} for key in _METRICS}
    summary = {
        **binding, "性质": "离线模拟，非业务实测", "知识页数": 1, "题数": 2, "问题题数": 1, "指标": combined_stats,
        "行为结果": {"符合": 1, "未评": 1}, "按问题统计题数": {"待人工核对": 1},
        "构建裁定摘要": _sha({"BF-001": built}), "问答裁定摘要": _sha({"BF-001": judged}),
        "分题型": {"基础事实": {"题数": 1, "问题题数": 1, "指标": complete_stats, "行为结果": {"符合": 1},
                       "按问题统计题数": {"待人工核对": 1}},
                "缺失资料": {"题数": 1, "问题题数": 0, "指标": missing_stats, "行为结果": {"未评": 1},
                         "按问题统计题数": {}}},
    }
    return dict(summary=summary, scores=[first_score, other_score], build_tasks=[build, other_build],
                inquiry_tasks=[inquiry], build_verdicts=[built], inquiry_verdicts=[judged], answers=[answer],
                display={"元数据": metadata, "逐题": {
                    "BF-001": {"构建任务摘要": build["输入摘要"], "问答任务摘要": inquiry["输入摘要"],
                               "依据原文": {"A01:21": "适用限额为八十元。"}},
                }})


class DisplayReportTest(unittest.TestCase):
    def test_projects_established_data_and_preserves_unknowns(self) -> None:
        fixture = _fixture()
        report = prepare_report(**fixture)
        self.assertEqual(set(report), {"元数据", "构建", "汇总", "逐题"})
        self.assertIsNone(report["构建"]["阶段"])
        first, missing = report["逐题"]
        self.assertEqual((first["案例编号"], missing["案例编号"]), ("BF-001", "BF-002"))
        self.assertEqual(first["实际回答"], "限额八十元。[1]")
        self.assertEqual(first["依据原文"]["A01:20"], {"文档": "A01", "行号": 20, "摘录": "限额八十元。"})
        self.assertEqual(first["依据原文"]["A01:21"]["摘录"], "适用限额为八十元。")
        self.assertEqual(first["引用"][0]["原文行号"], [20, 20])
        self.assertIsNone(first["引用"][0]["原文起列与末列"])
        self.assertEqual(set(first["问题"][0]), {"问题", "位置", "说明"})
        self.assertEqual(set(first["行为检查"][0]), {"编号", "陈述", "依据"})
        self.assertEqual(first["作答尝试"][0]["问答计量"]["耗时毫秒"], 15)
        self.assertIsNone(first["作答尝试"][0]["问答计量"]["请求记录"])
        self.assertIsNone(first["判卷计量"]["耗时毫秒"])
        self.assertNotIn("sk-raw-private-diagnostic", repr(report))
        for key in ("实际回答", "引用", "送达段落", "问答任务摘要", "问答裁定", "构建裁定", "作答尝试", "参考答案"):
            self.assertIsNone(missing[key])
        self.assertEqual(report["汇总"]["指标"], fixture["summary"]["指标"])
        self.assertEqual(report["汇总"]["分题型"], fixture["summary"]["分题型"])

    def test_rejects_different_version_task_answer_and_case_order(self) -> None:
        fixture = _fixture()
        fixture["display"]["元数据"]["版本编号"] = "其他版本"
        with self.assertRaisesRegex(ValueError, "版本或批次"):
            prepare_report(**fixture)
        fixture = _fixture()
        fixture["inquiry_tasks"][0]["输入摘要"] = "a" * 64
        with self.assertRaisesRegex(ValueError, "问答任务输入摘要"):
            prepare_report(**fixture)
        fixture = _fixture()
        fixture["answers"][0]["回答"] = "换成另一份答卷。"
        with self.assertRaisesRegex(ValueError, "答卷摘要"):
            prepare_report(**fixture)
        fixture = _fixture()
        fixture["scores"].reverse()
        with self.assertRaisesRegex(ValueError, "题号或顺序"):
            prepare_report(**fixture)

    def test_preserves_pre_submission_failure_without_fabricating_a_stream(self) -> None:
        fixture = _fixture()
        score = fixture["scores"][1]
        score["答题状态"] = "系统失败"
        fixture["answers"].append({"案例编号": score["案例编号"], "测试问题": score["测试问题"],
                                    "版本编号": fixture["display"]["元数据"]["版本编号"], "状态": "系统失败"})
        failed = prepare_report(**fixture)["逐题"][1]
        self.assertEqual(failed["答题状态"], "系统失败")
        self.assertIsNone(failed["实际回答"])
        self.assertIsNone(failed["问答任务摘要"])
        self.assertIsNone(failed["问答裁定"])
        self.assertIsNone(failed["作答尝试"])

    def test_rejects_measurement_and_summary_mismatch(self) -> None:
        fixture = _fixture()
        fixture["summary"]["分题型"]["基础事实"]["指标"]["知识覆盖率"]["逐题均值"] = 0.5
        with self.assertRaisesRegex(ValueError, "知识覆盖率.*汇总"):
            prepare_report(**fixture)
        fixture = _fixture()
        fixture["scores"][1]["指标"]["知识覆盖率"]["分母"] = 0
        with self.assertRaisesRegex(ValueError, "缺失状态"):
            prepare_report(**fixture)
        fixture = _fixture()
        fixture["display"]["逐题"]["BF-001"]["判卷计量"] = {"耗时毫秒": None, "请求记录": None, "说明": ""}
        with self.assertRaisesRegex(ValueError, "计量缺少说明"):
            prepare_report(**fixture)

    def test_rejects_misbound_verdict_originals_and_private_display(self) -> None:
        fixture = _fixture()
        fixture["inquiry_verdicts"][0]["输入摘要"] = "a" * 64
        fixture["summary"]["问答裁定摘要"] = _sha({"BF-001": fixture["inquiry_verdicts"][0]})
        with self.assertRaisesRegex(ValueError, "裁定与任务摘要"):
            prepare_report(**fixture)
        fixture = _fixture()
        fixture["display"]["逐题"]["BF-001"]["依据原文"]["A01:20"] = "不同制度内容。"
        with self.assertRaisesRegex(ValueError, "同一制度行"):
            prepare_report(**fixture)
        fixture = _fixture()
        fixture["display"]["元数据"]["范围说明"] = "Authorization: Bearer fake-private"
        with self.assertRaisesRegex(ValueError, "凭据"):
            prepare_report(**fixture)

    def test_display_links(self) -> None:
        fixture = _fixture()
        meta = fixture["display"]["元数据"]
        for address in ("127.0.0.1:8080", "https://example.org/?signature=fake", "https://example.org/#%6bey=fake",
                        "https://example.org/?%2573ignature=fake", "C%253A%252Ftmp%252Ftest"):
            meta["范围说明"] = address
            with self.assertRaisesRegex(ValueError, "凭据|内部服务"):
                prepare_report(**fixture)
        meta["范围说明"] = "https://example.org/rules?keyword=test&productCode=123"
        self.assertEqual(prepare_report(**fixture)["元数据"]["范围说明"], meta["范围说明"])

    def test_writes_only_new_output_and_preserves_existing_files(self) -> None:
        files = {"summary": "summary", "scores": "scores", "build-tasks": "build_tasks",
                 "inquiry-tasks": "inquiry_tasks", "build-verdicts": "build_verdicts",
                 "inquiry-verdicts": "inquiry_verdicts", "answers": "answers", "display": "display"}
        fixture = _fixture()
        with TemporaryDirectory() as temp:
            root = Path(temp)
            args: list[str] = []
            originals = {}
            for option, field in files.items():
                value = fixture[field]
                if isinstance(value, list):
                    path = root / f"{option}.jsonl"
                    content = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in value)
                else:
                    path = root / f"{option}.json"
                    content = json.dumps(value, ensure_ascii=False)
                path.write_text(content, encoding="utf-8")
                originals[path] = path.read_bytes()
                args.extend((f"--{option}", str(path)))
            out = root / "new.json"
            args.extend(("--out", str(out)))
            main(args)
            self.assertEqual(cast(Row, json.loads(out.read_text("utf-8")))["元数据"]["实际完成次数"], 1)
            before = out.read_bytes()
            with redirect_stderr(io.StringIO()) as stderr, self.assertRaises(SystemExit):
                main(args)
            self.assertIn("输出文件已存在", stderr.getvalue())
            self.assertEqual(out.read_bytes(), before)
            self.assertEqual({path: path.read_bytes() for path in originals}, originals)
