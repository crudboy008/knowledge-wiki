"""三期跨角色离线验收。只用临时目录、合成原件和内存中的脚本应答。"""

import json
from asyncio import Event
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import IsolatedAsyncioTestCase

from backend.tests.test_public_build import _Model, _directory
from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.application.build_records import recording
from backend.wiki.domain.materials import SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.runtime import schema
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, RuntimeFailure, ToolCall, Usage

_PAGE = "wiki/entities/star.md"
_DRAFT = "wiki/open_questions/questions-d0001.md"
_EXTRA = "wiki/open_questions/questions-d0001-review.md"
_GONE = "误写的疑问？"
_RETRY = "只在失败尝试中写入？"


class _DraftModel(_Model):
    def __init__(self, mode: str) -> None:
        super().__init__(mode)
        self.roles: list[str] = []
        self.commands: list[tuple[str, str]] = []
        self.receipt = ""
        self.retry = False
        self.wrong_receipts = 0

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        self.assert_schema(request)
        self.roles.append(request.role)
        outputs = [json.loads(str(message["content"])) for message in request.messages if message["role"] == "tool"]
        index = len(outputs)
        if outputs and not outputs[-1]["ok"]:
            if request.role != "resolver" or index != 5:
                raise AssertionError(outputs[-1])
            self.wrong_receipts += 1
        elif request.role == "resolver" and index == 5:
            raise AssertionError("伪造的修正依据没有被拒绝")
        shared = self.mode == "shared"
        commands: list[tuple[str, dict[str, Any]]]
        if request.role == "organizer":
            # 普通索引编辑后直接提交，仍须通过清单与来源等发布核对。
            commands = _directory(shared)[:-1] + [("finish", {"result": {"index_entries": 4 if shared else 3}})]
        elif request.role == "resolver":
            assert shared, "空清单不应请求解疑模型"
            commands = [("read", {"file_path": _DRAFT}), ("read", {"file_path": _PAGE})]
            if index >= 2:
                rows = outputs[0]["data"]["lines"]
                assert len(rows) == 2 and "登记了吗" in rows[0] and "登记主体" in rows[1]
                self.receipt = outputs[1]["data"]["lookup_id"]
                resolutions = [{"file_path": _DRAFT, "old_string": row,
                                "new_string": row.replace("状态：待解决", "状态：已解决", 1) + (
                                    " | 说明：已核对登记事实 | 回链：[[star]] | 依据行：2"
                                    f" | 处置依据：[d0001-c0001] | 查读：{self.receipt}"
                                )} for row in rows]
                insufficient = rows[0].replace("状态：待解决", "状态：当前资料不足", 1) + (
                    f" | 说明：已查登记页但暂未认定时点 | 待补：登记通知 | 查读：{self.receipt}"
                )
                commands.extend([("edit", {**resolutions[0], "new_string": insufficient}), ("read", {"file_path": _DRAFT})])
                if index >= 4:
                    revised = outputs[3]["data"]["lines"][0]
                    commands.extend([
                        ("edit", {**resolutions[1], "new_string": resolutions[1]["new_string"].replace(self.receipt, "虚构调用")}),
                        ("edit", {**resolutions[0], "old_string": revised}),
                        ("edit", resolutions[1]),
                        ("finish", {"result": {"resolved": 2, "unresolvable": 0, "still_open": 0}}),
                    ])
        else:
            commands = [
                ("read", {"file_path": "wiki/_schema.md"}),
                ("read", {"file_path": "batches/b0001/d0001.txt"}),
                ("glob", {"pattern": "**/*.md", "path": "wiki"}),
            ]
            if index > 1:
                path = outputs[1]["data"]["question_file_path"]
                assert path == (_DRAFT if request.role == "extractor" else _EXTRA)
            if request.role == "extractor":
                if self.retry:
                    commands += [
                        ("read", {"file_path": _DRAFT}),
                        ("edit", {"file_path": _DRAFT, "old_string": _RETRY, "new_string": ""}),
                    ]
                else:
                    commands += [
                        ("write", {"file_path": _PAGE, "content": f"# 星桥\n{self.fact}"}),
                        ("edit", {"file_path": _PAGE, "old_string": "已实施登记", "new_string": "星桥已实施登记"}),
                    ]
                    if shared:
                        commands += [
                            ("write", {"file_path": _DRAFT, "content": f"# 疑问\n{_GONE}\n登记主体？\n登记了吗？"}),
                            ("edit", {"file_path": _DRAFT, "old_string": f"{_GONE}\n登记主体？\n登记了吗？",
                                      "new_string": "登记了吗？\n登记主体？"}),
                        ]
                    elif self.mode == "interrupt":
                        commands += [("write", {"file_path": _DRAFT, "content": _RETRY})]
                    else:
                        commands += [
                            ("write", {"file_path": _DRAFT, "content": _GONE}),
                            ("edit", {"file_path": _DRAFT, "old_string": _GONE, "new_string": "更正后待撤销？"}),
                            ("edit", {"file_path": _DRAFT, "old_string": "更正后待撤销？", "new_string": ""}),
                        ]
                commands += [("finish", {"result": {"documents_filed": ["d0001.txt"]}})]
            else:
                commands += [("read", {"file_path": _PAGE})]
                if shared:
                    commands += [("write", {"file_path": _EXTRA, "content": "- 谁保管登记附件？"})]
                commands += [("finish", {"result": {}})]
        tool, params = commands[index]
        self.commands.append((request.role, tool))
        yield ModelReply(calls=(ToolCall(f"offline-{len(self.commands)}", tool, json.dumps(params, ensure_ascii=False)),),
                         usage=Usage(120, 28, None))


