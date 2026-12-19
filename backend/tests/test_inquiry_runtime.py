"""使用合成发布目录和内存分帧验证同会话只读问答。"""

import asyncio
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from types import SimpleNamespace
from typing import cast
from unittest.mock import patch

from backend.tests.release_fixture import prepare_release
from backend.wiki.application.inquiry_port import HistoryTurn, InquiryRequest, Mode
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import BilingualMap, BuildSelection, BuiltinSample, LineMapping, SourceInput, digest
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.infrastructure.material_files import json_bytes
from backend.wiki.infrastructure.version_reader import VersionReader
from backend.wiki.runtime.inquiry import InquiryEngine
from backend.wiki.runtime.inquiry_answer import InquiryAnswerFailure
from backend.wiki.runtime.loop import Budget, ToolLoop
from backend.wiki.runtime.protocol import (
    Json, JsonObject, ModelReply, ModelRequest, RuntimeFailure, TextDelta, ToolCall, Usage, parse_object, tool_content,
)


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
        self.assertEqual(failure.exception.code, "UPSTREAM_ERROR")
        self.assertEqual(self.deltas, [])
        self.deltas.clear()
        script = _Script((read,), _frames("未完成", f"迟到分片 [{self.cid}]。"))
        with self.assertRaises(RuntimeFailure) as failure:
            await InquiryEngine(ToolLoop(script), self.reader).answer(
                InquiryRequest(self.run_id, "wiki", "有何依据？"), emit_and_stop, stop,
            )
        self.assertEqual(failure.exception.code, "CANCELLED")
        self.assertEqual(self.deltas, ["未完成迟到分片 [1]。"])
