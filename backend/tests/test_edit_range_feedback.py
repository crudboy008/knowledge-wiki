"""通过实际共享候选页核对整理者的局部编辑回执。"""

from unittest import TestCase

from backend.tests import test_knowledge_shared as fixtures
from backend.wiki.runtime.files import FileTools
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import JsonObject, ToolCall, tool_content
from backend.wiki.runtime.schema import parse_arguments


class EditRangeFeedbackTests(TestCase):
    def setUp(self) -> None:
        self.scenario = fixtures.SharedKnowledgeTest()
        self.addCleanup(self.scenario.doCleanups)
        self.scenario.setUp()
        self.key = self.scenario.seed()
        self.before = self.scenario.worker._pages[self.key]
        self.header_end = self.before.lines.index("---", 1) + 1
        self.last = len(self.before.lines)
        _, self.tools = self.scenario.open("organizer")

    @staticmethod
    def submit(tools: FileTools, payload: JsonObject) -> JsonObject:
        tools.begin_response()
        call = ToolCall("offline-edit", "edit_page", tool_content(payload))
        return ToolLoop._execute(tools, call, lambda: None, describe=True).data

    def test_range_rejections_explain_actual_failure_and_valid_shapes(self) -> None:
        read = self.scenario.read(self.tools, self.key, 1, self.last)
        cases: tuple[tuple[JsonObject, str], ...] = (
            ({"start": self.last}, "只提供了"),
            ({"end": self.last}, "只提供了"),
            ({"start": self.last, "end": self.last - 1}, "起行晚于末行"),
            ({"start": 1, "end": self.last}, "请使用正式文件编辑工具修订页首"),
            ({"start": self.last + 1, "end": self.last + 1}, "超出当前页末行"),
        )
        for positions, reason in cases:
            with self.subTest(positions=positions):
                rejected = self.submit(self.tools, {
                    "page_id": self.key, "content": "这段失败草稿不得回显", **positions,
                })
                self.assertEqual(rejected["code"], "INVALID_ARGUMENT")
                self.assertIn(reason, str(rejected["message"]))
                self.assertNotIn("这段失败草稿不得回显", tool_content(rejected))
                self.assertEqual(self.scenario.worker._pages[self.key], self.before)
                next_action = rejected["next_action"]
                assert isinstance(next_action, dict)
                self.assertEqual(next_action["页首末行"], self.header_end)
                self.assertEqual(next_action["当前页末行"], self.last)
                for key in ("追加参数示意", "单行替换参数示意"):
                    shape = next_action[key]
                    assert isinstance(shape, dict)
                    parse_arguments("edit_page", tool_content(shape))

        corrected = self.submit(self.tools, {
            "page_id": self.key, "content": f"甲公司登记编号为 ZZ-001。[{read['citations'][0]}]",
            "start": self.last, "end": self.last,
        })
        self.assertTrue(corrected["ok"])
        self.assertIn("登记编号为 ZZ-001", self.scenario.worker._pages[self.key].lines[-1])

    def test_range_feedback_does_not_bypass_permissions_or_read_requirements(self) -> None:
        for target, code in (("_schema", "FORBIDDEN"), (self.key, "INVALID_ARGUMENT")):
            with self.subTest(target=target):
                payload: JsonObject = {"page_id": target, "content": "合成草稿", "start": self.last}
                rejected = self.submit(self.tools, payload)
                self.assertEqual(rejected["code"], code)
                self.assertNotIn("next_action", rejected)
        self.assertEqual(self.scenario.worker._pages[self.key], self.before)