class _InterruptedResolver(_DraftModel):
    def __init__(self, pending_first: bool) -> None:
        super().__init__("shared")
        self.pending_first = pending_first
        self.stale_errors: list[str] = []
        self.answer = "- 可提交的甲事项有登记依据 [d0001-c0001]"
        self.pending = "- 尚未交付的乙事项只写入角色工作区 [d0001-c0001]"

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        if request.role != "resolver":
            async for reply in super().receive(request):
                yield reply
            return
        self.assert_schema(request)
        outputs = [json.loads(str(message["content"])) for message in request.messages if message["role"] == "tool"]
        index = len(outputs)
        # 写在同一知识页。两种顺序都要求失败后只保留有逐问证据的甲事项。
        sequence = ["questions", "knowledge", "pending", "answer", "read_answer", "settle"] if self.pending_first else [
            "questions", "knowledge", "answer", "read_answer", "settle", "pending", "stale", "missing"]
        if index == len(sequence):
            if not self.pending_first:
                self.stale_errors = [o["message"] for o in outputs[-2:] if not o["ok"]]
            raise RuntimeFailure("NO_PROGRESS")
        action = sequence[index]
        assert all(output["ok"] for output in (outputs[:-1] if action == "missing" else outputs))
        tool = "read"
        params: dict[str, Any]
        if action == "questions":
            params = {"file_path": _DRAFT}
        elif action in ("knowledge", "read_answer"):
            params = {"file_path": _PAGE}
        elif action in ("answer", "pending"):
            anchor = self.pending if action == "answer" and self.pending_first else (
                self.answer if action == "pending" and not self.pending_first else outputs[1]["data"]["lines"][-1].split("│", 1)[1]
            )
            line = self.answer if action == "answer" else self.pending
            tool = "edit"
            replacement = (anchor.replace("有登记依据", "缺现行登记依据")
                           if action == "pending" and not self.pending_first else anchor)
            params = {"file_path": _PAGE, "old_string": anchor, "new_string": f"{replacement}\n{line}"}
        else:
            proof = outputs[sequence.index("read_answer")]["data"]
            row = int(next(line.split("│", 1)[0] for line in proof["lines"] if self.answer in line))
            original = outputs[0]["data"]["lines"][action in ("stale", "missing")]
            resolved = original.replace("状态：待解决", "状态：已解决", 1) + (
                f" | 说明：原件支持登记事项 | 回链：[[star]] | 依据行：{row}"
                f" | 处置依据：[d0001-c0001] | 查读：{proof['lookup_id']}"
            )
            if action == "missing":
                resolved = original.replace("状态：待解决", "状态：当前资料不足", 1) + (
                    f" | 说明：未找到登记主体 | 待补：登记附件 | 查读：{proof['lookup_id']}"
                )
            tool = "edit"
            params = {"file_path": _DRAFT, "old_string": original, "new_string": resolved}
        yield ModelReply(calls=(ToolCall(f"resolver-{index}", tool, json.dumps(params, ensure_ascii=False)),),
                         usage=Usage(120, 28, None))


