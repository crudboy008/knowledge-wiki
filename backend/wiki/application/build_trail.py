"""发布前独立核对实际调度档案、可回放进度与核查成功集合。"""

import json
from collections import defaultdict
from copy import deepcopy
from dataclasses import replace

from ..domain.materials import PreparedRun
from ..domain.plan import validate_plan
from ..model_route import BANK_EVAL
from .build_ports import Progress
from .build_records import RecordSink

_PHASE = {"extractor": "提取", "resolver": "解疑", "analyzer": "核查", "organizer": "整理"}
_STATES = {"本地复验整理": "started", "本地核查失败": "started", "实际派发": "started", "复用核对": "started", "尝试失败": "failed", "尝试完成": "succeeded", "尝试中断": "interrupted"}


class BuildTrail:
    """仅缓存已记入档案的调度元数据，不复制提示、正文和模型历史。"""

    def __init__(self, sink: RecordSink) -> None:
        self._sink = sink  # 单个构建专用的持久化出口。
        self._self_reports: dict[tuple[str, str | None, int], dict[str, object]] = {}  # 分次保留已通过的正式提交字段。
        self._reported_fragments: set[str] = set()  # 只汇入调度图确认成功的提取尝试。
        self._reported_files: set[str] = set()  # 成功提交中由提取者逐一报出的实际文件名。
        self._reported_pages: int | None = None  # 整理回执中的有效页面总数，与索引可达条目口径不同。
        self._index_entries: int | None = None  # 整理者自报且与程序生成的有效索引入口一致。
        self._local: set[str] = set()  # 图已开始本地复核的批次。
        self._reused: list[str] = []  # 原任务已完成、本次仅做本地核对的提取批次。
        self._confirmed_catalog = False  # 整理者确认完整清单时，编号由程序汇总，不能标作逐项自报。
        self._rows: list[tuple[str, dict[str, object]]] = []  # 按实际归档顺序保存的调度记录。

    def __call__(self, kind: str, data: dict[str, object]) -> None:
        self._sink(kind, data)
        agent, batch, number = data.get("agent"), data.get("batch"), data.get("attempt")
        if (isinstance(agent, str) and (batch is None or isinstance(batch, str)) and isinstance(number, int)
                and agent in ("extractor", "organizer")):
            key = (agent, batch, number)
            result = data.get("result")
            if kind == "复用核对" and isinstance(result, dict) and batch:
                self._local.add(batch)
                self._self_reports[key] = result
            elif kind == "工具回执" and data.get("tool") == "finish":
                response = data.get("result")
                if isinstance(response, dict) and response.get("ok") is True and isinstance(response.get("data"), dict):
                    report = response["data"].copy()
                    arguments = data.get("arguments")
                    if isinstance(arguments, str):
                        try:
                            arguments = json.loads(arguments)
                        except (ValueError, RecursionError):
                            arguments = None
                    declared = arguments.get("result") if isinstance(arguments, dict) else None
                    if isinstance(declared, dict):
                        if agent == "extractor":
                            report["documents_filed"] = declared.get("documents_filed")
                        elif agent == "organizer":
                            report["index_entries"] = declared.get("index_entries")
                            self._confirmed_catalog = declared == {"confirm_catalog": True}
                    self._self_reports[key] = report
            elif kind == "尝试完成" and key in self._self_reports:
                report = self._self_reports.pop(key)
                fragments, pages = report.get("fragments"), report.get("pages")
                if agent == "extractor" and isinstance(fragments, list):
                    documents = report.get("documents_filed")
                    if batch and batch in self._local:
                        self._reused.append(batch)
                    elif isinstance(documents, list) and all(isinstance(name, str) for name in documents):
                        self._reported_files.update(documents)
                    else:
                        self._reported_fragments.update(fragments)
                if agent == "organizer" and isinstance(pages, list):
                    self._reported_pages = len(pages)
                    index = report.get("index_entries")
                    if type(index) is int:
                        self._index_entries = index
        if kind in _STATES or kind in ("阶段汇合", "未启动", "派发被阻止", "规划通过", "撤回补查"):
            self._rows.append((kind, deepcopy(data)))

    def summaries(self) -> tuple[str, ...]:
        entries = []
        if self._reported_files:
            entries.append(f"成功提取批次自报归档 {len(self._reported_files)} 个不同文件，分段按实际文件名计。")
        if self._reported_fragments:
            entries.append(f"成功提取批次自报归档 {len(self._reported_fragments)} 个不同正文片段。")
        if self._reused:
            entries.append("已在本地核对并复用提取，无重复提取请求的批次为 " + "、".join(self._reused) + "。")
        if self._reported_pages is not None:
            if self._index_entries is not None:
                entries.append(f"整理者提交 {self._index_entries} 个有效索引入口，程序在提交时汇总 {self._reported_pages} 个候选页面。")
            else:
                origin = "整理者确认清单，程序汇总" if self._confirmed_catalog else "整理者自报"
                entries.append(f"{origin} {self._reported_pages} 个有效页面，索引实际入口另计。")
        return tuple(entries)

    def matches(self, run: PreparedRun, events: list[Progress], analyzed: tuple[str, ...]) -> bool:
        late = run.withdrawal.late_doc_ids if run.withdrawal else ()
        additions = [event for event in events if event.late_doc_ids]
        if tuple(doc for event in additions for doc in event.late_doc_ids) != late:
            return False
        plans = [event.plan for event in events if event.plan is not None and not event.late_doc_ids]
        if len(plans) != 1 or not self._rows or self._rows[0][0] != "规划通过":
            return False
        initial = tuple(batch.batch_id for batch in run.batches
                        if all(fragment.doc_id not in late for fragment in batch.fragments))
        plan = validate_plan(json.dumps(plans[0]), initial)
        if self._rows[0][1].get("plan") != plan.as_payload():
            return False
        states: dict[str | None, tuple[int, str]] = {}
        done: list[str] = []
        dispatched: list[str | None] = []
        expected: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
        index = 0
        rounds = 0
        awaiting = False
        prior_batches: list[set[str]] = []
        for kind, row in self._rows[1:]:
            if awaiting:
                event = additions[rounds]
                batches = tuple(batch for batch in run.batches
                                if any(part.doc_id in event.late_doc_ids for part in batch.fragments))
                extra = tuple(batch.batch_id for batch in batches)
                prior_batches.append(set(plan.steps[0].inputs))
                plan = replace(plan, steps=tuple(replace(step, inputs=step.inputs + extra)
                                                 if step.agent in ("extractor", "analyzer") else step
                                                 for step in plan.steps))
                updated = plan.as_payload()
                if (kind != "撤回补查" or not extra or row.get("sources") != event.late_doc_ids
                        or {part.doc_id for batch in batches for part in batch.fragments} != set(event.late_doc_ids)
                        or row.get("batches") != extra or row.get("plan") != updated
                        or event.plan != updated):
                    return False
                rounds += 1
                awaiting = False
                continue
            if index >= len(plan.steps):
                return False
            step = plan.steps[index]
            if row.get("agent") != step.agent or row.get("phase") != _PHASE[step.agent]:
                return False
            targets: tuple[str | None, ...] = step.inputs or (None,)
            if kind == "阶段汇合":
                if (tuple(dispatched) != targets or row.get("status") != "candidate" or row.get("expected") != step.inputs
                        or row.get("completed") != done):
                    return False
                for target in targets:
                    last = states.get(target)
                    if not (last and (last[1] == "succeeded" or BANK_EVAL and step.agent == "resolver" and last == (1, "failed")
                                      or step.agent == "analyzer" and last == (2, "failed"))):
                        return False
                if step.agent == "analyzer" and (not done or tuple(done) != analyzed):
                    return False
                # 补查波次的汇合记录含此前完成的提取，继续使用累计状态。
                if step.agent == "extractor" and rounds < len(additions):
                    awaiting = True
                    continue
                index += 1
                states.clear()
                done.clear()
                dispatched.clear()
                continue
            batch, attempt = row.get("batch"), row.get("attempt")
            if (kind not in _STATES or not isinstance(row.get("task"), str) or not isinstance(attempt, int)
                    or (batch is not None and not isinstance(batch, str)) or batch not in targets):
                return False
            previous = states.get(batch)
            if kind == "复用核对":
                result = row.get("result")
                source = self._rows[0][1].get("source")
                fragments = next((b.fragments for b in run.batches if b.batch_id == batch), ())
                if (not isinstance(source, str) or source == run.run_id or row.get("source") != source
                        or (step.agent != "extractor" and not (
                            step.agent == "analyzer" and batch in run.resumed_checks and run.segment_stamp
                            and row.get("segment_stamp") == run.segment_stamp))
                        or attempt != 1 or not isinstance(result, dict)
                        or not isinstance(result.get("fragments"), list)
                        or sorted(result["fragments"]) != sorted(f.fragment_id for f in fragments)):
                    return False
            if kind == "本地复验整理" and (
                step.agent != "organizer" or not run.segment_stamp or run.segment_stamp != row.get("segment_stamp")
                or row.get("source") != run.resume_run_id or not run.resumed_checks
            ):
                return False
            if kind == "本地核查失败" and (
                step.agent != "analyzer" or batch in run.resumed_checks or not run.segment_stamp
                or row.get("segment_stamp") != run.segment_stamp or row.get("source") != run.resume_run_id
            ):
                return False
            if kind in ("实际派发", "复用核对", "本地复验整理", "本地核查失败"):
                if attempt == 1:
                    dispatched.append(batch)
                if not (previous is None and attempt == 1 or
                        batch is not None and previous == (1, "failed") and attempt == 2):
                    return False
            elif previous != (attempt, "started") or kind == "尝试中断":
                return False
            states[batch] = (attempt, _STATES[kind])
            if batch is not None:
                expected[(step.agent, batch)].append(states[batch])
                if kind == "尝试完成":
                    done.append(batch)
        if index != len(plan.steps) or rounds != len(additions):
            return False

        # 事件由应用实际落盘后采集。不同批可交错，同批的尝试序号和状态必须逐条吻合。
        seen: dict[tuple[str, str], list[tuple[int, str]]] = defaultdict(list)
        order = ["builder", *(s.agent for s in plan.steps)]
        phases = {"builder": "规划", **_PHASE}
        current = 0
        replayed = 0
        extracted: set[str] = set()
        for event in events:
            agent = event.agent
            if agent is None or agent not in phases or phases[agent] != event.phase:
                return False
            position = order.index(agent)
            if event.late_doc_ids:
                if (agent != "extractor" or position != current or event.batch is not None
                        or event.attempt is not None or event.batch_state is not None
                        or extracted != prior_batches[replayed]):
                    return False
                replayed += 1
                continue
            if position not in (current, current + 1) or (event.plan is not None and agent != "builder"):
                return False
            current = position
            if agent in ("extractor", "analyzer"):
                if event.batch is None or event.attempt is None or (agent, event.batch) not in expected:
                    return False
                if agent == "extractor" and replayed < len(prior_batches) and event.batch not in prior_batches[replayed]:
                    return False
                history = seen[(agent, event.batch)]
                if event.batch_state:
                    if agent == "extractor" and event.batch_state == "succeeded":
                        extracted.add(event.batch)
                    history.append((event.attempt, event.batch_state))
                elif not history or history[-1] != (event.attempt, "started"):
                    return False
            elif event.batch is not None or event.attempt is not None or event.batch_state is not None:
                return False
        return current == len(order) - 1 and seen == expected
