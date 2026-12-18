"""复核第二版的跨题复用、旧编号覆盖和题内防重，所有故障仅注入临时副本。"""
import hashlib
import json
import tempfile
import unittest
from pathlib import Path

from scripts.check_bank_gold import verify_rules


class GoldRulesTest(unittest.TestCase):
    def setUp(self) -> None:
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.folder = Path(tmp.name) / "新"
        self.folder.mkdir()
        source = self.folder.parent / "旧"
        source.mkdir()
        self.records = [
            {"案例编号": case, "必要知识点": [
                {"编号": f"K{i}", "用途": "必要结论", "依据": [f"A:{i}"]} for i in (1, 2)
            ]} for case in ("甲", "乙")
        ]
        old = source / "标准知识点.jsonl"
        old.write_text("".join(json.dumps(r) + "\n" for r in self.records), encoding="utf8")
        self.freeze = {"源版本": "旧", "源知识点指纹": hashlib.sha256(old.read_bytes()).hexdigest(),
                       "文件指纹": {}, "统计": {"共享规则总数": 2, "跨题复用规则数": 2}}
        self.rules = [
            {"规则编号": f"R{i}", "适用对象": "账户", "适用条件": "支付", "判断项": item,
             "标准值": "限额", "引用题数": 2, "依据": [f"A:{i}"]}
            for i, item in enumerate(("单笔", "日累计"), 1)
        ]
        self.mapping = [
            {"案例编号": case, "映射": [
                {"编号": f"K{i}", "规则编号": f"R{i}", "源编号": [f"K{i}"]} for i in (1, 2)
            ]} for case in ("甲", "乙")
        ]

    def check(self) -> None:
        for name, items in [("业务规则.jsonl", self.rules), ("逐题映射.jsonl", self.mapping),
                            ("规则与变更说明.md", [])]:
            data = "".join(json.dumps(item) + "\n" for item in items).encode()
            (self.folder / name).write_bytes(data)
            self.freeze["文件指纹"][name] = hashlib.sha256(data).hexdigest()
        verify_rules(self.folder, self.freeze, self.records)

    def test_reuse_across_cases(self) -> None:
        self.check()

    def test_same_rule_twice_in_case(self) -> None:
        self.mapping[0]["映射"][1]["规则编号"] = "R1"
        with self.assertRaisesRegex(ValueError, "题内规则重复"):
            self.check()

    def test_same_key_under_another_id(self) -> None:
        self.rules[1]["判断项"] = "单笔"
        with self.assertRaisesRegex(ValueError, "业务键重复"):
            self.check()

    def test_missing_source(self) -> None:
        self.mapping[0]["映射"][1]["源编号"] = ["K1"]
        with self.assertRaisesRegex(ValueError, "未归入规则"):
            self.check()

    def test_knowledge_only_cannot_be_promoted(self) -> None:
        self.records[0]["必要知识点"][0]["用途"] = "知识依据"
        with self.assertRaisesRegex(ValueError, "计分用途错误"):
            self.check()

    def test_bad_location(self) -> None:
        self.rules[0]["依据"] = ["A:3"]
        with self.assertRaisesRegex(ValueError, "依据不符"):
            self.check()
