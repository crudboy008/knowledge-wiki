"""银行评测的离线回归。只使用临时目录、模拟额度和构造的判分对象。"""

import json
import tempfile
from pathlib import Path
from unittest import IsolatedAsyncioTestCase, TestCase
from unittest.mock import patch

import jsonschema
from fastapi.testclient import TestClient

from backend.wiki import main
from backend.wiki.model_route import BANK_MODEL
from backend.wiki.runtime import limits
from backend.wiki.runtime.gateway import ApplicationModel
from backend.wiki.runtime.protocol import ModelRequest, Usage
from scripts import bank_channel as channel, bank_judge as judge


class LimitsTest(IsolatedAsyncioTestCase):
    async def test_subscription_does_not_convert_to_currency(self) -> None:
        with patch.object(limits, "BANK_EVAL", True):
            meter = limits.BuildMeter(limits.BuildLimits())
            for _ in range(12):
                item = meter.reserve(ModelRequest("builder", ()))
                await meter.wait_for_funds(item, None)
                meter.record_send(item)
                meter.settle(item, Usage(900000, 20000, 10000))
                meter.release(item)
            self.assertEqual(meter.requests, 12)
            self.assertEqual(meter.reported, 12 * 920000)
            summary = meter.snapshot()
            self.assertIsNone(summary.cost_limit_micro_cny)
            self.assertIsNone(summary.cost_used_micro_cny)
            self.assertIsNone(summary.cost_reserved_micro_cny)

    def test_no_default_data_or_missing_guard(self) -> None:
        with patch.object(main, "BANK_EVAL", True):
            for guard in (None, ApplicationModel()):
                with self.assertRaises(ValueError):
                    with TestClient(main.create_app(bank_channel=guard)):
                        self.fail("默认库不应启动")


class ChannelTest(TestCase):
    def test_reject_exhausted_window(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            meters = [
                {"name": k, "remaining": v} for k, v in zip(("5 hours", "7 days", "Month"), (100, 0, 65))
            ]
            snap = [{"provider": "opencode-go", "readAt": "离线数据", "windows": meters}]
            with patch.object(channel, "cli", return_value=json.dumps(snap)), self.assertRaises(ValueError):
                channel.quota(Path(tmp))

    def test_reject_provider_fallback(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            file = Path(tmp) / "模拟.json"
            item = {
                "id": "opencode-go",
                "preset": "opencode-go",
                "chat": "https://opencode.ai/inference/go/openai/v1",
                "key": "仅测试",
                "fallback": ["错误渠道"],
            }
            file.write_text(json.dumps({"providers": [item]}), encoding="utf-8")
            with patch.object(channel, "PROVIDER", file), self.assertRaises(ValueError):
                channel.audit_provider()

    def test_check_exact_receipt(self) -> None:
        sample = {
            "provider": "opencode-go",
            "host": "opencode.ai",
            "req": BANK_MODEL,
            "model": channel.SHORT,
            "served": channel.SHORT,
            "effort": "high",
        }
        with patch.object(channel, "MODEL", BANK_MODEL):
            self.assertTrue(channel.routed(sample))
            for field, value in (
                ("swapped", True),
                ("effort", "low"),
                ("served", "other"),
                ("host", "other"),
            ):
                self.assertFalse(channel.routed({**sample, field: value}))


class RulesTest(TestCase):
    def setUp(self) -> None:
        self.answer = {"案例编号": "模拟", "回答": "这是一段模拟回答。"}
        self.row: judge.Obj = {
            "案例编号": "模拟",
            "状态": "已判",
            "命中要点": [],
            "缺漏与错误": [],
            "证据对应": [],
            "否决记录": [],
            **judge.DIMENSIONS,
            "证据支持": 0,
            "原始总分": 80,
            "原始等级": "合格",
            "最终合格": True,
            "简要理由": "模拟",
        }

    def test_zero_evidence(self) -> None:
        judge.validate(self.row, self.answer)
        with self.assertRaises(ValueError):
            judge.validate({**self.row, "核心结论": 20, "证据支持": 20}, self.answer)

    def test_invalid_band(self) -> None:
        with self.assertRaises(jsonschema.ValidationError):
            judge.validate({**self.row, "核心结论": 30}, self.answer)

    def test_veto_and_quote(self) -> None:
        veto = {"触发规则": "模拟", "回答原句": "模拟回答", "正文定位及依据": "测试用例"}
        self.row["否决记录"] = [veto]
        with self.assertRaises(ValueError):
            judge.validate(self.row, self.answer)
        self.row["最终合格"] = False
        judge.validate(self.row, self.answer)
        veto["回答原句"] = "未出现的内容"
        with self.assertRaises(ValueError):
            judge.validate(self.row, self.answer)

    def test_pending(self) -> None:
        self.row["状态"] = "待复核"
        with self.assertRaises(ValueError):
            judge.validate(self.row, self.answer)
        for name in (*judge.DIMENSIONS, "原始总分", "原始等级", "最终合格"):
            self.row[name] = None
        judge.validate(self.row, self.answer)
