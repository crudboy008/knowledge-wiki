"""隔离复测只读取同一任务的一份提取快照。文件、疑问和成功回执分开核实。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PurePosixPath
from typing import Any

from ..domain.materials import PreparedRun, digest
from ..domain.plan import Plan, validate_plan
from .files import Issue, PageInfo, PageSnapshot, merge_issue_discovery
from .knowledge_editor import IDENTIFIER, ROOT_PATHS, header, path_for, references
from .knowledge_files import CandidateFiles, open_verified, read_bytes
from .knowledge_pages import candidate_bytes, initial_pages, issue_summaries, manifest, snapshot_bytes
from .markdown_edit import PageTextError, page_info, source_of
from .schema import ExtractorResult, RegisterIssue

# 一期和 2.0 提交 29424cb 的完整知识规范摘要，保留原档，不用当前规范覆盖。
_PREVIOUS_SCHEMA_SHA256 = frozenset({
    "d7b1a1827fe0ea99c2e3bdd8ffd597d4b00e84b11d28a5f688ce2f17beffce60",
    "51f55ef8b8e04eabc91c8f7dd0feaf909428bac34e8107d8046c2454f21fcc3d",
})


def recognized_schema(page: PageSnapshot, current: PageSnapshot) -> bool:
    return page == current or (
        page.info == current.info and digest(snapshot_bytes(page)) in _PREVIOUS_SCHEMA_SHA256
    )


@dataclass(frozen=True)
class SavedExtraction:
    source: str  # 被选中的历史构建编号。
    plan: Plan  # 重新按本次清单校验过的原模型计划。
    completed: dict[str, ExtractorResult]  # 只有提交、进度和覆盖证据齐全的成功批次。
    touched: dict[str, list[str]]  # 上次各批写过的现存页号，供模型重新查读。


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("原提取档案与本次输入或完成记录不一致。")


def _rows(root: Path, name: str) -> Iterator[dict[str, Any]]:
    # 逐行处理，历史模型报文不进入复测上下文，整份档案无需驻留内存。
    with open_verified(root / name) as stream:
        for seq, line in enumerate(stream, 1):
            row = json.loads(line)
            _require(isinstance(row, dict) and row["run_id"] == root.name and row["seq"] == seq)
            yield row


def _same_inputs(root: Path, target: Path, run: PreparedRun) -> None:
    _require(bool(IDENTIFIER.fullmatch(root.name)) and root.name != run.run_id)
    for name in ("sources.json", "batches.json"):
        old, new = (json.loads(read_bytes(path / name)) for path in (root, target))
        _require(old.pop("run_id") == root.name and new.pop("run_id") == run.run_id and old == new)
    for doc in run.documents:
        source = root / "source" / doc.doc_id
        for path, data in ((source / "zh.input", doc.source.zh_bytes), (source / "en.txt", doc.source.en_bytes),
                           (source / "original.bin", doc.source.original_bytes),
                           (root / "text" / f"{doc.doc_id}.txt", doc.text.encode())):
            if data is not None:
                _require(read_bytes(path) == data)


def _page(text: str, system: dict[str, PageSnapshot], name: str) -> PageSnapshot:
    lines = tuple(text.removesuffix("\n").split("\n"))
    relative = PurePosixPath(name.removeprefix("wiki/"))
    key = next((key for key, path in ROOT_PATHS.items() if path == relative.as_posix()), relative.stem)
    source = None
    try:
        if key in system:
            base = system[key].info
            source = system[key].source_doc_id
        else:
            category, source, segment = source_of(key)
            base = PageInfo(key, category, key, source_segment=segment)
        info = page_info(base, lines)
    except PageTextError as failure:
        raise ValueError("档案页首与候选路径不一致。") from failure
    if key in system and lines[:len(header(base))] == header(base):
        info = base  # 旧系统页可能曾以固定标题生成用途，保留旧快照元数据。
    _require(name == "wiki/" + path_for(info, source).as_posix())
    return PageSnapshot(info, lines, () if info.category == "schema" else references(lines), source)


def load_extraction(
    root: Path, target: Path, run: PreparedRun,
) -> tuple[SavedExtraction, dict[str, PageSnapshot], dict[str, Issue]]:
    """从已失败的提取任务恢复已提交内容，保留原始任务，禁止复用其他阶段的读取授权。"""
    root = root.absolute()
    _same_inputs(root, target, run)
    batches = {b.batch_id: {p.fragment_id for p in b.fragments} for b in run.batches}
    parts = {p.fragment_id: (b.batch_id, p.doc_id) for b in run.batches for p in b.fragments}
    evidence = {c.cid: d.doc_id for d in run.documents for c in d.citations}
    plan = validate_plan(read_bytes(root / "plan.json").decode(), tuple(batches))
    system = initial_pages()
    pages: dict[str, PageSnapshot] = {}
    issues: dict[str, Issue] = {}
    touched: dict[str, list[str]] = {name: [] for name in batches}
    hashes: dict[str, str] = {}
    receipts: dict[tuple[str, int], ExtractorResult] = {}
    succeeded: dict[str, int] = {}
    confirmed_plan = False
    joined: dict[str, Any] = {}
    audit: dict[str, Any] = {}
    terminal = ""

    def restore_issue(issue_id: str, batch: str, args: RegisterIssue) -> None:
        owner, doc = parts[args.fragment_id]
        _require(owner == batch and issue_id not in issues and bool(IDENTIFIER.fullmatch(issue_id))
                 and all(cid in evidence for cid in args.citations) and args.related_issue is None)
        issues[issue_id] = Issue(issue_id, run.run_id, args.fragment_id, doc, owner, "extractor",
                                 " ".join(args.question.split()), tuple(args.citations), args.needed)

    for row in _rows(root, "records/trace.jsonl"):
        kind, data = row["kind"], row["data"]
        batch, attempt = data.get("batch"), data.get("attempt")
        _require(not terminal)
        if kind == "规划通过":
            _require(not confirmed_plan and data["plan"] == plan.as_payload())
            confirmed_plan = True
        elif kind == "复用候选":
            # 复测再次中断时也能携带原疑问和修改位置，无需访问更早的任务。
            for item in data["issues"]:
                restore_issue(item["id"], item["batch"], RegisterIssue.model_validate(item["arguments"]))
            for name, keys in data["touched"].items():
                touched[name].extend(keys)
        elif kind == "文件变更":
            # 路径从已解析的页号派生，档案中自带的路径从不用于打开文件。
            name = data["path"]
            _require(data["before_sha256"] == hashes.get(name))
            if data["after"] is None:
                del hashes[name]
                del pages[_page(data["before"], system, name).info.id]
                continue
            page = _page(data["after"], system, name)
            key = page.info.id
            _require(name == "wiki/" + path_for(page.info, page.source_doc_id).as_posix())
            hashes[name] = digest(snapshot_bytes(page))
            _require(hashes[name] == data["after_sha256"])
            pages[key] = page
            if data.get("call_id") and key not in touched[batch]:
                touched[batch].append(key)
        elif kind in ("实际派发", "复用核对"):
            _require(data["agent"] == "extractor" and batch in batches)
            if kind == "复用核对":
                receipts[batch, attempt] = ExtractorResult.model_validate(data["result"])
        elif kind in ("工具回执", "通用文件核验") and data["result"].get("ok") is True:
            value = data["result"]["data"]
            if data["tool"] == "finish":
                receipts[batch, attempt] = ExtractorResult.model_validate(value)
            elif data["tool"] == "register_issue" and not data.get("replay"):
                args = RegisterIssue.model_validate_json(data["arguments"])
                key = value["issue_id"]
                if value["registered"]:
                    restore_issue(key, batch, args)
                elif value.get("updated"):
                    prior = issues[key]
                    _require(parts[args.fragment_id] == (batch, prior.doc_id)
                             and prior.fragment_id == args.fragment_id and prior.question == " ".join(args.question.split())
                             and args.related_issue is None and set(args.citations) <= evidence.keys())
                    updated = merge_issue_discovery(prior, args)
                    _require(updated != prior)
                    issues[key] = updated
        elif kind == "尝试完成":
            _require(data["agent"] == "extractor" and batch in batches and batch not in succeeded)
            succeeded[batch] = attempt
        elif kind == "阶段汇合":
            _require(data["agent"] == "extractor" and not joined)
            joined = data
        elif kind == "程序核对":
            audit = data
        elif kind == "构建终态":
            terminal = data["status"]

    _require(confirmed_plan and terminal == "failed" and joined["status"] == "failed"
             and joined["expected"] == list(plan.steps[0].inputs) and joined["completed"] == list(succeeded))
    _require(audit["snapshot"] == hashes and system.keys() <= pages.keys()
             and recognized_schema(pages["_schema"], system["_schema"]))
    _require(audit["report"]["issues"] == list(issue_summaries(issues, frozenset())))
    CandidateFiles(root / "wiki").check(candidate_bytes(pages))
    manifest(pages, run.run_id, evidence)
    progress = {(e["batch"], e["attempt"]) for e in _rows(root, "events.jsonl")
                if e["agent"] == "extractor" and e.get("batch_state") == "succeeded"}
    _require(progress == set(succeeded.items()))
    completed: dict[str, ExtractorResult] = {}
    covered: set[str] = set()
    for name, number in succeeded.items():
        result = receipts[name, number]
        _require(set(result.fragments) == batches[name] and set(result.issues or ()) <= issues.keys()
                 and all(gap.fragment_id in batches[name] for gap in result.no_facts))
        completed[name] = result
        covered.update(result.fragments)
    _require(audit["extracted"] == sorted(covered) and not audit["checked"])
    for name, keys in touched.items():
        touched[name] = [key for key in keys if key in pages]
    return SavedExtraction(root.name, plan, completed, touched), pages, issues
