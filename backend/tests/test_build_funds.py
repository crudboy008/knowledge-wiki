"""在临时目录验证累计费用及跨连接发送边界。"""

import sqlite3
import tempfile
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from pathlib import Path
from threading import Barrier

from backend.wiki.runtime.build_funds import BUILD_COST_LIMIT_MICRO_CNY, BuildFunds, BuildFundsError, FundsBalance
from backend.wiki.runtime.limits import BuildLimitReached, BuildLimits, BuildMeter
from backend.wiki.runtime.protocol import ModelRequest, Usage


class BuildFundsTests(unittest.TestCase):
    def test_initial_history_is_recorded_once_and_in_flight_charge_survives_restart(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "账本.sqlite"
            first = BuildFunds(database, initial_micro_cny=913_236)
            self.assertEqual(first.balance(), FundsBalance(913_236, 0))
            self.assertTrue(first.reserve("发送后退出", 300_000, 524_288))
            reopened = BuildFunds(database, initial_micro_cny=1)
            self.assertEqual(reopened.balance(), FundsBalance(913_236, 824_288))
            self.assertTrue(reopened.reserve("第二次发送", 1, 2))
            self.assertEqual(first.balance(), FundsBalance(913_236, 824_291))

    def test_partial_and_complete_settlement_are_idempotent_and_release_only_reported_lines(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "账本.sqlite"
            first = BuildFunds(database, initial_micro_cny=50)
            self.assertTrue(first.reserve("已发送", 400, 800))
            self.assertEqual(first.settle("已发送", 200, None), FundsBalance(250, 800))
            reopened = BuildFunds(database)
            self.assertEqual(reopened.settle("已发送", 200, None), FundsBalance(250, 800))
            self.assertEqual(first.settle("已发送", None, 0), FundsBalance(250, 0))
            self.assertEqual(reopened.settle("已发送", 300, 300), FundsBalance(250, 0))
            with self.assertRaises(BuildFundsError):
                first.settle("未发送", None, 100)
            self.assertEqual(first.balance(), FundsBalance(250, 0))

    def test_competing_connections_cannot_spend_same_balance(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "账本.sqlite"
            before = BUILD_COST_LIMIT_MICRO_CNY - 600_000
            BuildFunds(database, initial_micro_cny=before)
            ready = Barrier(4)

            def reserve(index: int) -> bool:
                funds = BuildFunds(database)
                ready.wait(timeout=5)
                return funds.reserve(str(index), 60_000, 524_288)

            with ThreadPoolExecutor(max_workers=4) as pool:
                self.assertEqual(sum(pool.map(reserve, range(4))), 1)
            self.assertEqual(BuildFunds(database).balance(), FundsBalance(before, 584_288))

    def test_existing_invalid_and_unknown_database_are_left_untouched(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "账本.sqlite"
            for data in (b"", b"invalid ledger"):
                with self.subTest(data=data):
                    database.write_bytes(data)
                    with self.assertRaises(BuildFundsError):
                        BuildFunds(database, initial_micro_cny=100)
                    self.assertEqual(database.read_bytes(), data)
            database.unlink()
            with closing(sqlite3.connect(database)) as connection, connection:
                connection.execute("CREATE TABLE unrelated (value INTEGER)")
                connection.execute("INSERT INTO unrelated VALUES (123)")
            with self.assertRaises(BuildFundsError):
                BuildFunds(database)
            with closing(sqlite3.connect(database)) as connection:
                self.assertEqual(connection.execute("SELECT value FROM unrelated").fetchall(), [(123,)])
                self.assertEqual(connection.execute("PRAGMA user_version").fetchone(), (0,))

    def test_ledger_missing_after_open_is_not_recreated_during_use(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "账本.sqlite"
            funds = BuildFunds(database)
            database.unlink()
            meter = BuildMeter(BuildLimits(), funds=funds)
            request = meter.reserve(ModelRequest("builder", ()))
            with self.assertRaisesRegex(BuildLimitReached, "构建费用账本不可用"):
                meter.record_send(request)
            self.assertIsNone(meter.snapshot().cost_used_micro_cny)
            self.assertFalse(database.exists())

    def test_actual_receipt_above_reservation_is_kept_and_blocks_further_sends(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            database = Path(directory) / "账本.sqlite"
            estimated = 1_000_000 * 2 + 65_536 * 8
            before = BUILD_COST_LIMIT_MICRO_CNY - estimated
            funds = BuildFunds(database, initial_micro_cny=before)
            meter = BuildMeter(BuildLimits(), funds=funds)
            reservation = meter.reserve(ModelRequest("builder", ()))
            meter.record_send(reservation)
            meter.settle(reservation, Usage(reservation.input_tokens, 65_537, 65_000))
            with self.assertRaisesRegex(BuildLimitReached, "累计构建费用预算不足"):
                meter.checkpoint()
            self.assertEqual(BuildFunds(database).balance(), FundsBalance(BUILD_COST_LIMIT_MICRO_CNY + 8, 0))

    def test_meter_applies_partial_receipt_only_once_and_keeps_reasoning_inside_output(self) -> None:
        meter = BuildMeter(BuildLimits())
        reservation = meter.reserve(ModelRequest("builder", ()))
        meter.record_send(reservation)
        meter.settle(reservation, Usage(input_tokens=10, reasoning_tokens=5))
        meter.settle(reservation, Usage(input_tokens=10, reasoning_tokens=5))
        meter.settle(reservation, Usage(input_tokens=11, output_tokens=20, reasoning_tokens=8))
        usage = meter.snapshot()
        role = usage.roles[0]
        self.assertEqual((role.input_tokens, role.output_tokens, role.reasoning_tokens), (10, 20, 5))
        self.assertEqual((role.requests, role.reported_requests, role.estimated_tokens), (1, 1, 0))
        self.assertEqual((usage.cost_used_micro_cny, usage.cost_reserved_micro_cny), (180, 0))
