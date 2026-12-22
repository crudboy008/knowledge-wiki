"""按同库受理关系展示实际分段，不用文件修改时间推断建库耗时。"""

from __future__ import annotations

import json
import sqlite3
from dataclasses import dataclass
from datetime import datetime
from functools import lru_cache
from pathlib import Path
from typing import TYPE_CHECKING, Any

from ..domain.build_usage import BuildUsage
from ..runtime.knowledge_files import open_verified
from .build_records import read_restricted_archive
from ..runtime.protocol import RuntimeFailure
from .library_repository import run_library

if TYPE_CHECKING:
    from .knowledge_store import KnowledgeStore

_ERRORS = (RuntimeFailure, OSError, ValueError, TypeError, KeyError, IndexError, AttributeError)
Interval = tuple[datetime, datetime]
_MARKS = tuple(('"kind":"' + k + '"').encode() for k in (
    "模型请求", "传输结束", "受限记录缺口", "规划拒绝", "构建终态", "送达终态未明",
))
_REQUEST_LINE_LIMIT = 256 * 1024  # 历史提取只尝试读取首条构建请求，单位为字节。


@dataclass(frozen=True)
class ResumeCatalog:
    owners: dict[str, str]  # 构建编号到知识库编号的登记。
    resolver: dict[str, sqlite3.Row]  # 按受理的解疑后继编号索引。
    extraction: tuple[sqlite3.Row, ...]  # 已受理的提取续接关系。


def resume_catalog(db: sqlite3.Connection) -> ResumeCatalog:
    """复制同一次数据库读取的续接登记，供释放数据库锁后查历史首行。"""
    owners = dict(db.execute("SELECT run_id,library_id FROM library_run_index"))
    resolver = {row["run_id"]: row for row in db.execute(
        "SELECT run_id,predecessor,library_id,source_id,baseline FROM resolver_resumes",
    )}
    extraction = tuple(db.execute(
        "SELECT run_id,source_id AS predecessor,library_id,NULL AS source_id FROM extraction_resumes",
    ))
    return ResumeCatalog(owners, resolver, extraction)


def resume_paths(
    catalog: ResumeCatalog, store: KnowledgeStore | None = None, *, library_id: str | None = None,
) -> tuple[dict[str, tuple[str, ...]], set[str], dict[str, str], set[str]]:
    """合并登记与已确认的旧提取首行，只给同库内唯一的无环链提供后继。"""
    owners, resolver = catalog.owners, catalog.resolver
    children: dict[str, str] = {}  # 前驱编号到直接后继编号。
    parents: dict[str, str] = {}  # 后继编号到直接前驱编号。
    invalid: set[str] = set()  # 受归属异常或前驱歧义影响的任务编号。

    def link(task: str, prior: str) -> None:
        if task in parents or prior in children:
            invalid.update((task, prior, parents.get(task, prior), children.get(prior, task)))
        parents[task] = prior
        children[prior] = task

    for row in (*resolver.values(), *catalog.extraction):
        task, prior, library = row["run_id"], row["predecessor"], row["library_id"]
        if owners.get(task) != library or owners.get(prior) != library or task == prior:
            invalid.update((task, prior))
        source = row["source_id"]
        if source is not None:
            predecessor = resolver.get(prior)
            if prior == source:
                wrong_predecessor = predecessor is not None
            else:
                wrong_predecessor = (predecessor is None or predecessor["source_id"] != source
                                     or predecessor["baseline"] != row["baseline"])
            if owners.get(source) != library or source == task or wrong_predecessor:
                invalid.update((source, task, prior))
        link(task, prior)

    gaps: dict[str, str] = {}  # 无法核实的旧首行与前驱证据。
    unreadable: set[str] = set()  # 首行无法读取、前驱未知的候选。
    if store is not None:
        for task, library in owners.items():
            if task in parents or (library_id is not None and library != library_id):
                continue
            try:
                request = _head(store.path(task), limit=_REQUEST_LINE_LIMIT)
            except (*_ERRORS, RecursionError):
                gaps[task] = "构建请求首行不可核实，前驱和整链时长待核实。"
                unreadable.add(task)
                continue
            prior = request.get("resume_run_id")
            if prior is None:
                continue
            if (request.get("confirmed") is not True or request.get("resume_stage") is not None
                    or not isinstance(prior, str) or owners.get(prior) != library):
                gaps[task] = "历史提取前驱无法从同库受理证据核实。"
                continue
            link(task, prior)

    paths: dict[str, tuple[str, ...]] = {}  # 每一段都指向同一条自前驱至末段的有序链。
    for root in children.keys() - parents.keys():
        nodes = [root]
        while nodes[-1] in children and nodes[-1] not in invalid:
            nodes.append(children[nodes[-1]])
        if nodes[-1] not in invalid:
            path = tuple(nodes)
            paths.update(dict.fromkeys(path, path))
    # 无前驱且没有已知后继的同库候选可能接在任意已知末段之后。
    uncertain_libraries = {owners[task] for task in unreadable if task not in paths}
    latest_unverified = {task for task in paths if owners[task] in uncertain_libraries}
    return paths, invalid | (parents.keys() - paths.keys()) | (children.keys() - paths.keys()), gaps, latest_unverified


