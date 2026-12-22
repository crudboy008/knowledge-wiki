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
from backend.wiki.domain.materials import BuildError, BuildSelection, BuiltinSample, SourceInput
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.runtime.inquiry import InquiryEngine
from backend.wiki.runtime.loop import ToolLoop
from scripts.bank_metrics import compute
from scripts.bank_report_v2 import write_report
from scripts.bank_trace import attach_traces, bank_observers


class BankTraceTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.path = self.root / "问答查读" / "QA-001.jsonl"
        self.store = KnowledgeStore(self.root / "data")
        self.addCleanup(self.store.close)
        sample = BuiltinSample("合成案例", (SourceInput("样例.txt", "第一行试验\n第二行独立条件\n".encode(), simulated=True),))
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

    async def test_pattern_and_directory_trace_until_citation(self) -> None:
        script = _Script(
            _frames(calls=(_call(1, "list_pages", category=None, pattern="entities/*.md"),)),
            _frames(calls=(_call(2, "search", scope="wiki", directory="entities/", query="合成.*(主体|标记)"),)),
            _frames(calls=(_wiki_read(3, start=2),)),
            _frames(f"合成终答 [{self.cid}]。"),
        )
        service, chat = self.prepare(script)
        self.assertEqual((await self.result(service, chat))["status"], "done")
        records = self.records()
        catalog, hit, read = [entry for entry in records if entry["事件"] == "工具"]
        self.assertEqual(catalog["文件通配式"], "entities/*.md")
        self.assertEqual([page["页面"] for page in catalog["目录页"]], ["example"])
        self.assertEqual(hit["指定目录"], "entities/")
        self.assertEqual(hit["搜索词"], "合成.*(主体|标记)")
        self.assertNotIn("正文", hit)
        self.assertEqual(read["行段引证"][0]["编号"], self.cid)
        self.assertEqual(records[-1]["最终引用编号"], [self.cid])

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
        self.assertEqual(hit["命中证据"][-1]["证据"][0]["编号"], self.cid)
        self.assertEqual(read["原文定位"][0]["编号"], self.cid)
        self.assertEqual(next_reply["工具关联"], next_send["工具关联"])
        self.assertIn("耗时毫秒", next_reply)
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
        legacy = {"run_id": self.run_id, "questions": [{"id": "QA-001", "attempts": [
            {"number": 1, "chat_id": chat, "stream_id": result["stream_id"]},
        ]}]}
        loaded = attach_traces(legacy, self.root)["questions"][0]["attempts"][0]
        self.assertEqual((loaded["trace_status"], loaded["trace"]), ("complete", self.records()))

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
        *_, read, send, failed, final = self.records()
        self.assertEqual(failed["事件"], "模型请求未完成")
        self.assertEqual(failed["本次新增工具事件"], [read["事件号"]])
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

    async def test_explicit_repeats_and_raw_streams_assemble_into_separate_offline_report(self) -> None:
        search = _call(1, "search", scope="raw", query="第一行试验")
        partial_read = _call(2, "read_lines", scope="raw", target="d0001", start=2, end=2)
        self.assertEqual(VersionReader(self.store).read_inquiry_documents(self.run_id)[0].citations[0][1], (1, 2))
        script = _Script(
            _frames(calls=(_wiki_read(),)), _frames(f"知识回答 [{self.cid}]。"),
            (),
            _frames(calls=(search, partial_read)), _frames("原文回答。"),
            _frames("第二题次知识回答。"),
        )
        service = ChatService(self.store, InquiryEngine(ToolLoop(script), VersionReader(self.store)),
                              observer_factory=bank_observers(self.root))
        self.addAsyncCleanup(service.close)
        folder = self.root / "逐题" / "QA-001"
        folder.mkdir(parents=True)

        def register(attempt: int, chat: str, raw: bool) -> None:
            journal: dict[str, Any] = {"批次编号": "合成批次", "案例编号": "QA-001", "重复序号": attempt,
                                       "版本编号": self.run_id, "会话编号": chat}
            if raw:
                journal["原文对照"] = {}
            (folder / f"{attempt}.json").write_text(json.dumps(journal), "utf8")
            (self.root / "当前题.txt").write_text(f"QA-001\n{attempt}\n", "utf8")

        async def outcome(chat: str, stream: str) -> dict[str, Any]:
            async for event in service.events(chat, 1, stream, 0):
                if event and event["result"]:
                    return dict(event["result"])
            raise AssertionError("缺少问答终态")

        chat1 = service.create(self.run_id, "create1")["chat_id"]
        register(1, chat1, raw=True)
        wiki1 = await self.result(service, chat1)
        raw1 = service.compare(chat1, 1, "compare1")["raw"]
        assert raw1 is not None
        self.assertEqual((await outcome(chat1, raw1["stream_id"]))["status"], "failed")
        with self.assertRaises(BuildError) as missing_predecessor:
            service.compare(chat1, 1, "compare2")
        self.assertEqual(missing_predecessor.exception.code, "STATE_CHANGED")
        raw2 = service.compare(chat1, 1, "compare2", retry_stream=raw1["stream_id"])["raw"]
        assert raw2 is not None
        raw_reply = await outcome(chat1, raw2["stream_id"])
        self.assertEqual(raw_reply["status"], "done")
        self.assertNotEqual(raw2["stream_id"], raw1["stream_id"])
        self.assertEqual((await outcome(chat1, raw1["stream_id"]))["status"], "failed")
        raw_root = self.root / "问答查读" / "QA-001" / "1" / "raw"
        self.assertEqual({path.stem for path in raw_root.glob("*.jsonl")}, {raw1["stream_id"], raw2["stream_id"]})

        chat2 = service.create(self.run_id, "create2")["chat_id"]
        register(2, chat2, raw=False)
        self.assertIsNone(bank_observers(self.root)(InquiryIdentity(self.run_id, chat2, 1, "raw", "unregistered", "r")))
        wiki2 = await self.result(service, chat2)
        second_path = self.root / "问答查读" / "QA-001" / "2" / "wiki" / (wiki2["stream_id"] + ".jsonl")
        second_path.write_bytes(second_path.read_bytes()[:-7])
        source_map = {"d0001": {"制度编号": "模拟制度", "版本": "合成版本", "原文行数": 50,
                               "标准行到原文的行列映射": [[48, 0, 5], [50, 0, 7]]}}
        groups = [{"id": f"第{line}行", "sources": [{"document": "模拟制度", "version": "合成版本",
                                                  "start": line, "end": line}]} for line in (48, 49, 50)]
        payload = {"batch_id": "合成批次", "scope": "离线合成", "run_id": self.run_id, "source_map": source_map,
                   "questions": [{"id": "QA-001", "type": "基础事实", "question": "合成题", "planned_attempts": 2,
                                  "evidence_groups": groups, "attempts": [
                                      {"number": 1, "chat_id": chat1, "status": "passed", "answer": wiki1,
                                       "raw_comparison": {"status": "failed", "answer": raw_reply}},
                                      {"number": 2, "chat_id": chat2, "stream_id": wiki2["stream_id"], "status": "review",
                                       "citations": []},
                                  ]}]}
        assembled = attach_traces(payload, self.root)
        computed = compute(assembled)
        first, second = computed["questions"][0]["attempts"]
        raw = first["raw_comparison"]
        self.assertEqual((first["trace_status"], second["trace_status"], raw["trace_status"]),
                         ("complete", "partial", "complete"))
        self.assertEqual(first["metrics"]["search"]["status"], "not_searched")
        self.assertEqual(first["metrics"]["read"]["matched_groups"], ["第48行", "第50行"])
        self.assertEqual(first["metrics"]["cite"]["matched_groups"], ["第48行", "第50行"])
        self.assertEqual([(item["cid"], item["start"], item["end"]) for item in first["citations"]],
                         [(self.cid, 48, 48), (self.cid, 50, 50)])
        self.assertEqual(second["metrics"]["read"]["status"], "unavailable")
        self.assertEqual(raw["metrics"]["search"]["matched_groups"], ["第48行"])
        self.assertEqual(raw["metrics"]["read"]["matched_groups"], ["第50行"])
        self.assertEqual(raw["metrics"]["cite"]["matched"], 0)
        hit, read = [event for event in raw["trace"] if event["事件"] == "工具"]
        self.assertEqual(hit["命中证据"][0]["证据"][0]["中文末行"], 1)
        self.assertEqual(read["行段引证"], [])
        self.assertEqual(read["实际原文区间"]["中文起行"], 2)
        _, details = write_report(computed, self.root / "离线报告")
        html = details.read_text("utf8")
        for text in ("未搜索", "记录不完整", "原文对照 · 独立结果", "1 / 3 · 33.3%", "第二行独立条件"):
            self.assertIn(text, html)

        # 文件路径即使正确，也要核对逐行的真实流标识。资产仅在本测试的临时目录。
        original = raw_root / (raw2["stream_id"] + ".jsonl")
        lines = original.read_bytes().splitlines(keepends=True)
        missing_tool = [json.loads(line) for line in lines]
        missing_tool.pop(next(index for index, event in enumerate(missing_tool) if event["事件"] == "工具"))
        original.write_text("".join(json.dumps({**event, "事件号": index}) + "\n"
                                    for index, event in enumerate(missing_tool, 1)), encoding="utf-8")
        incomplete = attach_traces(payload, self.root)["questions"][0]["attempts"][0]["raw_comparison"]
        self.assertEqual(incomplete["trace_status"], "partial")
        original.write_bytes(lines[0] + lines[1] + b"".join(lines[1:]))
        duplicated = attach_traces(payload, self.root)["questions"][0]["attempts"][0]["raw_comparison"]
        self.assertEqual(duplicated["trace_status"], "partial")
        self.assertEqual([event["事件号"] for event in duplicated["trace"]], [1, 2])
        original.write_bytes((raw_root / (raw1["stream_id"] + ".jsonl")).read_bytes())
        with self.assertRaisesRegex(ValueError, "不一致"):
            attach_traces(payload, self.root)
        with self.assertRaisesRegex(ValueError, "不一致"):
            attach_traces({**payload, "run_id": "其他版本"}, self.root)
