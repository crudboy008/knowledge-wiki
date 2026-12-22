"""复核已发送后继的提交与逐批覆盖。旧任务和未提交文件均不改写。"""

import json
import sqlite3
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from ..domain.materials import PreparedRun, digest
from ..runtime.build_files import MOVED
from ..runtime.extraction_reuse import _rows, _same_inputs
from ..runtime.files import Issue, MigrationProof, PageSnapshot
from ..runtime.knowledge_files import CandidateFiles
from ..runtime.knowledge_pages import candidate_bytes, initial_pages, redirect_issue_resolutions, unlocatable_resolutions
from ..runtime.operation_journal import unpack
from ..runtime.resolution_round import RESOLUTION_LIMIT, checked_count, resolution_groups
from ..runtime.restore_resolved import ResolutionReplay
from ..runtime.review_checkpoint import ReviewProof
from . import retry_ledger
from .build_records import read_restricted_archive
from .candidate_journal import CandidateState, load_reviews, replay
from .operation_receipts import verified_tools
from .request_journal import denied
from .interrupted_build import interruption


@dataclass(frozen=True)
class OrganizedEdits:
    pages: dict[str, PageSnapshot]  # 上次整理已提交、可独立恢复的页面。
    issues: dict[str, Issue]  # 同一提交点的回链和疑问。
    writes: tuple[str, ...]  # 已变更入口，接续时交回整理角色。
    moves: dict[str, str] | None  # 空映射表示无迁移但已交卷，空值表示尚未交卷。
    interrupted_move: bool  # 未闭合迁移组从标记之前重新核实。
    sealed: bool = False  # 已逐字节核对的终稿，直接复用完成后的状态。


def _organizing(db: sqlite3.Connection, source: str, run: PreparedRun,
                entries: dict[str, str]) -> OrganizedEdits | None:
    """在已完整核过的提交链上逆序投影。本地复用核查时只装入整理前基线，整理阶段再装入已提交的编辑。"""
    records = db.execute("SELECT payload FROM candidate_groups WHERE run_id=? AND committed=1 "
                         "AND json_extract(payload,'$.agent')='organizer' ORDER BY ordinal", (source,))
    groups = [json.loads(row[0]) for row in records]
    if not groups:
        return None
    closed = [n for n, g in enumerate(groups) if g["operation"] == "整理交付"]
    if len(closed) > 1:
        raise denied()
    moves: dict[str, str] | None = groups[closed[0]]["moves"] if closed else None
    proofs: dict[str, MigrationProof] = {}
    pending_moves: dict[str, int] = {}  # 未闭合迁移只回退该组来源页和目标页。
    for pos, data in enumerate(groups):
        if moves is None and data["operation"] == "写入已核验的迁移标记":
            markers, _, _, _ = unpack(data["after"])
            if len(markers) != 1:
                raise denied()
            source_id, marker = next(iter(markers.items()))
            destination = MOVED.fullmatch(marker.lines[0]) if len(marker.lines) == 1 else None
            if destination is None:
                raise denied()
            pending_moves.setdefault("page:" + source_id, pos)
            pending_moves.setdefault("page:" + destination[1], pos)
        if data["operation"] == "移除已合并入口" and moves is None:
            raise denied()
        if closed and pos > closed[0] and data["operation"] not in (
            "移除已合并入口", "终稿复核解疑回链", "更新疑问视图", "更新目录与疑问视图",
        ):
            raise denied()
    current = entries.copy()
    for pos in reversed(range(len(groups))):
        step = groups[pos]
        for key in step["before"].keys() | step["after"].keys():
            if entries.get(key) != step["after"].get(key):
                raise denied()
            entries.pop(key, None)
            if pos >= pending_moves.get(key, len(groups)):
                current.pop(key, None)
                if key in step["before"]:
                    current[key] = step["before"][key]
        entries.update(step["before"])
        if moves is not None and step["operation"] == "写入已核验的迁移标记":
            if len(step["before"]) != 1:
                raise denied()
            source_id = next(iter(step["before"])).removeprefix("page:")
            dest = moves[source_id]
            if source_id in proofs or not isinstance(dest, str):
                raise denied()
            pair, _, _, _ = unpack({k: entries[k] for k in ("page:" + source_id, "page:" + dest)})
            proofs[source_id] = MigrationProof(pair[source_id], pair[dest])
        if closed and pos == closed[0]:
            current = entries.copy()
    pages, issues, _, _ = unpack(current)
    if moves is not None:
        if moves.keys() != proofs.keys():
            raise denied()
        for source, proof in proofs.items():
            if pages[source].lines != (f"MOVED TO [[{moves[source]}]]",):
                raise denied()
            target = source
            seen: set[str] = set()
            while target in moves:
                if target in seen:
                    raise denied()
                seen.add(target)
                target = moves[target]
            page = pages.get(target)
            names = {source, proof.origin.info.title, *proof.origin.info.aliases,
                     proof.destination.info.title, *proof.destination.info.aliases}
            needed = {evidence.id for original in (proof.origin, proof.destination) for evidence in original.evidence}
            if (page is None or proof.destination.info.id != moves[source]
                    or not names <= {page.info.title, *page.info.aliases}
                    or not needed <= {evidence.id for evidence in page.evidence}):
                raise denied()
    if any(i.version_id != source for i in issues.values()):
        raise denied()
    changed = tuple(sorted(k[5:] for k in current if k.startswith("page:") and current[k] != entries.get(k)))
    return OrganizedEdits(pages, {k: replace(i, version_id=run.run_id) for k, i in issues.items()},
                          changed, moves, bool(pending_moves))


