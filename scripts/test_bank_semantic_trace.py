"""验证银行评测查读适配的离线行为。"""

import json
import tempfile
import unittest
from copy import deepcopy
from pathlib import Path
from typing import Any

from scripts.bank_semantic_trace import delivered


class BankSemanticTraceTest(unittest.TestCase):
    def setUp(self) -> None:
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        root = Path(sandbox.name)
        self.path = root / "BF-TEST.jsonl"
        self.wiki = root / "runs" / "r-example" / "wiki"
        folder = self.wiki / "entities"
        folder.mkdir(parents=True)
        self.lines = ["---", "name: demo", "---", "# 办理条件", "正文第一行", "正文第二行",
                      "未读夹层", "在同段的读回行", "", "- 材料一", "  续行与来源 | 附件",
                      "- 材料二", "", "名称 | 用途", "--- | ---", "材料甲 | 用途甲", "材料乙 | 未读",
                      "<!-- 系统维护区开始 -->", "自动目录", "<!-- 系统维护区结束 -->"]
        (folder / "demo.md").write_text("\n".join(self.lines) + "\n", encoding="utf-8")
        self.identity = {"案例编号": "BF-TEST", "版本编号": "r-example", "会话编号": "chat-1", "执行流编号": "flow-1"}
        self.answer: dict[str, Any] = {**self.identity, "轮次": 1, "应用终态": "done"}
        self.rows: list[dict[str, Any]] = []
        self._add("开始", **self.identity, 会话轮次=1, 侧="wiki")
        self._send(1, [])

    def _add(self, kind: str, **fields: Any) -> dict[str, Any]:
        row = {"事件": kind, "事件号": len(self.rows) + 1, "追踪号": "trace-1", **fields}
        self.rows.append(row)
        return row

    def _send(self, round_no: int, tools: list[dict[str, Any]], receipt: str = "模型回执") -> None:
        feedback = {"模型轮次": round_no, "本次新增工具事件": [row["事件号"] for row in tools],
                    "工具关联": [{key: row[key] for key in ("模型轮次", "序号", "调用编号")} for row in tools]}
        self._add("准备发送", **feedback)
        if receipt:
            self._add(receipt, **feedback)

    def _tool(self, position: int, tool: str, **details: Any) -> dict[str, Any]:
        fields = {"模型轮次": 1, "序号": position, "调用编号": f"call-{position}",
                  "工具": tool, "成功": True, "重放": False, "范围": "wiki", **details}
        return self._add("工具", **fields)

    def _read(self, position: int, start: int, end: int, **details: Any) -> dict[str, Any]:
        fields = {"页面": "demo", "实际起行": start, "实际末行": end, "总行数": len(self.lines),
                  "正文": self.lines[start - 1:end], **details}
        return self._tool(position, "read_lines", **fields)

    def _end(self, pending: list[dict[str, Any]] | None = None) -> None:
        self._add("终态", 状态=self.answer["应用终态"], 未获下一轮完整回执的工具事件=[
            row["事件号"] for row in pending or []])

    def _result(self, suffix: bytes = b"") -> tuple[list[dict[str, Any]], str]:
        content = "".join(json.dumps(row, ensure_ascii=False) + "\n" for row in self.rows)
        self.path.write_bytes(content.encode("utf-8") + suffix)
        return delivered(self.answer, self.path, self.wiki)

    def test_merges_overlaps_without_gap_and_excludes_directory_search_replay_and_failure(self) -> None:
        tools = [self._read(1, 1, 6), self._read(2, 5, 6), self._read(3, 8, 16), self._read(4, 18, 20),
                 self._read(5, 7, 7, 重放=True), self._read(6, 17, 17, 成功=False),
                 self._tool(7, "list_pages", 目录页=[{"页面": "demo"}]),
                 self._tool(8, "search", 命中=[{"页面": "demo", "行号": 17, "末行": 17}]),
                 self._read(9, 1, 3, 页面="_index")]
        self._send(2, tools)
        self._end()
        segments, status = self._result()
        self.assertEqual(status, "完整")
        self.assertEqual([(row["起行"], row["末行"], row["正文"]) for row in segments], [
            (5, 6, "正文第一行\n正文第二行"), (8, 8, "在同段的读回行"),
            (10, 11, "- 材料一\n  续行与来源 | 附件"), (12, 12, "- 材料二"), (14, 14, "名称 | 用途"),
            (16, 16, "材料甲 | 用途甲"),
        ])
        self.assertTrue(all(set(row) == {"页面", "起行", "末行", "正文"} for row in segments))

    def test_valid_empty_context_is_different_from_unconfirmed_delivery(self) -> None:
        self._end()
        self.assertEqual(self._result(), ([], "完整"))
        self.rows.pop()
        read = self._read(1, 5, 5)
        self._send(2, [read], "模型请求未完成")
        self.answer["应用终态"] = "failed"
        self._end([read])
        self.assertEqual(self._result(), ([], "工具已返回，送达未知"))

    def test_partial_file_only_returns_previously_confirmed_body(self) -> None:
        first = self._read(1, 5, 5)
        self._send(2, [first])
        second = self._read(1, 6, 6, 模型轮次=2)
        self._send(3, [second], "")
        rows, status = self._result(b'{"cut"')
        self.assertEqual(status, "工具已返回，送达未知")
        self.assertEqual(rows, [{"页面": "demo", "起行": 5, "末行": 5, "正文": "正文第一行"}])

    def test_rejects_answer_binding_receipt_binding_and_body_tampering(self) -> None:
        read = self._read(1, 5, 6)
        self._send(2, [read])
        self._end()
        original = deepcopy(self.rows)
        variants: tuple[tuple[int, str, object], ...] = (
            (0, "执行流编号", "other-flow"), (3, "正文", ["改文", "正文第二行"]),
            (3, "实际末行", 9), (4, "本次新增工具事件", []),
            (5, "工具关联", [{"模型轮次": 1, "序号": 1, "调用编号": "other-call"}]),
            (5, "模型轮次", 3), (6, "追踪号", "wrong-trace"), (6, "状态", "failed"),
        )
        for index, key, value in variants:
            with self.subTest(index=index, key=key):
                self.rows = deepcopy(original)
                self.rows[index][key] = value
                segments, state = self._result()
                self.assertEqual(segments, [])
                self.assertTrue(state.startswith("查读证据无效"))

    def test_new_format_requires_every_row_bound_to_same_batch_and_attempt(self) -> None:
        read = self._read(1, 5, 5)
        self._send(2, [read])
        self._end()
        self.answer.update(批次编号="batch-1", 重复序号=2)
        for row in self.rows:
            row.update(**self.identity, 日志格式=2, 侧="wiki", 会话轮次=1, 批次编号="batch-1", 重复序号=2)
        self.assertEqual(self._result()[1], "完整")
        self.rows[-2]["重复序号"] = 1
        self.assertEqual(self._result()[0], [])
        self.assertTrue(self._result()[1].startswith("查读证据无效"))

    def test_missing_log_and_extra_bytes_after_termination_are_incomplete(self) -> None:
        self.assertEqual(delivered(self.answer, self.path, self.wiki), ([], "查读日志或 Wiki 正文缺失"))
        self._end()
        self.assertTrue(self._result(b'corrupt')[1].startswith("查读证据无效"))


if __name__ == "__main__":
    unittest.main()
