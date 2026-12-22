"""使用合成材料和真实工具循环验证候选文件，不触发外部模型。"""

from __future__ import annotations

import json
import os
import tempfile
import unittest
from asyncio import Event
from collections import Counter
from collections.abc import AsyncIterator, Generator
from pathlib import Path
from typing import Any

from backend.wiki.application.build_ports import Progress, Stage, StageTask
from backend.wiki.domain.materials import PreparedRun, SourceInput
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.batch_diagnostic import BatchDiagnostic
from backend.wiki.runtime.knowledge_pages import pending_links
from backend.wiki.runtime.loop import BUILD_TOOL_TITLES, ToolLoop
from backend.wiki.runtime.restore_resolved import OrganizerHandoff
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, RuntimeFailure, ToolCall, Usage

FIXTURE_SOURCES = (
    SourceInput("初始公告.txt", "星桥科技登记编号为 AB-771。星桥交易初始价格为每股八美元。公告生效于 2024 年 5 月。\n".encode(), simulated=True),
    SourceInput("修订公告.txt", "星桥集团登记编号为 AB-771。星桥交易于 2024 年 9 月改为每股九美元。融资明细未在本段披露。\n".encode(), simulated=True),
)
_RELATION_SOURCES = (FIXTURE_SOURCES[0], SourceInput(
    "修订公告.txt", "星桥集团登记编号为 AB-771。2024 年 9 月起每股九美元。银湾公司并入星桥集团。融资明细未披露。\n".encode(),
    simulated=True,
))


def knowledge_fixture_run(sources: tuple[SourceInput, ...] = FIXTURE_SOURCES) -> PreparedRun:
    return prepare_batches("fixture-run", tuple(prepare_document(f"d{index:04d}", source)
                                                for index, source in enumerate(sources, 1)),
                           fragment_chars=70, batch_chars=70)


Command = tuple[str, dict[str, Any]]
Script = Generator[tuple[Command, ...], list[dict[str, Any]], None]


