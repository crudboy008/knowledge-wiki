"""以合成原文验证正式构建角色取得的工具、结果和发布候选。"""

from __future__ import annotations

import json
import tempfile
import unittest
from asyncio import Event
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from unittest.mock import patch

from fastapi.testclient import TestClient

from backend.tests.test_one_entry import create_fixture_app
from backend.wiki.application.build_ports import Progress, StageTask
from backend.wiki.application.build_records import recording
from backend.wiki.domain.materials import SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, ToolCall, Usage


def _directory(review: bool = False) -> list[tuple[str, dict[str, Any]]]:
    path = "wiki/_index.md"
    content = ("# 知识索引\n\n## 从哪里开始\n登记见 [[star]]。\n\n## 办理事项\n"
               "- [[star]] — 登记条件\n- [[escalations]] — 风险\n- [[_schema]] — 规范")
    if review:
        content += "\n- [[questions-d0001]] — 待核事项"
    return [("read", {"file_path": path}),
            ("edit", {"file_path": path, "old_string": "# 知识索引", "new_string": content}),
            ("read", {"file_path": path})]


class _Model:
    ready = True

    def __init__(self, mode: str = "ordinary") -> None:
        self.results: dict[str, dict[str, Any]] = {}
        self.calls = 0
        self.mode = mode
        self.call_ids: list[str] = []
        self.fact = "- 已实施登记 [d0001-c0001] [source: 合成材料 | as-of: 2024-05]"
        self.old_fact = "- 登记期限为三年 [d0001-c0001]"

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        task = json.loads(str(request.messages[1]["content"]))
        if request.role == "builder":
            batches = [item["batch_id"] for item in task["batches"]]
            roles = ("extractor", "resolver", "analyzer", "organizer")
            plan = [{"id": role, "agent": role, "inputs": batches if role in ("extractor", "analyzer") else [],
                     "depends_on": [roles[index - 1]] if index else [],
                     "task": "请在 {批次目录} 查找原文，使用 {知识库目录} 完成本阶段。"}
                    for index, role in enumerate(roles)]
            yield ModelReply(content=json.dumps({"steps": plan}, ensure_ascii=False), usage=Usage(120, 28, None))
            return
        batch = task.get("原文目录", "")
        key = request.role + batch
        self.assert_schema(request)
        outputs = [json.loads(str(message["content"])) for message in request.messages if message["role"] == "tool"]
        if outputs:
            self.results[key] = outputs[-1]
        index = len(outputs)
        commands: list[tuple[str, dict[str, Any]]]
        if request.role == "organizer":
            commands = []
            if self.mode == "merge":
                damaged = self.old_fact.replace("登记期限为三年", "附录存在")
                commands += [
                    ("read", {"file_path": "wiki/entities/star-old.md"}),
                    ("read", {"file_path": "wiki/entities/star.md"}),
                    ("write", {"file_path": "wiki/entities/star-old.md", "content": "MOVED TO [[star]]"}),
                    ("read", {"file_path": "wiki/entities/star-old.md"}),
                    ("edit", {"file_path": "wiki/entities/star.md", "old_string": self.old_fact, "new_string": damaged}),
                    ("read", {"file_path": "wiki/entities/star.md"}),
                    ("finish", {"result": {"index_entries": 3}}),
                    ("edit", {"file_path": "wiki/entities/star.md", "old_string": damaged, "new_string": self.old_fact}),
                    ("read", {"file_path": "wiki/entities/star.md"}),
                ]
            commands.extend(_directory(self.mode == "review"))
            commands.append(("finish", {"result": {"index_entries": 4 if self.mode == "review" else 3,
                                                   "changes": "核对索引和可回查证据。"}}))
        elif request.role == "resolver":
            question = "wiki/open_questions/questions-d0001.md"
            commands = [
                ("read", {"file_path": question}),
                ("read", {"file_path": "wiki/entities/star.md"}),
                ("grep", {"pattern": "登记"}),
                ("grep", {"pattern": "不存在的合成词", "path": "batches/"}),
            ]
            if index >= 4:
                raw = outputs[0]["data"]["lines"][0]
                if (outputs[2]["data"]["search_path"] != "wiki" or not outputs[2]["data"]["hits"]
                        or any(not hit["file_path"].startswith("wiki/") for hit in outputs[2]["data"]["hits"])
                        or outputs[3]["data"]["search_path"] != "batches" or outputs[3]["data"]["hits"]):
                    raise AssertionError("解疑搜索范围与真实回执不同")
                lookup = outputs[1]["data"]["lookup_id"]
                resolved = raw.replace("状态：待解决", "状态：已解决", 1) + (
                    f" | 说明：已核实登记 | 回链：[[star]] | 依据行：7 | 处置依据：[d0001-c0001] | 查读：{lookup}"
                )
                edit = {"file_path": question, "old_string": raw, "new_string": resolved}
                commands += [
                    ("edit", {**edit, "new_string": resolved.replace(lookup, "fabricated-receipt")}),
                    ("edit", edit),
                    ("finish", {"result": {"resolved": 0, "unresolvable": 1, "still_open": 0}}),
                    ("finish", {"result": {"resolved": 1, "unresolvable": 0, "still_open": 0}}),
                ]
                self.call_ids = [lookup]
        else:
            name = "d0001.txt"
            file_path = batch + name
            commands = [
                ("read", {"file_path": "wiki/_schema.md"}),
                ("glob", {"pattern": "*.txt", "path": batch}),
                ("read", {"file_path": file_path}),
            ]
            if request.role == "extractor":
                commands += [("glob", {"pattern": "**/*.md", "path": "wiki"})]
                if batch.endswith("b0001/") and self.mode != "no_fact":
                    if index == 4:
                        self.proof = outputs[2]["data"]["citations"][0]
                    names = '["旧称","star-old"]' if self.mode == "merge" else "[]"
                    content = self.fact + ("\n" + self.old_fact if self.mode == "merge" else "")
                    if self.mode == "inline":
                        content = ("- [[old-name]] 的登记事实 [d0001-c0001] [d0001-c0002]\n"
                                   "- [[old-name]] 的期限三年 [d0001-c0002]")
                    metadata = "metadata:\n  type: company\n" if self.mode == "alias" else ""
                    commands += [
                        ("write", {"file_path": "wiki/entities/star.md",
                                   "content": f"---\nname: star\ndescription: 星桥\naliases: {names}\n{metadata}---\n"
                                              f"# 星桥\n{content}"}),
                        ("read", {"file_path": "wiki/entities/star.md"}),
                    ]
                    if self.mode == "alias":
                        commands += [
                            ("edit", {"file_path": "wiki/entities/star.md", "old_string": "aliases: []",
                                      "new_string": 'aliases: ["错误格式"'}),
                            ("edit", {"file_path": "wiki/entities/star.md", "old_string": "aliases: []",
                                      "new_string": 'aliases: ["星桥科技"]'}),
                            ("read", {"file_path": "wiki/entities/star.md"}),
                        ]
                    if self.mode == "merge":
                        commands += [
                            ("write", {"file_path": "wiki/entities/star-old.md", "content": f"# 旧称\n{self.old_fact}"}),
                            ("read", {"file_path": "wiki/entities/star-old.md"}),
                        ]
                    if self.mode == "review":
                        commands += [
                            ("write", {"file_path": "wiki/open_questions/questions-d0001.md",
                                       "content": "- 是否登记？ | 核对登记记录 | [d0001-c0001]"}),
                            ("read", {"file_path": "wiki/open_questions/questions-d0001.md"}),
                        ]
                result = {"documents_filed": [name]}
                if self.mode == "review":
                    result["memories_written"] = ["wiki/entities/star.md", "wiki/open_questions/questions-d0001.md"]
                commands += [("finish", {"result": result})]
            else:
                commands += [("read", {"file_path": "wiki/entities/star.md"})]
                if self.mode == "merge":
                    commands += [("read", {"file_path": "wiki/entities/star-old.md"})]
                if self.mode == "review":
                    commands += [
                        ("edit", {"file_path": "wiki/entities/star.md", "old_string": self.fact,
                                  "new_string": self.fact.replace("已实施登记", "登记期限为三年")}),
                        ("read", {"file_path": "wiki/entities/star.md"}),
                        ("finish", {"result": {}}),
                    ]
                if self.mode in ("conflict", "partial"):
                    commands.extend([("edit", {"file_path": "wiki/entities/star.md", "old_string": self.fact,
                                               "new_string": "- 登记期限为三年 [d0001-c0001]"}),
                                     ("read", {"file_path": "wiki/entities/star.md"})])
                if self.mode == "partial":
                    page = "wiki/entities/star.md"
                    commands[-1] = ("read", {"file_path": page, "view_range": [7, 7]})
                    if index >= 6:
                        positions = outputs[4]["data"]["核查依据已变化，请重新读完原区间"]
                        assert positions == [{"file_path": page, "view_range": [1, 7]}]
                        commands.append(("read", positions[0]))
                review_result = {"notes": "已核对登记期限"} if self.mode == "conflict" else {}
                commands.append(("finish", {"result": review_result}))
        expected_failure = ((request.role == "resolver" and index in (5, 7))
                            or (request.role == "analyzer" and self.mode == "review" and index == 7)
                            or (request.role == "organizer" and self.mode == "merge" and index == 7)
                            or (request.role == "extractor" and self.mode == "alias" and index == 7))
        if outputs and not outputs[-1]["ok"]:
            if not expected_failure:
                raise AssertionError(outputs[-1])
            if request.role == "organizer" and "原事实与引证" not in str(outputs[-1]["missing"]):
                raise AssertionError(outputs[-1])
        elif expected_failure:
            raise AssertionError("无效提交没有被拦截")
        tool, params = commands[index]
        self.calls += 1
        yield ModelReply(calls=(ToolCall(f"upstream-{self.calls}", tool, json.dumps(params, ensure_ascii=False)),),
                         usage=Usage(120, 28, None))

    @staticmethod
    def assert_schema(request: ModelRequest) -> None:
        offered = {item["function"]["name"] for item in request.tools if isinstance(item["function"], dict)}
        expected = {"glob", "grep", "read", "write", "edit", "finish"}
        if request.role == "resolver":
            assert all("resolve_issue" not in str(message.get("content")) for message in request.messages
                       if message.get("role") == "system")
        if request.role == "analyzer":
            assert "invalid_existing" not in json.dumps(request.tools)
        if offered != expected:
            raise AssertionError(offered)