class _CrossSourceModel(_Model):
    question = "乙附录适用于甲吗？ | 状态：已解决 | [d0002-c0001] | [[future-page]]"
    review_question = "乙附录的生效日在哪里？"
    answer = "- 乙附录规定星桥须办理登记 [d0002-c0001]"

    def __init__(self) -> None:
        super().__init__()
        self.roles: set[str] = set()

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        self.assert_schema(request)
        self.roles.add(request.role)
        outputs = [json.loads(str(message["content"])) for message in request.messages if message["role"] == "tool"]
        role, index = request.role, len(outputs)
        raw_paths = [f"batches/b0001/d000{number}.txt" for number in (1, 2)]
        commands: list[tuple[str, dict[str, Any]]]
        if role in ("extractor", "analyzer"):
            system = request.messages[0]["content"]
            write = next(function for item in request.tools
                         if isinstance(function := item["function"], dict) and function["name"] == "write")
            parameters = write["parameters"]
            assert isinstance(parameters, dict) and isinstance(properties := parameters["properties"], dict)
            assert isinstance(content := properties["content"], dict)
            assert schema.DRAFT_QUESTION_GUIDANCE in str(system)
            assert schema.DRAFT_QUESTION_GUIDANCE in str(content["description"])
            assert "问题 | 待核事项" not in str(system)
            commands = [("read", {"file_path": path}) for path in ["wiki/_schema.md", *raw_paths]]
            draft = _DRAFT if role == "extractor" else _EXTRA
            if index >= 3:
                assert "每行一问" in "\n".join(outputs[0]["data"]["lines"])
                assert "待核事项和证据列" not in "\n".join(outputs[0]["data"]["lines"])
                assert outputs[1]["data"]["question_file_path"] == draft
                assert outputs[1]["data"]["question_file_guidance"] == schema.DRAFT_QUESTION_GUIDANCE
                assert outputs[2]["data"]["citations"]
            if role == "extractor":
                commands.extend([
                    ("glob", {"path": "wiki", "pattern": "**/*.md"}),
                    ("write", {"file_path": draft, "content": self.question}),
                    ("write", {"file_path": _PAGE, "content": f"# 星桥\n{self.answer}"}),
                    ("finish", {"result": {"documents_filed": ["d0001.txt", "d0002.txt"]}}),
                ])
            else:
                commands.extend([
                    ("read", {"file_path": _PAGE}),
                    ("write", {"file_path": draft, "content": self.review_question}),
                    ("finish", {"result": {}}),
                ])
        elif role == "resolver":
            commands = [("read", {"file_path": path}) for path in [_DRAFT, _PAGE, raw_paths[1]]]
            if index >= 3:
                line, = outputs[0]["data"]["lines"]
                assert line.startswith(f"- {self.question}〔疑问 ") and line.endswith(" | 状态：待解决")
                assert "发现依据" not in line
                page, raw = (output["data"] for output in outputs[1:3])
                fixed = line.removesuffix("状态：待解决") + (
                    "状态：已解决 | 说明：已经查证乙附录 | 回链：[[star]]"
                    f" | 处置依据：[d0002-c0001] | 查读：{page['lookup_id']}、{raw['lookup_id']}"
                )
                commands.extend([
                    ("edit", {"file_path": _DRAFT, "old_string": line,
                              "new_string": fixed.replace(raw["lookup_id"], "伪造回执")}),
                    ("edit", {"file_path": _DRAFT, "old_string": line, "new_string": fixed}),
                    ("finish", {"result": {"resolved": 1, "unresolvable": 0, "still_open": 0}}),
                ])
        else:
            commands = _directory(True)[:-1] + [("finish", {"result": {"index_entries": 4}})]
        assert all(output["ok"] == (role != "resolver" or number != 3) for number, output in enumerate(outputs))
        tool, args = commands[index]
        yield ModelReply(calls=(ToolCall(f"cross-{role}-{index}", tool, json.dumps(args, ensure_ascii=False)),),
                         usage=Usage(120, 28, None))