class KnowledgeFixtureModel:
    """确定性执行两个合成公告的工具请求，并从真实结果取得动态页及疑问编号。"""

    ready = True  # 隔离测试不需要真实模型密钥。

    def __init__(self, *, fail_first: bool = False, check_source_scope: bool = False, relations: bool = False) -> None:
        self.requests: list[ModelRequest] = []
        self._scripts: dict[tuple[str, str | None, int], tuple[Script, int]] = {}
        self._counter = 0
        self._fail_first = fail_first
        self._check_source_scope = check_source_scope
        self._relations = relations
        self._entities: dict[str, str] = {}

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        self.requests.append(request)
        if request.role == "builder":
            batches = [item["batch_id"] for item in json.loads(str(request.messages[-1]["content"]))["batches"]]
            roles = ("extractor", "resolver", "analyzer", "organizer")
            steps = [{"id": role, "agent": role, "inputs": batches if role in ("extractor", "analyzer") else [],
                      "depends_on": [roles[index - 1]] if index else [], "task": "按已确认的合成材料完成角色任务"}
                     for index, role in enumerate(roles)]
            yield ModelReply(content=json.dumps({"steps": steps}, ensure_ascii=False), usage=Usage(120, 28, None))
            return

        metadata = json.loads(str(request.messages[1]["content"]))
        key = (request.role, metadata["当前批次"], metadata["本次尝试"])
        if len(request.messages) == 2:
            script = self._stage(request.role, metadata)
            commands = next(script)
        else:
            script, count = self._scripts[key]
            outputs = request.messages[-count:]
            assert all(item["role"] == "tool" for item in outputs)
            commands = script.send([{**json.loads(str(item["content"])), "_call": item["tool_call_id"]} for item in outputs])
        calls = []
        for name, arguments in commands:
            self._counter += 1
            calls.append(ToolCall(str(self._counter), name, json.dumps(arguments, ensure_ascii=False)))
        self._scripts[key] = (script, len(calls))
        yield ModelReply(calls=tuple(calls), usage=Usage(120, 28, None))

    def _stage(self, role: str, task: dict[str, Any]) -> Script:
        if role == "resolver":
            yield from self._resolver()
        elif role == "organizer":
            yield from self._organizer()
        else:
            yield from self._read_spec(task["规范读取入口"])
            parts = task["本批入口"]
            for part in parts:
                raw, = yield (self._read_raw(part),)
                self._require_fixture(raw["ok"])
                part.update(raw["data"])
            if role == "extractor":
                for part in parts:
                    yield from self._extractor(part, task["本次尝试"])
                yield (("finish", {"result": {"fragments": [part["fragment_id"] for part in parts]}}),)
            else:
                yield from self._analyzer(parts)
                yield (("finish", {"result": {}}),)

    def _read_spec(self, entry: dict[str, Any]) -> Script:
        pages = yield from self._pages()
        spec, = (page for page in pages if page["page_id"] == "_schema")
        self._require_fixture(entry == self._read_page(spec)[1])
        output, = yield (("read_lines", entry),)
        self._require_fixture(output["ok"] and bool(output["data"]["lines"]))

    def _pages(self) -> Generator[tuple[Command, ...], list[dict[str, Any]], list[dict[str, Any]]]:
        pages = []
        cursor = None
        while True:
            output, = yield (("list_pages", {"category": None, "cursor": cursor}),)
            self._require_fixture(output["ok"])
            pages.extend(output["data"]["pages"])
            cursor = output["data"]["cursor"]
            if cursor is None:
                return pages

    def _issues(self) -> Generator[tuple[Command, ...], list[dict[str, Any]], list[dict[str, Any]]]:
        issues = []
        cursor = None
        while True:
            output, = yield (("list_issues", {"cursor": cursor}),)
            self._require_fixture(output["ok"])
            issues.extend(output["data"]["issues"])
            cursor = output["data"]["cursor"]
            if cursor is None:
                return issues

    def _extractor(self, part: dict[str, Any], attempt: int) -> Script:
        doc_id, citations = part["doc_id"], part["citations"]
        initial = doc_id == "d0001"
        name = "星桥科技" if initial else "星桥集团"
        self._require_fixture(name in part["lines"][0] and bool(citations))
        yield (("search", {"scope": "wiki", "query": name, "cursor": None}),)
        if self._fail_first and attempt == 1 and initial:
            written, = yield (self._write("retained-attempt", "补跑前已提交主体", self._fact("此事实已独立提交", citations)),)
            self._require_fixture(written["ok"])
            raise ConnectionError("合成报错，无权带入日志")

        entity_id = "starbridge-tech" if initial else "starbridge-group"
        commands = [self._write(entity_id, name, "\n".join((
            "## 初始公告" if initial else "## 修订公告",
            self._fact(f"{name}登记编号为 AB-771。", citations),
            self._fact(f"{name}披露星桥交易价格。", citations),
        )))]
        if self._relations and not initial:
            commands.append(self._write("silver-bay", "银湾公司", self._fact("银湾公司并入星桥集团。", citations)))
        outputs = yield tuple(commands)
        self._require_fixture(all(output["ok"] for output in outputs))
        yield tuple(self._read_changed(output["data"]) for output in outputs)
        entity_page = outputs[0]["data"]["page_id"]
        self._entities[doc_id] = entity_page

        source_key = "d9999" if self._check_source_scope and initial else part["source_key"]
        price = "初始为每股八美元" if initial else "修订生效后为每股九美元"
        commands = [self._write(f"metrics-{source_key}", f"{name}披露的交易价格",
                                self._fact(f"[[{entity_page}]] 披露星桥交易价格{price}。", citations))]
        if self._relations and not initial:
            acquired = outputs[1]["data"]["page_id"]
            commands.append(self._write(f"relations-{source_key}", "银湾公司并入星桥集团",
                                        self._fact(f"[[{acquired}]] 并入 [[{entity_page}]]。", citations)))
        updates = yield tuple(commands)
        if self._check_source_scope and initial:
            denied, = updates
            self._require_fixture(denied["code"] == "FORBIDDEN" and "data" not in denied)
            self._require_fixture("请" in denied["message"] and source_key not in denied["message"])
            foreign, = yield (self._write("metrics-d0002", f"{name}披露的交易价格",
                                          self._fact(f"[[{entity_page}]] 披露星桥交易价格{price}。", citations)),)
            self._require_fixture(foreign["code"] == "FORBIDDEN" and "data" not in foreign)
            updates = yield (self._write(f"metrics-{part['source_key']}", f"{name}披露的交易价格",
                                         self._fact(f"[[{entity_page}]] 披露星桥交易价格{price}。", citations)),)
        self._require_fixture(all(update["ok"] for update in updates))
        yield tuple(self._read_changed(update["data"]) for update in updates)
        if initial:
            yield tuple(("register_issue", {"fragment_id": part["fragment_id"], "question": question,
                                            "citations": citations, "needed": "修订公告"})
                        for question in ("新价格  何时生效？", " 新价格 何时生效？ "))

    def _analyzer(self, parts: list[dict[str, Any]]) -> Script:
        pages = yield from self._pages()
        results = yield tuple(self._read_page(page) for page in pages)
        self._require_fixture(all(output["ok"] for output in results))
        for part in parts:
            if part["doc_id"] != "d0002":
                continue
            citations = part["citations"]
            _, written = yield (
                ("register_issue", {"fragment_id": part["fragment_id"], "question": "融资明细何在？",
                                    "citations": citations, "needed": "融资披露文件"}),
                self._edit("escalations", self._fact(
                    f"关注：[[{self._entities['d0002']}]] 的融资明细仍需核对，当前片段未披露细项，影响融资安排查证。",
                    citations,
                )),
            )
            self._require_fixture(written["ok"])
            yield (self._read_changed(written["data"]),)

    def _resolver(self) -> Script:
        issues = yield from self._issues()
        pages = yield from self._pages()
        listed, = yield (("list_docs", {}),)
        self._require_fixture(len(issues) == 1)
        chosen = issues[0]["issue_id"]
        entity = next(page for page in pages if page["title"] == "星桥集团")
        doc = next(doc for doc in listed["data"]["docs"] if doc["doc_id"] == "d0002")
        part = {**doc["fragments"][0], "doc_id": doc["doc_id"]}
        self._require_fixture("lookup_id" not in listed["data"])
        search, = yield (("search", {"scope": "wiki", "query": entity["title"], "cursor": None}),)
        knowledge, raw = yield (self._read_page(entity), self._read_raw(part))
        edit, = yield (self._edit(entity["page_id"], self._fact(
            "2024 年 9 月起修订价格生效，初始价格不再适用。", raw["data"]["citations"],
        )),)
        self._require_fixture(edit["ok"])
        checked, = yield (self._read_changed(edit["data"]),)
        self._require_fixture("lookup_id" not in edit["data"])
        received = (search, knowledge, raw, checked)
        self._require_fixture(all(item["data"]["lookup_id"] == item["_call"] for item in received))
        yield (
            ("resolve_issue", {"issue_id": chosen, "outcome": "resolved", "target": entity["page_id"],
                               "reason": "修订公告载明新价格的生效月份", "needed": None,
                               "calls": [item["data"]["lookup_id"] for item in received],
                               "rows": [checked["data"]["end"]], "citations": checked["data"]["citations"]}),
            ("finish", {"result": {"resolved": [chosen], "unresolvable": [], "still_open": []}}),
        )

    def _organizer(self) -> Script:
        issues = yield from self._issues()
        pages = yield from self._pages()
        outputs = yield tuple(self._read_page(page) for page in pages)
        self._require_fixture(all(output["ok"] for output in outputs))
        duplicate = self._entities["d0002"]
        merged, = yield (("merge_entity", {"survivor": self._entities["d0001"], "duplicate": duplicate,
                                          "basis": "两份公告对应主体的登记编号均为 AB-771。"}),)
        self._require_fixture(merged["ok"])
        changes = merged["data"]["changes"]
        verified = yield tuple(self._read_changed(change) for change in changes)
        self._require_fixture(all(answer["ok"] for answer in verified))
        if self._relations:
            rejected, = yield (self._edit("skill", "最后交易价格是 88 美元 [[../absent-node]]"),)
            self._require_fixture(rejected.get("code") == "INVALID_ARGUMENT")
            written, = yield (self._edit("skill", f"价格沿革：星桥科技 [[{self._entities['d0001']}]]"),)
            self._require_fixture(written["ok"])
            yield (self._read_changed(written["data"]),)
        yield (("finish", {"result": {
            "pages": [item["page_id"] for item in pages if item["page_id"] != duplicate],
            "issues": [item["issue_id"] for item in issues if item["outcome"] != "resolved"],
        }}),)

    @staticmethod
    def _require_fixture(assertion: bool) -> None:
        if not assertion:
            raise AssertionError("合成场景收到不匹配的工具数据")

    @staticmethod
    def _fact(text: str, citations: list[str]) -> str:
        return f"- {text} " + " ".join(f"[{citation}]" for citation in citations)

    @staticmethod
    def _write(page: str, title: str, content: str, *, aliases: list[str] | None = None) -> Command:
        return "write_page", {"page_id": page, "title": title, "content": content, "aliases": aliases or []}

    @staticmethod
    def _edit(page: str, content: str, *, start: int | None = None, end: int | None = None) -> Command:
        return "edit_page", {"page_id": page, "content": content, "start": start, "end": end}

    @staticmethod
    def _read_page(page: dict[str, Any]) -> Command:
        return "read_lines", {"scope": "wiki", "target": page["page_id"], "start": 1, "end": page["line_count"]}

    @staticmethod
    def _read_changed(change: dict[str, Any]) -> Command:
        return "read_lines", {"scope": "wiki", "target": change["page_id"], "start": change["start"], "end": change["end"]}

    @staticmethod
    def _read_raw(part: dict[str, Any]) -> Command:
        return "read_lines", {"scope": "raw", "target": part["doc_id"], "start": part["start"], "end": part["end"]}


