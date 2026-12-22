"""使用合成发布目录和内存分帧验证同会话只读问答。"""

import asyncio
import json
import unittest
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import replace
from itertools import count
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from time import monotonic
from typing import Any, cast
from unittest.mock import patch

from backend.tests.release_fixture import prepare_release
from backend.wiki.application.inquiry_port import HistoryTurn, InquiryRequest, Mode
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BilingualMap, BuildSelection, BuiltinSample, LineMapping, SourceInput, digest
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.material_files import json_bytes
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.model_route import BANK_MODEL
from backend.wiki.runtime.archive import current_request
from backend.wiki.runtime.gateway import ApplicationModel
from backend.wiki.runtime.inquiry import InquiryEngine
from backend.wiki.runtime.inquiry_answer import InquiryAnswerFailure
from backend.wiki.runtime.loop import Budget, ToolLoop
from backend.wiki.runtime.protocol import (
    Json, JsonObject, ModelReply, ModelRequest, RuntimeFailure, TextDelta, ToolCall, Usage, parse_object, tool_content,
)
from scripts import bank_channel as bank


def _call(number: int, name: str, **args: Json) -> ToolCall:
    return ToolCall(f"t{number}", name, tool_content(args))


def _frames(*parts: str, calls: tuple[ToolCall, ...] = (), usage: Usage = Usage(5, 3)) -> tuple[ModelReply | TextDelta, ...]:
    return (*(TextDelta(part) for part in parts), ModelReply("".join(parts), calls=calls, usage=usage))



def _search(scope: str = "wiki", query: str = "待补资料本版不存在") -> ModelReply:
    return ModelReply(calls=(_call(1, "search", scope=scope, query=query, cursor=None),))


def _wiki_read(number: int = 2, target: str = "example", start: int = 1, end: int = 60, **args: Json) -> ToolCall:
    return _call(number, "read_lines", scope="wiki", target=target, start=start, end=end, **args)


class _Script:
    def __init__(self, *frames: tuple[ModelReply | TextDelta, ...]) -> None:
        self.frames = frames  # 每次请求的内存增量与终态结果。
        self.requests: list[ModelRequest] = []  # 只在单个测试中读取的合成模型报文。

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply | TextDelta]:
        index = len(self.requests)
        self.requests.append(request)
        if index >= len(self.frames):
            raise AssertionError("发生预期之外的模型请求")
        for frame in self.frames[index]:
            yield frame