class QuestionHandoffTests(IsolatedAsyncioTestCase):
    async def run_scenario(self, mode: str) -> tuple[KnowledgeWorker, _DraftModel]:
        temporary = TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        root = Path(temporary.name)
        raw = root / "text"
        raw.mkdir()
        source = prepare_document("d0001", SourceInput("合成登记.txt", "星桥已实施登记。".encode(), simulated=True))
        (raw / "d0001.txt").write_bytes(source.text.encode())
        run = prepare_batches("fixture", (source,))
        model = _DraftModel(mode)
        events: list[tuple[str, dict[str, object]]] = []

        async def emit(event: Progress) -> None:
            if mode == "interrupt" and not model.retry and event.agent == "extractor" and event.tool is None:
                self.assertEqual(model.commands[-1], ("extractor", "finish"))
                raise RuntimeFailure("TOOL_ERROR")

        worker = KnowledgeWorker(ToolLoop(model), run, raw, root / "wiki", emit)
        with recording(lambda label, payload: events.append((label, payload))):
            if mode == "interrupt":
                with self.assertRaises(RuntimeFailure):
                    await worker.execute(StageTask("extractor", "处理 {批次目录}", "b0001", 1), Event())
                self.assertFalse(worker._issues)
                self.assertFalse(worker.audit().extracted)
                model.retry = True
            for role in ("extractor", "resolver", "analyzer", "organizer"):
                batch = "b0001" if role in ("extractor", "analyzer") else None
                attempt = 2 if role == "extractor" and model.retry else 1
                await worker.execute(StageTask(role, "处理 {批次目录}", batch, attempt), Event())
        audit = worker.audit()
        self.assertEqual(audit.failures, ())
        self.assertNotIn(_GONE, str(audit.issues))
        self.assertNotIn(_RETRY, str(audit.issues))
        self.assertEqual(sum(body.get("tool") == "register_issue" for _, body in events), 3 if mode == "shared" else 0)
        self.assertFalse(any("question_drafts" in name for name in worker._pages))
        if mode != "shared":
            self.assertNotIn("resolver", model.roles)
            self.assertFalse(worker._issues)
            self.assertFalse((root / _DRAFT).exists())
            self.assertFalse((root / "question_drafts/open_questions/questions-d0001.md").exists())
            self.assertTrue(any(name == "疑问草稿变更" and body["operation"] == "删除" for name, body in events))
        else:
            published = (root / _DRAFT).read_text(encoding="utf-8")
            self.assertNotIn(_GONE, published)
            self.assertNotIn(model.receipt, published)
            self.assertIn("核查新增", published)
            self.assertFalse((root / _EXTRA).exists())
            self.assertTrue((root / "question_drafts/open_questions/questions-d0001-review.md").exists())
            first, correction, second = [data for label, data in events if label == "解疑逐问提交"]
            self.assertEqual(first["issue_id"], correction["issue_id"])
            self.assertEqual(correction["previous_submission"], first["sequence"])
            self.assertNotEqual(second["issue_id"], correction["issue_id"])
        return worker, model

    async def test_two_issues_share_true_lookup_and_review_is_separate(self) -> None:
        worker, model = await self.run_scenario("shared")
        first, second, extra = worker._issues.values()
        self.assertEqual([first.question, second.question, extra.question], ["登记了吗？", "登记主体？", "谁保管登记附件？"])
        self.assertEqual(model.wrong_receipts, 1)
        self.assertEqual(first.resolution_calls, second.resolution_calls)
        self.assertEqual(first.resolution_calls, (model.receipt,))
        self.assertTrue(all(item.target == "star" and item.resolution_citations == ("d0001-c0001",)
                            and item.resolution_facts for item in (first, second)))
        self.assertEqual(worker._selected, {first.id, second.id})
        self.assertEqual(worker._resolved_counts, (2, 0, 0))
        self.assertEqual((extra.stage, extra.outcome), ("analyzer", "still_open"))
        self.assertIn("核查新增有效疑问 1 项", worker.audit().checks)

    async def test_entire_draft_deleted_skips_resolver(self) -> None:
        await self.run_scenario("delete")

    async def test_interrupted_after_finish_then_delete_does_not_revive_issue(self) -> None:
        await self.run_scenario("interrupt")

    async def test_both_worker_prompts_keep_cross_source_discovery_and_real_resolution_separate(self) -> None:
        for dedicated in (False, True):
            with self.subTest(dedicated=dedicated), TemporaryDirectory() as temp:
                root = Path(temp)
                raw = root / "text"
                raw.mkdir()
                sources = tuple(prepare_document(f"d000{index}", SourceInput(name, content.encode(), simulated=True))
                                for index, (name, content) in enumerate((
                                    ("合成甲.txt", "登记办法附录见乙。"), ("合成乙.txt", "乙附录说星桥须办理登记。"),
                                ), 1))
                for source in sources:
                    (raw / f"{source.doc_id}.txt").write_text(source.text, encoding="utf-8")

                async def emit(_: Progress) -> None:
                    pass

                model = _CrossSourceModel()
                worker = KnowledgeWorker(ToolLoop(model, general_materials=dedicated), prepare_batches("cross", sources),
                                         raw, root / "wiki", emit)
                events: list[tuple[str, dict[str, object]]] = []
                with recording(lambda name, body: events.append((name, body))):
                    for role in ("extractor", "resolver", "analyzer", "organizer"):
                        batch = "b0001" if role in ("extractor", "analyzer") else None
                        await worker.execute(StageTask(role, "处理 {批次目录}", batch, 1), Event())

                original, review = worker._issues.values()
                self.assertEqual((original.doc_id, original.question, original.citations, original.outcome),
                                 ("d0001", model.question, (), "resolved"))
                self.assertEqual((original.target, original.resolution_facts, original.resolution_citations),
                                 ("star", (model.answer,), ("d0002-c0001",)))
                self.assertEqual((review.doc_id, review.question, review.outcome),
                                 ("d0001", model.review_question, "still_open"))
                self.assertEqual(worker._selected, {original.id})
                self.assertEqual(worker.audit().failures, ())
                self.assertEqual(model.roles, {"extractor", "analyzer", "resolver", "organizer"})
                read_raw, = [body for name, body in events if name == "通用文件核验"
                             and body.get("tool") == "read_lines" and "d0002" in str(body.get("arguments"))]
                self.assertIn(original.resolution_calls[1], str(read_raw))
                self.assertIn("[[star]]", (root / _DRAFT).read_text(encoding="utf-8"))

    async def test_interrupted_resolver_keeps_only_bound_working_changes(self) -> None:
        for pending_first in (True, False):
            with self.subTest(pending_first=pending_first), TemporaryDirectory() as temp:
                root = Path(temp)
                raw = root / "text"
                raw.mkdir()
                source = prepare_document("d0001", SourceInput("合成登记.txt", "星桥已实施登记。".encode(), simulated=True))
                (raw / "d0001.txt").write_bytes(source.text.encode())
                model = _InterruptedResolver(pending_first)
                notices: list[Progress] = []

                async def emit(event: Progress) -> None:
                    notices.append(event)

                worker = KnowledgeWorker(ToolLoop(model), prepare_batches("isolated", (source,)), raw, root / "wiki", emit)
                events: list[tuple[str, dict[str, object]]] = []
                with recording(lambda label, payload: events.append((label, payload))):
                    await worker.execute(StageTask("extractor", "提取 {批次目录}", "b0001", 1), Event())
                    with self.assertRaisesRegex(RuntimeFailure, "没有产生新证据或写入"):
                        await worker.execute(StageTask("resolver", "实际查证", None, 1), Event())
                    with self.assertRaises(RuntimeFailure) as failure:
                        await worker.execute(StageTask("analyzer", "核查 {批次目录}", "b0001", 1), Event())
                    self.assertEqual(failure.exception.code, "INVALID_RESULT")
                published_work = (root / _PAGE).read_text(encoding="utf-8")
                if not pending_first:
                    self.assertEqual(len(model.stale_errors), 2)
                    for error in model.stale_errors:
                        self.assertRegex(error, "回执未覆盖|支持结论的已读行号")
                        self.assertNotIn(model.pending, error)
                self.assertIn(model.answer, published_work)
                self.assertNotIn(model.pending, published_work)
                self.assertEqual([issue.outcome for issue in worker._issues.values()], ["resolved", "still_open"])
                saved, = [data for label, data in events if label == "解疑逐问提交"]
                self.assertNotIn(model.pending, str(saved))
                self.assertTrue(any(label == "解疑暂存文件变更" and model.pending in str(data) for label, data in events))
                self.assertTrue(any(label == "隔离解疑未交付文件" for label, _ in events))
                self.assertEqual(worker._resolved_counts, (0, 0, 0))
                self.assertTrue(any("已解决 1 项，材料不足 0 项，未处理 1 项" in check for check in worker.audit().checks))