class LegacyKnowledgeWorker(KnowledgeWorker):
    """历史回执兼容测试继续从原有参数驱动真实页状态变更。"""

    _public_file_tools = False

    def _task_text(self, stage: StageTask, handoff: OrganizerHandoff | None = None) -> str:
        verified = [batch for batch, parts in self._batches.items() if parts.issubset(self._checked)]
        task: dict[str, object] = {
            "计划中的任务": stage.task, "当前批次": stage.batch, "本次尝试": stage.attempt,
            "仍未恢复的执行错误": stage.failures,
        }
        if stage.agent == "organizer":
            task["已成功核查的批次"] = stage.analyzed or verified
            task["已成功核查的不同批次数"] = len(verified)
            task["未完成核查的批次"] = [batch for batch in self._batches if batch not in verified]
            task["待补知识链接（来源页、目标裸名）"] = pending_links(self._pages)
            if handoff is not None:
                task["同一整理尝试接续"] = {
                    "已提交编辑的页面": handoff.writes,
                    "已成功工具次数（不含重放）": {BUILD_TOOL_TITLES.get(tool, tool): count
                                                   for tool, count in handoff.tools.items()},
                    "上次编辑拒绝": handoff.last_edit_rejection,
                    "接续要求": ("基于当前已提交的候选继续整理。先重新查读目录、疑问清单和当前页面，"
                                 "保留已提交的修改，勿重复写入。仍需局部编辑时，按工具定义检查参数，"
                                 "追加不传行号，修订用已读正文的起止行，避开页首。"
                                 "编辑后按回执回读，再提交整理结果。"),
                }
        if stage.batch is not None:
            # 只发定位，不代读规范。知识规范与原文属于不同权限范围。
            task["规范读取入口"] = {
                "scope": "wiki", "target": "_schema",  # 读取知识区的规范页。
                "start": 1, "end": len(self._pages["_schema"].lines),  # 规范首页至实际末行。
            }
            task["本批入口"] = [
                {"doc_id": doc.id, "fragment_id": part.id, "start": part.span.start, "end": part.span.end,
                 "source_key": part.source_key(doc.id),
                 "source_header": part.source_header, "segment": part.segment, "segment_count": part.segment_count,
                 "context": [{"start": region.start, "end": region.end} for region in part.context]}
                for doc in self._documents for part in doc.fragments if part.batch_id == stage.batch
            ]
        if stage.agent == "extractor" and stage.batch and self.saved is not None:
            task["前次已写入的相关页"] = [
                {"page_id": key, "line_count": len(self._pages[key].lines)}
                for key in self.saved.touched[stage.batch] if key in self._pages
            ]
            task["前次本批已登记的疑问编号"] = [q.id for q in self._issues.values() if q.batch_id == stage.batch]
            task["复测指引"] = ("之前没有完整结束，已提交的修改仍在。先读规范和本批原文，再核对已有页中引用本批的行。可同轮读多个短页。"
                               "已有的事实和疑问无需重复创建，只纠错、补缺并回读变更，确认本批完整后提交。")
        if stage.batch is not None and stage.attempt == 2:
            key = (stage.agent, stage.batch)
            error = self._retry_errors.get(key)
            guidance = ("前次尝试已关闭，已经提交的页面、事实和疑问仍在当前候选中。"
                        "重新读取规范、本批正文和相关页，核对已有内容，只补写或纠正缺项，局部编辑后回读。")
            if isinstance(error, BatchDiagnostic):
                task["上次中止原因"] = str(error)
                task["补跑指引"] = guidance + error.correction + "重新完整提交本批。条目序号对应前一次提交的原始分组数组。"
            else:
                task["上次中止原因"] = error or "未通过阶段检查"
                task["补跑指引"] = guidance
        return json.dumps(task, ensure_ascii=False)


