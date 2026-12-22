"""用合成数据核对列表和快速详情的旧提取续接关系。"""

import json
from pathlib import Path
from typing import Any, cast
from unittest.mock import patch

from backend.tests.test_build_read_preview import BuildReadPreviewFixture
from backend.wiki.infrastructure import resume_history
from backend.wiki.infrastructure.library_repository import LibraryRepository


class LegacyResumeLinksTests(BuildReadPreviewFixture):
    def _trace(self, task: str) -> Path:
        return self.store.path(task) / "records/trace.jsonl"

    def _write_old_request(self, task: str, parent: str, *, confirmed: bool = True) -> None:
        # 旧版首行无归档版本与续接阶段字段。其余内容无须参与发现。
        head = json.dumps({"seq": 1, "kind": "构建请求", "run_id": task, "data": {
            "confirmed": confirmed, "resume_run_id": parent,
        }}, ensure_ascii=False).encode()
        self._trace(task).write_bytes(head + b"\n" + b"{" * (2 * resume_history._REQUEST_LINE_LIMIT))

    def _detail(self, task: str) -> dict[str, Any]:
        result = self.client.get(f"{self.api}/{task}?view=progress")
        self.assertEqual(result.status_code, 200, result.text)
        return cast(dict[str, Any], result.json())

    def _listed_links(self) -> dict[str, str]:
        result = self.client.get(self.api)
        self.assertEqual(result.status_code, 200, result.text)
        return {row["run_id"]: row["latest_run_id"] for row in result.json() if "latest_run_id" in row}

    def _assert_chain(self, *chain: str) -> None:
        self.assertEqual(self._listed_links(), dict.fromkeys(chain[:-1], chain[-1]))
        for task in chain:
            with self.subTest(current=task):
                detail = self._detail(task)
                self.assertEqual([segment["run_id"] for segment in detail["history"]["segments"]], list(chain))
                self.assertEqual(detail.get("successor_run_id"), None if task == chain[-1] else chain[-1])

    def test_legacy_links_find_latest_from_every_segment_using_only_bounded_request_lines(self) -> None:
        middle = self._run("旧提取前段")
        latest = self._run("旧提取末段", status="running")
        self._write_old_request(middle, self.source)
        self._write_old_request(latest, middle)
        with (
            patch.object(resume_history, "_head", wraps=resume_history._head) as requests,
            patch.object(resume_history, "_timing", side_effect=AssertionError("不应扫描追溯档案")),
            patch.object(resume_history, "read_restricted_archive", side_effect=AssertionError("不应读受限记录")),
        ):
            self._assert_chain(self.source, middle, latest)
            self.assertEqual(self._detail(latest)["resume_run_id"], middle)
            self.assertTrue(all(call.kwargs == {"limit": resume_history._REQUEST_LINE_LIMIT}
                                for call in requests.call_args_list))

    def test_registered_resolver_and_legacy_extraction_links_share_one_chain(self) -> None:
        registered = self._run("登记解疑", source=self.source)
        middle = self._run("旧提取前段")
        tail = self._run("旧提取末段")
        self._write_old_request(middle, registered)
        self._write_old_request(tail, middle)
        latest = self._run("新的登记解疑", source=tail, status="ready")
        with patch.object(resume_history, "_head", wraps=resume_history._head) as requests:
            self._assert_chain(self.source, registered, middle, tail, latest)
        self.assertEqual({call.args[0].name for call in requests.call_args_list}, {self.source, middle, tail})
        self.assertEqual(self._detail(latest)["run"]["status"], "ready")

    def test_mixed_fork_and_mixed_cycle_withhold_all_ambiguous_successors(self) -> None:
        registered = self._run("已登记前段", source=self.source)
        old = self._run("旧提取后段")
        self._write_old_request(old, self.source)
        self.assertEqual(self._listed_links(), {})
        for task in (self.source, registered, old):
            self.assertNotIn("successor_run_id", self._detail(task))

        self._write_old_request(self.source, registered)
        self._write_old_request(old, registered, confirmed=False)
        self.assertEqual(self._listed_links(), {})
        for task in (self.source, registered):
            detail = self._detail(task)
            self.assertNotIn("successor_run_id", detail)
            self.assertTrue(any("循环" in gap for gap in detail["history"]["gaps"]))

    def test_unknown_same_library_candidate_withholds_latest_but_keeps_registered_history(self) -> None:
        known = self._run("已登记后继", source=self.source)
        candidate = self._run("首行待核候选")
        other_library = LibraryRepository(self.store).create("独立的合成库", "").library_id
        other_root = self._run("另一库原任务", library_id=other_library)
        other_tail = self._run("另一库后继", source=other_root, library_id=other_library)
        trace = self._trace(candidate)
        original = trace.read_bytes()
        for first_line in (b"{broken}\n", None):
            with self.subTest(first_line=first_line):
                if first_line is None:
                    trace.unlink()
                else:
                    trace.write_bytes(first_line)
                self.assertEqual(self._listed_links(), {other_root: other_tail})
                for task in (self.source, known):
                    detail = self._detail(task)
                    self.assertNotIn("successor_run_id", detail)
                    self.assertEqual([segment["run_id"] for segment in detail["history"]["segments"]],
                                     [self.source, known])
                    self.assertTrue(any("最新续接段待核实" in gap for gap in detail["history"]["gaps"]))
                    self.assertIsNone(detail["history"]["elapsed_ms"])
                unresolved = self._detail(candidate)
                self.assertNotIn("resume_run_id", unresolved)
                self.assertEqual([segment["run_id"] for segment in unresolved["history"]["segments"]], [candidate])
                self.assertEqual(self._detail(other_root)["successor_run_id"], other_tail)

        trace.write_bytes(original)
        self._trace(self.source).unlink()
        self.assertEqual(self._listed_links(), {self.source: known, other_root: other_tail})
        self.assertEqual(self._detail(self.source)["successor_run_id"], known)

    def test_cross_library_missing_and_corrupt_requests_do_not_invent_links(self) -> None:
        foreign_id = LibraryRepository(self.store).create("隔离的合成库", "").library_id
        foreign = self._run("隔离前驱", library_id=foreign_id)
        candidate = self._run("待核实后继")
        for payload in (foreign, "r-missing", self.source, None):
            with self.subTest(parent=payload):
                if payload is None:
                    self._trace(candidate).write_bytes(b"{broken}\n")
                else:
                    self._write_old_request(candidate, payload, confirmed=payload != self.source)
                self.assertEqual(self._listed_links(), {})

                with patch.object(resume_history, "_head", wraps=resume_history._head) as heads:
                    detail = self._detail(candidate)
                self.assertEqual({call.args[0].name for call in heads.call_args_list}, {self.source, candidate})
                self.assertNotIn("resume_run_id", detail)
                self.assertNotIn("successor_run_id", detail)
                self.assertTrue(detail["history_pending"])
                self.assertIsNone(detail["history"]["elapsed_ms"])