@dataclass(frozen=True)
class RestoredReview:
    pages: dict[str, PageSnapshot]  # 后继已提交的页面，不读取中间文件。
    issues: dict[str, Issue]  # 已按当前目标版本重新绑定的疑问。
    checks: dict[str, ReviewProof]  # 交付时已核实的成功批次。
    stamp: str  # 将本次核实的内容与确认动作绑定。
    complete: bool  # 已满足原轮目标且没有已开始但仍待查的项目。
    organized: OrganizedEdits | None  # 仅独占整理可复原的编辑。
    failures: dict[str, tuple[str, ...]]  # 已核实的普通失败尝试，跨段保留原重试次数。
    resolution_target: int | None = None  # 原轮有效目标。旧全查档案留空。
    resolution_started_issues: tuple[str, ...] = ()  # 已开始但仍待查的项目，续接时保留。


def _sealed_candidate(root: Path, state: CandidateState, edits: OrganizedEdits, next_run: str,
                      snapshot: object | None, baseline: dict[str, PageSnapshot]) -> OrganizedEdits:
    if state.pending:
        raise denied()
    pages, issues, _, _ = unpack(state.entries)
    if any(issue.version_id != root.name for issue in issues.values()):
        raise denied()
    content = candidate_bytes(pages)
    if snapshot is not None and snapshot != {f"wiki/{path.as_posix()}": digest(data) for path, data in content.items()}:
        raise denied()
    rebound = {k: replace(i, version_id=next_run) for k, i in issues.items()}
    if edits.moves is not None:
        active = {key: page for key, page in edits.pages.items()
                  if key not in edits.moves and page.info.category != "open_questions"}
        if edits.moves.keys() & pages.keys() or active != {
            key: page for key, page in pages.items() if page.info.category != "open_questions"
        }:
            raise denied()
        redirected = redirect_issue_resolutions(edits.issues, edits.moves, tuple(edits.moves))
        for key in unlocatable_resolutions(pages, redirected, baseline):
            redirected[key] = replace(redirected[key], review_required=True)
        if redirected != rebound:
            raise denied()
    CandidateFiles(root / "wiki").check(content)
    return replace(edits, pages=pages, issues=rebound, sealed=True)