def history_rows(db: sqlite3.Connection, task: str) -> dict[str, sqlite3.Row]:
    return {row["run_id"]: row for row in db.execute(
        "SELECT r.run_id,r.created_at,r.finished_at,r.status,u.snapshot_json,s.source_id,s.predecessor,s.summary "
        "FROM runs r JOIN library_run_index i ON i.run_id=r.run_id LEFT JOIN build_usage u ON r.run_id=u.run_id "
        "LEFT JOIN resolver_resumes s ON s.run_id=r.run_id AND s.library_id=i.library_id "
        "WHERE i.library_id=? ORDER BY r.created_at,r.rowid", (run_library(db, task),),
    )}


def _union(intervals: list[Interval]) -> int:
    """区间并集毫秒数，跨日使用带时区的业务时间戳。"""
    right = None
    seconds = 0.0
    for start, end in sorted(intervals):
        if start.tzinfo is None or end.tzinfo is None or end < start:
            raise ValueError("区间时间无效。")
        if right is None or end > right:
            seconds += (end - (start if right is None else max(start, right))).total_seconds()
            right = end
    return round(seconds * 1000)


def _head(root: Path, *, limit: int | None = None) -> dict[str, Any]:
    with open_verified(root / "records/trace.jsonl") as stream:
        if limit is None:
            line = next(stream, b"")
        else:
            line = stream.readline(limit + 1)
            if len(line) > limit or not line.endswith(b"\n"):
                raise ValueError("构建请求首行未完整写入或超过进度视图上限。")
        row = json.loads(line)
    if (row["kind"] != "构建请求" or row["run_id"] != root.name or not isinstance(row["data"], dict)
            or (limit is not None and row.get("seq") != 1)):
        raise ValueError("构建请求归属不符。")
    return dict(row["data"])


@lru_cache(maxsize=64)
def _intervals(path: Path, stamp: tuple[int, int, int]) -> tuple[list[Interval], bool, bool, bool]:
    """仅缓存已结束任务的计时元数据。按文件身份、长度和修改时间失效。"""
    starts: dict[str, datetime] = {}
    ends: dict[str, datetime] = {}
    missing = rejected = done = uncertain = False
    with open_verified(path) as stream:
        for line in stream:
            if not any(marker in line[:200] for marker in _MARKS):
                continue
            item = json.loads(line)
            if item["run_id"] != path.parent.parent.name:
                raise ValueError("异段记录。")
            kind = item["kind"]
            if kind in ("模型请求", "传输结束"):
                key = item["data"]["charge_id"]
                target = starts if kind == "模型请求" else ends
                if not key or key in target:
                    raise ValueError("请求编号缺失或重复。")
                target[key] = datetime.fromisoformat(item["at"])
            elif kind == "受限记录缺口":
                missing = True
            elif kind == "规划拒绝":
                rejected = True
            elif kind == "构建终态":
                done = True
            elif kind == "送达终态未明":
                uncertain = True
    if starts.keys() != ends.keys() or not done:
        raise ValueError("未完整结束。")
    return [(at, ends[key]) for key, at in starts.items()], missing, rejected, uncertain


