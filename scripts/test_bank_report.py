"""核对银行制度评测报告的多段来源、发布状态及已报告用量。"""

import json
import tempfile
import unittest
from contextlib import redirect_stdout
from io import StringIO
from pathlib import Path

from backend.wiki.model_route import BANK_MODEL
from scripts import bank_report
from scripts.bank_judge import DIMENSIONS, Obj, digest, rows, write
from scripts.bank_report import PACK, SCORE


_VERSION = "r-offline"
_START = "2026-12-16T03:00:00+08:00"
_END = "2026-12-16T03:01:00+08:00"


def _jsonl(path: Path, values: list[Obj]) -> None:
    path.write_text("".join(json.dumps(row, ensure_ascii=False) + "\n" for row in values), "utf8")


def _request(number: str, case: str | None = None) -> Obj:
    return {"时间": _START, "编号": number, "角色": "analyst" if case else "analyzer",
            "请求模型": BANK_MODEL, "请求档位": "high", "题号": case}


def _proxy(route_id: int, status: int) -> Obj:
    target = BANK_MODEL
    return {
        "route_id": route_id, "status": status, "provider": "opencode-go", "host": "opencode.ai",
        "req": target, "model": target.split("/")[1], "served": target, "effort": "high", "cache_read": 0, "ms": 300,
    }


def _receipt(request: Obj, route_id: int) -> Obj:
    return {**request, "时间": _END, "代理": _proxy(route_id, 200), "输入": 190, "输出": 23, "推理": 3}


def _segment(path: Path, state: str, covered: int, version: str = _VERSION) -> None:
    package = path / "data" / "runs" / version
    package.mkdir(parents=True)
    write(path / "构建状态.json", {"run_id": version, "status": state, "created_at": _START, "finished_at": _END})
    failures = {"failed": ["离线首段失败"], "incomplete": ["离线整理未通过"]}
    write(package / "report.json", {"expected": 14, "covered": covered, "failures": failures.get(state, [])})
    write(package / "batches.json", {"batches": [{}, {}]})
    if state == "ready":
        write(package / "pages.json", {"pages": [{}]})


