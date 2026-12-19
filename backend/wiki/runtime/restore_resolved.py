"""同一构建只读核验解疑汇合位置，恢复该位置的真实候选与进度。"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Mapping
from dataclasses import asdict, dataclass, field, replace
from pathlib import Path
from typing import Any

from ..domain.materials import PreparedRun, digest
from ..domain.plan import validate_plan
from ..domain.preparation import text_lines
from ..infrastructure.material_files import SourceManifest
from .extraction_reuse import _page, _rows, recognized_schema
from .files import Issue, LookupReceipt, MigrationProof, PageInfo, PageSnapshot, Span, merge_issue_discovery
from .knowledge_editor import IDENTIFIER, path_for, safe_label
from .knowledge_files import CandidateFiles, read_bytes
from .knowledge_pages import (
    candidate_bytes, initial_pages, issue_summaries, legacy_render_pages, manifest, render_pages, snapshot_bytes,
)
from .protocol import RuntimeFailure
from .schema import AnalyzerResult, ExtractorResult, RegisterIssue, RelinkIssue, ResolveIssue, ResolverResult


@dataclass(frozen=True)
class OrganizerHandoff:
    sequence: int  # 整理中断位置，尚无成功整理回执。
    writes: tuple[str, ...]  # 整理阶段模型已提交编辑的知识页编号。
    tools: dict[str, int]  # 整理阶段工具独立成功回执数，排除结果重放。
    last_edit_rejection: str | None  # 最后一次编辑工具拒绝的白名单提示。
    migrations: tuple[MigrationProof, ...] = ()  # 恢复迁移标记前后的已核验快照。
    baseline: dict[str, PageSnapshot] = field(default_factory=dict, repr=False)  # 首次派发整理时的原始页面快照。


@dataclass(frozen=True)
class ResolvedCandidate:
    sequence: int  # 原轨迹中成功解疑汇合的序号。
    carried: tuple[int, ...]  # 初次核查未完成前实际提交的操作在原轨迹中的序号。
    pages: dict[str, PageSnapshot]  # 核查中断时已逐字节核实的候选页。
    issues: dict[str, Issue]  # 提取、解疑及中断前已提交疑问与回链。
    page_revisions: dict[str, int]  # 原候选页的已提交修订计数。
    issue_revisions: dict[str, int]  # 原疑问的已提交修订计数。
    extraction: dict[str, ExtractorResult]  # 具有成功提交、完成及脱敏进度证据的批次结果。
    analysis: dict[str, AnalyzerResult]  # 原核查完成回执，只有整理接续才能恢复。
    selected: frozenset[str]  # 原运行的解疑范围，新版为冻结全量，旧版为实际变更项。
    counts: tuple[int, int, int]  # 已解决、材料不足、未处理计数。
    organizer: OrganizerHandoff | None  # 只在整理实际派发并中断时提供。


_EDIT_PARAMETERS = "追加时省略起止行。修订须同时指定已读正文的起行和末行，不能覆盖页首。"
_ISSUE_VIEW_UPDATE = "更新疑问视图"
_LEGACY_VIEW_UPDATE = "更新目录与疑问视图"


def _require(valid: bool, detail: str) -> None:
    if not valid:
        raise ValueError(f"构建接续核对失败：{detail}。")


def _read_inputs(source: Path, target: Path, run: PreparedRun) -> None:
    _require(source.name == run.run_id and bool(IDENTIFIER.fullmatch(run.run_id)), "构建编号不同")
    for name in ("sources.json", "batches.json"):
        _require(read_bytes(source / name) == read_bytes(target / name), f"{name} 清单不同")
    expected_batches = {"run_id": run.run_id, "batches": [asdict(batch) for batch in run.batches]}
    _require(json.loads(read_bytes(source / "batches.json")) == json.loads(json.dumps(expected_batches)), "实际分批不同")
    sources = SourceManifest.model_validate_json(read_bytes(source / "sources.json"))
    _require(sources.confirmed and sources.run_id == run.run_id and len(sources.documents) == len(run.documents), "资料登记不同")
    for entry, doc in zip(sources.documents, run.documents, strict=True):
        original = doc.source
        prefix = f"source/{doc.doc_id}"
        _require((entry.doc_id, entry.name, entry.date, entry.synthetic, entry.source_url, entry.line_origins,
                  entry.batch_chars) == (doc.doc_id, original.display_name, original.source_date, original.simulated,
                                        original.source_url, doc.line_origins, doc.batch_chars), "实际资料登记不同")
        _require(tuple((item.cid, item.zh, item.en) for item in entry.citations)
                 == tuple((item.cid, item.zh, item.en) for item in doc.citations), "实际证据范围不同")
        for record, name, data in (
            (entry.snapshot, f"{prefix}/zh.input", original.zh_bytes),
            (entry.zh, f"text/{doc.doc_id}.txt", doc.text.encode()),
            (entry.en, f"{prefix}/en.txt", original.en_bytes),
            (entry.original, f"{prefix}/original.bin", original.original_bytes),
        ):
            if data is None:
                _require(record is None, "原档案有不同的双语材料")
            else:
                _require(record is not None and record.path == name and record.sha256 == digest(data)
                         and read_bytes(source / name) == data and read_bytes(target / name) == data, "实际资料字节不同")


def _restore_change(files: dict[str, bytes], data: Mapping[str, Any]) -> None:
    name = data["path"]
    before, after = (data[key].encode() if data[key] is not None else None for key in ("before", "after"))
    _require(name.startswith("wiki/") and files.get(name) == before and before != after
             and data["before_sha256"] == (digest(before) if before is not None else None)
             and data["after_sha256"] == (digest(after) if after is not None else None), "文件修订链不一致")
    if after is None:
        del files[name]
    else:
        files[name] = after


def _question_part(path: str, doc_id: str) -> str | None:
    match = re.fullmatch(r"wiki/open_questions/questions-(" + re.escape(doc_id) + r"(?:-[A-Za-z0-9_-]{1,72})?)\.md", path)
    return match[1] if match is not None else None


def _restore_partition(data: Mapping[str, Any], issues: Mapping[str, Issue], pages: Mapping[str, PageSnapshot]) -> Issue:
    issue = issues.get(data["issue"])
    _require(issue is not None, "疑问分册无对应已登记疑问")
    assert issue is not None
    prior = issue.question_part or issue.doc_id
    part = _question_part(data["target"], issue.doc_id)
    _require(data["source"] == f"wiki/open_questions/questions-{prior}.md" and part is not None and part != prior,
             "疑问分册未指向同资料的其他分册")
    target = pages.get(f"questions-{part}")
    _require(target is None or target.info.category == "open_questions", "疑问分册目标已被其他知识类型占用")
    return replace(issue, question_part=part if part != issue.doc_id else None)


def _load_page(
    name: str, content: bytes, system: dict[str, PageSnapshot], names: Mapping[str, str],
    previous: PageSnapshot | None = None,
) -> PageSnapshot:
    from .build_files import MOVED

    text = content.decode()
    if previous is not None and previous.info.category == "entities" and MOVED.fullmatch(text.removesuffix("\n")):
        page = replace(previous, lines=(text.removesuffix("\n"),), evidence=())
    elif name.startswith("wiki/open_questions/"):
        key = Path(name).stem
        sources = [(doc_id, part) for doc_id in names if (part := _question_part(name, doc_id)) is not None]
        _require(len(sources) == 1, "疑问页路径无唯一对应资料")
        doc_id, part = sources[0]
        suffix = f" · {part[len(doc_id) + 1:]}" if part != doc_id else ""
        info = PageInfo(key, "open_questions", f"构建疑问 · {safe_label(names[doc_id])}{suffix}")
        page = _page(text, {key: PageSnapshot(info, (), (), doc_id)}, name)
    else:
        page = _page(text, system, name)
    _require(name == f"wiki/{path_for(page.info, page.source_doc_id).as_posix()}"
             and snapshot_bytes(page) == content, "页正文与受控路径不一致")
    return page


def _read_receipt(
    data: Mapping[str, Any], pages: Mapping[str, PageSnapshot], raw: Mapping[str, tuple[str, ...]],
    revisions: Mapping[str, int],
) -> LookupReceipt:
    args = json.loads(data["arguments"])
    result = data["result"]["data"]
    scope = args["scope"]
    _require(scope in ("raw", "wiki") and result["lookup_id"] == data["call_id"], "查读回执身份不一致")
    if data["tool"] == "search":
        return LookupReceipt(scope, query=args["query"])
    start, end = result["start"], result["end"]
    target = args["target"]
    if scope == "wiki":
        lines = pages[target].lines
        _require(result["revision"] == revisions[target], "知识查读修订不一致")
    else:
        lines = raw[target]
    _require((start, end) == (args["start"], args["end"]) and 1 <= start <= end <= len(lines), "查读范围不一致")
    selected = lines[start - 1:end]
    displayed = tuple(line.split("│", 1)[1] for line in result["lines"])
    _require(displayed == selected, "查读正文与当时的文件不同")
    return LookupReceipt(scope, target=target, span=Span(start, end), citations=frozenset(result["citations"]), lines=selected)


def _restore_resolution(
    data: Mapping[str, Any], prior: Issue, reads: Mapping[str, LookupReceipt], pages: Mapping[str, PageSnapshot],
    evidence: set[str],
) -> Issue:
    args = ResolveIssue.model_validate_json(data["arguments"])
    _require(args.issue_id == prior.id and all(key in reads for key in args.calls), "疑问处置无对应疑问或查读回执")
    receipts = tuple(reads[key] for key in args.calls)
    cited = set(args.citations)
    _require(len(set(args.calls)) == len(args.calls) and cited <= evidence
             and cited <= {key for item in receipts for key in item.citations}, "疑问处置引用无对应查读回执")
    _require(args.outcome == "still_open" or (bool(receipts) and receipts[0].scope == "wiki"), "缺少知识查读回执")
    facts: tuple[str, ...] = ()
    positions = "、".join(
        f"{'知识' if item.scope == 'wiki' else '原文'} {item.target} 第 {item.span.start} 至 {item.span.end} 行"
        if item.span is not None else f"{'知识' if item.scope == 'wiki' else '原文'}查找“{item.query}”"
        for item in receipts
    )
    if args.outcome == "resolved":
        _require(args.target in pages, "已解决疑问缺少实际处置目标")
        assert args.target is not None
        page = pages[args.target]
        available = {item.span.start for item in page.evidence if item.id in cited and any(
            receipt.scope == "wiki" and receipt.target == args.target and receipt.span is not None
            and receipt.span.covers(item.span) and item.id in receipt.citations
            and receipt.lines[item.span.start - receipt.span.start] == page.lines[item.span.start - 1]
            for receipt in receipts
        )}
        rows = args.rows if args.rows is not None else (list(available) if len(available) == 1 else [])
        _require(page.info.category in ("entities", "metrics", "relations") and args.needed is None
                 and bool(rows) and len(set(rows)) == len(rows) and set(rows) <= available, "已解决疑问无法重建所选证据行")
        facts = tuple(page.lines[row - 1] for row in rows)
        positions += f"。所选依据行：{args.target} 第{'、'.join(map(str, rows))}行"
    else:
        _require(args.target is None and not args.rows, "未决疑问含已解决定位")
    updated = replace(prior, outcome=args.outcome, target=args.target, reason=args.reason,
                      resolution_citations=tuple(args.citations), resolution_needed=args.needed,
                      resolution_facts=facts, resolution_trace=positions or None,
                      resolution_calls=tuple(args.calls) if "resolution_calls" in data["result"]["data"] else ())
    _require(updated.payload() == data["result"]["data"], "疑问处置回执与通过的操作不同")
    return updated


def _registered(
    data: Mapping[str, Any], run_id: str, fragments: Mapping[str, tuple[str, str]], evidence: set[str],
    issues: Mapping[str, Issue],
) -> Issue | None:
    result = data["result"]["data"]
    key, created = result["issue_id"], result["registered"]
    args = RegisterIssue.model_validate_json(data["arguments"])
    owner, doc = fragments[args.fragment_id]
    agent = data["agent"]
    _require(owner == data["batch"] and bool(IDENTIFIER.fullmatch(key)) and set(args.citations) <= evidence,
             "疑问发现回执不一致")
    _require(args.related_issue is None or (agent == "analyzer" and args.related_issue in issues
             and issues[args.related_issue].outcome == "resolved"), "核查疑问关联不存在或未解决")
    question = " ".join(args.question.split())
    if not created:
        _require(key in issues and issues[key].fragment_id == args.fragment_id and issues[key].question == question
                 and issues[key].related_issue == args.related_issue, "疑问去重回执无对应登记")
        if result.get("updated"):
            updated = merge_issue_discovery(issues[key], args)
            _require(updated != issues[key], "疑问新增依据或待核事项与回执不一致")
            return updated
        return None
    _require(key not in issues, "新疑问编号重复")
    return Issue(key, run_id, args.fragment_id, doc, owner, agent, question, tuple(args.citations), args.needed,
                 related_issue=args.related_issue)


def _relinked(data: Mapping[str, Any], prior: Issue, pages: Mapping[str, PageSnapshot]) -> Issue:
    args = RelinkIssue.model_validate_json(data["arguments"])
    page = pages[args.target]
    rows, citations = set(args.rows), set(args.citations)
    selected = tuple(item for item in page.evidence if item.span.start in rows and item.id in citations)
    _require(args.issue_id == prior.id and prior.outcome == "resolved"
             and page.info.category in ("entities", "metrics", "relations")
             and rows == {item.span.start for item in selected} and citations == {item.id for item in selected}
             and len(rows) == len(args.rows), "核查回链行号或证据不一致")
    updated = replace(prior, target=args.target, resolution_facts=tuple(page.lines[row - 1] for row in args.rows),
                      linked_citations=tuple(args.citations))
    _require(updated.payload() == data["result"]["data"], "核查回链回执与通过的操作不同")
    return updated


def load_resolved(source: Path, target: Path, run: PreparedRun, *, organizing: bool = False) -> ResolvedCandidate:
    """恢复当前执行位置以前的已提交变更，并以成功回执重建覆盖。"""
    from .build_files import MOVED, _path

    _read_inputs(source, target, run)
    batches = {b.batch_id: {p.fragment_id for p in b.fragments} for b in run.batches}
    fragments = {p.fragment_id: (b.batch_id, p.doc_id) for b in run.batches for p in b.fragments}
    evidence = {c.cid: doc.doc_id for doc in run.documents for c in doc.citations}
    raw = {doc.doc_id: tuple(text_lines(doc.text)) for doc in run.documents}
    names = {doc.doc_id: doc.source.display_name for doc in run.documents}
    plan = validate_plan(read_bytes(source / "plan.json").decode(), tuple(batches))
    system = initial_pages()
    recorded: dict[str, bytes] = {}
    pages: dict[str, PageSnapshot] = {}
    issues: dict[str, Issue] = {}
    page_revisions: dict[str, int] = {}
    issue_revisions: dict[str, int] = {}
    extraction: dict[str, ExtractorResult] = {}
    attempts: set[tuple[str, int]] = set()
    finished: dict[tuple[str, int], ExtractorResult] = {}
    completed: dict[str, int] = {}
    receipts: dict[str, LookupReceipt] = {}
    public_resolutions: dict[str, tuple[ResolveIssue, dict[str, Any]]] = {}
    plan_passed = extracted = resolver_started = resolver_completed = False
    resolver_result: ResolverResult | None = None
    frozen: dict[str, Issue] = {}
    frozen_view_operation: str | None = None  # 从原档追溯冻结视图采用的生成方式。
    selected: frozenset[str] = frozenset()
    counts = (0, 0, 0)
    checkpoint = 0
    carried: list[int] = []
    analyzer_attempts: set[tuple[str, int]] = set()
    analyzer_active: dict[str, int] = {}
    analyzer_failed: set[tuple[str, int]] = set()
    analyzers_resumed: set[str] = set()
    analyzer_finished: dict[tuple[str, int], AnalyzerResult] = {}
    analyzer_completed: dict[str, int] = {}
    analysis: dict[str, AnalyzerResult] = {}
    analyzer_joined = analyzer_checkpoint = False
    organizer_start = organizer_end = 0
    organizer_baseline: dict[str, PageSnapshot] = {}
    organizer_joined = False
    organizer_writes: list[str] = []
    organizer_tools: Counter[str] = Counter()
    organizer_moves: list[MigrationProof] = []
    edit_rejection: str | None = None
    organizer_interrupted_transport = 0
    organizer_failure: str | None = None
    terminal_audit: dict[str, Any] = {}
    terminal_report: dict[str, Any] = {}
    terminal = False
    expected_terminal = "incomplete" if organizing else "failed"

    for row in _rows(source, "records/trace.jsonl"):
        kind, data = row["kind"], row["data"]
        agent, batch, attempt = (data.get(key) for key in ("agent", "batch", "attempt"))
        _require(not terminal, "失败终态之后仍有构建记录")
        if kind == "文件变更":
            name = data["path"]
            operation = data["operation"]
            if operation == _ISSUE_VIEW_UPDATE:
                _require(name.startswith("wiki/open_questions/"), "疑问视图更新超出实际疑问文件范围")
            if not checkpoint and agent == "resolver" and operation in (_ISSUE_VIEW_UPDATE, _LEGACY_VIEW_UPDATE):
                _require(resolver_started and not resolver_completed and not data.get("call_id")
                         and frozen_view_operation in (None, operation), "原冻结疑问视图的生成方式不一致")
                frozen_view_operation = operation
            _restore_change(recorded, data)
            old_key = Path(name.removesuffix(".md")).name
            if name in recorded:
                previous_page = pages.get(old_key)
                page = _load_page(name, recorded[name], system, names, previous_page)
                if len(page.lines) == 1 and (marker := MOVED.fullmatch(page.lines[0])):
                    target_id = marker[1]
                    _require(organizing and agent == "organizer" and bool(data.get("call_id"))
                             and data["operation"] == "写入已核验的迁移标记" and target_id in pages and previous_page is not None,
                             "迁移标记无法还原两页文件")
                    assert previous_page is not None
                    organizer_moves.append(MigrationProof(previous_page, pages[target_id]))
                pages[page.info.id] = page
                old_key = page.info.id
            else:
                del pages[old_key]
            page_revisions[old_key] = page_revisions.get(old_key, 0) + 1
            if checkpoint:
                if agent == "organizer":
                    _require(organizing and bool(organizer_start) and not organizer_end and batch is None and attempt == 1,
                             "整理文件变化无对应实际派发")
                    if data.get("call_id"):
                        if old_key not in organizer_writes:
                            organizer_writes.append(old_key)
                    else:
                        _require(operation in (_ISSUE_VIEW_UPDATE, _LEGACY_VIEW_UPDATE), "整理程序变更来源无法恢复")
                else:
                    _require(agent == "analyzer" and analyzer_active.get(batch) == attempt and bool(data.get("call_id")),
                             "核查文件变化无对应实际工具调用")
                carried.append(row["seq"])
        elif checkpoint:
            if kind == "接续恢复已解疑候选":
                _require(organizing and not analyzer_checkpoint and data["source"] == run.run_id
                         and data["checkpoint_seq"] == checkpoint and data["carried_sequences"] == carried
                         and data["snapshot"] == {name: digest(value) for name, value in recorded.items()},
                         "核查接续恢复标记与原候选不一致")
                analyzer_checkpoint = True
            elif kind == "实际派发":
                if agent == "organizer":
                    _require(organizing and analyzer_joined and not organizer_start and batch is None and attempt == 1
                             and data["analyzed"] == list(analyzer_completed), "整理派发未沿用成功核查集合")
                    organizer_start = row["seq"]
                    organizer_baseline = pages.copy()
                else:
                    _require(agent == "analyzer" and not analyzer_joined and batch in batches and attempt in (1, 2)
                             and (batch, attempt) not in analyzer_attempts and batch not in analyzer_active
                             and (attempt == 1 or (batch, 1) in analyzer_failed), "核查派发顺序不一致")
                    analyzer_attempts.add((batch, attempt))
                    analyzer_active[batch] = attempt
            elif kind == "接续派发":
                _require(organizing and analyzer_checkpoint and agent == "analyzer" and batch not in analyzers_resumed
                         and attempt == 1 and analyzer_active.get(batch) == attempt, "核查接续派发与原尝试不一致")
                analyzers_resumed.add(batch)
            elif kind == "尝试失败" and agent == "analyzer":
                _require(analyzer_active.get(batch) == attempt, "核查失败无对应真实派发")
                del analyzer_active[batch]
                analyzer_failed.add((batch, attempt))
            elif kind == "尝试中断" and agent == "analyzer":
                _require(not organizing, "核查仍有中断批次，不能接续整理")
                _require(analyzer_active.get(batch) == attempt, "核查中断无对应真实派发")
                del analyzer_active[batch]
            elif kind in ("工具回执", "通用文件核验") and agent == "analyzer" and data["result"].get("ok") is True and not data.get("replay"):
                tool = data["tool"]
                _require(analyzer_active.get(batch) == attempt, "核查回执无对应真实派发")
                if tool == "register_issue":
                    new = _registered(data, run.run_id, fragments, set(evidence), issues)
                    if new is not None:
                        issues[new.id] = new
                        issue_revisions[new.id] = issue_revisions.get(new.id, 0) + 1
                        carried.append(row["seq"])
                elif tool == "relink_issue":
                    key = data["result"]["data"]["issue_id"]
                    updated = _relinked(data, issues[key], pages)
                    if updated != issues[key]:
                        issues[key] = updated
                        issue_revisions[key] += 1
                        carried.append(row["seq"])
                elif tool == "finish":
                    _require(organizing and (batch, attempt) not in analyzer_finished, "核查已完成回执不符合接续位置")
                    analyzer_finished[batch, attempt] = AnalyzerResult.model_validate(data["result"]["data"])
            elif kind == "尝试完成":
                _require(organizing and agent == "analyzer" and batch not in analyzer_completed
                         and analyzer_active.get(batch) == attempt and (batch, attempt) in analyzer_finished,
                         "核查完成无对应真实派发或成功回执")
                reviewed = analyzer_finished[batch, attempt]
                _require(len(reviewed.fragments) == len(batches[batch]) and set(reviewed.fragments) == batches[batch]
                         and all(key in issues and issues[key].batch_id == batch for key in reviewed.issues)
                         and all(gap.fragment_id in batches[batch] for gap in reviewed.no_facts), "核查回执未覆盖本批")
                analyzer_completed[batch], analysis[batch] = attempt, reviewed
                del analyzer_active[batch]
            elif kind == "阶段汇合" and agent == "analyzer":
                status = "candidate" if organizing else "failed"
                _require(not analyzer_joined and not analyzer_active and data["status"] == status
                         and data["expected"] == list(batches) and data["completed"] == list(analyzer_completed)
                         and (not organizing or analyzer_completed.keys() == batches.keys()), "核查汇合与成功批次不同")
                analyzer_joined = True
            elif kind == "解疑回链复核":
                _require(agent in ("analyzer", "organizer"), "解疑回链复核的角色不符合")
                for key, status in data["review"].items():
                    _require(isinstance(status, bool) and key in issues, "解疑回链复核的编号或者状态非法")
                    if status:
                        previous = issues[key]
                        _require(bool(previous.resolution_calls and previous.resolution_trace and previous.resolution_citations)
                                 and set(previous.resolution_citations) <= evidence.keys(), "解疑回链缺少可复原的原始依据")
                    issues[key] = replace(issues[key], review_required=status)
                    issue_revisions[key] += 1
                carried.append(row["seq"])
            elif kind == "疑问分册":
                _require(organizing and agent == "organizer" and bool(organizer_start) and not organizer_end
                         and batch is None and attempt == 1, "疑问分册无对应实际整理派发")
                updated = _restore_partition(data, issues, pages)
                issues[updated.id] = updated
                issue_revisions[updated.id] += 1
                carried.append(row["seq"])
            elif kind in ("工具回执", "通用文件核验") and agent == "organizer" and data["result"].get("ok") is True and not data.get("replay"):
                _require(organizing and bool(organizer_start) and not organizer_end and batch is None and attempt == 1,
                         "整理工具回执无对应真实派发")
                tool = data["tool"]
                _require(tool in ("read_lines", "list_pages", "list_issues", "search", "edit_page", "write_page",
                                  "read", "glob", "grep", "edit", "write", "relink_issue"),
                         "源档案含当前接续机制未覆盖的整理工具状态")
                if tool == "relink_issue":
                    key = data["result"]["data"]["issue_id"]
                    updated = _relinked(data, issues[key], pages)
                    if updated != issues[key]:
                        issues[key] = updated
                        issue_revisions[key] += 1
                        carried.append(row["seq"])
                organizer_tools[tool] += 1
            elif kind == "工具拒绝" and agent == "organizer" and data.get("tool") == "edit_page":
                edit_rejection = _EDIT_PARAMETERS if data.get("reason") == _EDIT_PARAMETERS else None
            elif kind == "传输结束" and agent == "organizer" and data.get("complete") is False:
                organizer_interrupted_transport = row["seq"]
            elif kind == "尝试失败" and agent == "organizer":
                _require(organizing and bool(organizer_start) and not organizer_end and batch is None and attempt == 1
                         and data["retry"] is False,
                         "整理失败无对应唯一真实派发")
                _require(organizer_interrupted_transport == row["seq"] - 1, "整理失败前未找到连续的未完成传输")
                organizer_end = organizer_interrupted_transport
                organizer_failure = data["reason"]
                if organizer_failure == f"整理执行失败（{RuntimeFailure('CHANNEL_STOPPED')}）。":
                    # 渠道关闭会使整个执行段失败，候选仍停在未通过整理的检查点。
                    expected_terminal = "failed"
            elif kind == "阶段汇合" and agent == "organizer":
                _require(organizing and bool(organizer_end) and not organizer_joined and data["status"] == expected_terminal
                         and not data["expected"] and not data["completed"], "整理中断未保持未完成状态")
                organizer_joined = True
            elif kind == "程序核对":
                _require(not terminal_audit, "失败核对重复")
                terminal_audit = data
            if kind == "构建终态":
                expected_report = terminal_audit["report"].copy()
                if organizing:
                    _require(terminal_audit["failures"] == ["全局整理尚未通过候选校验"], "候选另有发布核验失败")
                    if expected_terminal == "incomplete":
                        expected_report["failures"] = [*expected_report["failures"], *terminal_audit["failures"]]
                    else:
                        _require(expected_report["failures"] == [organizer_failure], "候选终态还有其他失败原因")
                terminal_report = data["report"]
                _require(data["status"] == expected_terminal and terminal_report == expected_report,
                         "构建终态与核对报告不符")
                terminal = True
        elif kind == "规划通过":
            _require(not plan_passed and data["plan"] == plan.as_payload(), "原规划未经实际校验")
            plan_passed = True
        elif kind == "实际派发":
            if agent == "extractor":
                _require(plan_passed and not extracted and batch in batches and attempt in (1, 2)
                         and (batch, attempt) not in attempts, "提取派发顺序不一致")
                attempts.add((batch, attempt))
            else:
                _require(agent == "resolver" and extracted and not resolver_started and batch is None and attempt == 1,
                         "解疑派发顺序不一致")
                frozen = issues.copy()
                resolver_started = True
        elif kind in ("工具回执", "通用文件核验") and data["result"].get("ok") is True and not data.get("replay"):
            tool, result = data["tool"], data["result"]["data"]
            if agent == "extractor" and tool in ("finish", "register_issue"):
                _require((batch, attempt) in attempts and not extracted, "提取回执无对应真实派发")
                if tool == "finish":
                    _require((batch, attempt) not in finished, "提取完成回执重复")
                    finished[batch, attempt] = ExtractorResult.model_validate(result)
                else:
                    new = _registered(data, run.run_id, fragments, set(evidence), issues)
                    if new is not None:
                        issues[new.id] = new
                        issue_revisions[new.id] = issue_revisions.get(new.id, 0) + 1
            elif agent == "resolver":
                _require(resolver_started and not resolver_completed, "解疑回执无对应真实派发")
                if tool in ("read_lines", "search"):
                    receipts[data["call_id"]] = _read_receipt(data, pages, raw, page_revisions)
                elif tool == "resolve_issue":
                    key = result["issue_id"]
                    _require(key in frozen, "处置项不属于原冻结疑问")
                    call_id = data["call_id"]
                    if kind == "工具回执" and call_id in public_resolutions:
                        # 通用文件工具先记录归一化的页编号，再记录模型提交的文件路径。
                        normalized, verified = public_resolutions.pop(call_id)
                        original = ResolveIssue.model_validate_json(data["arguments"])
                        if original.target is not None and "/" in original.target:
                            linked_page = pages.get(normalized.target) if normalized.target is not None else None
                            _require(linked_page is not None and _path(original.target) ==
                                     f"wiki/{path_for(linked_page.info, linked_page.source_doc_id).as_posix()}",
                                     "解疑原始回执文件路径与核验的目标不同")
                            original = original.model_copy(update={"target": normalized.target})
                        _require(original == normalized and result == verified, "解疑原始回执与通用文件核验不同")
                        continue
                    updated = _restore_resolution(data, issues[key], receipts, pages, set(evidence))
                    if kind == "通用文件核验":
                        _require(call_id not in public_resolutions, "解疑通用文件核验重复")
                        public_resolutions[call_id] = ResolveIssue.model_validate_json(data["arguments"]), result
                    issue_revisions[key] += updated != issues[key]
                    issues[key] = updated
                elif tool == "finish":
                    _require(resolver_result is None, "解疑完成回执重复")
                    resolver_result = ResolverResult.model_validate(result)
        elif kind == "尝试完成":
            if agent == "extractor":
                _require(batch not in completed and (batch, attempt) in finished, "提取完成无对应成功回执")
                result = finished[batch, attempt]
                _require(set(result.fragments) == batches[batch] and set(result.issues or ()) <= issues.keys()
                         and all(gap.fragment_id in batches[batch] for gap in result.no_facts), "提取回执未覆盖本批")
                completed[batch], extraction[batch] = attempt, result
            else:
                _require(agent == "resolver" and resolver_started and not resolver_completed
                         and (resolver_result is not None or not frozen), "解疑完成无对应成功回执")
                resolver_completed = True
        elif kind == "阶段汇合":
            if agent == "extractor":
                _require(not extracted and completed.keys() == batches.keys() and data["status"] == "candidate"
                         and data["expected"] == list(batches) and data["completed"] == list(completed), "提取批次未全部成功汇合")
                extracted = True
            else:
                _require(agent == "resolver" and resolver_completed and data["status"] == "candidate"
                         and not public_resolutions and not data["expected"] and not data["completed"], "解疑未成功汇合")
                checkpoint = row["seq"]
                groups = tuple([key for key in frozen if issues[key].outcome == outcome]
                               for outcome in ("resolved", "unresolvable", "still_open"))
                if resolver_result is not None:
                    saved = (resolver_result.resolved, resolver_result.unresolvable, resolver_result.still_open)
                    _require(all(len(a) == len(b) and set(a) == set(b) for a, b in zip(saved, groups, strict=True)),
                             "解疑汇总不同于实际处置")
                resolved, unresolvable, still_open = groups
                counts = len(resolved), len(unresolvable), len(still_open)
                # 原文件在解疑调用前刷新，整理时才将已提交的解疑写入疑问视图。
                ordered = {key: pages[key] for key in system}
                ordered.update((key, page) for key, page in pages.items()
                               if key not in system and page.info.category != "open_questions")
                ordered.update((key, pages[key]) for issue in frozen.values()
                               if (key := f"questions-{issue.question_part or issue.doc_id}") in pages)
                legacy_view = frozen_view_operation == _LEGACY_VIEW_UPDATE or (
                    frozen_view_operation is None and "<!-- 系统维护区开始 -->" in ordered["_index"].lines
                )
                renderer = legacy_render_pages if legacy_view else render_pages
                frozen_selection = frozenset() if legacy_view else frozenset(frozen)
                selected = (frozenset(key for key, old in frozen.items() if issues[key] != old)
                            if legacy_view else frozen_selection)
                _require(ordered.keys() == pages.keys() and recognized_schema(pages["_schema"], system["_schema"])
                         and candidate_bytes(renderer(ordered, frozen, frozen_selection, names)) == candidate_bytes(ordered),
                         "解疑汇合的文件与冻结视图不同")
                renderer(ordered, issues, selected, names, organized=True)
                pages = ordered

    _require(bool(checkpoint) and terminal and analyzer_joined and organizer_joined == organizing
             and terminal_audit.get("extracted") == sorted(fragments)
             and terminal_audit.get("checked") == (sorted(fragments) if organizing else [])
             and terminal_audit.get("analyzed") == list(analyzer_completed), "构建档案没有可信的接续点")
    _require({name: digest(value) for name, value in recorded.items()} == terminal_audit["snapshot"]
             and json.loads(read_bytes(source / "report.json")) == terminal_report
             and terminal_audit["report"]["issues"] == list(issue_summaries(issues, selected)), "失败末尾快照与实核不一致")
    CandidateFiles(source / "wiki").check({Path(name).relative_to("wiki"): value for name, value in recorded.items()})
    events = tuple(_rows(source, "events.jsonl"))
    progress = [(r["batch"], r["attempt"]) for r in events
                if r["agent"] == "extractor" and r.get("batch_state") == "succeeded"]
    _require(progress == list(completed.items()), "提取完成脱敏进度与轨迹不同")
    _require(events[-1]["status"] == expected_terminal and sum(r["agent"] == "resolver" and r["message"] == "解疑已完成。"
             for r in events) == 1, "脱敏进度缺少成功解疑或构建终态")
    checked_progress = [(r["batch"], r["attempt"]) for r in events
                        if r["agent"] == "analyzer" and r.get("batch_state") == "succeeded"]
    _require(checked_progress == list(analyzer_completed.items()), "核查完成脱敏进度与轨迹不同")
    organizer = None
    if organizing:
        _require(sum(r["agent"] == "organizer" and r["message"] == "整理开始第 1 次尝试。" for r in events) == 1
                 and sum(r["agent"] == "organizer" and r["message"] == organizer_failure for r in events) == 1,
                 "脱敏进度缺少唯一整理尝试或中断收尾")
        organizer = OrganizerHandoff(organizer_end, tuple(organizer_writes), dict(organizer_tools), edit_rejection,
                                     tuple(organizer_moves), organizer_baseline)

    manifest(pages, run.run_id, evidence)
    return ResolvedCandidate(checkpoint, tuple(carried), pages, issues, page_revisions, issue_revisions,
                             extraction, analysis, selected, counts, organizer)
