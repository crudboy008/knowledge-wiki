"""验证专用网页在审计文件被 Windows 只读枚举时仍然保存逐笔证据。"""
from __future__ import annotations

import asyncio
import ctypes
import json
import os
import sys
import tempfile
import unittest
from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from ctypes import wintypes
from pathlib import Path
from typing import Any, BinaryIO
from unittest.mock import patch

import httpx

from backend.tests.test_private_web import _record, _response
from backend.wiki.infrastructure.audit_append import append_audit_line, read_audit_lines
from backend.wiki.infrastructure import dispatch_proof
from backend.wiki.infrastructure.dispatch_proof import _terminal_proof
from backend.wiki.runtime.archive import ArchiveFailure
from backend.wiki.runtime.files import RuntimeContext
from backend.wiki.runtime.knowledge_files import open_verified
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import RejectedModelReply, RuntimeFailure
from scripts import bank_channel as bank
from scripts import build_cache_report
from scripts.build_cache_report import report


@contextmanager
def _deny_write(path: Path) -> Iterator[None]:
    """打开与默认 File.ReadLines 相同的共享方式，只允许其他句柄读取。"""
    path.touch()
    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                  wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    kernel.CreateFileW.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle.restype = wintypes.BOOL
    handle = kernel.CreateFileW(str(path), 0x80000000, 1, None, 3, 0x80, None)
    if handle == ctypes.c_void_p(-1).value:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        yield
    finally:
        if not kernel.CloseHandle(handle):
            raise ctypes.WinError(ctypes.get_last_error())


class AuditSharingTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.log = self.root / "合成代理.jsonl"
        self.log.touch()
        self.audit = self.root / "审计"
        self.audit.mkdir()
        self.enterContext(patch.object(bank, "LOG", self.log))
        self.enterContext(patch.object(bank, "audit_provider", return_value=b"synthetic-provider"))
        self.model = bank.PrivateWebChannel(self.audit)

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 文件共享语义")
    async def test_locked_request_and_receipt_are_counted_once(self) -> None:
        sent: list[httpx.Request] = []

        async def send(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            _record(self.log, request, 1)
            return _response(1)

        self.model._transport = httpx.MockTransport(send)
        requested, received = self.audit / "模型请求.jsonl", self.audit / "模型回执.jsonl"
        with _deny_write(requested), _deny_write(received):
            with self.assertRaises(PermissionError):
                bank.append(received, {"测试": "读锁确实禁止原追加"})
            result = await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True),
                                                         system="合成", task="回执锁定期间交付")
            self.assertEqual(result.text, "合成回复")
            self.assertEqual(len(sent), 1)
            stats = report(self.audit)
            self.assertEqual((stats["请求"], stats["未配齐终态"]), (1, 0))
            self.assertEqual(stats["阶段"]["builder"]["合计"]["成功回执"], 1)
            self.assertEqual(requested.read_bytes() + received.read_bytes(), b"")
        self.assertFalse(self.model.stop_file.exists())

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 文件共享语义")
    async def test_late_terminal_is_read_under_persistent_lock_and_conflict_blocks(self) -> None:
        sent: list[httpx.Request] = []

        async def send(request: httpx.Request) -> httpx.Response:
            sent.append(request)
            _record(self.log, request, 37, interrupted=True)
            raise httpx.ReadError("合成中断")

        self.model._transport = httpx.MockTransport(send)
        terminal = self.audit / "代理终态.jsonl"
        with _deny_write(terminal), patch.object(bank, "RECEIPT_POLL_INTERVAL", 0.01):
            with self.assertRaises(RuntimeFailure):
                await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True),
                                                     system="合成", task="迟到终态")
            self.assertEqual(len(sent), 1)
            request, = (self.audit / "模型请求.jsonl").read_bytes().splitlines()
            key = json.loads(request)["编号"]
            entered = {"占位": ("builder", key)}
            self.assertIsNone(_terminal_proof(self.root, self.audit, {"占位"}, entered, live=True))
            _record(self.log, sent[0], 37)
            for _ in range(50):
                if not self.model.request_slots.held:
                    break
                await asyncio.sleep(0.02)
            self.assertFalse(self.model.request_slots.held)
            self.assertEqual(report(self.audit)["代理终态"], 1)
            self.assertIsNotNone(_terminal_proof(self.root, self.audit, {"占位"}, entered, live=True))
            conflict = self.audit / "代理冲突.jsonl"
            with _deny_write(conflict):
                self.model._append_audit("代理冲突.jsonl", {"编号": key})
                self.assertIsNone(_terminal_proof(self.root, self.audit, {"占位"}, entered, live=True))
                with self.assertRaises(ValueError):
                    report(self.audit)
        self.assertEqual(len(sent), 1)
        self.assertFalse(self.model.stop_file.exists())

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 文件共享语义")
    def test_concurrent_locked_writes_keep_all_distinct_records(self) -> None:
        path = self.audit / "合成.jsonl"
        with _deny_write(path), ThreadPoolExecutor(max_workers=8) as pool:
            self.assertEqual(list(pool.map(
                lambda number: self.model._append_audit(path.name, {"编号": number}), range(40),
            )), [None] * 40)
            self.assertCountEqual((json.loads(line)["编号"] for line in read_audit_lines(path)), range(40))
        self.assertEqual(path.read_bytes(), b"")

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 文件共享语义")
    async def test_locked_rejected_reply_saves_verified_cost_without_delivery(self) -> None:
        sent = 0

        async def send(request: httpx.Request) -> httpx.Response:
            nonlocal sent
            sent += 1
            _record(self.log, request, 2)
            content = _response(2).content.replace(b'"finish_reason": "stop"', b'"finish_reason": "length"')
            return httpx.Response(200, content=content)

        self.model._transport = httpx.MockTransport(send)
        receipt = self.audit / "模型回执.jsonl"
        with _deny_write(receipt):
            with self.assertRaises(RejectedModelReply) as rejected:
                await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True),
                                                     system="合成", task="模型输出截断")
            self.assertEqual(rejected.exception.reason, "length")
            raw, = read_audit_lines(receipt)
            self.assertIs(json.loads(raw)["已核实终态"], True)
            stats = report(self.audit)
            self.assertEqual((stats["请求"], stats["未配齐终态"], stats["模型拒收"]), (1, 0, 1))
            self.assertEqual(stats["阶段"]["builder"]["合计"]["未交付代理输入"], 8)
        self.assertEqual(sent, 1)

    async def test_non_sharing_request_open_error_stops_before_transport(self) -> None:
        requested = self.audit / "模型请求.jsonl"
        requested.mkdir()
        sent = 0

        async def send(_: httpx.Request) -> httpx.Response:
            nonlocal sent
            sent += 1
            return _response(3)

        self.model._transport = httpx.MockTransport(send)
        with self.assertRaises(ArchiveFailure) as stopped:
            await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True),
                                                 system="合成", task="本机审计目录错误")
        self.assertIn("构建过程记录未能完整保存", str(stopped.exception))
        self.assertEqual(sent, 0)
        self.assertFalse(requested.with_name(requested.name + ".补记").exists())
        self.assertEqual(json.loads(self.model.stop_file.read_bytes())["原因"], "本机渠道审计未能完整保存")

    async def test_receipt_short_write_never_replays_on_disk_or_transport(self) -> None:
        sent = 0
        real_write = os.write

        def partial_write(fd: int, line: bytes) -> int:
            if "已核实终态".encode("utf-8") in line:
                return real_write(fd, line[:len(line) // 2])
            return real_write(fd, line)

        async def send(request: httpx.Request) -> httpx.Response:
            nonlocal sent
            sent += 1
            _record(self.log, request, 3)
            return _response(3)

        self.model._transport = httpx.MockTransport(send)
        with patch("backend.wiki.infrastructure.audit_append.os.write", side_effect=partial_write):
            with self.assertRaises(ArchiveFailure):
                await ToolLoop(self.model).generate(RuntimeContext("builder", "v1", True),
                                                     system="合成", task="本机回执部分写入")
        self.assertEqual(sent, 1)
        receipt = self.audit / "模型回执.jsonl"
        self.assertTrue(receipt.read_bytes())
        self.assertFalse(receipt.with_name(receipt.name + ".补记").exists())
        with self.assertRaises(ValueError):
            report(self.audit)

    @unittest.skipUnless(sys.platform == "win32", "需要 Windows 文件共享语义")
    def test_report_deduplicates_exact_records_and_rejects_conflicting_metadata(self) -> None:
        request = self.audit / "模型请求.jsonl"
        receipt = self.audit / "模型回执.jsonl"
        bank.append(request, {"角色": "resolver", "编号": "样本", "轮次": 2})
        bank.append(receipt, {"角色": "resolver", "编号": "样本", "轮次": 2,
                              "代理": {"route_id": 11, "cache_read": 4}, "输入": 8})
        request_row, receipt_row = request.read_bytes(), receipt.read_bytes()
        with _deny_write(request), _deny_write(receipt):
            append_audit_line(request, request_row)
            append_audit_line(receipt, receipt_row)
            stats = report(self.audit)
            self.assertEqual(stats["请求"], 1)
            self.assertEqual(stats["阶段"]["resolver"]["合计"]["成功回执"], 1)
            self.assertEqual(stats["阶段"]["resolver"]["合计"]["缓存读取"], 4)
            changed = {**json.loads(receipt_row), "输入": 9}
            append_audit_line(receipt, json.dumps(changed).encode("ascii") + b"\n")
            with self.assertRaisesRegex(ValueError, "回执相互矛盾"):
                report(self.audit)

    def test_reader_ignores_unpublished_file_and_rejects_linked_part(self) -> None:
        audit = self.audit / "代理终态.jsonl"
        parts = audit.with_name(audit.name + ".补记")
        parts.mkdir()
        (parts / "审计-abcdefgh.tmp").write_bytes(b"partially written")
        self.assertEqual(list(read_audit_lines(audit)), [])
        external = self.root / "外部合成文件"
        external.write_bytes(b'{"test": 1}\n')
        os.link(external, parts / "审计-abcdefgh.jsonl")
        with self.assertRaises(RuntimeFailure) as forbidden:
            list(read_audit_lines(audit))
        self.assertEqual(forbidden.exception.code, "FORBIDDEN")

    def test_report_reads_new_request_after_its_terminal_snapshot(self) -> None:
        real_read = build_cache_report._read
        request = self.audit / "模型请求.jsonl"
        receipt = self.audit / "模型回执.jsonl"

        def arriving(path: Path) -> Iterator[dict[str, Any]]:
            if path == receipt and not request.exists():
                bank.append(request, {"角色": "resolver", "编号": "新请求", "轮次": 2})
                bank.append(receipt, {"角色": "resolver", "编号": "新请求", "轮次": 2,
                                      "代理": {"route_id": 24, "cache_read": 4}, "输入": 8})
            yield from real_read(path)

        with patch.object(build_cache_report, "_read", side_effect=arriving):
            stats = report(self.audit)
        self.assertEqual((stats["请求"], stats["未配齐终态"]), (1, 0))
        self.assertEqual(stats["阶段"]["resolver"]["合计"]["成功回执"], 1)

    def test_report_rejects_a_real_orphan_receipt(self) -> None:
        bank.append(self.audit / "模型回执.jsonl", {"角色": "resolver", "编号": "孤立回执",
                                                   "代理": {"route_id": 24}, "输入": 8})
        with self.assertRaisesRegex(ValueError, "回执缺少发送记录"):
            report(self.audit)

    def test_terminal_proof_rejects_conflict_arriving_during_archive_read(self) -> None:
        archive = self.root / "records" / "restricted.jsonl"
        archive.parent.mkdir()
        archive.touch()
        conflict = self.audit / "代理冲突.jsonl"
        terminal = self.audit / "代理终态.jsonl"
        key = "0123456789abcdef0123456789abcdef"
        bank.append(terminal, {"编号": key, "route_id": 24, "status": 200, "已核实终态": True})

        @contextmanager
        def arriving(path: Path) -> Iterator[BinaryIO]:
            if path == archive:
                bank.append(conflict, {"编号": key})
            with open_verified(path) as stream:
                yield stream

        with patch.object(dispatch_proof, "open_verified", side_effect=arriving):
            self.assertIsNone(_terminal_proof(self.root, self.audit, {"占位"}, {"占位": ("builder", key)}, live=True))

    def test_report_checks_receipt_role_and_round_when_both_are_present(self) -> None:
        request, receipt = self.audit / "模型请求.jsonl", self.audit / "模型回执.jsonl"
        bank.append(request, {"角色": "resolver", "编号": "归属检查", "轮次": 2})
        for metadata in ({"角色": "builder", "轮次": 2}, {"角色": "resolver", "轮次": 3}):
            with self.subTest(metadata=metadata):
                receipt.unlink(missing_ok=True)
                bank.append(receipt, {"编号": "归属检查", "代理": {"route_id": 31}, "输入": 8, **metadata})
                with self.assertRaisesRegex(ValueError, "回执与请求的角色或轮次不符"):
                    report(self.audit)
        receipt.unlink()
        bank.append(receipt, {"角色": "resolver", "编号": "归属检查", "代理": {"route_id": 31}, "输入": 8})
        self.assertEqual(report(self.audit)["阶段"]["resolver"]["合计"]["成功回执"], 1)