def _verify_resolution_segment(
    db: sqlite3.Connection, root: Path, run: PreparedRun,
    tools: dict[tuple[str, str | None, int], list[dict[str, Any]]],
) -> None:
    entries: dict[str, str] = {}
    submissions: dict[str, dict[str, Any]] = {}
    for row in db.execute("SELECT payload FROM candidate_groups WHERE run_id=? AND committed=1 ORDER BY ordinal", (root.name,)):
        group = json.loads(row[0])
        if group.get("agent") in ("analyzer", "organizer"):
            break
        if group["operation"] == "解疑处置生效" and any(
            item.get("format") == 2 for item in group["evidence"]["proofs"]
        ):
            call_id = group["call_id"]
            if not call_id or call_id in submissions:
                raise denied()
            submissions[call_id] = group
        if not submissions:
            for key in group["before"]:
                entries.pop(key, None)
            entries.update(group["after"])
    if not submissions:
        return
    checker = ResolutionReplay(run)
    pages, issues, revisions, _ = unpack(entries)
    system = initial_pages(general_materials=True)
    verified: dict[tuple[str, int], dict[str, Any]] = {}
    for tool in tools.get(("resolver", None, 1), ()):
        if tool["source"] != root.name:
            continue
        for effect in tool["effects"]:
            key = effect["kind"], effect["data"]["sequence"]
            if key in verified:
                raise denied()
            verified[key] = effect["data"]
    for row in _rows(root, "records/trace.jsonl"):
        kind, data = row["kind"], row["data"]
        if data.get("agent") != "resolver":
            continue
        if kind in ("解疑暂存文件变更", "解疑逐问提交"):
            stored = verified.pop((kind, data["sequence"]), None)
            if stored is not None and any(data.get(key) != value for key, value in stored.items()):
                raise denied()
        if kind == "解疑暂存文件变更":
            checker.stage(data, pages, revisions, system)
        elif kind == "通用文件核验" and data["result"].get("ok"):
            checker.prepare(data, pages, revisions)
        elif kind == "工具回执" and data["result"].get("ok"):
            checker.confirm(data)
        elif kind == "解疑已送达查读":
            checker.sent_feedback(data)
        elif kind == "解疑逐问提交":
            group = submissions.pop(data["call_id"], None)
            if group is None:
                raise denied()
            if any(group["evidence"][key] != data[key] for key in ("rows", "proofs", "changes", "sequence")):
                raise denied()
            issue_id = data["issue_id"]
            prior = issues[issue_id]
            restored = checker.verify(data, prior, pages, revisions)
            changed_pages, changed_issues, changed_revisions, _ = unpack(group["after"])
            if restored is None or changed_issues != {issue_id: restored} or prior.payload() != data["before"]:
                raise denied()
            pages.update(changed_pages)
            revisions.update(changed_revisions)
            issues[issue_id] = restored
    if verified:
        if not interruption(db, root):
            raise denied()
        for (kind, _), data in sorted(verified.items(), key=lambda item: item[0][1]):
            if kind == "解疑暂存文件变更":
                checker.stage(data, pages, revisions, system)
            elif kind != "解疑逐问提交" or data["call_id"] not in submissions:
                raise denied()
    if submissions:
        if len(submissions) != 1 or not interruption(db, root):
            raise denied()
        group, = submissions.values()
        _, changed, _, _ = unpack(group["after"])
        item, = changed.values()
        prior = issues[item.id]
        details = {**group["evidence"], "result": item.payload(), "facts": item.resolution_facts,
                   "trace": item.resolution_trace}
        if checker.verify(details, prior, pages, revisions) != item:
            raise denied()


def _settled_review_delivery(db: sqlite3.Connection, source: str, scope: tuple[str, int],
                             requests: dict[str, bool | None]) -> bool:
    """候选凭据须有同尝试的真实发送和最后一笔完整响应。"""
    if not requests or next(reversed(requests.values())) is not True or None in requests.values():
        return False
    rows = db.execute("SELECT charge_id,state FROM build_dispatches WHERE run_id=? AND agent='analyzer' "
                      "AND batch=? AND attempt=? AND state<>'unsent'", (source, *scope))
    actual = {row[0]: row[1] for row in rows}
    return actual.keys() == requests.keys() and all(state == "settled" for state in actual.values())


