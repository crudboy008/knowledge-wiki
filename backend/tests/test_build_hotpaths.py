"""合成材料下验证候选和事件复用不跳过原有检查。"""

import json
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import cast
from unittest import TestCase
from unittest.mock import patch

from backend.tests.test_knowledge import KnowledgeFixtureModel, LegacyKnowledgeWorker, knowledge_fixture_run
from backend.wiki.application.build_ports import Progress
from backend.wiki.domain.materials import RunRecord
from backend.wiki.infrastructure import build_repository as repository
from backend.wiki.runtime import knowledge
from backend.wiki.runtime.files import PageInfo, PageSnapshot
from backend.wiki.runtime.knowledge_files import _READ_CHUNK_BYTES, read_bytes
from backend.wiki.runtime.knowledge_pages import candidate_bytes, initial_pages, snapshot_bytes
from backend.wiki.runtime.loop import ToolLoop, _ContextSize
from backend.wiki.runtime.protocol import (
    Json, JsonObject, ModelReply, ModelRequest, RuntimeFailure, ToolCall, request_bytes,
)


class CandidateReuseTests(TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        root = Path(temp.name)
        raw = root / "text"
        raw.mkdir()
        prepared = knowledge_fixture_run()
        for document in prepared.documents:
            (raw / f"{document.doc_id}.txt").write_bytes(document.text.encode("utf-8"))

        async def emit(_: Progress) -> None:
            pass

        model = KnowledgeFixtureModel()
        self.worker = LegacyKnowledgeWorker(ToolLoop(model), prepared, raw, root / "wiki", emit)
        self.addCleanup(lambda: self.assertEqual(model.requests, []))
        self.worker._files.initialize()
        self.page = PageSnapshot(PageInfo("sample-entity", "entities", "样例"), ("原始正文",), ())
        self.worker._commit({**initial_pages(), self.page.info.id: self.page}, {}, "合成初始化")

    def test_update_and_remove_serialize_only_changed_page(self) -> None:
        key = self.page.info.id
        revised = replace(self.page, lines=("新版正文",))
        with patch.object(knowledge, "snapshot_bytes", wraps=snapshot_bytes) as serialize:
            self.worker._commit({key: revised}, {}, "修订合成页")
            self.worker._files.check(candidate_bytes(self.worker._pages))
            self.worker._commit({key: replace(revised)}, {}, "同内容提交")
            self.worker._commit({key: None}, {}, "删除合成页")
        serialize.assert_called_once_with(revised)
        self.worker._files.check(candidate_bytes(self.worker._pages))
        self.assertNotIn(key, self.worker._serialized_pages)

    def test_verified_read_preserves_chunk_boundaries_and_file_size_limit(self) -> None:
        target = self.worker._files.root / "entities" / "sample-entity.md"
        data = b"x" * _READ_CHUNK_BYTES + "中".encode()
        with patch("backend.wiki.runtime.knowledge_files._MAX_BYTES", len(data)):
            for size in (0, _READ_CHUNK_BYTES - 1, _READ_CHUNK_BYTES, len(data)):
                with self.subTest(size=size):
                    target.write_bytes(data[:size])
                    self.assertEqual(read_bytes(target), data[:size])
            target.write_bytes(data + b"!")
            with self.assertRaises(RuntimeFailure) as error:
                read_bytes(target)
            self.assertEqual(error.exception.code, "BUDGET_EXHAUSTED")

    def test_replace_unchanged_file_does_not_bypass_integrity_check(self) -> None:
        target = self.worker._files.root / "entities" / "sample-entity.md"
        substitute = target.with_suffix(".tmp")
        substitute.write_bytes(target.read_bytes().replace("原".encode(), "伪".encode()))
        substitute.replace(target)
        added = PageSnapshot(PageInfo("next-entity", "entities", "新增样例"), ("新增正文",), ())
        with self.assertRaises(RuntimeFailure):
            self.worker._commit({added.info.id: added}, {}, "校验原有页面")
        self.assertNotIn(added.info.id, self.worker._pages)
        self.assertTrue(self.worker._unsafe)


class EventLogReuseTests(TestCase):
    def setUp(self) -> None:
        temp = TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.path = Path(temp.name) / "events.jsonl"
        self.run_record = RunRecord("fixture", "running", None, "提取", "now", None, False)
        self.log = repository._EventLog()
        self.path.write_bytes(self.event_line(1))

    def event_line(self, sequence: int, **fields: object) -> bytes:
        data = {
            "run_id": self.run_record.run_id, "seq": sequence, "status": "running", "phase": "提取",
            "agent": "extractor", "batch": "b0001", "doc_ids": ["d0001"], "message": "原始进度",
            "tool": None, "elapsed_ms": 1, "at": "now", **fields,
        }
        return (json.dumps(data, ensure_ascii=False) + "\n").encode("utf-8")

    def test_validated_prefix_and_new_append_incremental_read(self) -> None:
        self.log.read(self.path, self.run_record, 0)
        with patch.object(json, "loads", wraps=json.loads) as parse:
            docs = ["d0002"]
            self.log.append(self.path, self.run_record, Progress("提取", "下一条"), docs)
            docs.append("d0003")
            with self.path.open("ab") as stream:
                stream.write(self.event_line(3, usage={"invalid": True}))
            events, count, sealed = self.log.read(self.path, self.run_record, 1)
            self.assertEqual(parse.call_count, 1)
        self.assertEqual((count, sealed), (3, False))
        self.assertEqual([event["seq"] for event in events], [2, 3])
        self.assertEqual(events[0]["doc_ids"], ["d0002"])
        self.assertNotIn("usage", events[1])
        cast(list[str], events[0]["doc_ids"]).clear()
        restarted = repository._EventLog()
        self.assertEqual(self.log.read(self.path, self.run_record, 0), restarted.read(self.path, self.run_record, 0))

    def test_replacement_even_with_same_length_and_time_is_revalidated(self) -> None:
        from os import utime

        self.log.read(self.path, self.run_record, 0)
        before = self.path.stat()
        replacement = self.path.with_suffix(".tmp")
        replacement.write_bytes(self.event_line(2))
        utime(replacement, ns=(before.st_atime_ns, before.st_mtime_ns))
        replacement.replace(self.path)
        self.assertEqual(self.path.stat().st_size, before.st_size)
        with self.assertRaisesRegex(ValueError, "编号"):
            self.log.read(self.path, self.run_record, 1)
        with self.assertRaisesRegex(ValueError, "编号"):
            self.log.append(self.path, self.run_record, Progress("提取", "不应写入"))
        self.assertEqual(self.path.read_bytes(), self.event_line(2))

    def test_read_rejects_cached_prefix_from_another_run_at_same_path(self) -> None:
        self.log.read(self.path, self.run_record, 0)
        other = replace(self.run_record, run_id="other")

        with self.assertRaisesRegex(ValueError, "编号"):
            self.log.read(self.path, other, 1)

        self.path.write_bytes(self.event_line(1, run_id=other.run_id))
        events, total, sealed = self.log.read(self.path, other, 0)
        self.assertEqual((events[0]["run_id"], total, sealed), (other.run_id, 1, False))

    def test_append_rejects_cached_prefix_from_another_run_at_same_path(self) -> None:
        self.log.read(self.path, self.run_record, 0)
        other = replace(self.run_record, run_id="other")
        original = self.path.read_bytes()

        with self.assertRaisesRegex(ValueError, "编号"):
            self.log.append(self.path, other, Progress("提取", "不应写入"))

        self.assertEqual(self.path.read_bytes(), original)
        self.log.append(self.path, self.run_record, Progress("提取", "原任务继续"))
        events, total, _ = self.log.read(self.path, self.run_record, 1)
        self.assertEqual((events[0]["run_id"], events[0]["seq"], total), (self.run_record.run_id, 2, 2))

    def test_partial_write_is_rejected_until_repaired_and_terminal_stays_ordered(self) -> None:
        initial = self.path.read_bytes()
        self.log.read(self.path, self.run_record, 0)
        broken = initial + self.event_line(2)[:-1]
        self.path.write_bytes(broken)
        with self.assertRaisesRegex(ValueError, "不完整"):
            self.log.append(self.path, self.run_record, Progress("提取", "不应写入"))
        self.assertEqual(self.path.read_bytes(), broken)
        terminal = replace(self.run_record, status="cancelled", phase=None, cancel_requested=True)
        self.path.write_bytes(initial + self.event_line(2, status="cancelled", phase=None))
        events, count, sealed = self.log.read(self.path, terminal, 1)
        self.assertEqual((events[0]["status"], count, sealed), ("cancelled", 2, True))
        with self.assertRaisesRegex(ValueError, "状态不一致"):
            self.log.read(self.path, self.run_record, 0)
        self.path.write_bytes(self.path.read_bytes() + self.event_line(3))
        with self.assertRaisesRegex(ValueError, "顺序"):
            self.log.read(self.path, terminal, 0)

    def test_oversized_history_uses_full_validation_without_retaining_cache(self) -> None:
        with patch.object(repository, "_EVENT_CACHE_COUNT", 1):
            self.log.append(self.path, self.run_record, Progress("提取", "超过缓存条数"))
            self.assertIsNone(self.log._prefix)
            with patch.object(json, "loads", wraps=json.loads) as parse:
                events, total, _ = self.log.read(self.path, self.run_record, 1)
            self.assertEqual((total, events[0]["seq"], parse.call_count), (2, 2, 2))
            self.assertIsNone(self.log._prefix)


class ContextSizeReuseTests(TestCase):
    def test_exact_wire_size_and_no_full_reencode_for_same_prefix(self) -> None:
        tools: tuple[JsonObject, ...] = ({"type": "function", "function": {"name": "read"}},)
        empty = ModelRequest("resolver", (), tools)
        old, _ = _ContextSize.measure(empty, None)
        initial = replace(empty, messages=({"role": "user", "content": "样例 😃 \n \""},))
        first = ModelReply(calls=(ToolCall("a", "read", '{"路径":"样例"}'),)).tool_message()
        extended = replace(initial, messages=(*initial.messages, first,
            {"role": "tool", "tool_call_id": "a", "content": '{"ok":true,"data":"原样"}'}))
        with patch("backend.wiki.runtime.loop.request_bytes") as full:
            started, prefix = _ContextSize.measure(initial, old)
            measured, next_prefix = _ContextSize.measure(extended, started)
        full.assert_not_called()
        self.assertTrue(prefix and next_prefix)
        self.assertEqual(started.size, request_bytes(initial))
        self.assertEqual(measured.size, request_bytes(extended))

        for changed in (replace(extended, tools=()), replace(extended, max_tokens=200),
                        replace(extended, messages=extended.messages[1:]), replace(extended, stream_text=True)):
            with self.subTest(request=changed):
                fallback, prefix = _ContextSize.measure(changed, measured)
                self.assertFalse(prefix)
                self.assertEqual(fallback.size, request_bytes(changed))

    def test_wire_distinct_values_and_in_place_changes_invalidate_prefix(self) -> None:
        nested: list[Json] = [1, 0.0, True]
        function: JsonObject = {"name": "read"}
        first = ModelRequest(
            "resolver", ({"role": "tool", "content": {"nested": nested}},),
            ({"type": "function", "function": function},),
        )
        measured, _ = _ContextSize.measure(first, None)
        nested[0] = True
        nested[1] = -0.0
        nested[2] = 1.0
        self.assertEqual(nested, [1, 0.0, True])
        changed, prefix = _ContextSize.measure(first, measured)
        self.assertFalse(prefix)
        self.assertEqual(changed.size, request_bytes(first))
        self.assertNotEqual(changed.size, measured.size)

        function["name"] = "search"
        updated, prefix = _ContextSize.measure(first, changed)
        self.assertFalse(prefix)
        self.assertEqual(updated.size, request_bytes(first))