class PublicBuildTests(unittest.IsolatedAsyncioTestCase):
    async def test_normal_worker_uses_public_tools_and_accepts_unread_organizer_catalog(self) -> None:
        await self._check_build(_Model())

    async def test_organizer_migrates_factual_page_and_removes_old_entry(self) -> None:
        await self._check_build(_Model("merge"))

    async def test_genuine_resolution_receipt_allows_broken_page_to_publish_as_review(self) -> None:
        await self._check_build(_Model("review"))

    async def test_analyzer_can_correct_existing_fact_and_finish(self) -> None:
        await self._check_build(_Model("conflict"))

    async def test_partial_readback_rechecks_changed_span_before_batch_restart(self) -> None:
        await self._check_build(_Model("partial"))

    async def test_fully_read_fragment_without_evidenced_facts_completes_and_is_observed(self) -> None:
        await self._check_build(_Model("no_fact"))

    async def test_malformed_alias_is_rejected_and_entity_type_is_saved_in_yaml(self) -> None:
        await self._check_build(_Model("alias"))

    async def test_inline_replacement_preserves_atomic_read_permission_and_evidence(self) -> None:
        class InlineModel(_Model):
            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                if request.role != "organizer":
                    async for reply in super().receive(request):
                        yield reply
                    return
                page, index = "wiki/entities/star.md", "wiki/_index.md"
                redirect = {"file_path": page, "old_string": "[[old-name]]", "new_string": "[[star]]"}
                commands = [
                    ("read", {"file_path": page, "view_range": [1, 7]}, None),
                    ("edit", {**redirect, "old_string": "[[Old-Name]]"}, "重新查看待改行"),
                    ("edit", redirect, "有多处精确匹配"),
                    ("edit", {**redirect, "replace_all": True}, "尚未读取"),
                    ("read", {"file_path": page, "view_range": [7, 7]}, None),
                    ("edit", {**redirect, "old_string": "name: sta", "new_string": "name: oth"}, "页首"),
                    ("read", {"file_path": index}, None),
                    ("edit", {"file_path": index, "old_string": "系统维护区开始", "new_string": "另一正文",
                              "replace_all": True}, "重新查看待改行"),
                    ("read", {"file_path": page, "view_range": [8, 8]}, None),
                    ("edit", {**redirect, "old_string": "[d0001-c0001]", "new_string": "[d0001-c9999]"}, "引证"),
                    ("edit", {**redirect, "replace_all": True}, None),
                    ("finish", {"result": {"index_entries": 3}}, "缺口"),
                    ("read", {"file_path": page, "view_range": [7, 8]}, None),
                    ("edit", {"file_path": page, "old_string": " [d0001-c0002]\n- [[star]] 的期限",
                              "new_string": " [d0001-c0002]\n- [[star]] 的适用期限"}, None),
                    ("read", {"file_path": page, "view_range": [8, 8]}, None),
                    ("finish", {"result": {"index_entries": 3}}, None),
                ]
                results = [json.loads(str(row["content"])) for row in request.messages if row["role"] == "tool"]
                commands[-1:-1] = [(name, params, None) for name, params in _directory()]
                for outcome, (_, _, error) in zip(results, commands):
                    if error is None:
                        assert outcome["ok"], outcome
                    else:
                        assert not outcome["ok"] and error in outcome["message"], outcome
                if len(results) >= 5:
                    assert "[[old-name]]" in results[4]["data"]["lines"][0]
                if len(results) >= 13:
                    proof_lines = results[12]["data"]["lines"]
                    assert all("[[star]]" in line for line in proof_lines)
                    assert "[d0001-c0001] [d0001-c0002]" in proof_lines[0]
                if len(results) >= 15:
                    assert "适用期限三年 [d0001-c0002]" in results[14]["data"]["lines"][0]
                name, arguments, _ = commands[len(results)]
                yield ModelReply(calls=(ToolCall(f"inline-{len(results)}", name, json.dumps(arguments, ensure_ascii=False)),))

        await self._check_build(InlineModel("inline"))

    async def test_split_filenames_and_cross_batch_reads_are_checked_before_accepting(self) -> None:
        source = SourceInput("合成材料.txt", ("第一部分披露早期登记。[甲]\n\n" + "第二部分补充登记期限。[乙]\n").encode(),
                             simulated=True)
        run = prepare_batches("test-split", (prepare_document("d0001", source),), fragment_chars=10, batch_chars=10)
        earlier, current = run.batches
        fragment, = current.fragments
        name = f"d0001-part-{fragment.segment}.txt"
        path = f"batches/{current.batch_id}/{name}"
        outside = f"batches/{earlier.batch_id}/d0001-part-{earlier.fragments[0].segment}.txt"
        commands = [
            ("glob", {"pattern": "**/*.txt", "path": "batches/"}),
            ("read", {"file_path": outside}),
            ("finish", {"result": {"documents_filed": [name]}}),
            ("read", {"file_path": path}),
            ("read", {"file_path": "wiki/_schema.md"}),
            ("finish", {"result": {"documents_filed": ["d0001.txt"]}}),
            ("finish", {"result": {"documents_filed": [name]}}),
        ]

        class SplitModel:
            ready = True

            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                outputs = [json.loads(str(row["content"])) for row in request.messages if row["role"] == "tool"]
                if outputs:
                    assert set(outputs[0]["data"]["file_paths"]) == {outside, path}
                if len(outputs) > 1:
                    assert outputs[1]["ok"] and outputs[1]["data"]["fragment_id"] == earlier.fragments[0].fragment_id
                    assert "question_file_path" not in outputs[1]["data"]
                if len(outputs) > 2:
                    assert outputs[2]["missing"]["待补读文件"] == [
                        {"file_path": path, "view_range": [1, fragment.end - fragment.start + 1]},
                    ]
                if len(outputs) > 3:
                    assert outputs[3]["data"]["original_start"] == fragment.start
                    assert outputs[3]["data"]["original_end"] == fragment.end
                if len(outputs) > 5:
                    assert outputs[5]["missing"]["归档文件清单"]["实际本批文件名"] == [name]
                number = len(outputs)
                tool, arguments = commands[number]
                yield ModelReply(calls=(ToolCall(f"split-{number}", tool, json.dumps(arguments, ensure_ascii=False)),))

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            text = root / "text"
            text.mkdir()
            (text / "d0001.txt").write_bytes(run.documents[0].text.encode())

            async def emit(_: Progress) -> None:
                pass

            worker = KnowledgeWorker(ToolLoop(SplitModel()), run, text, root / "wiki", emit)
            await worker.execute(StageTask("extractor", "处理 {批次目录}。", current.batch_id, 1), Event())
            self.assertEqual(worker.audit().extracted, {fragment.fragment_id})

    async def test_safe_miss_keeps_identifiers_and_paths_but_escape_is_redacted(self) -> None:
        bad_path = "../other-library/secret.md"
        correctable: list[dict[str, Any]] = [
            {"file_path": "wiki/entities/typo-a.md"}, {"file_path": "wiki/entities/typo-b.md"},
            {"file_path": "batches/b0001/missing.txt"},
            {"file_path": "wiki/_schema.md", "view_range": [99999, 99999]},
            {"file_path": "wiki/_schema.md", "view_range": [1]},
        ]
        cmds: list[tuple[str, dict[str, Any]]] = [("read", a) for a in correctable]
        cmds += [("read", {"file_path": bad_path, "view_range": [1]}),
                 ("read", {"file_path": bad_path}), ("read", {"file_path": "wiki/_schema.md"}),
                 ("read", {"file_path": "batches/b0001/d0001.txt"}),
                 ("finish", {"result": {"documents_filed": ["d0001.txt"]}})]

        class MissModel:
            ready = True

            async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
                outputs = [json.loads(str(m["content"])) for m in request.messages if m["role"] == "tool"]
                i = len(outputs)
                if 1 <= i <= len(correctable):
                    assert not outputs[-1]["ok"] and outputs[-1]["code"] != "FORBIDDEN"
                    calls = request.messages[-2]["tool_calls"]
                    assert isinstance(calls, list) and isinstance(calls[0], dict)
                    assert calls[0]["id"] == f"read-{i - 1}"
                    function = calls[0]["function"]
                    assert isinstance(function, dict) and isinstance(function["arguments"], str)
                    assert json.loads(function["arguments"]) == correctable[i - 1]
                if i in (len(correctable) + 1, len(correctable) + 2):
                    assert outputs[-1]["code"] == "FORBIDDEN"
                    assert bad_path not in str(request.messages)
                if i == len(correctable) + 3:
                    assert outputs[-1]["ok"]
                name, args = cmds[i]
                yield ModelReply(calls=(ToolCall(f"read-{i}", name, json.dumps(args)),))

        source = SourceInput("合成材料.txt", "甲方交付。".encode(), simulated=True)
        run = prepare_batches("test-paths", (prepare_document("d0001", source),))
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            text = root / "text"
            text.mkdir()
            (text / "d0001.txt").write_bytes(run.documents[0].text.encode())

            async def emit(_: Progress) -> None:
                pass

            worker = KnowledgeWorker(ToolLoop(MissModel()), run, text, root / "wiki", emit)
            records: list[tuple[str, dict[str, Any]]] = []
            with recording(lambda kind, data: records.append((kind, data))):
                await worker.execute(StageTask("extractor", "处理 {批次目录}。", "b0001", 1), Event())
            self.assertEqual(len(worker.audit().extracted), 1)
            rejected = [data for kind, data in records if kind == "工具拒绝"]
            self.assertNotIn(bad_path, str(records))
            for i, original in enumerate(correctable):
                self.assertEqual(rejected[i]["call_id"], f"read-{i}")
                self.assertEqual(json.loads(rejected[i]["arguments"]), original)
                self.assertTrue(rejected[i]["reason"])

    async def test_correct_text_and_retry_only_the_unanswered_turn(self) -> None:
        from backend.wiki.runtime.protocol import RuntimeFailure
        attempts: list[ModelRequest] = []

        class Interrupted(_Model):
            async def receive(inner, request: ModelRequest) -> AsyncIterator[ModelReply]:
                attempts.append(request)
                if len(attempts) == 1:
                    yield ModelReply(content="已完成。")
                    return
                if len(attempts) == 2:
                    self.assertIn("工具", str(request.messages[-1]["content"]))
                if len(attempts) == 3:
                    yield ModelReply()
                    return
                if len(attempts) == 4:
                    raise RuntimeFailure("UPSTREAM_ERROR")
                async for item in super().receive(request):
                    yield item

        await self._check_build(Interrupted("no_fact"))
        self.assertEqual(attempts[2], attempts[3])
        self.assertEqual(attempts[2], attempts[4])
        self.assertEqual(sum(m["role"] == "tool" for m in attempts[4].messages), 1)

    async def _check_build(self, model: _Model) -> None:
        raw = ("星桥又称星桥科技，已实施登记，登记期限为三年。"
               if model.mode != "inline" else "星桥已实施登记。\n\n登记期限为三年。")
        run = prepare_batches("test-v2", (prepare_document("d0001", SourceInput(
            "合成材料.txt", raw.encode(), simulated=True,
        )),))
        self.assertEqual("b0001", run.batches[0].batch_id)
        with tempfile.TemporaryDirectory() as raw:
            root = Path(raw)
            text = root / "text"
            text.mkdir()
            (text / "d0001.txt").write_bytes(run.documents[0].text.encode())
            events: list[Progress] = []

            async def emit(event: Progress) -> None:
                events.append(event)

            worker = KnowledgeWorker(ToolLoop(model), run, text, root / "wiki", emit)
            if model.mode == "no_fact":
                await worker.execute(StageTask("extractor", "处理 {批次目录}。", "b0001", 1), Event())
                audit = worker.audit()
                self.assertEqual(audit.extracted, {"f0001"})
                self.assertTrue(any("未匹配现有引证" in check for check in audit.checks))
                return
            for role in ("extractor", "resolver", "analyzer", "organizer"):
                await worker.execute(StageTask(role, "处理 {批次目录}，使用 {知识库目录}。",
                                               "b0001" if role in ("extractor", "analyzer") else None, 1), Event())
            audit = worker.audit()
            self.assertEqual(audit.failures, ())
            self.assertIn("star", audit.pages.decode())
            self.assertEqual(model.proof, "d0001-c0001")
            if model.mode == "merge":
                self.assertFalse((root / "wiki/entities/star-old.md").exists())
                survivor = (root / "wiki/entities/star.md").read_text(encoding="utf8")
                self.assertIn(model.fact, survivor)
                self.assertIn(model.old_fact, survivor)
            if model.mode == "review":
                self.assertIn("待复核", audit.issues[0])
                self.assertNotIn("已解决", audit.issues[0])
                issue = (root / "wiki/open_questions/questions-d0001.md").read_text(encoding="utf8")
                self.assertNotIn(model.call_ids[0], issue)
                self.assertIn("d0001-c0001", issue)
            if model.mode == "conflict":
                self.assertIn("登记期限为三年", (root / "wiki/entities/star.md").read_text(encoding="utf8"))
            if model.mode == "alias":
                page = (root / "wiki/entities/star.md").read_text(encoding="utf8")
                self.assertIn('aliases: ["星桥科技"]', page)
                self.assertIn('metadata:\n  type: company', page)
                self.assertNotIn("伪造别名", page)


