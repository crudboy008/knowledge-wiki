"""用合成资料核对构建结束失败的工具回填。"""

from pathlib import Path
from tempfile import TemporaryDirectory
from unittest import TestCase

from backend.wiki.runtime.files import Document, Evidence, FileTools, Fragment, Issue, Page, PageInfo, RuntimeContext, Span
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import JsonObject, ToolCall, tool_content
from backend.wiki.runtime.schema import ReadLines


def checkpoint() -> None:
    """允许离线工具执行。"""


class FinishFeedbackTests(TestCase):
    def setUp(self) -> None:
        directory = self.enterContext(TemporaryDirectory())
        root = Path(directory)
        source = root / "raw"
        wiki = root / "wiki"
        source.mkdir()
        wiki.mkdir()
        (source / "d1.txt").write_text("交易对价为八元\n", encoding="utf-8")
        (wiki / "p1.md").write_text("交易对价为八元。[c1]\n", encoding="utf-8")
        raw = Document("d1", "v1", Path("d1.txt"), (Fragment("f1", "b1", Span(1, 1)),),
                       (Evidence("c1", Span(1, 1)),))
        page = Page(PageInfo("p1", "entities", "交易对价"), "v1", "candidate", Path("p1.md"),
                    (Evidence("c1", Span(1, 1)),))
        prior = Issue("prior-issue", "v1", "f1", "d1", "b1", "extractor", "价格是多少？", ("c1",), "核实对价")
        self.tools = FileTools(RuntimeContext("analyzer", "v1", True, "b1"), raw_root=source, wiki_root=wiki,
                               documents=(raw,), pages=(page,), issues=(prior,))
        self.tools.begin()

    def submit(self, result: JsonObject) -> JsonObject:
        call = ToolCall("offline-finish", "finish", tool_content({"result": result}))
        return ToolLoop._execute(self.tools, call, checkpoint, describe=True).data

    def read_proof(self) -> None:
        self.tools.execute(ReadLines(scope="raw", target="d1", start=1, end=1), checkpoint)
        self.tools.execute(ReadLines(scope="wiki", target="p1", start=1, end=1), checkpoint)

    def test_historical_issue_is_not_a_current_registration(self) -> None:
        self.read_proof()
        rejected = self.submit({"issues": ["prior-issue"]})
        self.assertEqual(rejected["code"], "INVALID_RESULT")
        self.assertIn("登记", str(rejected["message"]))
        self.assertIn("回链", str(rejected["message"]))
        self.assertEqual(rejected["missing"], {"本次登记疑问": []})
        self.assertNotIn("prior-issue", tool_content(rejected))
        accepted = self.submit({})
        self.assertEqual(accepted["data"], {"fragments": ["f1"], "issues": [], "no_facts": []})

    def test_existing_facts_cannot_be_reported_as_no_facts(self) -> None:
        self.read_proof()
        result: JsonObject = {"no_facts": [{"fragment_id": "f1", "reason": "没有可用事实"}]}
        rejected = self.submit(result)
        self.assertEqual(rejected["code"], "INVALID_RESULT")
        self.assertEqual(rejected["missing"], {"已有事实但被报为无事实的片段": ["f1"]})
        self.assertEqual(self.submit({})["ok"], True)

    def test_wrong_fragment_list_reveals_only_current_batch_ids(self) -> None:
        self.read_proof()
        rejected = self.submit({"fragments": ["untrusted-value"]})
        self.assertEqual(rejected["code"], "INVALID_RESULT")
        self.assertEqual(rejected["missing"], {"本批片段": ["f1"]})
        self.assertNotIn("untrusted-value", tool_content(rejected))
        self.assertEqual(self.submit({})["ok"], True)

    def test_analyzer_receives_the_outer_result_shape(self) -> None:
        self.read_proof()
        call = ToolCall("offline-finish", "finish", "{}")
        rejected = ToolLoop._execute(self.tools, call, checkpoint, describe=True).data
        self.assertEqual(rejected["code"], "INVALID_ARGUMENT")
        self.assertIn('{"result":{}}', str(rejected["message"]))
        self.assertEqual(self.submit({})["ok"], True)