def _timing(root: Path) -> tuple[list[Interval], bool, bool, bool]:
    path = root / "records/trace.jsonl"
    stat = path.stat()
    return _intervals(path, (stat.st_ino, stat.st_size, stat.st_mtime_ns))


def _usage(row: sqlite3.Row) -> tuple[int | None, int | None, int | None]:
    try:
        roles = BuildUsage.model_validate_json(row["snapshot_json"]).roles
    except (TypeError, ValueError):
        return None, None, None
    count = sum(r.requests for r in roles)
    if any(r.reported_requests != r.requests for r in roles):
        return count, None, None
    return count, sum(r.input_tokens or 0 for r in roles), sum(r.output_tokens or 0 for r in roles)


def _resume_fields(row: sqlite3.Row) -> dict[str, Any]:
    summary = json.loads(row["summary"])
    return {**{name: summary[name] for name in (
        "source_documents", "reused_batches", "frozen_issues", "isolated_changes",
        "derived_views", "pending_checks",
    ) if name in summary}, "resume_stage": "resolver", "resume_run_id": row["source_id"]}


def progress_history(
    rows: dict[str, sqlite3.Row], task: str, paths: dict[str, tuple[str, ...]],
    unverified: set[str], request_gaps: dict[str, str], latest_unverified: set[str],
) -> dict[str, Any]:
    """前台显示登记的运行区间，模型耗时保留给按需打开的完整核验。"""
    chain = list(paths.get(task, (task,)))
    extras: dict[str, Any] = {}
    gaps: list[str] = []
    if task in unverified:
        gaps.append("续接前驱有分叉、循环或归属不一致，整链待核实。")
    else:
        gaps.extend(f"{key}：{request_gaps[key]}" for key in chain if key in request_gaps)
        position = chain.index(task)
        if position:
            if rows[task]["source_id"]:
                try:
                    extras.update(_resume_fields(rows[task]))
                except _ERRORS:
                    gaps.append("续接汇总不可用，请查看完整核验。")
            else:
                extras.update(resume_stage="extractor", resume_run_id=chain[position - 1])
        if task in latest_unverified:
            gaps.append("同库另有候选的构建请求首行不可核实，最新续接段待核实。")
        elif position < len(chain) - 1:
            extras["successor_run_id"] = chain[-1]

    if len(chain) == 1 and not gaps:
        return extras
    active: list[Interval] = []
    segments = []
    valid_time = not gaps
    for key in chain:
        row = rows[key]
        count, inputs, outputs = _usage(row)
        elapsed = None
        if row["finished_at"]:
            try:
                interval = (datetime.fromisoformat(row["created_at"]), datetime.fromisoformat(row["finished_at"]))
                elapsed = _union([interval])
                active.append(interval)
            except (TypeError, ValueError):
                valid_time = False
                gaps.append(f"{key} 的登记时间不完整。")
        else:
            valid_time = False
            gaps.append(f"{key} 尚未结束，整链时长待结算。")
        if inputs is None:
            gaps.append(f"{key} 词元有缺报，请查本段用量。")
        segments.append(dict(run_id=key, status=row["status"], elapsed_ms=elapsed, requests=count,
                             input_tokens=inputs, output_tokens=outputs))
    wall = busy = gap = None
    if valid_time and active:
        wall = _union([(min(start for start, _ in active), max(end for _, end in active))])
        busy = _union(active)
        gap = wall - busy
    extras["history_pending"] = True
    extras["history"] = dict(segments=segments, elapsed_ms=wall, active_ms=busy, gap_ms=gap, model_ms=None,
                             gaps=gaps)
    return extras