class PublishedBuildTests(unittest.TestCase):
    def test_application_publishes_review_required_with_original_evidence(self) -> None:
        model = _Model("review")
        with (
            tempfile.TemporaryDirectory() as directory,
            patch("backend.wiki.main.project_key", return_value=None),
            patch("backend.wiki.main.ApplicationModel", return_value=model),
        ):
            root = Path(directory)
            with TestClient(create_fixture_app(data_dir=root, sample_root=root / "unused")) as client:
                accepted = client.post("/api/v1/runs", headers={"Idempotency-Key": "public-review"},
                                       files={"files": ("合成材料.txt", "星桥已实施登记，登记期限为三年。".encode())},
                                       data={"confirmed": "true"})
                self.assertEqual(accepted.status_code, 202, accepted.text)
                url = "/api/v1/runs/" + accepted.json()["run_id"]
                self.assertEqual(client.get(url + "/events").status_code, 200)
                detail = client.get(url).json()
                self.assertEqual(detail["run"]["status"], "ready", detail["report"])
                self.assertIn("待复核", " ".join(detail["report"]["issues"]))
                self.assertIn("整理者提交", " ".join(detail["report"]["checks"]))
                self.assertIn("程序在提交时汇总", " ".join(detail["report"]["checks"]))
                self.assertEqual(client.get(url + "/citations/d0001-c0001").status_code, 200)
