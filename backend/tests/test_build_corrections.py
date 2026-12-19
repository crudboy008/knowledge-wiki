"""隔离服务中核对纠错请求、受限档案、普通进度和实际交付的同一行正文。"""

import json
import tempfile
import unittest
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.tests.test_public_build import _Model, _directory
from backend.wiki.main import create_app
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, ToolCall, Usage

_TEXT = (r"金额<100万元 [注：不含上限] `编号` 说明\* https://example.invalid/?q=[d9998-c0001]"
         r" \[[literal]] \[d9997-c0001] https://example.invalid/?page=[[literal]]")
_LINE = f"- 方案 A {_TEXT} [[d9999-c0001]] [d0001-c0001] [来源：合成材料 | 截至：2024-05]"
_PATH = "wiki/entities/star.md"


class _CorrectionModel(_Model):
    def __init__(self) -> None:
        super().__init__()
        self.fact = _LINE
        self.failed = ToolCall("edit-attempt", "edit", json.dumps(
            {"file_path": _PATH, "old_string": "方案  A", "new_string": "仅供纠错的初稿"}, ensure_ascii=False,
        ))
        self.feedback: dict[str, Any] = {}

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        if request.role != "organizer":
            async for reply in super().receive(request):
                yield reply
            return
        replies = [m for m in request.messages if m["role"] == "tool"]
        if len(replies) == 1:
            call = self.failed
        elif len(replies) == 2:
            assert request.messages[-2]["tool_calls"] == [self.failed.message()]
            assert replies[-1]["tool_call_id"] == self.failed.id
            self.feedback = json.loads(str(replies[-1]["content"]))
            action = self.feedback["next_action"]
            location = action["matches"][0]
            assert action["file_path"] == _PATH
            assert location["lines"] == [_LINE]
            old = location["lines"][0]
            call = ToolCall("edit-fixed", "edit", json.dumps({
                "file_path": _PATH, "old_string": old, "new_string": old.replace("方案 A", "方案 甲"),
            }, ensure_ascii=False))
        elif 4 <= len(replies) < 7:
            if len(replies) == 4:
                assert "方案 甲" in str(replies[-1]["content"])
            name, args = _directory()[len(replies) - 4]
            call = ToolCall(f"catalog-{len(replies)}", name, json.dumps(args, ensure_ascii=False))
        elif len(replies) == 7:
            assert "知识索引" in str(replies[-1]["content"])
            call = ToolCall("submit", "finish", '{"result":{"index_entries":3}}')
        else:
            assert len(replies) in (0, 3)
            call = ToolCall(f"read-{len(replies)}", "read", json.dumps({"file_path": _PATH}))
        yield ModelReply(calls=(call,), usage=Usage(100, 20, None))


class BuildCorrectionTests(unittest.TestCase):
    def test_real_record_sink_and_public_readers_after_correction(self) -> None:
        model = _CorrectionModel()
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("backend.wiki.main.project_key", return_value=None),
            patch("backend.wiki.main.ApplicationModel", return_value=model),
        ):
            root = Path(directory)
            with TestClient(create_app(data_dir=root, sample_root=root / "unused")) as client:
                accepted = client.post("/api/v1/runs", headers={"Idempotency-Key": "correction"},
                                       files={"files": ("合成材料.txt", f"星桥方案 A 即方案甲。{_TEXT}".encode())},
                                       data={"confirmed": "true"})
                self.assertEqual(accepted.status_code, 202, accepted.text)
                url = "/api/v1/runs/" + accepted.json()["run_id"]
                events = client.get(url + "/events")
                detail = client.get(url)
                self.assertEqual(detail.json()["run"]["status"], "ready", detail.json()["report"])
                for text in (events.text, detail.text):
                    self.assertNotIn("仅供纠错的初稿", text)
                    self.assertNotIn("不含上限", text)
                page = client.get(url + "/pages/star").json()
                self.assertIn(f"方案 甲 {_TEXT}", page["markdown"])
                self.assertIn("d9999-c0001（待补知识页）", page["markdown"])
                self.assertEqual(page["citations"], ["d0001-c0001"])
                self.assertEqual(client.get(url + "/citations/d0001-c0001").status_code, 200)
            trace, = root.rglob("records/trace.jsonl")
            rows = [json.loads(line) for line in trace.read_bytes().splitlines()]
            failed, = [row["data"] for row in rows if row["kind"] == "工具拒绝"
                       and row["data"].get("call_id") == model.failed.id]
            self.assertEqual(failed["arguments"], model.failed.arguments)
            self.assertEqual(failed["result"], model.feedback)
            self.assertTrue(any(row["kind"] == "工具回执" and row["data"]["call_id"] == "submit"
                                for row in rows))
