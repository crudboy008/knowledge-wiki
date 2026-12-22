"""用合成文件验证集中解疑指令及全清单结算。"""

import json
from asyncio import Event
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any
from unittest import IsolatedAsyncioTestCase

from backend.tests.test_public_build import _Model
from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.domain.materials import SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, ToolCall, Usage

_PAGE = "wiki/entities/star.md"
_QUESTIONS = ("wiki/open_questions/questions-d0001.md", "wiki/open_questions/questions-d0002.md")
_LOW_VALUE = ("第一份原件的封面配色？", "第一份原件的页脚字号？")
_INSUFFICIENT = "附件的批准日期？"
_DRAFTS = (
    (*_LOW_VALUE, *(f"第一份资料的第 {number} 项完成登记了吗？" for number in range(1, 5))),
    (*(f"第二份资料的第 {number} 项完成登记了吗？" for number in range(1, 6)), _INSUFFICIENT),
)


class _PriorityModel(_Model):
    resolver_prompt: str
    rejected_counts: dict[str, int] | None = None
    retain_extra = False

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        self.assert_schema(request)
        outputs = [json.loads(str(message["content"])) for message in request.messages if message["role"] == "tool"]
        if outputs and not outputs[-1]["ok"]:
            missing = outputs[-1].get("missing", {})
            assert request.role == "resolver" and "冻结疑问实际数量" in missing, outputs[-1]
            self.rejected_counts = missing["冻结疑问实际数量"]
            assert missing["本轮剩余名额"] == 1
            assert "待查疑问" not in missing
        commands: list[tuple[str, dict[str, Any]]]
        if request.role == "extractor":
            commands = [
                ("read", {"file_path": "wiki/_schema.md"}),
                ("read", {"file_path": "batches/b0001/d0001.txt"}),
                ("read", {"file_path": "batches/b0001/d0002.txt"}),
                ("glob", {"pattern": "**/*.md", "path": "wiki"}),
                ("write", {"file_path": _PAGE, "content": f"# 星桥\n{self.fact}"}),
                *(("write", {"file_path": path, "content": "\n".join(questions)})
                  for path, questions in zip(_QUESTIONS, _DRAFTS)),
                ("finish", {"result": {"documents_filed": ["d0001.txt", "d0002.txt"]}}),
            ]
        else:
            assert request.role == "resolver"
            commands = [("read", {"file_path": path}) for path in (*_QUESTIONS, _PAGE)]
            if len(outputs) >= len(commands):
                first, second, proof = (output["data"] for output in outputs[:3])
                assert len(first["lines"]) == len(second["lines"]) == 6
                for path, rows in zip(_QUESTIONS, (first["lines"][2:], second["lines"])):
                    for row in rows:
                        if _INSUFFICIENT in row:
                            updated = row.replace("状态：待解决", "状态：当前资料不足", 1) + (
                                f" | 说明：登记页未记录批准日期 | 待补：批准附件 | 查读：{proof['lookup_id']}"
                            )
                        else:
                            updated = row.replace("状态：待解决", "状态：已解决", 1) + (
                                f" | 说明：已核对登记事实 | 回链：[[star]] | 依据行：2"
                                f" | 处置依据：[d0001-c0001] | 查读：{proof['lookup_id']}"
                            )
                        commands.append(("edit", {"file_path": path, "old_string": row, "new_string": updated}))
                before_gap = {"resolved": 9, "unresolvable": 0, "still_open": 3}
                commands.insert(-1, ("finish", {"result": before_gap}))
                if self.retain_extra:
                    row = first["lines"][0]
                    updated = row.replace("状态：待解决", "状态：当前资料不足", 1) + (
                        f" | 说明：登记页没有版式信息 | 待补：原版式样 | 查读：{proof['lookup_id']}"
                    )
                    commands.append(("edit", {"file_path": _QUESTIONS[0], "old_string": row, "new_string": updated}))
                commands.append(("finish", {"result": {"resolved": 9, "unresolvable": 1 + self.retain_extra,
                                                        "still_open": 2 - self.retain_extra}}))
            if not outputs:
                self.resolver_prompt = str(request.messages[0]["content"])

        tool, params = commands[len(outputs)]
        yield ModelReply(calls=(ToolCall(f"{request.role}-{len(outputs)}", tool, json.dumps(params, ensure_ascii=False)),),
                         usage=Usage(120, 28, None))


