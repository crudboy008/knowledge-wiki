"""离线复算核对同页多来源、断档、替代依据和复测。"""
import unittest
from copy import deepcopy
from typing import Any

from scripts.bank_metrics import Row, compute, metrics, stability


def loc(doc: str, line: int, end: int | None = None) -> dict[str, Any]:
    return {"document": doc, "start": line, "end": end or line}


class CoverageTests(unittest.TestCase):
    def setUp(self) -> None:
        self.groups: list[dict[str, Any]] = [{"id": "苏州", "sources": [loc("A04", 48), loc("替代", 19)]},
                       {"id": "成都", "sources": [loc("A02", 48)]}]
        self.mapping: dict[str, Any] = {"d01": "A04", "d02": "A02"}
        self.pos = [{"编号": key, "资料编号": key, "中文起行": 48, "中文末行": 48} for key in self.mapping]
        self.trace: list[dict[str, Any]] = [
            {"事件": "开始", "案例编号": "BF-012", "执行流编号": "s1"},
            {"事件": "工具", "工具": "search", "成功": True, "命中数": 2,
             "命中": [{"页面": "同一页", "行号": i, "末行": i} for i in (1, 2)],
             "命中证据": [{"资源编号": "同一页", "命中起行": i, "命中末行": i, "证据": [e]}
                        for i, e in enumerate(self.pos, 1)]},
            {"事件": "工具", "工具": "read_lines", "成功": True,
             "实际起行": 1, "实际末行": 2, "正文": ["苏州", "成都"],
             "行段引证": [dict(p, 起行=i, 末行=i) for i, p in enumerate(self.pos, 1)], "原文定位": self.pos},
            {"事件": "终态", "状态": "done", "最终引用编号": ["d01"]},
        ]
        self.attempt: dict[str, Any] = {"number": 1, "trace": self.trace, "trace_status": "complete",
                                        "citations": [dict(loc("A04", 48), cid="d01")], "status": "passed", "score": 93}

    def measure(self) -> dict[str, Any]:
        for i, event in enumerate(self.trace, 1):
            event.update(事件号=i, 追踪号="本次")
        return metrics(self.groups, self.attempt, self.mapping)

    def test_independent_stages_and_no_search(self) -> None:
        result = self.measure()
        self.assertEqual([(v["matched"], v["required"]) for v in result.values()], [(2, 2), (2, 2), (1, 2)])
        self.trace.pop(1)
        self.assertEqual(self.measure()["search"]["status"], "not_searched")

    def test_partial_and_duplicate_and_unchanged_score(self) -> None:
        self.trace[1].update(命中证据=[], 命中数=0, 命中=[])
        self.trace.insert(2, deepcopy(self.trace[2]))
        self.trace[2].update(原文定位=self.pos[:1], 行段引证=self.trace[2]["行段引证"][:1])
        alternative = {"编号": "替代引证", "资料编号": "d-alternative", "中文起行": 19, "中文末行": 19}
        self.mapping["d-alternative"] = "替代"
        self.trace[3].update(原文定位=[alternative], 行段引证=[dict(alternative, 起行=1, 末行=1)])
        self.trace[-1]["最终引用编号"] = ["替代引证"]
        self.attempt["citations"] = [dict(loc("替代", 19), cid="替代引证")]
        self.assertEqual([x["matched"] for x in self.measure().values()], [0, 1, 1])
        question: Row = {"id": "BF-012", "planned_attempts": 3, "attempts": [self.attempt], "evidence_groups": self.groups}
        result = compute({"questions": [question], "source_map": self.mapping})["questions"][0]
        self.assertEqual(result["attempts"][0]["score"], 93)
        self.assertNotIn("metrics", self.attempt)
        self.assertEqual(result["stability"]["status"], "missing")
        question["attempts"].append(dict(self.attempt, number=2))
        with self.assertRaises(ValueError):
            compute({"questions": [question]})

    def test_unavailable_is_not_zero(self) -> None:
        del self.mapping["d02"]
        self.assertEqual(self.measure()["read"]["status"], "unavailable")
        self.trace.pop()
        self.assertIsNone(self.measure()["search"]["matched"])
        self.assertEqual(self.measure()["cite"]["matched"], 1)
        self.attempt["status"] = "system_failure"
        self.assertEqual(self.measure()["cite"]["status"], "not_delivered")
        self.assertIsNone(metrics([], self.attempt, {})["cite"]["required"])

    def test_mismatched_positions_and_truncated_body(self) -> None:
        self.trace[1]["命中"][0]["行号"] = 99
        self.trace[1]["命中"][0]["末行"] = 99
        self.trace[2]["行段引证"][0].update(起行=4, 末行=4)
        self.assertEqual([r["matched"] for r in self.measure().values()], [None, None, 1])
        self.trace[2]["行段引证"][0].update(起行=1, 末行=1)
        self.trace[2]["正文"] = []
        self.assertEqual(self.measure()["read"]["status"], "unavailable")

    def test_map_lines_and_version(self) -> None:
        self.mapping["d01"] = {"制度编号": "A04", "版本": "3", "标准行到原文的行列映射": [[49, 0, 5]] * 48}
        self.assertEqual(self.measure()["read"]["matched"], 1)
        self.groups[0]["sources"][0].update(start=49, end=49, version="3")
        self.assertEqual(self.measure()["read"]["matched"], 2)
        self.assertEqual(self.measure()["cite"]["status"], "unavailable")

    def test_adjacent_and_gap(self) -> None:
        self.groups = [{"id": "同一依据", "sources": [loc("A04", 47, 49)]}]
        self.trace[-1]["最终引用编号"] = ["一", "二"]
        positions = [
            {"编号": cid, "资料编号": "d01", "中文起行": line, "中文末行": line}
            for cid, line in (("一", 47), ("二", 49))
        ]
        self.trace[-1]["最终引用定位"] = positions
        self.attempt["citations"] = [dict(loc("A04", 47), cid="一"), dict(loc("A04", 49), cid="二")]
        self.assertEqual(self.measure()["cite"]["matched"], 0)
        self.attempt["citations"][0]["end"] = 48
        self.assertEqual(self.measure()["cite"]["status"], "unavailable")
        positions[0]["中文末行"] = 48
        self.assertEqual(self.measure()["cite"]["matched"], 1)

    def test_same_number_of_citations_with_a_different_source_or_id_is_unavailable(self) -> None:
        self.trace[-1]["最终引用定位"] = self.pos[:1]
        self.attempt["citations"] = [dict(loc("A02", 48), cid="d01")]
        self.assertEqual(self.measure()["cite"]["status"], "unavailable")
        self.attempt["citations"] = [dict(loc("A04", 48), cid="d02")]
        self.assertEqual(self.measure()["cite"]["status"], "unavailable")
        self.attempt["citations"] = [dict(loc("A04", 48), cid="d01")]
        self.assertEqual(self.measure()["cite"]["matched"], 1)

    def test_corrected_request_counts_real_operations_without_replaying_other_ranges(self) -> None:
        original = self.trace[1]
        refused = {"事件": "工具", "工具": "search", "成功": False}
        replay = dict(original, 重放=True, 命中数=1, 命中证据=[{"证据": [
            {"资料编号": "d01", "中文起行": 48, "中文末行": 48}
        ]}])
        self.trace[1:2] = [refused, dict(original, 命中数=0, 命中证据=[], 命中=[]), replay]
        self.assertEqual(self.measure()["search"]["matched"], 0)
        self.trace.pop(2)
        self.assertEqual(self.measure()["search"]["status"], "unavailable")

    def test_cannot_fill_evidence_gap_with_a_different_version(self) -> None:
        self.groups = [{"id": "整段", "sources": [loc("A04", 47, 48)]}]
        self.trace.clear()
        self.attempt["citations"] = [dict(loc("A04", 47), version="甲"), dict(loc("A04", 48), version="乙")]
        self.assertEqual(self.measure()["cite"]["matched"], 0)
        self.attempt["citations"][1]["version"] = "甲"
        self.assertEqual(self.measure()["cite"]["matched"], 1)

    def test_stability(self) -> None:
        a = {"status": "passed", "conditions": ["甲", "乙"], "conclusion": "可用"}
        self.assertEqual(stability([a], 1)["status"], "not_repeated")
        self.assertEqual(stability([a, dict(a, conditions=["乙", "甲"])], 2)["status"], "stable_pass")
        self.assertEqual(stability([a, dict(a, status="failed")], 2)["status"], "fluctuating")
        for b in [dict(a, conditions=["甲"]), dict(a, conclusion="需核对")]:
            self.assertEqual(stability([a, b], 2)["status"], "fluctuating_review")
        self.assertEqual(stability([dict(a, status="veto")] * 2, 2)["status"], "stable_error")
