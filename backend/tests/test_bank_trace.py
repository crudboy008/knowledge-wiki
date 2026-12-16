"""使用临时发布版本与内存传输，核对问答执行、查读明细和可见结果。"""

import json
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest.mock import patch

from backend.tests.release_fixture import prepare_release
from backend.tests.test_inquiry_runtime import _call, _frames, _Script, _wiki_read
from backend.wiki.application.chat_service import ChatService
from backend.wiki.application.inquiry_port import InquiryIdentity
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BuildSelection, BuiltinSample, SourceInput
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.runtime.inquiry import InquiryEngine
from backend.wiki.runtime.loop import ToolLoop
from scripts.bank_trace import bank_observers


class BankTraceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "问答查读" / "QA-001.jsonl"
        self.store = KnowledgeStore(self.root / "data")
        self.addCleanup(self.store.close)
        sample = BuiltinSample("合成案例", (SourceInput("样例.txt", "试验。\n".encode(), simulated=True),))
        intake = MaterialIntake(self.store, {"demo": sample})
        accepted = intake.accept(BuildSelection(True, sample_id="demo"), "验证版")
        run = intake.start(accepted.run.run_id)
        self.run_id = run.run_id
        self.cid = run.documents[0].citations[0].cid
        self.store.publish(self.run_id, prepare_release(self.store.path(self.run_id), run))

    def prepare(self, script: _Script, *, enabled: bool = True) -> tuple[ChatService, str]:
        engine = InquiryEngine(ToolLoop(script), VersionReader(self.store))
        service = ChatService(self.store, engine, observer_factory=bank_observers(self.root) if enabled else None)
        self.addAsyncCleanup(service.close)
        chat = service.create(self.run_id, "create")["chat_id"]
        (self.root / "当前题.txt").write_text("QA-001\n", "utf-8")
        (self.root / "逐题").mkdir()
        (self.root / "逐题/QA-001.json").write_text(json.dumps({
            "案例编号": "QA-001", "版本编号": self.run_id, "会话编号": chat,
        }), "utf-8")
        return service, chat

    async def result(self, service: ChatService, chat: str) -> dict[str, Any]:
        flow = service.ask(chat, "用户问题仅在本次会话可见", "ask")["wiki"]
        async for event in service.events(chat, 1, flow["stream_id"], 0):
            if event and event["result"]:
                return dict(event["result"])
        raise AssertionError("缺少问答终态")

    def records(self) -> list[dict[str, Any]]:
        lines = self.path.read_text("utf-8")
        self.assertNotIn("用户问题仅在本次会话可见", lines)
        self.assertNotIn("合成终答", lines)
        entries = [json.loads(line) for line in lines.splitlines()]
        self.assertEqual([e["事件号"] for e in entries], list(range(1, len(entries) + 1)))
        self.assertEqual(len({e["追踪号"] for e in entries}), 1)
        return entries

    async def test_search_read_and_final_citation_are_separate(self) -> None:
        script = _Script(_frames(calls=(
            _call(1, "search", scope="wiki", query="合成主体"),
            _call(2, "search", scope="wiki", query="没有此词"),
            _wiki_read(3, start=2),
        )), _frames(f"合成终答 [{self.cid}]。"))
        service, chat = self.prepare(script)
        result = await self.result(service, chat)
        self.assertEqual(result["status"], "done")
        header, send, reply, hit, empty, read, next_send, next_reply, final = self.records()
        self.assertEqual((header["案例编号"], header["会话编号"], header["版本编号"]), ("QA-001", chat, self.run_id))
        self.assertEqual(header["执行流编号"], result["stream_id"])
        self.assertEqual((send["事件"], reply["事件"]), ("准备发送", "模型回执"))
        self.assertEqual((hit["搜索词"], hit["命中数"]), ("合成主体", 2))
        self.assertEqual((empty["命中数"], empty["命中"]), (0, []))
        self.assertEqual((read["页面"], read["请求起行"], read["请求末行"]), ("example", 2, 60))
        self.assertEqual((read["实际起行"], read["实际末行"], read["裁剪原因"]), (2, 2, "file_end"))
        self.assertEqual(read["正文"], [f"合成主体 [{self.cid}]"])
        self.assertEqual(read["行段引证"], [{"编号": self.cid, "起行": 2, "末行": 2}])
        for record in (next_send, next_reply):
            self.assertEqual(record["本次新增工具事件"], [4, 5, 6])
        self.assertEqual(final["命中但未成功读取的行"], [{"页面": "example", "行号": 1}])
        self.assertEqual(final["有回执的已读未引编号"], [])
        self.assertEqual(final["最终引用编号"], [c["cid"] for c in result["citations"]])
        self.assertEqual(final["最终引用编号"], [self.cid])
        self.assertEqual(final["最终引用未匹配查读回执"], [])
        self.assertEqual(len(script.requests), 2)

    async def test_unquoted_read_and_secret_filtering_are_independent_of_delivery(self) -> None:
        script = _Script(_frames(calls=(
            _call(1, "search", scope="wiki", query="token=synthetic-credential"),
            _wiki_read(),
        )), _frames("合成终答。"))
        service, chat = self.prepare(script)
        self.assertEqual((await self.result(service, chat))["status"], "done")
        self.assertNotIn("synthetic-credential", self.path.read_text("utf-8"))
        final = self.records()[-1]
        self.assertEqual(final["有回执的已读未引编号"], [self.cid])
        self.assertEqual(final["最终引用编号"], [])

    async def test_failed_next_request_is_not_confirmation(self) -> None:
        search = _call(1, "search", scope="wiki", query="合成主体")
        script = _Script(_frames(calls=(search,)), _frames(calls=(_wiki_read(),)), ())
        service, chat = self.prepare(script)
        self.assertEqual((await self.result(service, chat))["status"], "failed")
        *_, read, send, final = self.records()
        self.assertEqual((send["事件"], final["状态"]), ("准备发送", "failed"))
        self.assertTrue(final["错误码"])
        self.assertEqual(final["未获下一轮完整回执的工具事件"], [read["事件号"]])
        self.assertEqual(final["命中但未成功读取的行"], [])
        self.assertEqual(final["已读但尚无完整回执的编号"], [self.cid])
        self.assertEqual(final["有回执的已读未引编号"], [])

    async def test_unbound_chat_never_creates_trace(self) -> None:
        service, chat = self.prepare(_Script(_frames("合成终答。")), enabled=False)
        self.assertEqual((await self.result(service, chat))["status"], "done")
        self.assertFalse(self.path.parent.exists())

    async def test_catalog_is_not_a_read_or_an_empty_search_and_rejection_has_no_inputs(self) -> None:
        script = _Script(_frames(calls=(_call(1, "list_pages", category=None),)), _frames(calls=(
            _call(2, "read_lines", scope="raw", target="禁止的目标", start=1, end=2),
        )))
        service, chat = self.prepare(script)
        result = await self.result(service, chat)
        self.assertEqual(result["status"], "failed")
        logs = self.records()
        catalog, denied = [e for e in logs if e["事件"] == "工具"]
        self.assertIn("example", [item["页面"] for item in catalog["目录页"]])
        self.assertNotIn("命中数", catalog)
        self.assertFalse(denied["成功"])
        self.assertNotIn("禁止的目标", repr(logs))
        self.assertEqual(logs[-1]["有回执的已读未引编号"], [])
        self.assertEqual(logs[-1]["未获下一轮完整回执的工具事件"], [denied["事件号"]])
        self.assertEqual(logs[-1]["追踪号"], result["error"]["request_id"])

    async def test_identity_and_no_overwrite(self) -> None:
        service, chat = self.prepare(_Script(_frames("合成终答。")))
        bind = bank_observers(self.root)
        self.assertIsNone(bind(InquiryIdentity(self.run_id, chat, 1, "raw", "s", "r")))
        for version, session, turn in ((self.run_id, "错题", 1), ("旧版", chat, 1), (self.run_id, chat, 2)):
            with self.assertRaises(ValueError):
                bind(InquiryIdentity(version, session, turn, "wiki", "s", "r"))
        self.assertFalse(self.path.exists())
        self.path.parent.mkdir()
        self.path.write_bytes(b"old")
        with self.assertLogs("backend.wiki.application.chat_service", level="WARNING"):
            self.assertEqual((await self.result(service, chat))["status"], "done")
        self.assertEqual(self.path.read_bytes(), b"old")

    async def test_diagnostic_write_error_does_not_fail_delivery(self) -> None:
        service, chat = self.prepare(_Script(_frames("合成终答。")))
        original = Path.open

        def fail_append(path: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
            if path == self.path and mode == "a":
                raise OSError("模拟明细文件写入失败")
            return original(path, mode, *args, **kwargs)

        with patch.object(Path, "open", fail_append), self.assertLogs("scripts.bank_trace", level="WARNING"):
            self.assertEqual((await self.result(service, chat))["status"], "done")
        self.assertEqual([event["事件"] for event in self.records()], ["开始"])