def review_source(db: sqlite3.Connection, root: Path, run: PreparedRun) -> RestoredReview | None:
    state = replay(db, root.name)
    if not state.receipt:
        return None
    _same_inputs(root, None, run)
    stopped = bool(interruption(db, root))
    generic = retry_ledger.protocol(db, root.name) is not None
    tools = verified_tools(db, root.name) if generic else {}
    if not generic and read_restricted_archive(root, expected_version=2, interrupted=stopped).status != "ready":
        raise denied()
    _verify_resolution_segment(db, root, run, tools)
    baseline = state.entries.copy()
    edits = _organizing(db, root.name, run, baseline)
    pages, issues, _, _ = unpack(baseline)
    if any(i.version_id != root.name for i in issues.values()):
        raise denied()
    available = {c.cid for doc in run.documents for c in doc.citations}
    for key in unlocatable_resolutions(pages, issues):
        item = issues[key]
        if not (item.review_required and item.resolution_citations and set(item.resolution_citations) <= available):
            raise denied()
    receipts = load_reviews(db, root.name)
    if stopped:
        # 通用协议的工具回执可能早于核查依据。该段已成功交卷但缺依据时，不能当作未核查重新派发。
        for (role, batch, attempt), outcomes in tools.items():
            if role == "analyzer" and (batch, attempt) not in receipts and any(
                item["source"] == root.name and item["tool"] == "finish" and item["result"].get("finished") is not None
                for item in outcomes
            ):
                raise denied()
    batches = {b.batch_id: {p.fragment_id for p in b.fragments} for b in run.batches}
    analyzer_events = [event for event in _rows(root, "events.jsonl") if event["agent"] == "analyzer"]
    starts = {(event["batch"], event["attempt"]) for event in analyzer_events if event.get("batch_state") == "started"}
    events = {(event["batch"], event["attempt"]): event for event in analyzer_events
              if event.get("batch_state") in ("succeeded", "failed", "interrupted")}
    actual_requests: dict[tuple[str, int], dict[str, bool | None]] = {}
    interrupted_attempts: set[tuple[str, int]] = set()
    projected: set[tuple[str, int]] = set()
    failure_rows: dict[tuple[str, int], dict[str, Any]] = {}
    passed: dict[str, ReviewProof] = {}
    done: set[tuple[str, int]] = set()
    frozen: list[str] | None = None
    resolution_target: int | None = None
    resolution_started: dict[str, None] = {}
    effective: dict[str, int] = {}  # 仅复核旧档调度顺序中的历史状态。
    discovered: dict[str, str] = {}  # 本段实际首次登记的核查草稿，不含继承项。
    excluded: list[str] | None = None  # 图最终排除的未确认新问，不删除原档记录。
    joined = False
    analyzed = False
    organized = False  # 交卷后已完成移除、回链和终稿检查。
    sealed: dict[str, str] | None = None

    def generic_finish(key: tuple[str, int], proof: ReviewProof) -> bool:
        finished = [item["result"]["finished"] for item in tools.get(("analyzer", *key), ())
                    if item["tool"] == "finish" and item["result"].get("finished") is not None]
        return finished == [proof.result.model_dump(mode="json")]

    def project(key: tuple[str, int]) -> None:
        delivered = (key in receipts and generic_finish(key, ReviewProof.parse(receipts[key])) if generic else
                     _settled_review_delivery(db, root.name, key, actual_requests.get(key, {})))
        if not stopped or key not in starts or key in events or key in interrupted_attempts or not delivered:
            raise denied()
        projected.add(key)

    def accept(key: tuple[str, int]) -> None:
        batch, number = key
        if (not joined or batch not in batches or number not in (1, 2) or batch in effective
                or key in done or key not in receipts):
            raise denied()
        proof = ReviewProof.parse(receipts[key])
        if sorted(proof.result.fragments) != sorted(batches[batch]) or generic and not generic_finish(key, proof):
            raise denied()
        done.add(key)
        effective[batch] = number
        passed[batch] = proof

    for row in _rows(root, "records/trace.jsonl"):
        kind = row["kind"]
        data = row["data"]
        if stopped and not generic and data.get("agent") == "analyzer" and kind in ("实际派发", "模型请求", "传输结束", "尝试中断"):
            attempt_key = data["batch"], data["attempt"]
            if kind == "实际派发":
                actual_requests[attempt_key] = {}
            elif kind == "尝试中断":
                interrupted_attempts.add(attempt_key)
            elif attempt_key in actual_requests:
                requests = actual_requests[attempt_key]
                charge = data["charge_id"]
                if kind == "模型请求":
                    if charge in requests:
                        raise denied()
                    requests[charge] = None
                else:
                    if charge not in requests or requests[charge] is not None:
                        raise denied()
                    requests[charge] = data.get("complete") is True
        if (stopped and not generic and data.get("agent") == "analyzer" and kind == "工具回执" and data.get("tool") == "finish"
                and data["result"].get("ok") is True and (data["batch"], data["attempt"]) not in receipts):
            raise denied()
        if row["kind"] == "通用文件核验" and data.get("agent") == "analyzer" and data.get("tool") == "register_issue":
            value = data["result"]["data"]
            if value.get("registered") is True and "draft_revision" in value:
                key = value["issue_id"]
                if key in discovered or data["batch"] not in batches:
                    raise denied()
                discovered[key] = data["batch"]
        if row["kind"] == "排除未确认批次的新增疑问":
            if excluded is not None or not isinstance(data["issue_ids"], list) or not data["issue_ids"]:
                raise denied()
            excluded = data["issue_ids"]
        if kind == "解疑冻结清单":
            if frozen is not None or not isinstance(data.get("issue_ids"), list):
                raise denied()
            frozen = data["issue_ids"]
            if "target" in data:
                target = data["target"]
                carried = data.get("started_issue_ids", [])
                if (type(target) is not int or target != min(RESOLUTION_LIMIT, len(frozen))
                        or not isinstance(carried, list) or any(not isinstance(key, str) for key in carried)
                        or len(carried) != len(set(carried)) or not set(carried) <= set(frozen)):
                    raise denied()
                resolution_target = target
                resolution_started.update(dict.fromkeys(carried))
        if (resolution_target is not None and data.get("agent") == "resolver"
                and kind in ("通用文件核验", "工具回执") and data.get("tool") == "edit"
                and data["result"].get("ok") is True
                and (key := data["result"]["data"].get("pending_question")) is not None):
            if frozen is None or key not in frozen or joined:
                raise denied()
            resolution_started[key] = None
        if data.get("agent") == "resolver" and row["kind"] == "阶段汇合":
            joined = data["status"] == "candidate"
        if data.get("agent") == "analyzer" and row["kind"] == "阶段汇合":
            analyzed = data["status"] == "candidate" and sorted(data["completed"]) == sorted(effective)
        if data.get("agent") == "organizer" and row["kind"] != "未启动":
            if not analyzed:
                raise denied()
            if row["kind"] == "整理封存":
                if sealed is not None or not isinstance(data["snapshot"], dict):
                    raise denied()
                sealed = data["snapshot"]
            if row["kind"] == "尝试完成":
                organized = True
        if row["kind"] == "核查依据失效":
            batch = data["batch"]
            if data.get("agent") != "analyzer" or batch not in effective or effective.pop(batch) != data["attempt"]:
                raise denied()
        if data.get("agent") == "analyzer" and row["kind"] == "尝试失败":
            batch, number = data["batch"], data["attempt"]
            event = events.get((batch, number))
            if (batch not in batches or number not in (1, 2) or (batch, number) in failure_rows
                    or not event or event["batch_state"] != "failed" or event["message"] != data["reason"]):
                raise denied()
            failure_rows[batch, number] = data
        if data.get("agent") == "analyzer" and row["kind"] == "尝试完成":
            attempt_key = data["batch"], data["attempt"]
            if attempt_key not in events:
                project(attempt_key)
            accept(attempt_key)
    for attempt_key in receipts.keys() - done:
        if analyzed or edits or excluded is not None:
            raise denied()
        project(attempt_key)
        accept(attempt_key)
    # 复核原档当时确实排除的草稿，不把历史撤销事件用作新的派发依据。
    if excluded is not None:
        expected = sorted(key for key, owner in discovered.items() if owner not in effective)
        if excluded != expected or edits is not None:
            raise denied()
        for key in expected:
            issue = issues.get(key)
            if (issue is None or issue.stage != "analyzer" or issue.batch_id != discovered[key]
                    or issue.outcome != "still_open" or issue.fragment_id not in batches[issue.batch_id]):
                raise denied()
            del issues[key]
    if edits and (not analyzed or not passed):
        raise denied()
    if organized and not (edits and (edits.moves is not None or sealed is not None)):
        raise denied()
    if sealed is not None or organized:
        if edits is None:
            raise denied()
        edits = _sealed_candidate(root, state, edits, run.run_id, sealed, pages)
    inherited_base, retained = run.derived_base.start_issues(root.name) if run.derived_base else ({}, frozenset())
    initial = {k: i for k, i in issues.items()
               if k not in retained and (i.stage == "extractor" or k in inherited_base)}
    if not initial and joined and frozen is None:
        frozen = []  # 已完成空队列的本地汇合，旧实现没有另记空冻结清单。
    successful = {key for key, event in events.items() if event["batch_state"] == "succeeded"}
    failed = {key for key, event in events.items() if event["batch_state"] == "failed"}
    if done != successful | projected or set(receipts) != done or set(failure_rows) != failed or frozen != sorted(initial):
        raise denied()
    # 复用段继承的待查新问已在更早的交卷中确认，须与当时登记一致。
    first = db.execute("SELECT payload FROM candidate_groups WHERE run_id=? AND ordinal=1 AND committed=1",
                       (root.name,)).fetchone()
    start = json.loads(first[0]) if first else {}
    inherited = start["after"] if start.get("operation") == "复用已提交候选" else {}
    for issue in issues.values():
        if issue.id in retained:
            if issue != inherited_base[issue.id]:
                raise denied()
            continue
        if issue.id not in inherited_base and issue.stage == "analyzer" and issue.batch_id not in passed:
            entry = "issue:" + issue.id
            if (issue.outcome != "still_open" or issue.id in discovered
                    or issue.fragment_id not in batches.get(issue.batch_id, set())
                    or entry not in inherited or inherited[entry] != baseline.get(entry)):
                raise denied()
        if issue.outcome == "still_open":
            continue
        if (issue.outcome not in ("resolved", "unresolvable") or not issue.reason
                or not issue.resolution_calls or not issue.resolution_trace
                or issue.outcome == "resolved" and (not issue.resolution_citations
                                                       or not set(issue.resolution_citations) <= available)
                or issue.outcome == "unresolvable" and not issue.resolution_needed):
            raise denied()
    counts = resolution_groups(initial, frozenset(initial))
    started_pending = tuple(key for key in resolution_started if initial[key].outcome == "still_open")
    target = len(initial) if resolution_target is None else resolution_target
    complete = checked_count(counts) >= target and not started_pending
    if joined and not complete:
        raise denied()
    failures: dict[str, tuple[str, ...]] = {}
    for batch in batches.keys() - passed.keys():
        first_failure = failure_rows.get((batch, 1))
        last_failure = failure_rows.get((batch, 2))
        if not first_failure or first_failure["retry"] is not True:
            continue
        reasons: tuple[str, ...] = (first_failure["reason"],)
        if last_failure and last_failure["retry"] is False and (last_failure.get("recoverable") is True or analyzed):
            reasons += (last_failure["reason"],)
        failures[batch] = reasons
    stamp = digest(json.dumps([root.name, state.receipt, state.pending, frozen, sealed, failures, sorted(projected),
                               {k: v.payload() for k, v in passed.items()}], sort_keys=True).encode())
    if resolution_target is not None:
        stamp = digest(json.dumps([stamp, resolution_target, started_pending]).encode())
    return RestoredReview(pages, {k: replace(i, version_id=run.run_id) for k, i in issues.items()}, passed,
                          stamp, complete, edits, failures, resolution_target, started_pending)