class ResolverPriorityTests(IsolatedAsyncioTestCase):
    async def test_ordinary_role_prioritizes_across_files_and_leaves_unselected(self) -> None:
        prompt = await self.run_resolution(general_materials=False)
        self.assertNotIn("交易团队", prompt)

    async def test_general_materials_role_uses_one_queue(self) -> None:
        prompt = await self.run_resolution(general_materials=True)
        self.assertIn("读者对适用范围、具体条件、冲突或风险的理解", prompt)
        self.assertNotIn("交易团队", prompt)

    async def test_valid_extra_disposition_keeps_real_counts(self) -> None:
        await self.run_resolution(general_materials=False, retain_extra=True)

    async def run_resolution(self, *, general_materials: bool, retain_extra: bool = False) -> str:
        with TemporaryDirectory() as temporary:
            root = Path(temporary)
            raw = root / "text"
            raw.mkdir()
            documents = tuple(
                prepare_document(doc_id, SourceInput(f"合成登记-{doc_id}.txt", text.encode(), simulated=True))
                for doc_id, text in (("d0001", "星桥的登记事项均已实施登记。"), ("d0002", "星桥提交登记资料。"))
            )
            for document in documents:
                (raw / f"{document.doc_id}.txt").write_bytes(document.text.encode())

            messages: list[str] = []

            async def emit(event: Progress) -> None:
                if event.message.startswith("解疑进度："):
                    messages.append(event.message)

            model = _PriorityModel()
            model.retain_extra = retain_extra
            loop = ToolLoop(model, general_materials=general_materials)
            worker = KnowledgeWorker(loop, prepare_batches("synthetic", documents), raw, root / "wiki", emit)
            await worker.execute(StageTask("extractor", "提取 {批次目录}", "b0001", 1), Event())
            frozen = worker._issues.copy()
            self.assertEqual(len(frozen), 12)
            await worker.execute(StageTask("resolver", "集中解疑", None, 1), Event())

            groups = worker._resolution_groups()
            self.assertEqual({issue_id for group in groups.values() for issue_id in group}, set(frozen))
            self.assertEqual(len(groups["resolved"]), 9)
            self.assertCountEqual([worker._issues[key].question for key in groups["unresolvable"]],
                                  [_INSUFFICIENT, *(_LOW_VALUE[:1] if retain_extra else ())])
            self.assertCountEqual([worker._issues[key].question for key in groups["still_open"]], _LOW_VALUE[retain_extra:])
            for key in groups["still_open"]:
                self.assertEqual(worker._issues[key], frozen[key])
            self.assertEqual(model.rejected_counts, {"resolved": 9, "unresolvable": 0, "still_open": 3})
            self.assertIn(f"集中解疑完成时已解决 9 项、材料不足 {1 + retain_extra} 项、未处理 {2 - retain_extra} 项",
                          worker.audit().checks)
            self.assertEqual(messages[0], "解疑进度：已查 0 / 10 项，待查名额 10 项，未处理 12 项（全清单 12 项）。")
            self.assertEqual(messages[-1], f"解疑进度：已查 {10 + retain_extra} / 10 项，待查名额 0 项，"
                                           f"未处理 {2 - retain_extra} 项（全清单 12 项）。其中未入选 {2 - retain_extra} 项。")

        prompt = model.resolver_prompt
        self.assertIn("统一队列", prompt)
        self.assertIn("优先级最高的十项", prompt)
        self.assertIn("不足十项时全部入选", prompt)
        self.assertIn("发现新证据时可以在本轮结束前修正判断", prompt)
        self.assertIn("按全部冻结疑问统计", prompt)
        return prompt