class BankReportTest(unittest.TestCase):
    def setUp(self) -> None:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.root = Path(directory.name) / "首轮"
        self.resumed = self.root / "核查接续"
        _segment(self.root, "failed", 0)
        requests = [_request(number) for number in ("first", "broken", "local")]
        _jsonl(self.root / "模型请求.jsonl", requests)
        _jsonl(self.root / "模型回执.jsonl", [_receipt(requests[0], 3)])
        write(self.root / "中断核对.json", {"提交": 3, "完整回执": 1, "代理本地拒绝": 1, "上游中断": 1})

    def _run(self) -> Obj:
        with redirect_stdout(StringIO()):
            bank_report.main(self.root)
        return bank_report._optional(self.root / "评测统计.json")

    def test_unpublished_initial_run_retains_failure_and_pending_questions(self) -> None:
        result = self._run()
        self.assertFalse(result["已发布"])
        self.assertEqual(result["构建分段"]["首段"]["失败原因"], ["离线首段失败"])
        self.assertEqual(result["全体"]["待处理"], 81)
        self.assertEqual(result["用量"]["应用累计"]["未核对提交"], 0)
        self.assertIsNone(result["订阅末次采样"])

    def _frozen_answer(self, segment: Path) -> Path:
        answers = rows(PACK / "盲测问题.jsonl")
        answer_file = segment / "问答结果.jsonl"
        source_file = segment / "来源映射.json"
        for a in answers:
            a.update({"状态": "未执行", "版本编号": _VERSION})
            if a["案例编号"] == "BF-001":
                a.update({"状态": "已回答", "回答": "离线实际回答", "会话编号": "temporary",
                          "提问尝试时间": _START, "记录时间": _END})
        _jsonl(answer_file, answers)
        write(source_file, {"版本编号": _VERSION, "资料": {}})
        pack_file = SCORE / "02-逐题评分包.jsonl"
        pack = next(p for p in rows(pack_file) if p["案例编号"] == "BF-001")
        judge = segment / "独立判卷"
        group = judge / pack["建议组别"]
        group.mkdir(parents=True)
        freeze = (answer_file, source_file, pack_file, SCORE / "00-裁判手册.md",
                  Path(bank_report.__file__).with_name("bank_judge.py"))
        write(judge / "判前冻结.json", {path.name: digest(path) for path in freeze})
        write(group / "BF-001.json", {
            "案例编号": "BF-001", "核验": "通过",
            "裁判判定": {
                **pack["空白输出"], **DIMENSIONS, "案例编号": "BF-001", "状态": "已判",
                "原始总分": 100, "原始等级": "优秀", "最终合格": True, "简要理由": "离线判卷示例。",
            },
            "计量": {"启动": _START, "结束": _END, "用量": {"inputTokens": 240, "outputTokens": 33}},
        })
        (group / "BF-001.已送").touch()
        return source_file

    def test_published_continuation_uses_its_verified_answers_and_scores(self) -> None:
        _segment(self.resumed, "ready", 14)
        write(self.resumed / "接续记录.json", {"开始时间": _START, "结束时间": _END})
        requests = [_request("resumed"), _request("answer", "BF-001"), _request("second-local"),
                    _request("second-broken"), _request("unmatched")]
        _jsonl(self.resumed / "模型请求.jsonl", requests)
        _jsonl(self.resumed / "模型回执.jsonl", [_receipt(requests[0], 7), _receipt(requests[1], 8)])
        _jsonl(self.resumed / "代理本地拒绝.jsonl", [{"route_id": 9, "原因": "离线本地拒绝"}])
        _jsonl(self.resumed / "代理失败.jsonl", [_proxy(9, 499), _proxy(10, 499)])
        probe = self.root.parent / "合成预检-离线"
        probe.mkdir()
        _jsonl(probe / "模型请求.jsonl", [_request("probe")])
        _jsonl(probe / "模型回执.jsonl", [_receipt(_request("probe"), 11)])
        source_file = self._frozen_answer(self.resumed)
        result = self._run()
        self.assertTrue(result["已发布"])
        self.assertEqual(result["构建分段"]["首段"]["终态"], "failed")
        self.assertEqual(result["构建分段"]["核查接续"]["已核查片段"], 14)
        self.assertEqual(result["用量"]["构建"]["墙钟秒"], 120.0)
        self.assertEqual(result["用量"]["合成预检"]["请求"], 1)
        cumulative = result["用量"]["应用累计"]
        self.assertEqual(cumulative["请求"], 8)
        self.assertEqual(cumulative["完整回执"], 3)
        self.assertEqual(cumulative["代理本地拒绝"], 2)
        self.assertEqual(cumulative["上游中断"], 2)
        self.assertEqual(cumulative["未核对提交"], 1)
        self.assertEqual(cumulative["输入"], 570)
        self.assertEqual(result["全体"]["合格"], 1)
        self.assertEqual(result["用量"]["判卷"]["完整回执"], 1)
        self.assertTrue(result["核验"]["冻结输入复核"])
        self.assertEqual(result["问答结果目录"], "核查接续")
        self.assertFalse((self.resumed / "评测统计.json").exists())
        self.assertTrue((self.root / "银行制度评测报告.html").exists())
        source_file.write_text("{}", "utf8")
        with self.assertRaisesRegex(ValueError, "判卷后输入发生变化"):
            self._run()

    def test_continuation_refuses_an_unrelated_build_identifier(self) -> None:
        _segment(self.resumed, "incomplete", 14)
        _segment(self.root / "整理接续", "ready", 14, "r-different")
        with self.assertRaisesRegex(ValueError, "与原构建编号不同"):
            self._run()

    def test_three_segments_keep_failure_and_use_latest_publication_and_freeze(self) -> None:
        _segment(self.resumed, "incomplete", 14)
        write(self.resumed / "接续记录.json", {"开始时间": _START, "结束时间": _END})
        verification, blocked = _request("verification"), _request("blocked")
        _jsonl(self.resumed / "模型请求.jsonl", [verification, blocked])
        _jsonl(self.resumed / "模型回执.jsonl", [_receipt(verification, 5)])
        _jsonl(self.resumed / "代理本地拒绝.jsonl", [{"route_id": 6, "原因": "离线本地拒绝"}])
        final = self.root / "整理接续"
        final.mkdir()
        pending = self._run()
        self.assertFalse(pending["已发布"])
        self.assertEqual(pending["构建分段"]["核查接续"]["失败原因"], ["离线整理未通过"])
        self.assertEqual(pending["构建分段"]["核查接续"]["已核查片段"], 14)
        self.assertEqual(pending["全体"]["待处理"], 81)

        _segment(final, "ready", 14)
        write(final / "接续记录.json", {"开始时间": _START, "结束时间": _END})
        merge, answer = _request("merge"), _request("answer", "BF-001")
        _jsonl(final / "模型请求.jsonl", [merge, answer])
        _jsonl(final / "模型回执.jsonl", [_receipt(merge, 7), _receipt(answer, 8)])
        self._frozen_answer(final)
        result = self._run()
        stages = result["构建分段"]
        self.assertEqual([(name, stage["终态"]) for name, stage in stages.items()],
                         [("首段", "failed"), ("核查接续", "incomplete"), ("整理接续", "ready")])
        self.assertEqual(stages["核查接续"]["失败原因"], ["离线整理未通过"])
        self.assertEqual(result["问答结果目录"], "整理接续")
        self.assertEqual(result["全体"]["合格"], 1)
        self.assertEqual(result["用量"]["构建"]["墙钟秒"], 180.0)
        self.assertEqual(result["用量分段"]["核查接续"]["构建"]["首末请求或回执跨度秒"], 60.0)
        self.assertEqual(result["用量分段"]["整理接续"]["问答"]["完整回执"], 1)
        cumulative = result["用量"]["应用累计"]
        self.assertEqual([cumulative[k] for k in ("请求", "完整回执", "代理本地拒绝", "上游中断")], [7, 4, 2, 1])
        self.assertFalse((final / "评测统计.json").exists())


if __name__ == "__main__":
    unittest.main()