class InquiryRuntimeTest(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        data = TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.store = KnowledgeStore(Path(data.name))
        self.addCleanup(self.store.close)
        zh = "材料事实标记：合成交易八十元。\n".encode()
        english = b"ENGLISH SOURCE ONLY"
        first = SourceInput("测试公告.txt", zh, simulated=True, en_bytes=english, bilingual=BilingualMap(
            digest(zh), digest(english), (LineMapping((1, 1), (1, 1)),),
        ))
        duplicate = SourceInput("同句公告.txt", zh, simulated=True)
        self.intake = MaterialIntake(self.store, {"demo": BuiltinSample("测试案例", (first, duplicate))})
        accepted = self.intake.accept(BuildSelection(True, sample_id="demo"), "验证版")
        run = self.intake.start(accepted.run.run_id)
        self.run_id = run.run_id
        self.cid = run.documents[0].citations[0].cid
        self.duplicate_cid = run.documents[1].citations[0].cid
        self.root = self.store.path(run.run_id)
        self.store.publish(run.run_id, prepare_release(self.root, run))
        self.reader = VersionReader(self.store)
        self.deltas: list[str] = []  # 模拟客户端收到的原生增量。

    async def _emit(self, delta: str) -> None:
        self.deltas.append(delta)

    async def test_model_amount_and_direction_are_forwarded_unedited_on_both_sides(self) -> None:
        original = "甲设备年费由31.25美元调整至36.75美元。"
        source = SourceInput("合成修订.txt", original.encode())
        intake = MaterialIntake(self.store, {"amount": BuiltinSample("合成费用案例", (source,))})
        accepted = intake.accept(BuildSelection(True, sample_id="amount"), "合成费用版")
        run = intake.start(accepted.run.run_id)
        root = self.store.path(run.run_id)
        proof = prepare_release(root, run)
        cid = run.documents[0].citations[0].cid
        page = f"# 合成设备\n{original} [{cid}]\n".encode()
        (root / "wiki/entities/example.md").write_bytes(page)
        proof.digests["wiki/entities/example.md"] = digest(page)
        self.store.publish(run.run_id, proof)

        for mode in ("wiki", "raw"):
            scope: Mode = mode
            target, line = ("example", 2) if scope == "wiki" else ("d0001", 1)
            read = ModelReply(calls=(_call(1, "read_lines", scope=scope, target=target, start=line, end=line),))
            cases = (
                ("甲设备年费", "提", "高5", ".50美元"),
                # 真实证据可以和错误的事实同时出现，验收者对照原文判错。
                ("乙设备年费", "降", "低8", ".00美元"),
            )
            for body in cases:
                with self.subTest(mode=mode, body=body):
                    self.deltas.clear()
                    citation_frames = (" [", cid[:5], cid[5:], "]。")
                    script = _Script((read,), _frames(*body, *citation_frames))
                    engine = InquiryEngine(ToolLoop(script), self.reader)
                    result = await engine.answer(
                        InquiryRequest(run.run_id, scope, "甲设备年费怎么变了？"), self._emit, asyncio.Event(),
                    )
                    self.assertEqual(self.deltas, [result.answer])
                    self.assertEqual(result.answer, "".join(body) + " [1]。")
                    self.assertEqual(result.citations[0]["cid"], cid)
                    self.assertEqual(result.citations[0]["zh"]["excerpt"], original)
                    self.assertEqual(len(script.requests), 2)

    async def test_amount_text_cannot_supply_an_unread_raw_citation(self) -> None:
        read = ModelReply(calls=(_call(1, "read_lines", scope="raw", target="d0001", start=1, end=1),))
        script = _Script((read,), _frames("声明价格为八十元 ", f"[{self.duplicate_cid}]。"))
        result = await InquiryEngine(ToolLoop(script), self.reader).answer(
            InquiryRequest(self.run_id, "raw", "价格是多少？"), self._emit, asyncio.Event(),
        )
        self.assertEqual(result.evidence, "unverified")
        self.assertEqual(result.citations, ())
        self.assertEqual(self.deltas, [f"声明价格为八十元 [{self.duplicate_cid}]（引用未核验）。"])

    async def test_published_description_issue_and_merged_link_lead_to_delivered_citation(self) -> None:
        accepted = self.intake.accept(BuildSelection(True, sample_id="demo"), "更新的合成知识版")
        run = self.intake.start(accepted.run.run_id)
        root = self.store.path(run.run_id)
        proof = prepare_release(root, run)
        cid = run.documents[0].citations[0].cid
        purpose = "收录合成交易的原始金额与待核事项"
        manifest = parse_object((root / "pages.json").read_text(encoding="utf-8"))
        pages = cast(list[JsonObject], manifest["pages"])
        entry = next(page for page in pages if page["page_id"] == "_index")
        entry["links"] = ["example", "questions-d0001"]
        example = next(page for page in pages if page["page_id"] == "example")
        example.update(description=purpose, aliases=["old-example"], evidence=[{"cid": cid, "start": 7, "end": 7}])
        issue_path = "wiki/open_questions/questions-d0001.md"
        pages.append({"page_id": "questions-d0001", "title": "合成交易疑问", "category": "待解疑问", "aliases": [],
                      "path": issue_path, "source_doc_id": "d0001", "links": ["example"], "evidence": []})
        (root / "wiki/open_questions").mkdir()
        files = {
            "wiki/_index.md": "# 索引\n- 金额条款 [[example]]\n- 疑问 [[questions-d0001]]\n".encode(),
            "wiki/entities/example.md": (f"---\nname: example\ntitle: 合成主体\ndescription: {purpose}\n---\n"
                                         f"# 合成主体\n交易金额为八十元 [{cid}]\n").encode(),
            issue_path: "# 合成交易疑问\n- 旧主题合并后的核对入口 [[example]]。\n".encode(),
            "pages.json": json_bytes(manifest),
        }
        for path, content in files.items():
            (root / path).write_bytes(content)
            proof.digests[path] = digest(content)
        self.store.publish(run.run_id, proof)

        query = "成交对价几何？"
        calls = (
            _call(1, "search", scope="wiki", query=query, view="files"), _call(2, "list_pages", category=None),
            _wiki_read(3, "_index"), _wiki_read(4, "questions-d0001"),
            _call(5, "search", scope="wiki", query="交易金额", target="example", view="lines"),
            _wiki_read(6, "example", 7, 7),
        )
        script = _Script(*((ModelReply(calls=(call,)),) for call in calls), _frames(f"合成交易对价为八十元 [{cid}]。"))
        result = await InquiryEngine(ToolLoop(script), self.reader).answer(
            InquiryRequest(run.run_id, "wiki", query), self._emit, asyncio.Event(),
        )
        receipts = [parse_object(str(message["content"])) for message in script.requests[-1].messages if message["role"] == "tool"]
        self.assertEqual(receipts[0]["data"], {"hits": [], "cursor": None, "view": "files"})
        self.assertIn(purpose, tool_content(receipts[1]))
        self.assertIn("[[questions-d0001]]", tool_content(receipts[2]))
        self.assertIn("[[example]]", tool_content(receipts[3]))
        hits = cast(list[JsonObject], cast(JsonObject, receipts[4]["data"])["hits"])
        self.assertEqual((hits[0]["target"], hits[0]["start"]), ("example", 7))
        self.assertNotIn(cid, tool_content(receipts[4]))
        self.assertEqual(result.citations[0]["cid"], cid)
        self.assertEqual(self.deltas, ["合成交易对价为八十元 [1]。"])

    async def test_same_conversation_wiki_streams_real_frames_then_raw_uses_only_question(self) -> None:
        question = "那主体呢？"
        resolved = "合成交易的主体是谁？"
        unrelated = "以前讨论过的设备维修周期是多少？"
        previous = "合成交易的价格是多少？"
        index = ModelReply(calls=(_wiki_read(1, "_index", resolved_question=f" {resolved} "),), usage=Usage(11, 4))
        review_note = "正在读取候选。"
        reasoning = "不可向客户端曝光的内部推理"
        read = ModelReply(review_note, calls=(_wiki_read(),), reasoning_content=reasoning, usage=Usage(12, 4))
        raw_answer = f"是合成主体 [{self.cid}]。"
        script = _Script((index,), (TextDelta(review_note), read),
                         _frames("是合成", "主体 [", self.cid[:5], self.cid[5:] + "]。", usage=Usage(6, 4)))
        before = {path: path.read_bytes() for path in self.root.glob("wiki/**/*.md")}
        engine = InquiryEngine(ToolLoop(script), self.reader)
        request = InquiryRequest(self.run_id, "wiki", question, (HistoryTurn(unrelated), HistoryTurn(previous)))
        result = await engine.answer(request, self._emit, asyncio.Event())
        self.assertEqual(request.progress.resolved_question, resolved)
        self.assertEqual(result.answer, "是合成主体 [1]。")
        self.assertEqual(self.deltas, [result.answer])
        self.assertEqual(result.citations[0]["cid"], self.cid)
        self.assertEqual(result.retrieved_doc_ids, ())
        self.assertEqual(result.tokens, 41)
        self.assertTrue(all(request.role == "analyst" and request.stream_text and request.tools for request in script.requests))
        last = script.requests[-1]
        self.assertEqual(len(script.requests), 3)
        self.assertNotIn('"name":"finish"', tool_content(list(last.tools)))
        self.assertEqual(last.messages[:2], script.requests[0].messages)
        task = parse_object(str(last.messages[1]["content"]))
        self.assertEqual(task["本轮用户问题"], question)
        self.assertEqual(task["历史用户提问"], [unrelated, previous])
        self.assertTrue(str(task["只读挂载说明"]).startswith("只读知识库。"))
        self.assertIn("escalations.md（重点风险）", str(task["只读挂载说明"]))
        wiki_prompt = str(script.requests[0].messages[0]["content"])
        for phrase in ("前 60 行", "在该文件中搜索", "CONFLICT（冲突）", "知识库中没有该信息", "几句话加上引用"):
            self.assertIn(phrase, wiki_prompt)
        self.assertNotIn("引用表格时", wiki_prompt)
        self.assertIn('"resolved_question"', tool_content(list(script.requests[0].tools)))
        self.assertNotIn('"resolved_question"', tool_content(list(last.tools)))
        self.assertEqual([m.get("tool_call_id") for m in last.messages if m["role"] == "tool"], ["t1", "t2"])
        self.assertNotIn(self.cid, tool_content(list(script.requests[0].messages)))
        sent = tool_content(list(last.messages))
        self.assertIn(review_note, sent)
        self.assertIn(reasoning, sent)
        self.assertNotIn(reasoning, "".join(self.deltas))
        self.assertNotIn(reasoning, "".join(result.trace))
        self.assertIn("本版目录入口", sent)
        self.assertNotIn("材料事实标记", sent)
        self.assertNotIn("ENGLISH SOURCE ONLY", sent)
        self.assertEqual(before, {path: path.read_bytes() for path in self.root.glob("wiki/**/*.md")})
        self.assertEqual(raw_answer.replace(self.cid, "1"), result.answer)

        self.assertEqual(result.resolved_question, resolved)
        raw = _Script((_search("raw", "合成交易"),),
                      (ModelReply(calls=(_call(2, "read_lines", scope="raw", target="d0001", start=1, end=1),
                                         _call(3, "read_lines", scope="raw", target="d0002", start=1, end=1))),),
                      _frames(f"原文载八十元 [{self.cid}]。"))
        raw_result = await InquiryEngine(ToolLoop(raw), self.reader).answer(
            InquiryRequest(self.run_id, "raw", resolved), self._emit, asyncio.Event(),
        )
        self.assertEqual(raw_result.resolved_question, resolved)
        self.assertEqual(raw_result.retrieved_doc_ids, ("d0001", "d0002"))
        self.assertIsNone(raw_result.gap)
        evidence = raw_result.citations[0]["original"]
        assert evidence is not None
        self.assertEqual(evidence["excerpt"], "ENGLISH SOURCE ONLY")
        raw_task = parse_object(str(raw.requests[0].messages[1]["content"]))
        self.assertEqual(set(raw_task), {"完整问题", "只读挂载说明"})
        self.assertEqual(raw_task["完整问题"], resolved)
        self.assertIn("长文档分段读取", str(raw_task["只读挂载说明"]))
        raw_prompt = str(raw.requests[0].messages[0]["content"])
        for phrase in ("继续往下读之前", "资料室中没有该信息", "几句话加上引用"):
            self.assertIn(phrase, raw_prompt)
        for phrase in ("CONFLICT", "历史用户提问", "指定文件"):
            self.assertNotIn(phrase, raw_prompt)
        raw_messages = tool_content(list(raw.requests[-1].messages))
        self.assertNotIn("本版目录入口", raw_messages)
        self.assertNotIn("是合成主体", raw_messages)
        self.assertNotIn(unrelated, raw_messages)
        self.assertNotIn(previous, raw_messages)
        self.assertNotIn("ENGLISH SOURCE ONLY", raw_messages)
        self.assertIn("材料事实标记", raw_messages)

    async def test_follow_up_without_rewrite_preserves_the_current_question(self) -> None:
        question = "合成交易的主体是谁？"
        prior = ("最旧的问题？", "前几轮的问题？", "之前的话题？", "最新无关话题？")
        script = _Script((ModelReply(calls=(_wiki_read(),)),),
                         _frames(f"合成主体 [{self.cid}]。"))
        result = await InquiryEngine(ToolLoop(script), self.reader).answer(
            InquiryRequest(self.run_id, "wiki", question, tuple(HistoryTurn(item) for item in prior)),
            self._emit, asyncio.Event(),
        )
        task = parse_object(str(script.requests[0].messages[1]["content"]))
        self.assertEqual(task["历史用户提问"], list(prior[-3:]))
        self.assertEqual(result.resolved_question, question)

    async def test_rewrite_after_successful_search_directory_or_read_is_rejected(self) -> None:
        question = "那主体呢？"
        history = (HistoryTurn("合成交易的价格是多少？"),)
        attempts = (
            ((_search().calls[0],), (_wiki_read(2, resolved_question="偷换成历史问题"),)),
            ((_call(1, "list_pages", category=None), _wiki_read(2, resolved_question="偷换成历史问题")),),
            ((_wiki_read(1, "_index"),), (_wiki_read(2, resolved_question="偷换成历史问题"),)),
        )
        for rounds in attempts:
            with self.subTest(first=rounds[0][0].name):
                script = _Script(*((ModelReply(calls=calls),) for calls in rounds),
                                 (ModelReply(calls=(_wiki_read(3),)),),
                                 _frames(f"合成主体 [{self.cid}]。"))
                result = await InquiryEngine(ToolLoop(script), self.reader).answer(
                    InquiryRequest(self.run_id, "wiki", question, history), self._emit, asyncio.Event(),
                )
                receipts = {message["tool_call_id"]: parse_object(str(message["content"]))
                            for message in script.requests[-1].messages if message["role"] == "tool"}
                self.assertTrue(receipts["t1"]["ok"])
                self.assertEqual(receipts["t2"]["code"], "INVALID_ARGUMENT")
                self.assertTrue(receipts["t3"]["ok"])
                self.assertEqual(result.resolved_question, question)

    async def test_no_history_or_raw_scope_cannot_submit_rewrite(self) -> None:
        question = "合成交易的主体是谁？"
        cases: tuple[tuple[Mode, str, tuple[HistoryTurn, ...]], ...] = (
            ("wiki", "example", ()),
            ("wiki", "example", (HistoryTurn("超" * 1601),)),
            ("raw", "d0001", ()),
        )
        for mode, target, history in cases:
            with self.subTest(mode=mode, has_history=bool(history)):
                rewrite = _call(1, "read_lines", scope=mode, target=target, start=1, end=1,
                                resolved_question="越权改写的问题")
                read = _call(2, "read_lines", scope=mode, target=target, start=1, end=2)
                script = _Script((ModelReply(calls=(rewrite, read)),),
                                 _frames(f"合成主体 [{self.cid}]。"))
                result = await InquiryEngine(ToolLoop(script), self.reader).answer(
                    InquiryRequest(self.run_id, mode, question, history), self._emit, asyncio.Event(),
                )
                initial = script.requests[0]
                self.assertNotIn('"resolved_question"', tool_content(list(initial.tools)))
                self.assertNotIn("历史用户提问", parse_object(str(initial.messages[1]["content"])))
                rejection = parse_object(str(script.requests[-1].messages[-2]["content"]))
                self.assertEqual(rejection["code"], "INVALID_ARGUMENT")
                self.assertEqual(result.resolved_question, question)
        script = _Script()
        with self.assertRaises(RuntimeFailure) as failure:
            await InquiryEngine(ToolLoop(script), self.reader).answer(
                InquiryRequest(self.run_id, "raw", question, (HistoryTurn("不得馈入原文的历史提问"),)),
                self._emit, asyncio.Event(),
            )
        self.assertEqual(failure.exception.code, "FORBIDDEN")
        self.assertEqual(script.requests, [])

    async def test_failed_read_keeps_rewrite_available_and_preserves_natural_clarification(self) -> None:
        initial = _wiki_read(1, "_index", start=600, end=600, resolved_question="此次改写不应保存")
        retry = _wiki_read(2, "_index", resolved_question="哪家参与合成交易？")
        script = _Script((ModelReply(calls=(initial,)),), (ModelReply(calls=(retry,)),),
                         _frames("请明确所指的参与方。"))
        result = await InquiryEngine(ToolLoop(script), self.reader).answer(
            InquiryRequest(self.run_id, "wiki", "那家呢？", (HistoryTurn("合成交易的价格是多少？"),)),
            self._emit, asyncio.Event(),
        )
        receipts = [parse_object(str(message["content"])) for message in script.requests[-1].messages
                    if message["role"] == "tool"]
        self.assertEqual([receipt["ok"] for receipt in receipts], [False, True])
        self.assertIn('"resolved_question"', tool_content(list(script.requests[1].tools)))
        self.assertEqual(result.evidence, "unverified")
        self.assertEqual(result.resolved_question, "哪家参与合成交易？")

    async def test_verified_and_unverified_references_are_delivered_together(self) -> None:
        note = "普通数字标识 [1]、【2024年】、［1.5亿元］、【D12项目】、【１２项】。"
        fabricated = "d9999-c9999"
        content = (f"真实证据 [{self.cid}]、未读证据 [{self.duplicate_cid}]、"
                   f"伪造证据 【{fabricated}】。重复真实证据 [[{self.cid}]]。")
        read = ModelReply(calls=(_wiki_read(),))
        script = _Script((read,), _frames(note, content))
        result = await InquiryEngine(ToolLoop(script), self.reader).answer(
            InquiryRequest(self.run_id, "wiki", "最初估值？"), self._emit, asyncio.Event(),
        )
        self.assertEqual(result.evidence, "unverified")
        self.assertIsNone(result.gap)
        self.assertEqual([item["cid"] for item in result.citations], [self.cid])
        self.assertEqual(result.answer, note.replace("[1]", "［1］") +
                         f"真实证据 [1]、未读证据 [{self.duplicate_cid}]（引用未核验）、"
                         f"伪造证据 【{fabricated}】（引用未核验）。重复真实证据 [1]。")
        self.assertEqual(self.deltas, [result.answer])

    async def test_empty_or_inconsistent_final_reply_reports_its_round(self) -> None:
        first_round = _frames("工具同时输出的文字。", calls=(_wiki_read(),))
        for frames, expected in (
            ((ModelReply(None),), "模型最后一轮未返回可交付的正文。"),
            (_frames("  "), "模型最后一轮未返回可交付的正文。"),
            ((TextDelta("已发送分帧"), ModelReply("其他结果")), "模型最后一轮的文本增量与完整回执不一致。"),
        ):
            with self.subTest(expected=expected):
                script = _Script(first_round, frames)
                request = InquiryRequest(self.run_id, "wiki", "金额？")
                with self.assertLogs("backend.wiki.runtime.loop", level="WARNING") as captured:
                    with self.assertRaisesRegex(InquiryAnswerFailure, expected) as failure:
                        await InquiryEngine(ToolLoop(script), self.reader).answer(
                            request, self._emit, asyncio.Event(),
                        )
                self.assertIn(request.progress.request_id, captured.output[0])
                self.assertEqual(failure.exception.code, "INVALID_RESULT")
                self.assertIn("角色=analyst 轮次=2", captured.output[0])
                self.assertIn(expected, captured.output[0])
                self.assertNotIn("工具同时输出的文字", captured.output[0])
                self.assertEqual(self.deltas, [])

    async def test_text_is_silent_until_complete_reply_confirms_no_tools(self) -> None:
        class ObservedScript(_Script):
            async def receive(observed, request: ModelRequest) -> AsyncIterator[ModelReply | TextDelta]:
                async for frame in super().receive(request):
                    self.assertEqual(self.deltas, [])
                    yield frame

        script = ObservedScript(
            _frames("看起来已经作答。", calls=(_wiki_read(),)),
            _frames("依据是", f"八十元 [{self.cid}]。"),
        )
        result = await InquiryEngine(ToolLoop(script), self.reader).answer(
            InquiryRequest(self.run_id, "wiki", "金额？"), self._emit, asyncio.Event(),
        )
        self.assertEqual(result.answer, "依据是八十元 [1]。")
        self.assertEqual(result.evidence, "cited")
        self.assertEqual(self.deltas, [result.answer])

    async def test_wrong_scope_and_unknown_page_remain_forbidden(self) -> None:
        cases: tuple[tuple[Mode, ToolCall], ...] = (
            ("wiki", _call(1, "read_lines", scope="raw", target="d0001", start=1, end=1)),
            ("wiki", _wiki_read(1, "other-version-page")),
            ("raw", _wiki_read(1)),
        )
        for mode, call in cases:
            with self.subTest(mode=mode, call=call):
                script = _Script((ModelReply(calls=(call,)),))
                with self.assertRaises(RuntimeFailure) as failure:
                    await InquiryEngine(ToolLoop(script), self.reader).answer(
                        InquiryRequest(self.run_id, mode, "金额？"), self._emit, asyncio.Event(),
                    )
                self.assertEqual(failure.exception.code, "FORBIDDEN")

    async def test_natural_answer_without_search_or_citations_is_deliverable_on_both_sides(self) -> None:
        cases: tuple[tuple[Mode, str], ...] = (
            ("wiki", "签订日期不详。可以查正式合同。"),
            ("raw", "正文没有披露签订日期。"),
        )
        for scope, body in cases:
            with self.subTest(mode=scope):
                self.deltas.clear()
                # 无增量的完整回执同样可交付，且不需要额外请求。
                script = _Script((ModelReply(body),))
                result = await InquiryEngine(ToolLoop(script), self.reader).answer(
                    InquiryRequest(self.run_id, scope, "签订日期？"), self._emit, asyncio.Event(),
                )
                self.assertEqual(result.evidence, "unverified")
                self.assertEqual(result.answer, body)
                self.assertIsNone(result.gap)
                self.assertEqual(self.deltas, [body])
                self.assertEqual(len(script.requests), 1)

    async def test_raw_can_continue_from_empty_search_to_new_document_directory(self) -> None:
        empty = _search("raw", "合同签订日期")
        directory = ModelReply(calls=(_call(2, "list_docs"),))
        read = ModelReply(calls=(_call(3, "read_lines", scope="raw", target="d0001", start=1, end=1),))
        body = "本次导入的原文中未找到签订日期，建议核对正式合同。"
        script = _Script((empty,), (directory,), (read,), _frames(body))
        result = await InquiryEngine(ToolLoop(script, budget=Budget(no_progress_rounds=2)), self.reader).answer(
            InquiryRequest(self.run_id, "raw", "签订日期？"), self._emit, asyncio.Event(),
        )
        self.assertEqual(result.answer, body)
        self.assertIsNone(result.gap)
        self.assertEqual(result.citations, ())
        self.assertEqual(result.retrieved_doc_ids, ("d0001",))
        self.assertNotIn("<gap>", str(script.requests[0].messages[0]["content"]))
        with self.assertRaises(RuntimeFailure) as failure:
            script = _Script((empty,), (directory,), (directory,), (directory,))
            await InquiryEngine(ToolLoop(script, budget=Budget(no_progress_rounds=2)), self.reader).answer(
                InquiryRequest(self.run_id, "raw", "签订日期？"), self._emit, asyncio.Event(),
            )
        self.assertEqual(failure.exception.code, "NO_PROGRESS")

    async def test_raw_citation_with_mismatched_excerpt_is_not_linked(self) -> None:
        read = ModelReply(calls=(_call(1, "read_lines", scope="raw", target="d0001", start=1, end=1),
                                 _call(2, "read_lines", scope="raw", target="d0002", start=1, end=1)))
        valid, invalid = self.reader.read_inquiry_citations(self.run_id, (self.cid, self.duplicate_cid))
        invalid["zh"]["excerpt"] = "与实际交付内容不同"
        script = _Script((read,), _frames(f"第一份 [{self.cid}]。第二份 [{self.duplicate_cid}]。"))
        with patch.object(self.reader, "read_inquiry_citations", return_value=(valid, invalid)):
            result = await InquiryEngine(ToolLoop(script), self.reader).answer(
                InquiryRequest(self.run_id, "raw", "两份资料的金额？"), self._emit, asyncio.Event(),
            )
        self.assertEqual(result.evidence, "unverified")
        self.assertEqual(result.answer, f"第一份 [1]。第二份 [{self.duplicate_cid}]（引用未核验）。")
        self.assertEqual(result.citations, (valid,))

    async def test_raw_citation_requires_every_line_of_its_span(self) -> None:
        zh = "结算金额八十元。\n范围仅限本季度。".encode()
        english = b"The settlement is 80 units for this quarter only."
        source = SourceInput("双行资料.txt", zh, en_bytes=english, bilingual=BilingualMap(
            digest(zh), digest(english), (LineMapping((1, 2), (1, 1)),),
        ))
        intake = MaterialIntake(self.store, {"span": BuiltinSample("合成双行案例", (source,))})
        accepted = intake.accept(BuildSelection(True, sample_id="span"), "双行版")
        run = intake.start(accepted.run.run_id)
        self.store.publish(run.run_id, prepare_release(self.store.path(run.run_id), run))
        cid = run.documents[0].citations[0].cid
        first = ModelReply(calls=(_call(1, "read_lines", scope="raw", target="d0001", start=1, end=1),))
        second = ModelReply(calls=(_call(2, "read_lines", scope="raw", target="d0001", start=2, end=2),))
        final = _frames(f"本季度八十元 [{cid}]。")
        question = InquiryRequest(run.run_id, "raw", "本季度金额？")

        partial = await InquiryEngine(ToolLoop(_Script((first,), final)), self.reader).answer(
            question, self._emit, asyncio.Event(),
        )
        self.assertEqual(partial.evidence, "unverified")
        self.assertEqual(partial.citations, ())

        full = await InquiryEngine(ToolLoop(_Script((first,), (second,), final)), self.reader).answer(
            question, self._emit, asyncio.Event(),
        )
        self.assertEqual(full.evidence, "cited")
        self.assertEqual(full.answer, "本季度八十元 [1]。")
        self.assertEqual(full.citations[0]["zh"]["excerpt"], zh.decode())

    async def test_conflict_references_follow_first_mention_and_allow_a_source_to_cover_both_sides(self) -> None:
        combined = "同一时点，甲公告每股八十元，乙公告每股九十元，尚未核实替代关系。"
        materials = (SourceInput("甲公告.txt", "合成主体，同一时点每股八十元。".encode()),
                     SourceInput("乙公告.txt", "合成主体，同一时点每股九十元。".encode()),
                     SourceInput("比对记录.txt", combined.encode()))
        intake = MaterialIntake(self.store, {"values": BuiltinSample("合成价格冲突", materials)})
        accepted = intake.accept(BuildSelection(True, sample_id="values"), "合成冲突版")
        run = intake.start(accepted.run.run_id)
        self.store.publish(run.run_id, prepare_release(self.store.path(run.run_id), run))
        first, second, both = (doc.citations[0].cid for doc in run.documents)
        read = ModelReply(calls=(_call(1, "read_lines", scope="raw", target="d0001", start=1, end=1),
                                 _call(2, "read_lines", scope="raw", target="d0002", start=1, end=1)))
        script = _Script((read,), _frames(f"乙公告九十元 [{second}]，甲公告八十元 [{first}]。",
                                       f"两者同一时点且未核实替代关系 [{second}]。"))
        result = await InquiryEngine(ToolLoop(script), self.reader).answer(
            InquiryRequest(run.run_id, "raw", "两份公告对同一时点的价格说法一致吗？"), self._emit, asyncio.Event(),
        )
        self.assertEqual(result.answer, "乙公告九十元 [1]，甲公告八十元 [2]。两者同一时点且未核实替代关系 [1]。")
        self.assertEqual([citation["cid"] for citation in result.citations], [second, first])
        self.assertIsNone(result.gap)

        self.deltas.clear()
        read_combined = ModelReply(calls=(_call(1, "read_lines", scope="raw", target="d0003", start=1, end=1),))
        script = _Script((read_combined,), _frames(f"甲公告每股八十元 [{both}]，乙公告每股九十元 [{both}]。"))
        result = await InquiryEngine(ToolLoop(script), self.reader).answer(
            InquiryRequest(run.run_id, "raw", "比对记录列出了什么冲突？"), self._emit, asyncio.Event(),
        )
        self.assertEqual(result.evidence, "cited")
        self.assertEqual(result.answer, "甲公告每股八十元 [1]，乙公告每股九十元 [1]。")
        self.assertEqual([citation["cid"] for citation in result.citations], [both])
        self.assertEqual(result.citations[0]["zh"]["excerpt"], combined)

    async def test_read_citation_across_frames_preserves_history_tag_and_plain_text(self) -> None:
        script = _Script((ModelReply(calls=(_wiki_read(),)),),
                         _frames("原始披露：\n【", "历史值】八十元 [", self.cid[:5], self.cid[5:],
                                "]。附记 D"))
        result = await InquiryEngine(ToolLoop(script), self.reader).answer(
            InquiryRequest(self.run_id, "wiki", "最初多少？"), self._emit, asyncio.Event(),
        )
        self.assertEqual(self.deltas, ["原始披露：\n【历史值】八十元 [1]。附记 D"])
        self.assertEqual(result.answer, "".join(self.deltas))

    async def test_single_side_deadline_includes_final_text_and_prefers_cancel(self) -> None:
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                stop = asyncio.Event()
                entered = asyncio.Event()

                async def wait_in_final(_: str) -> None:
                    entered.set()
                    try:
                        await asyncio.Event().wait()
                    finally:
                        if cancel:
                            stop.set()

                read = ModelReply(calls=(_wiki_read(),))
                script = _Script((read,), _frames(f"已核实 [{self.cid}]。"))
                with patch("backend.wiki.runtime.inquiry.ROLE_LIMITS", {"analyst": SimpleNamespace(seconds=0.5)}):
                    with self.assertRaises(RuntimeFailure) as failure:
                        await asyncio.wait_for(InquiryEngine(ToolLoop(script), self.reader).answer(
                            InquiryRequest(self.run_id, "wiki", "有何依据？"), wait_in_final, stop,
                        ), 1.5)
                self.assertTrue(entered.is_set())
                self.assertEqual(failure.exception.code, "CANCELLED" if cancel else "BUDGET_EXHAUSTED")

    async def test_disconnect_and_stop_after_first_delta_do_not_complete_or_emit_next(self) -> None:
        stop = asyncio.Event()

        async def emit_and_stop(value: str) -> None:
            await self._emit(value)
            stop.set()

        read = ModelReply(calls=(_wiki_read(),))
        script = _Script((read,), (TextDelta("已核实"),))
        with self.assertRaises(RuntimeFailure) as failure:
            await InquiryEngine(ToolLoop(script), self.reader).answer(
                InquiryRequest(self.run_id, "wiki", "有何依据？"), self._emit, asyncio.Event(),
            )
        self.assertEqual(failure.exception.code, "UPSTREAM_TIMEOUT")
        self.assertEqual(len(script.requests), 2)
        self.assertEqual(self.deltas, [])
        self.deltas.clear()
        script = _Script((read,), _frames("未完成", f"迟到分片 [{self.cid}]。"))
        with self.assertRaises(RuntimeFailure) as failure:
            await InquiryEngine(ToolLoop(script), self.reader).answer(
                InquiryRequest(self.run_id, "wiki", "有何依据？"), emit_and_stop, stop,
            )
        self.assertEqual(failure.exception.code, "CANCELLED")
        self.assertEqual(self.deltas, ["未完成迟到分片 [1]。"])


class PrivateWebInquirySessionTest(unittest.IsolatedAsyncioTestCase):
    """专用网页问答经真实工具循环与模拟传输，核对逻辑会话、逐笔回执及收尾。"""

    # 由复用的合成发布夹具在 setUp 中赋值。
    deltas: list[str]
    cid: str
    reader: VersionReader
    run_id: str

    def setUp(self) -> None:
        InquiryRuntimeTest.setUp(cast(InquiryRuntimeTest, self))
        sandbox = Path(self.enterContext(TemporaryDirectory())).resolve()
        audit = sandbox / "audit"
        audit.mkdir()
        self.log = sandbox / "合成代理记录.jsonl"
        self.log.touch()
        self.enterContext(patch.object(bank, "LOG", self.log))
        self.enterContext(patch.object(bank, "audit_provider", return_value=b"synthetic-provider"))
        self.enterContext(patch.object(bank, "cli", side_effect=AssertionError("专用网页不调用代理命令")))
        self.channel = bank.PrivateWebChannel(audit)
        self.sent: list[dict[str, Any]] = []  # 每次物理发送的会话、轮次、路由和模型报文。
        self.routes = count(1)
        self.before_reply: Callable[[dict[str, Any]], Awaitable[None]] | None = None
        self.enterContext(patch.object(ApplicationModel, "_receive_transport", self._offline))

    async def _emit(self, delta: str) -> None:
        self.deltas.append(delta)

    def _reply(self, role: str, step: int) -> ModelReply:
        if role == "analyst":
            reads = (_wiki_read(1, "_index"), _wiki_read(2))
            if step < len(reads):
                return ModelReply(calls=(reads[step],), usage=Usage(8, 3))
            if step == len(reads):
                return ModelReply(f"是合成主体 [{self.cid}]。", usage=Usage(5, 3))
        elif step == 0:
            return ModelReply(calls=(_call(1, "read_lines", scope="raw", target="d0001", start=1, end=1),),
                              usage=Usage(8, 3))
        elif step == 1:
            return ModelReply(f"声明价格为八十元 [{self.cid}]。", usage=Usage(5, 3))
        raise AssertionError("发生预期之外的模型请求")

    def proxy_row(self, session: str, route: int, usage: Usage, **fields: object) -> None:
        bank.append(self.log, {
            "route_id": route, "native_session": session, "response_id": str(route), "status": 200,
            "provider": "opencode-go", "host": "opencode.ai", "req": BANK_MODEL, "model": bank.SHORT,
            "served": bank.SHORT, "ep": "/v1/chat/completions", "providerKeyId": "synthetic-provider",
            "in": usage.input_tokens, "out": usage.output_tokens, "swapped": False, "handed_on": False, **fields,
        })

    async def _offline(
        self, request: ModelRequest, on_send: Callable[[], None], *, private_session: str, diagnostics: object,
    ) -> AsyncIterator[ModelReply]:
        # 问答不得借用构建物理请求，否则会激活构建档案与计量。
        self.assertIsNone(current_request.get())
        on_send()
        task = parse_object(str(request.messages[1]["content"]))
        step = sum(message["role"] == "assistant" for message in request.messages)
        reply = self._reply(request.role, step)
        entry: dict[str, Any] = {
            "session": private_session, "role": request.role, "step": step, "route": next(self.routes),
            "question": task.get("本轮用户问题", task.get("完整问题")), "request": request, "usage": reply.usage,
            "diagnostics": diagnostics,
        }
        self.sent.append(entry)
        if self.before_reply is not None:
            await self.before_reply(entry)
        if entry.get("row", True):
            self.proxy_row(private_session, entry["route"], reply.usage)
        yield replace(reply, response_id=entry.get("reply_id", str(entry["route"])))

    def audit(self, name: str) -> list[dict[str, Any]]:
        path = self.channel.path / name
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]

    def assert_settled(self) -> None:
        self.assertFalse(self.channel.stop_file.exists())
        self.assertFalse(self.channel.request_slots.held)
        self.assertFalse(self.channel.active_sessions)
        self.assertFalse(self.channel.sessions)
        self.assertFalse(self.channel.receipts)
        self.assertFalse(self.channel._wire_requests)

    async def _wait_held(self, size: int) -> None:
        deadline = monotonic() + 8
        while len(self.channel.request_slots.held) != size:
            self.assertLess(monotonic(), deadline, self.channel.request_slots.held)
            await asyncio.sleep(0.05)

    async def test_qa_session_rounds_reuse_one_session_new_question_and_baseline_isolated(self) -> None:
        async def replay_previous(entry: dict[str, Any]) -> None:
            if entry["step"] == 1:
                # 上一轮已结回执原样重复追加，须按已消费路由逐笔核对后忽略。
                previous = self.sent[-2]
                self.proxy_row(previous["session"], previous["route"], previous["usage"])

        self.before_reply = replay_previous
        engine = InquiryEngine(ToolLoop(self.channel), self.reader)
        question = "合成交易的主体是谁？"
        for mode in ("wiki", "wiki", "raw"):
            await engine.answer(InquiryRequest(self.run_id, mode, question), self._emit, asyncio.Event())

        sessions = [entry["session"] for entry in self.sent]
        self.assertEqual([entry["step"] for entry in self.sent], [0, 1, 2, 0, 1, 2, 0, 1])
        # 同一题多轮共用逻辑会话，换题（同原句）和原文对照各自隔离。
        self.assertEqual([len(set(sessions[0:3])), len(set(sessions[3:6])), len(set(sessions[6:8]))], [1, 1, 1])
        self.assertEqual(len({sessions[0], sessions[3], sessions[6]}), 3)
        self.assertEqual([entry["role"] for entry in self.sent], ["analyst"] * 6 + ["baseline"] * 2)
        requests = self.audit("模型请求.jsonl")
        self.assertEqual(len({row["编号"] for row in requests}), 8)  # 每次物理发送仍是全新唯一编号。
        self.assertEqual([row["会话摘要"] for row in requests], [bank.session_tag(item) for item in sessions])
        self.assertEqual([row["轮次"] for row in requests], [1, 2, 3, 1, 2, 3, 1, 2])
        receipts = self.audit("模型回执.jsonl")
        self.assertEqual([row["代理"]["route_id"] for row in receipts], list(range(1, 9)))
        for entry in self.sent:
            # 逻辑号只在传输关联中出现，不进入模型可见报文。
            visible = json.dumps([list(entry["request"].messages), list(entry["request"].tools)], ensure_ascii=False)
            self.assertNotIn(entry["session"], visible)
        # 与不经渠道的同一脚本相比，消息、工具、流式开关和调用次数完全一致。
        script = _Script(*((self._reply("analyst", step),) for step in range(3)))
        await InquiryEngine(ToolLoop(script), self.reader).answer(
            InquiryRequest(self.run_id, "wiki", question), self._emit, asyncio.Event())
        self.assertEqual(script.requests, [entry["request"] for entry in self.sent[0:3]])
        self.assert_settled()

    async def test_qa_session_concurrent_same_question_keeps_each_conversation_separate(self) -> None:
        barriers = [asyncio.Barrier(2) for _ in range(3)]

        async def together(entry: dict[str, Any]) -> None:
            await barriers[entry["step"]].wait()

        self.before_reply = together
        engine = InquiryEngine(ToolLoop(self.channel), self.reader)
        await asyncio.wait_for(asyncio.gather(*(
            engine.answer(InquiryRequest(self.run_id, "wiki", "同句并发的主体是谁？"), self._emit, asyncio.Event())
            for _ in range(2)
        )), 20)
        by_session: dict[str, list[int]] = {}
        for entry in self.sent:
            by_session.setdefault(entry["session"], []).append(entry["step"])
        self.assertEqual(sorted(by_session.values()), [[0, 1, 2], [0, 1, 2]])
        requests = self.audit("模型请求.jsonl")
        self.assertEqual(len({row["编号"] for row in requests}), 6)
        self.assertEqual({row["会话摘要"] for row in requests}, {bank.session_tag(item) for item in by_session})
        self.assert_settled()

    async def test_qa_session_failed_or_cancelled_round_settles_late_and_next_question_is_fresh(self) -> None:
        for mode in ("failure", "cancel"):
            with self.subTest(mode=mode):
                self.sent.clear()
                stop = asyncio.Event()
                armed = [True]

                async def interrupt(entry: dict[str, Any]) -> None:
                    if entry["step"] == 1 and armed[0]:
                        armed[0] = False
                        # 网关已读到带本轮响应号的部分帧后才中断；无身份的中断另有用例。
                        entry["diagnostics"].response_id = str(entry["route"])
                        if mode == "cancel":
                            stop.set()
                            await asyncio.Event().wait()
                        raise RuntimeFailure("UPSTREAM_ERROR")

                self.before_reply = interrupt
                engine = InquiryEngine(ToolLoop(self.channel), self.reader)
                question = "中断后的主体是谁？"
                with self.assertRaises(RuntimeFailure) as failure:
                    await asyncio.wait_for(engine.answer(InquiryRequest(self.run_id, "wiki", question), self._emit, stop), 10)
                self.assertEqual(failure.exception.code, "CANCELLED" if mode == "cancel" else "UPSTREAM_ERROR")
                lost = self.sent[-1]
                self.assertEqual([entry["step"] for entry in self.sent], [0, 1])
                self.assertEqual(self.sent[0]["session"], lost["session"])
                # 已发出但终态未核实的请求继续占用许可，不能被当成失败重发或被下一题沿用。
                await self._wait_held(1)
                self.assertFalse(self.channel.stop_file.exists())

                await engine.answer(InquiryRequest(self.run_id, "wiki", question), self._emit, asyncio.Event())
                fresh = [entry["session"] for entry in self.sent[2:]]
                self.assertEqual(len(fresh), 3)
                self.assertEqual(len(set(fresh)), 1)
                self.assertNotEqual(fresh[0], lost["session"])

                self.proxy_row(lost["session"], lost["route"], lost["usage"])
                await self._wait_held(0)
                late = self.audit("代理终态.jsonl")[-1]
                self.assertEqual(late["route_id"], lost["route"])
                self.assertTrue(late["已核实终态"])
                self.assert_settled()

    async def test_qa_session_conflicting_late_receipt_of_earlier_round_stops_channel(self) -> None:
        async def conflict(entry: dict[str, Any]) -> None:
            if entry["step"] == 1:
                previous = self.sent[-2]
                self.proxy_row(previous["session"], previous["route"], Usage(8, 4))

        self.before_reply = conflict
        with self.assertRaises(RuntimeFailure) as failure:
            await InquiryEngine(ToolLoop(self.channel), self.reader).answer(
                InquiryRequest(self.run_id, "wiki", "回执冲突时的主体是谁？"), self._emit, asyncio.Event())
        self.assertEqual(failure.exception.code, "CHANNEL_STOPPED")
        self.assertEqual([entry["step"] for entry in self.sent], [0, 1])
        self.assertTrue(self.channel.stop_file.exists())
        self.assertEqual(len(self.audit("代理冲突.jsonl")), 1)
        self.assertEqual(len(self.audit("模型回执.jsonl")), 1)

    def _fresh_channel(self) -> None:
        audit = Path(self.enterContext(TemporaryDirectory())).resolve() / "audit"
        audit.mkdir()
        self.channel = bank.PrivateWebChannel(audit)
        self.sent.clear()

    async def test_qa_session_late_new_route_of_settled_round_cannot_settle_next_round(self) -> None:
        # 旧轮已结清后又落一个新路由终态，用量与第二轮相同；第二轮自身记录尚未落盘。
        cases = (("missing", False), ("replayed", True), ("unseen", True))
        for late_id, drop_reply_id in cases:
            with self.subTest(late=late_id, drop_reply_id=drop_reply_id):
                self._fresh_channel()

                async def late_terminal(entry: dict[str, Any], late_id: str = late_id,
                                        drop_reply_id: bool = drop_reply_id) -> None:
                    if entry["step"] != 1:
                        return
                    previous = self.sent[-2]
                    response = {"missing": None, "replayed": str(previous["route"]),
                                "unseen": f"late-{entry['route']}"}[late_id]
                    self.proxy_row(previous["session"], 900 + entry["route"], entry["usage"], response_id=response)
                    entry["row"] = False
                    if drop_reply_id:
                        entry["reply_id"] = None

                self.before_reply = late_terminal
                with self.assertRaises(RuntimeFailure) as failure:
                    await InquiryEngine(ToolLoop(self.channel), self.reader).answer(
                        InquiryRequest(self.run_id, "wiki", "旧账能否串入下一轮？"), self._emit, asyncio.Event())
                self.assertEqual(failure.exception.code, "CHANNEL_STOPPED")
                self.assertEqual([entry["step"] for entry in self.sent], [0, 1])
                self.assertTrue(self.channel.stop_file.exists())
                self.assertEqual(len(self.audit("模型回执.jsonl")), 1)

    async def test_qa_session_first_round_without_response_id_isolates_later_rounds(self) -> None:
        for missing in ("reply", "proxy"):
            with self.subTest(missing=missing):
                self._fresh_channel()

                async def drop_first(entry: dict[str, Any], missing: str = missing) -> None:
                    if entry["step"] != 0:
                        return
                    if missing == "reply":
                        entry["reply_id"] = None
                    else:
                        self.proxy_row(entry["session"], entry["route"], entry["usage"], response_id=None)
                        entry["row"] = False

                self.before_reply = drop_first
                await InquiryEngine(ToolLoop(self.channel), self.reader).answer(
                    InquiryRequest(self.run_id, "wiki", "首轮缺号后的主体是谁？"), self._emit, asyncio.Event())
                sessions = [entry["session"] for entry in self.sent]
                self.assertEqual([entry["step"] for entry in self.sent], [0, 1, 2])
                # 首轮无法稳定关联时，后续轮按原逐笔新会话隔离，仍正常完成。
                self.assertEqual(len(set(sessions)), 3)
                requests = self.audit("模型请求.jsonl")
                self.assertEqual([row["会话摘要"] for row in requests], [bank.session_tag(item) for item in sessions])
                self.assertEqual([row["轮次"] for row in requests], [1, 2, 3])
                self.assertEqual(len(self.audit("模型回执.jsonl")), 3)
                self.assert_settled()

    async def _lose_second_round(self, *, identity: bool, cancel: bool = False,
                                 http_status: int | None = None) -> dict[str, Any]:
        """第二轮复用会话在途时中断，返回仍占许可、待核终态的那笔发送。"""
        stop = asyncio.Event()

        async def interrupt(entry: dict[str, Any]) -> None:
            if entry["step"] != 1:
                return
            if identity:
                entry["diagnostics"].response_id = str(entry["route"])
            if http_status is not None:
                entry["diagnostics"].http_status = http_status
            if cancel:
                stop.set()
                await asyncio.Event().wait()
            raise RuntimeFailure("UPSTREAM_ERROR")

        self.before_reply = interrupt
        with self.assertRaises(RuntimeFailure) as failure:
            await asyncio.wait_for(InquiryEngine(ToolLoop(self.channel), self.reader).answer(
                InquiryRequest(self.run_id, "wiki", "中断后迟到终态归谁？"), self._emit, stop), 10)
        self.assertEqual(failure.exception.code, "CANCELLED" if cancel else "UPSTREAM_ERROR")
        self.assertEqual([entry["step"] for entry in self.sent], [0, 1])
        self.assertEqual(self.sent[0]["session"], self.sent[1]["session"])
        await self._wait_held(1)
        return self.sent[1]

    async def test_qa_session_interrupted_round_without_identity_keeps_late_terminal_pending(self) -> None:
        for cancel in (False, True):
            for late in ("own", "unseen", "missing"):
                with self.subTest(cancel=cancel, late=late):
                    self._fresh_channel()
                    lost = await self._lose_second_round(identity=False, cancel=cancel)
                    route = lost["route"] if late == "own" else 900 + lost["route"]
                    response = {"own": str(lost["route"]), "unseen": f"late-{route}", "missing": None}[late]
                    self.proxy_row(lost["session"], route, lost["usage"], response_id=response)
                    self.channel.collect()
                    await asyncio.sleep(0.3)  # 迟到扫描也不得据此释放。
                    self.assertEqual(len(self.channel.request_slots.held), 1)
                    self.assertFalse(self.channel.stop_file.exists())
                    self.assertFalse((self.channel.path / "代理终态.jsonl").exists())

    async def test_qa_session_interrupted_round_with_identity_rejects_old_or_unproven_late_terminal(self) -> None:
        cases = ("unseen", "replayed", "failed_replayed", "failed_missing", "failed_own")
        for late in cases:
            with self.subTest(late=late):
                self._fresh_channel()
                lost = await self._lose_second_round(identity=True)
                previous = str(self.sent[0]["route"])
                own = late == "failed_own"
                route = lost["route"] if own else 900 + lost["route"]
                response = {"unseen": f"late-{route}", "replayed": previous, "failed_replayed": previous,
                            "failed_missing": None, "failed_own": str(lost["route"])}[late]
                status = {"status": 422, "served": None} if late.startswith("failed") else {}
                self.proxy_row(lost["session"], route, lost["usage"], response_id=response, **status)
                self.channel.collect()
                self.assertFalse((self.channel.path / "代理终态.jsonl").exists())
                failures = ([row for row in self.audit("代理失败.jsonl")]
                            if (self.channel.path / "代理失败.jsonl").exists() else [])
                if late in ("unseen", "replayed", "failed_replayed"):
                    # 旧号或异号先判后写：直接停发，不留已核实失败。
                    self.assertTrue(self.channel.stop_file.exists())
                    self.assertEqual(len(self.audit("代理冲突.jsonl")), 1)
                    self.assertFalse(any(row.get("已核实终态") for row in failures))
                elif late == "failed_missing":
                    # 本笔已读到响应号，无号失败不能证明属于本笔，保留待核。
                    self.assertFalse(self.channel.stop_file.exists())
                    self.assertEqual(len(self.channel.request_slots.held), 1)
                    self.assertEqual(len(failures), 1)
                    self.assertFalse(failures[0].get("已核实终态"))
                else:
                    # 同号的正常失败有明确来源，照常收尾并归还许可。
                    self.assertFalse(self.channel.stop_file.exists())
                    self.assertEqual(len(failures), 1)
                    self.assertTrue(failures[0]["已核实终态"])
                    await self._wait_held(0)
                    self.assert_settled()

    async def test_qa_session_late_422_without_ids_on_both_sides_stays_pending(self) -> None:
        # 本笔与迟到记录都无响应号，仅 HTTP 状态相同，不能排除旧轮额外路由。
        for own_route in (True, False):
            with self.subTest(own_route=own_route):
                self._fresh_channel()
                lost = await self._lose_second_round(identity=False, http_status=422)
                route = lost["route"] if own_route else 900 + lost["route"]
                self.proxy_row(lost["session"], route, lost["usage"], response_id=None, status=422, served=None)
                self.channel.collect()
                await asyncio.sleep(0.3)
                self.assertFalse(self.channel.stop_file.exists())
                self.assertEqual(len(self.channel.request_slots.held), 1)
                failures = self.audit("代理失败.jsonl")
                self.assertEqual(len(failures), 1)
                self.assertFalse(failures[0].get("已核实终态"))
                self.assertFalse((self.channel.path / "代理终态.jsonl").exists())

    async def test_qa_session_early_failure_record_is_not_confirmed_before_transport_ends(self) -> None:
        self._fresh_channel()
        stop = asyncio.Event()

        async def early_failure(entry: dict[str, Any]) -> None:
            if entry["step"] != 1:
                return
            diagnostics = entry["diagnostics"]
            diagnostics.response_id = str(entry["route"])
            # 传输尚未结束时先落同号失败记录，不能先写已核实。
            self.proxy_row(entry["session"], entry["route"], entry["usage"], response_id=str(entry["route"]),
                           status=422, served=None)
            self.channel.collect()
            # 传输内断言会被异常收尾吞掉，故只记录结果，由外层核对。
            entry["confirmed_early"] = str(entry["route"]) in self.channel._used_routes
            # 随后读到不同编号的帧，本笔实际响应号已不可靠。
            diagnostics.response_id = None
            diagnostics.response_conflict = True
            raise RuntimeFailure("UPSTREAM_ERROR")

        self.before_reply = early_failure
        with self.assertRaises(RuntimeFailure) as failure:
            await InquiryEngine(ToolLoop(self.channel), self.reader).answer(
                InquiryRequest(self.run_id, "wiki", "提前失败记录归谁？"), self._emit, stop)
        self.assertEqual(failure.exception.code, "UPSTREAM_ERROR")
        self.assertFalse(self.sent[1]["confirmed_early"])
        await self._wait_held(1)
        await asyncio.sleep(0.3)
        self.assertEqual(len(self.channel.request_slots.held), 1)
        self.assertFalse(self.channel.stop_file.exists())
        failures = self.audit("代理失败.jsonl")
        self.assertEqual(len(failures), 1)
        self.assertFalse(any(row.get("已核实终态") for row in failures))

    async def _wait_until(self, predicate: Callable[[], bool]) -> None:
        deadline = monotonic() + 8
        while not predicate():
            self.assertLess(monotonic(), deadline)
            await asyncio.sleep(0.05)

    def _write_cross(self, entry: dict[str, Any], *, failure_first: bool, success_id: bool = True) -> None:
        """同一请求写入同号 422（新路由）与 200（本路由）两条终态，顺序可调。"""
        own = str(entry["route"])

        def failed() -> None:
            self.proxy_row(entry["session"], 900 + entry["route"], entry["usage"], response_id=own,
                           status=422, served=None)

        def succeeded() -> None:
            self.proxy_row(entry["session"], entry["route"], entry["usage"], response_id=own if success_id else None)

        for write in ((failed, succeeded) if failure_first else (succeeded, failed)):
            write()

    def assert_unconfirmed(self) -> None:
        self.assertFalse((self.channel.path / "代理终态.jsonl").exists())
        if (self.channel.path / "代理失败.jsonl").exists():
            self.assertFalse(any(row.get("已核实终态") for row in self.audit("代理失败.jsonl")))

    async def test_qa_session_in_flight_same_id_failure_and_success_never_settle_either(self) -> None:
        for failure_first in (True, False):
            for cancel in (False, True):
                with self.subTest(failure_first=failure_first, cancel=cancel):
                    self._fresh_channel()
                    stop = asyncio.Event()

                    async def cross(entry: dict[str, Any], failure_first: bool = failure_first,
                                    cancel: bool = cancel, stop: asyncio.Event = stop) -> None:
                        if entry["step"] != 1:
                            return
                        entry["diagnostics"].response_id = str(entry["route"])
                        self._write_cross(entry, failure_first=failure_first)
                        self.channel.collect()  # 收流途中两条候选都已到达，均不得先结。
                        if cancel:
                            stop.set()
                            await asyncio.Event().wait()
                        raise RuntimeFailure("UPSTREAM_ERROR")

                    self.before_reply = cross
                    with self.assertRaises(RuntimeFailure):
                        await asyncio.wait_for(InquiryEngine(ToolLoop(self.channel), self.reader).answer(
                            InquiryRequest(self.run_id, "wiki", "同号交叉终态归谁？"), self._emit, stop), 10)
                    await self._wait_until(self.channel.stop_file.exists)
                    self.assert_unconfirmed()

    async def test_qa_session_pending_batch_with_two_terminals_stops_without_confirming(self) -> None:
        for success_id in (True, False):
            for failure_first in (True, False):
                with self.subTest(success_id=success_id, failure_first=failure_first):
                    self._fresh_channel()
                    lost = await self._lose_second_round(identity=True)
                    self._write_cross(lost, failure_first=failure_first, success_id=success_id)
                    with self.assertRaises(RuntimeFailure):
                        self.channel.collect()
                    self.assertTrue(self.channel.stop_file.exists())
                    self.assert_unconfirmed()

    async def test_qa_session_exact_duplicate_failure_counts_once_including_relay(self) -> None:
        for timing in ("in_flight", "pending", "relay"):
            with self.subTest(timing=timing):
                self._fresh_channel()
                status = 502 if timing == "relay" else 422

                def final(entry: dict[str, Any], status: int = status) -> None:
                    self.proxy_row(entry["session"], entry["route"], entry["usage"], response_id=str(entry["route"]),
                                   status=status, served=None)

                if timing == "in_flight":
                    async def twice(entry: dict[str, Any]) -> None:
                        if entry["step"] != 1:
                            return
                        entry["diagnostics"].response_id = str(entry["route"])
                        final(entry)
                        final(entry)
                        self.channel.collect()
                        raise RuntimeFailure("UPSTREAM_ERROR")

                    self.before_reply = twice
                    with self.assertRaises(RuntimeFailure) as failure:
                        await InquiryEngine(ToolLoop(self.channel), self.reader).answer(
                            InquiryRequest(self.run_id, "wiki", "重复失败只认一次吗？"), self._emit, asyncio.Event())
                    self.assertEqual(failure.exception.code, "UPSTREAM_ERROR")
                    lost = self.sent[1]
                else:
                    lost = await self._lose_second_round(identity=True)
                    if timing == "relay":
                        # 同端点中转：先报暂态转交，再报同路由同号的最终失败，并精确重复一次。
                        self.proxy_row(lost["session"], lost["route"], lost["usage"], response_id=str(lost["route"]),
                                       status=502, served=None, handed_on=True)
                    final(lost)
                    final(lost)
                    self.channel.collect()
                await self._wait_held(0)
                failures = self.audit("代理失败.jsonl")
                self.assertEqual(len(failures), 1)
                self.assertTrue(failures[0]["已核实终态"])
                self.assertEqual(failures[0]["route_id"], lost["route"])
                # 结清后再来一次精确重复，只按已消费路由忽略。
                final(lost)
                self.channel.collect()
                self.assertEqual(len(self.audit("代理失败.jsonl")), 1)
                self.assert_settled()
                self.assertFalse(self.channel.pending_retries)