class KnowledgeTests(unittest.IsolatedAsyncioTestCase):
    def setUp(self) -> None:
        root = tempfile.TemporaryDirectory[str]()
        self.addCleanup(root.cleanup)
        self.root = Path(root.name)
        self.raw = self.root / "text"
        self.raw.mkdir()
        self.prepared = knowledge_fixture_run()
        self.events: list[Progress] = []
        for doc in self.prepared.documents:
            self.raw.joinpath(f"{doc.doc_id}.txt").write_bytes(doc.text.encode())

    async def _record(self, event: Progress) -> None:
        self.events.append(event)

    def worker(self, model: KnowledgeFixtureModel) -> KnowledgeWorker:
        return LegacyKnowledgeWorker(ToolLoop(model), self.prepared, self.raw, self.root / "wiki", self._record)

    async def test_reviewer_corrects_missing_and_read_only_targets_in_one_attempt(self) -> None:
        test = self

        class Reviewer(KnowledgeFixtureModel):
            def _analyzer(self, parts: list[dict[str, Any]]) -> Script:
                private = "请求中的未授权内容"
                missing, readonly = yield (self._edit("not-in-catalog", private), self._edit("_schema", private))
                test.assertEqual([missing["code"], readonly["code"]], ["FORBIDDEN", "FORBIDDEN"])
                test.assertIn("未找到", missing["message"])
                test.assertIn("只读", readonly["message"])
                test.assertNotIn(private, str((missing, readonly)))
                test.assertNotIn("not-in-catalog", str(missing))
                yield from super()._analyzer(parts)

        worker = self.worker(Reviewer())
        sequence: tuple[tuple[Stage, str | None], ...] = (
            ("extractor", "b0001"), ("extractor", "b0002"), ("resolver", None), ("analyzer", "b0002"),
        )
        for role, batch in sequence:
            await worker.execute(StageTask(role, "测试候选编辑纠正", batch, 1), Event())
        self.assertIn("融资明细仍需核对", str(worker._pages["escalations"].lines))
        self.assertNotIn("请求中的未授权内容", str(worker._pages))
        self.assertFalse(worker._unsafe)

    async def test_edit_guidance_reaches_the_model_without_granting_readback(self) -> None:
        """模型接收工具消息。漏读仍拒绝，读对后可继续，同内容重交不产生新的回读任务。"""
        test = self

        class Reader(KnowledgeFixtureModel):
            def _extractor(self, part: dict[str, Any], attempt: int) -> Script:
                test.assertNotIn("next_action", part)
                test.assertEqual(part["source_doc_id"], part["doc_id"])
                test.assertIn("metrics-" + part["doc_id"], part["source_rule"])
                test.assertIn("relations-" + part["doc_id"], part["source_rule"])
                citations = part["citations"]
                yield (("search", {"scope": "wiki", "query": "独立合成主体", "cursor": None}),)
                created, = yield (self._write("standalone-subject", "独立合成主体", self._fact("主体披露。", citations)),)
                first = created["data"]
                target = first["page_id"]
                test.assertIn(target, first["next_action"])
                test.assertIn(f"第 {first['start']} 至 {first['end']} 行", first["next_action"])
                text = "补充合成事项。"
                append = self._edit(target, self._fact(text, citations))
                partial, = yield (("read_lines", {"scope": "wiki", "target": target, "start": 1, "end": 1}),)
                test.assertNotIn("追加事实", partial["data"].get("next_action", ""))
                denied, = yield (append,)
                test.assertFalse(denied["ok"])
                test.assertIn("还未回读", denied["message"])
                read, = yield (self._read_changed(first),)
                test.assertEqual(read["data"]["revision"], first["revision"])
                test.assertNotIn("next_action", read["data"])  # 完整回读共享主体后不再提示重复写入。
                added, = yield (append,)
                changed = added["data"]
                test.assertGreater(changed["start"], first["end"])
                test.assertGreater(changed["revision"], first["revision"])
                test.assertIn(target, changed["next_action"])
                test.assertIn(f"第 {changed['start']} 至 {changed['end']} 行", changed["next_action"])
                checked, = yield (self._read_changed(changed),)
                test.assertIn(text, checked["data"]["lines"][-1])
                test.assertEqual(checked["data"]["revision"], changed["revision"])
                repeated, = yield (append,)
                test.assertTrue(repeated["ok"])
                test.assertNotIn("next_action", repeated["data"])
                test.assertEqual(repeated["data"]["revision"], changed["revision"])

        worker = self.worker(Reader())
        await worker.execute(StageTask("extractor", "合成测试", "b0001", 1), Event())
        self.assertEqual(worker.audit().extracted, frozenset(("f0001",)))

    async def test_organizer_is_given_only_its_edit_modes_and_must_read_before_confirmation(self) -> None:
        test = self
        received = Event()

        class Organizer(KnowledgeFixtureModel):
            def _organizer(self) -> Script:
                request = self.requests[-1]
                prompt = str(request.messages[0]["content"])
                test.assertIn("新建前查找已有文件", prompt)
                test.assertIn("整理者对整份清单排序", prompt)
                test.assertIn("写入或编辑后读回改动", prompt)
                test.assertIn("无权访问原文", prompt)
                tools = {item["function"]["name"]: item["function"] for item in request.tools
                         if isinstance(item["function"], dict)}
                test.assertEqual(set(tools), {"search", "read_lines", "list_pages", "list_issues", "write_page",
                                              "edit_page", "rename_page", "merge_entity", "relink_issue", "finish"})
                test.assertIn("指定起止行局部修订", str(tools["edit_page"]["description"]))
                test.assertIn("confirm_catalog", str(tools["finish"]["parameters"]))
                confirm = (("finish", {"result": {"confirm_catalog": True}}),)
                denied, = yield confirm
                test.assertFalse(denied["ok"])
                denied, = yield (("read_lines", {"scope": "raw", "target": "d0001", "start": 1, "end": 1}),)
                test.assertEqual(denied["code"], "FORBIDDEN")
                test.assertNotIn("data", denied)
                yield from self._issues()
                pages = yield from self._pages()
                denied, = yield confirm
                test.assertFalse(denied["ok"])
                outputs = yield tuple(self._read_page(page) for page in pages)
                test.assertTrue(all(output["ok"] for output in outputs))
                original = self._entities["d0001"]
                renamed, = yield (("rename_page", {"page_id": original, "new_id": "starbridge-company",
                                                   "title": "星桥科技"}),)
                test.assertTrue(renamed["ok"])
                changes = renamed["data"]["changes"]
                renamed_id = renamed["data"]["page_id"]
                inspected = yield tuple(self._read_changed(change) for change in changes)
                reads = {change["page_id"]: output["data"] for change, output in zip(changes, inspected, strict=True)}
                test.assertIn("星桥科技", "\n".join(reads[renamed_id]["lines"]))
                test.assertIn(f"[[{renamed_id}]]", "\n".join(reads["metrics-d0001"]["lines"]))
                test.assertNotIn(f"[[{original}]]", "\n".join(reads["metrics-d0001"]["lines"]))

                risk = next(output["data"] for page, output in zip(pages, outputs, strict=True)
                            if page["page_id"] == "escalations")
                row, = (number for number, line in enumerate(risk["lines"], start=risk["start"])
                        if "融资明细仍需核对" in line)
                correction = self._fact(f"关注：[[{self._entities['d0002']}]] 的融资安排细项在修订片段未披露。",
                                        risk["citations"])
                corrected, = yield (self._edit("escalations", correction, start=row, end=row),)
                test.assertTrue(corrected["ok"])
                checked, = yield (self._read_changed(corrected["data"]),)
                test.assertEqual(checked["data"]["start"], row)
                test.assertIn("融资安排细项在修订片段未披露", checked["data"]["lines"][0])
                test.assertNotIn("融资明细仍需核对", checked["data"]["lines"][0])
                written, = yield (self._edit("_index", f"证据回查 [[{renamed_id}]]"),)
                test.assertTrue(written["ok"])
                denied, = yield confirm
                test.assertFalse(denied["ok"])
                read, caught = yield (self._read_changed(written["data"]), *confirm)
                test.assertTrue(read["ok"])
                test.assertFalse(caught["ok"])
                test.assertIn("单独", caught["message"])
                received.set()
                yield confirm

        worker = self.worker(Organizer())
        for role in ("extractor", "resolver", "analyzer", "organizer"):
            for batch in (("b0001", "b0002") if role in ("extractor", "analyzer") else (None,)):
                await worker.execute(StageTask(role, "隔离核对整理权限", batch, 1), Event())
        self.assertTrue(received.is_set(), "整理者没有收到最终回读结果就完成了确认")

    async def test_end_to_end_tools_persist_sources_issues_merged_identity_and_evidence(self) -> None:
        model = KnowledgeFixtureModel(fail_first=True)
        worker = self.worker(model)
        stop = Event()
        with self.assertRaises(RuntimeFailure):
            await worker.execute(StageTask("extractor", "合成测试", "b0001", 1), stop)
        self.assertEqual(worker.audit().extracted, frozenset())
        saved = self.root.joinpath("wiki/entities/retained-attempt.md").read_text(encoding="utf-8")
        self.assertIn("此事实已独立提交", saved)
        failed_requests = len(model.requests)
        await worker.execute(StageTask("extractor", "合成测试", "b0001", 2), stop)
        retry = model.requests[failed_requests]
        self.assertEqual(len(retry.messages), 2)
        task = json.loads(str(retry.messages[1]["content"]))
        self.assertEqual(task["上次中止原因"], "模型响应异常或连接中断")
        self.assertNotIn("本批剩余模型请求上限", task)
        self.assertNotIn("本批剩余工具上限", task)
        self.assertNotIn("合成报错", str(retry.messages))
        self.assertNotIn("补跑前已提交主体", str(retry.messages))
        await worker.execute(StageTask("extractor", "合成测试", "b0002", 1), stop)
        await worker.execute(StageTask("resolver", "合成测试", None, 1), stop)
        with self.assertRaises(RuntimeFailure):
            await worker.execute(StageTask("resolver", "合成测试", None, 1), stop)
        for batch in ("b0001", "b0002"):
            await worker.execute(StageTask("analyzer", "合成测试", batch, 1), stop)
        await worker.execute(StageTask("organizer", "合成测试", None, 1), stop)
        requests_by_role = Counter(request.role for request in model.requests[failed_requests:])
        self.assertTrue(all(requests_by_role[role] > 1 for role in ("extractor", "resolver", "analyzer", "organizer")))
        self.assertTrue({"list_pages", "list_docs", "list_issues"}.issubset(e.tool for e in self.events))
        read_backs = [event for event in self.events if event.tool == "read_lines"]
        self.assertTrue(read_backs)
        self.assertIn("extractor", {event.agent for event in read_backs})

        audit = worker.audit()
        self.assertEqual(audit.failures, ())
        self.assertEqual(audit.extracted, frozenset(("f0001", "f0002")))
        self.assertEqual(audit.checked, audit.extracted)
        self.assertEqual(len(audit.issues), 2)
        self.assertTrue(audit.issues[0].startswith("已解决"))
        self.assertTrue(audit.issues[1].startswith("未处理"))
        pages = json.loads(audit.pages)["pages"]
        entities = {page["title"]: page for page in pages if page["category"] == "实体"}
        self.assertEqual(set(entities), {"星桥科技", "补跑前已提交主体"})
        merged = entities["星桥科技"]
        self.assertEqual(merged["aliases"], ["星桥集团"])
        self.assertEqual({entry["cid"] for entry in merged["evidence"]}, {"d0001-c0001", "d0002-c0001"})
        self.assertEqual(set(merged["links"]), {page["page_id"] for page in pages if page["category"] == "指标"})
        old_metric = self.root.joinpath("wiki/metrics/metrics-d0001.md").read_text(encoding="utf-8")
        new_metric = self.root.joinpath("wiki/metrics/metrics-d0002.md").read_text(encoding="utf-8")
        old_issue = self.root.joinpath("wiki/open_questions/questions-d0001.md").read_text(encoding="utf-8")
        entity = self.root.joinpath(merged["path"]).read_text(encoding="utf-8")
        risk = self.root.joinpath("wiki/escalations.md").read_text(encoding="utf-8")
        self.assertIn("初始为每股八美元", old_metric)
        self.assertIn("修订生效后为每股九美元", new_metric)
        self.assertNotIn("d0002-c0001", old_metric)
        self.assertNotIn("d0001-c0001", new_metric)
        self.assertIn(f"[[{merged['page_id']}]]", old_issue)
        self.assertLess(entity.index("## 初始公告"), entity.index("星桥科技登记编号"))
        self.assertLess(entity.index("星桥科技登记编号"), entity.index("## 修订公告"))
        self.assertLess(entity.index("## 修订公告"), entity.index("星桥集团登记编号"))
        self.assertIn("融资明细仍需核对", risk)
        self.assertIn(f"[[{merged['page_id']}]]", risk)
        self.assertEqual({page["path"] for page in pages}, audit.digests.keys())
        self.assertTrue(self.root.joinpath("wiki/relations").is_dir())
        self.assertTrue(any(event.tool == "merge_entity" for event in self.events))
        self.assertNotIn("AB-771", repr(self.events))

        self.root.joinpath("wiki/_index.md").write_text("外部改写", encoding="utf-8")
        edited = worker.audit()
        self.assertIn("候选目录、索引、证据行段或文件内容核验失败", edited.failures)
        self.assertEqual(edited.pages, b"")

    async def test_build_attempt_and_retry_can_both_read_beyond_former_model_quotas(self) -> None:
        # 从成功批次生成长候选页，在后续批次读取预读未覆盖的不同知识行。
        sources = (SourceInput("底稿.txt", "验收底稿包含若干条模拟记录。\n".encode()),
                   SourceInput("新材料.txt", "仅测试请求次数和工具调用额度。\n".encode()))
        prepared = prepare_batches("quota-run", tuple(prepare_document(f"d{index:04d}", source)
                                                      for index, source in enumerate(sources, 1)), batch_chars=20)
        for doc in prepared.documents:
            self.raw.joinpath(f"{doc.doc_id}.txt").write_bytes(doc.text.encode("utf-8"))

        class Reader(KnowledgeFixtureModel):
            def __init__(self) -> None:
                super().__init__()
                self.page_id: str | None = None
                self.received_by_attempt: Counter[int] = Counter()

            def _stage(self, role: str, task: dict[str, Any]) -> Script:
                if task["当前批次"] != "b0001":
                    attempt = task["本次尝试"]
                    for line in range(1, 10):
                        self.received_by_attempt[attempt] += 1
                        yield (("read_lines", {"scope": "wiki", "target": self.page_id, "start": line, "end": line}),)
                    self.received_by_attempt[attempt] += 1
                    raise ConnectionError("合成断开")

                yield from self._read_spec(task["规范读取入口"])
                part, = task["本批入口"]
                raw, = yield (self._read_raw(part),)
                yield (("search", {"scope": "wiki", "query": "验收底稿", "cursor": None}),)
                content = "\n".join(self._fact(f"模拟记录 {index}", raw["data"]["citations"]) for index in range(6))
                written, = yield (self._write("sample-register", "验收底稿", content),)
                self.page_id = written["data"]["page_id"]
                yield (self._read_changed(written["data"]),)
                yield (("finish", {"result": {"fragments": [part["fragment_id"]]}}),)

        reader = Reader()
        worker = LegacyKnowledgeWorker(ToolLoop(reader), prepared, self.raw, self.root / "wiki", self._record)
        await worker.execute(StageTask("extractor", "生成长候选页", "b0001", 1), Event())
        for attempt in (1, 2):
            self.events.clear()
            with self.assertRaises(RuntimeFailure) as raised:
                await worker.execute(StageTask("extractor", "持续读取新行", "b0002", attempt), Event())
            self.assertEqual(raised.exception.code, "UPSTREAM_ERROR")
            self.assertEqual(reader.received_by_attempt[attempt], 10)
            self.assertEqual(sum(event.tool == "read_lines" for event in self.events), 9)
        self.assertEqual(worker.audit().extracted, frozenset(("f0001",)))

    async def test_unknown_and_other_batch_metric_writes_refused_then_own_source_accepted(self) -> None:
        model = KnowledgeFixtureModel(check_source_scope=True)
        worker = self.worker(model)
        await worker.execute(StageTask("extractor", "合成测试", "b0001", 1), Event())
        path, = self.root.joinpath("wiki/metrics").iterdir()
        self.assertEqual(path.stem, "metrics-d0001")
        self.assertIn("[d0001-c0001]", path.read_text(encoding="utf-8"))
        self.assertEqual(len(list(self.root.joinpath("wiki/entities").iterdir())), 1)
        self.assertEqual(worker.audit().extracted, frozenset(("f0001",)))
        self.assertTrue(any("拒绝" in event.message for event in self.events if event.tool == "write_page"))

    async def test_changed_raw_file_is_refused_before_any_request(self) -> None:
        model = KnowledgeFixtureModel()
        worker = self.worker(model)
        self.raw.joinpath("d0001.txt").write_text("被替换的材料\n", encoding="utf-8")
        with self.assertRaises(RuntimeFailure) as raised:
            await worker.execute(StageTask("extractor", "合成测试", "b0001", 1), Event())
        self.assertEqual(raised.exception.code, "INVALID_RESULT")
        self.assertEqual(model.requests, [])
        self.assertEqual(worker.audit().pages, b"")

    async def test_hard_link_to_matching_raw_bytes_is_also_refused(self) -> None:
        model = KnowledgeFixtureModel()
        authorized = self.raw / "d0001.txt"
        outside = authorized.replace(self.root / "other.txt")
        os.link(outside, authorized)
        with self.assertRaises(RuntimeFailure) as raised:
            await self.worker(model).execute(StageTask("extractor", "合成测试", "b0001", 1), Event())
        self.assertEqual(raised.exception.code, "FORBIDDEN")
        self.assertEqual(model.requests, [])

    async def test_modified_raw_after_real_read_cannot_be_read_or_committed(self) -> None:
        victim = self.raw / "d0001.txt"
        original = victim.read_bytes()
        for reread, code in ((True, "FORBIDDEN"), (False, "INVALID_RESULT")):
            with self.subTest(reread=reread):
                victim.write_bytes(original)

                class ChangingModel(KnowledgeFixtureModel):
                    def _stage(self, role: str, task: dict[str, Any]) -> Script:
                        yield from self._read_spec(task["规范读取入口"])
                        part, = task["本批入口"]
                        raw, = yield (self._read_raw(part),)
                        victim.write_text("模型进行中替换成其他资料\n", encoding="utf-8")
                        if reread:
                            yield (self._read_raw(part),)
                        else:
                            yield (("search", {"scope": "wiki", "query": "星桥科技", "cursor": None}),)
                            written, = yield (self._write("starbridge-tech", "星桥科技",
                                                         self._fact("星桥交易每股八美元。", raw["data"]["citations"])),)
                            yield (self._read_changed(written["data"]),)
                            yield (("finish", {"result": {"fragments": [part["fragment_id"]]}}),)

                model = ChangingModel()
                wiki = self.root / f"wiki-{reread}"
                worker = LegacyKnowledgeWorker(ToolLoop(model), self.prepared, self.raw, wiki, self._record)
                with self.assertRaises(RuntimeFailure) as raised:
                    await worker.execute(StageTask("extractor", "合成测试", "b0001", 1), Event())
                self.assertEqual(raised.exception.code, code)
                self.assertNotIn("模型进行中替换", repr(model.requests[-1].messages))
                kept = list(wiki.joinpath("entities").iterdir())
                if reread:
                    self.assertEqual(kept, [])
                else:
                    saved, = kept
                    self.assertIn("星桥交易每股八美元", saved.read_text(encoding="utf-8"))
                audit = worker.audit()
                self.assertEqual(audit.extracted, frozenset())
                self.assertIn("本版中文标准文本不能完整回读或与已确认资料不符", audit.failures)

    async def test_relation_keeps_direction_and_source_after_entity_merge(self) -> None:
        self.prepared = knowledge_fixture_run(_RELATION_SOURCES)
        for doc in self.prepared.documents:
            self.raw.joinpath(f"{doc.doc_id}.txt").write_bytes(doc.text.encode("utf-8"))
        worker = self.worker(KnowledgeFixtureModel(relations=True))
        stop = Event()
        for role in ("extractor", "resolver", "analyzer", "organizer"):
            batches: tuple[str | None, ...] = ("b0001", "b0002") if role in ("extractor", "analyzer") else (None,)
            for batch in batches:
                await worker.execute(StageTask(role, "验证关系方向", batch, 1), stop)
        audit = worker.audit()
        self.assertEqual(audit.failures, ())
        pages = json.loads(audit.pages)["pages"]
        keys = {page["title"]: page["page_id"] for page in pages}
        relation = next(page for page in pages if page["category"] == "关系")
        self.assertEqual(relation["path"], "wiki/relations/relations-d0002.md")
        self.assertEqual(relation["source_doc_id"], "d0002")
        self.assertEqual(relation["links"], [keys["银湾公司"], keys["星桥科技"]])
        self.assertEqual([entry["cid"] for entry in relation["evidence"]], ["d0002-c0001"])
        self.assertIn(f"[[{keys['银湾公司']}]] 并入 [[{keys['星桥科技']}]]",
                      self.root.joinpath(relation["path"]).read_text(encoding="utf-8"))
        guide = self.root.joinpath("wiki/SKILL.md").read_text(encoding="utf-8")
        self.assertIn(f"价格沿革：星桥科技 [[{keys['星桥科技']}]]", guide)
        self.assertNotIn("88 美元", guide)

    async def test_no_fact_fragment_reason_is_kept_in_auditable_diagnostic(self) -> None:
        material = SourceInput("空白页说明.txt", "此页为装订时预留的分隔页。\n".encode(), simulated=True)
        prepared = knowledge_fixture_run((material,))
        doc = prepared.documents[0]
        self.raw.joinpath(f"{doc.doc_id}.txt").write_bytes(doc.text.encode("utf-8"))

        class NoFactModel(KnowledgeFixtureModel):
            def _stage(self, role: str, task: dict[str, Any]) -> Script:
                if role == "resolver":
                    raise AssertionError("没有疑问时不应请求解疑模型")
                if role == "organizer":
                    pages = yield from self._pages()
                    yield from self._issues()
                    yield tuple(self._read_page(page) for page in pages)
                    yield (("finish", {"result": {"pages": [item["page_id"] for item in pages],
                                                   "issues": []}}),)
                    return
                yield from self._read_spec(task["规范读取入口"])
                part, = task["本批入口"]
                yield (self._read_raw(part),)
                summary: dict[str, Any] = {"no_facts": [{"fragment_id": part["fragment_id"], "reason": "正文只标示装订分隔"}]}
                if role == "extractor":
                    summary["fragments"] = [part["fragment_id"]]
                yield (("finish", {"result": summary}),)

        model = NoFactModel()
        worker = LegacyKnowledgeWorker(ToolLoop(model), prepared, self.raw, self.root / "wiki", self._record)
        stop = Event()
        await worker.execute(StageTask("extractor", "处理装订说明", "b0001", 1), stop)
        await worker.execute(StageTask("resolver", "解疑", None, 1), stop)
        await worker.execute(StageTask("analyzer", "复核装订说明", "b0001", 1), stop)
        await worker.execute(StageTask("organizer", "整理索引", None, 1), stop)
        audit = worker.audit()
        self.assertEqual(audit.failures, ())
        self.assertEqual(audit.extracted, audit.checked)
        self.assertEqual({request.role for request in model.requests}, {"extractor", "analyzer", "organizer"})
        self.assertIn("提取片段 f0001 无可用事实：正文只标示装订分隔", audit.checks)
        self.assertIn("核查片段 f0001 无可用事实：正文只标示装订分隔", audit.checks)