def _history(store: KnowledgeStore, rows: dict[str, sqlite3.Row], task: str) -> dict[str, Any]:
    chain: list[str] = []
    current = task
    extras: dict[str, Any] = {}
    gaps: list[str] = []
    while current:
        if current not in rows or current in chain:
            gaps.append("前驱缺失或归属不符，无法核实整条链。")
            break
        chain.append(current)
        row = rows[current]
        if row["source_id"]:
            if current == task:
                extras.update(_resume_fields(row))
            current = row["predecessor"]
            continue
        try:
            parent = _head(store.path(current)).get("resume_run_id")
        except _ERRORS:
            gaps.append("一段历史请求缺失，链路可能不完整。")
            break
        if not parent:
            break
        if not isinstance(parent, str) or parent not in rows:
            gaps.append("同库前驱缺失。")
            break
        if current == task:
            extras.update(resume_stage="extractor", resume_run_id=parent)
        # 同一前驱曾在本次确认之前被拒绝规划。只计有零请求和明确规划拒绝证据的同源尝试。
        for other, sibling in rows.items():
            if (sibling["status"] != "failed" or sibling["source_id"] or other in chain
                    or not rows[parent]["created_at"] < sibling["created_at"] < row["created_at"]
                    or _usage(sibling)[0] != 0):
                continue
            try:
                path = store.path(other)
                if _head(path).get("resume_run_id") == parent and _timing(path)[2]:
                    chain.append(other)
            except _ERRORS:
                continue
        current = parent

    successors = [key for key, item in rows.items() if item["source_id"] == task]
    if successors:
        extras["successor_run_id"] = successors[-1]
        chain = successors[::-1] + chain
    if len(chain) == 1 and not rows[task]["source_id"]:
        return extras

    active: list[Interval] = []
    calls: list[Interval] = []
    segments = []
    valid_time = valid_model = not gaps
    selected = set(chain)
    for key, row in rows.items():
        if key not in selected:
            continue
        path = store.path(key)
        count, inputs, outputs = _usage(row)
        elapsed = None
        if row["finished_at"]:
            interval = (datetime.fromisoformat(row["created_at"]), datetime.fromisoformat(row["finished_at"]))
            elapsed = _union([interval])
            active.append(interval)
            try:
                spans, missing, _, uncertain = _timing(path)
                if missing:
                    gaps.append(f"{key} 新版受限记录写入中断。")
                if uncertain:
                    gaps.append(f"{key} 上游送达或终态未明，整链模型区间待核实。")
                    valid_model = False
                version = _head(path).get("archive_version")
                if version is None:
                    gaps.append(f"{key} 旧版未采集完整拒绝原号及参数，无法反推目标。")
                elif version != 2 or read_restricted_archive(path, expected_version=2).status != "ready":
                    gaps.append(f"{key} 新版受限记录缺失、损坏或不支持。")
                if len(spans) != count:
                    raise ValueError("用量与传输数不符。")
                calls.extend(spans)
            except _ERRORS:
                gaps.append(f"{key} 传输配对、归档或用量不完整。")
                valid_model = False
        else:
            valid_time = valid_model = False
            gaps.append(f"{key} 尚未结束，整链时长待结算。")
        if inputs is None:
            gaps.append(f"{key} 词元有缺报，请查本段用量。")
        segments.append(dict(run_id=key, status=row["status"], elapsed_ms=elapsed, requests=count,
                             input_tokens=inputs, output_tokens=outputs))
    wall = busy = gap = None
    if valid_time and active:
        wall = _union([(min(a for a, _ in active), max(b for _, b in active))])
        busy = _union(active)
        gap = wall - busy
    extras["history"] = dict(segments=segments, elapsed_ms=wall, active_ms=busy, gap_ms=gap,
                             model_ms=_union(calls) if valid_model else None, gaps=gaps)
    return extras


def history(store: KnowledgeStore, rows: dict[str, sqlite3.Row], task: str) -> dict[str, Any]:
    try:
        return _history(store, rows, task)
    except _ERRORS:
        return {"history": dict(segments=[], elapsed_ms=None, active_ms=None, gap_ms=None, model_ms=None,
                                gaps=["历史链证据不完整，请核对原段。"])}
