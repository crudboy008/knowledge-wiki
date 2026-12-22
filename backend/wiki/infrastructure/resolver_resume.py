"""专用网页的解疑续接。预览不登记任务，受理和动作去重使用同一事务。"""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Callable
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Any
from uuid import uuid4

from ..application.material_intake import AcceptedBuild
from ..domain.build_usage import BuildUsage
from ..domain.materials import BuildError, BuildSelection, PreparedRun, SourceInput, digest
from ..runtime.extraction_reuse import has_resolution_handoff, load_extraction
from ..runtime.knowledge_files import open_verified
from ..runtime.protocol import RuntimeFailure
from ..runtime.resolution_round import checked_count, resolution_groups
from . import retry_ledger
from .build_records import read_restricted_archive
from .candidate_journal import submitted
from .dispatch_proof import _terminal_proof
from .knowledge_store import KnowledgeStore
from .legacy_delivery import historical_proof
from .library_repository import require_active_library, run_library
from .material_files import json_bytes
from .maintenance import append_metadata, copy_derivation, restore_append
from .request_journal import active_source, verify_dispatches
from .review_resume import review_source
from .interrupted_build import interruption
from .preparation_resume import previous_steps
from .resume_chain import STOPPED, ChainMismatch, resume_chain

Prepare = Callable[[str, tuple[SourceInput, ...]], PreparedRun]
_CONFLICT = "原任务或续接条件已变化，请重新预览。"
_PROOF_ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, RuntimeFailure, RecursionError)
_RESTART_STAGES = ("resolver", "analyzer", "organizer")


def _ancestors(store: KnowledgeStore, db: sqlite3.Connection, library: str, source: str) -> tuple[str, ...]:
    """只跟随有效登记，路径永远由已确认的同库任务编号派生。"""
    ids = [source]
    while True:
        with open_verified(store.path(ids[-1]) / "records/trace.jsonl") as stream:
            row = json.loads(next(stream, b""))
        if row["run_id"] != ids[-1] or row["kind"] != "构建请求":
            raise ValueError("来源段不一致。")
        prev = row["data"].get("resume_run_id")
        if prev is None:
            return tuple(ids[1:])
        if (not isinstance(prev, str) or prev in ids or run_library(db, prev) != library
                or store.find_run(db, prev).status not in ("failed", "cancelled")):
            raise ValueError("来源链不完整。")
        if row["data"].get("resume_stage") == "extractor":
            edge = db.execute("SELECT source_id FROM extraction_resumes WHERE run_id=? AND library_id=?",
                              (ids[-1], library)).fetchone()
            if not edge or edge[0] != prev:
                raise ValueError("提取前驱登记不一致。")
            # 已核对同库前驱，但它可能从未开始提取。此时没有要继承的批次凭据。
            with open_verified(store.path(prev) / "events.jsonl") as stream:
                if not any(json.loads(raw).get("agent") == "extractor" for raw in stream):
                    return tuple(ids[1:])
        ids.append(prev)


def _empty(source: str) -> dict[str, Any]:
    return dict(eligible=False, mode="unavailable", resume_run_id=source, resume_stage="resolver",
                preview_digest=None, reasons=[], source_documents=None, reused_batches=None,
                frozen_issues=None, isolated_changes=None, derived_views=None, pending_checks=None,
                successor_run_id=None, executed_stages=[], restart_stages=[], delivery_status=None, extra_rounds=[])


def _dispatch_proof(root: Path, source: str, usage: str | None, audit: Path | None,
                    usage_log: Path | None = None, expected_status: str = "failed", *,
                    interrupted: bool = False) -> tuple[list[str], bool, str]:
    """验证已发送后继的阶段与逐笔送达。仅有本地等待结束记录不能确认上游终态。"""
    stamp = sha256()
    dispatched = set()
    entered: dict[str, tuple[str, str | None]] = {}
    requests: dict[str, str] = {}
    finished = set()
    incomplete: set[str] = set()
    send_scopes: dict[str, tuple[object, object, object]] = {}
    last_request: dict[tuple[object, object, object], str] = {}
    unknown_stages = set()
    resolver_joined = failed = uncertain = False
    with open_verified(root / "records/trace.jsonl") as stream:
        for seq, raw in enumerate(stream, 1):
            stamp.update(raw)
            row = json.loads(raw)
            kind, data = row["kind"], row["data"]
            if failed or row["run_id"] != root.name or row["seq"] != seq or not raw.endswith(b"\n"):
                raise ValueError("后继记录归属、顺序或终态不符。")
            if seq == 1 and (kind != "构建请求" or data.get("resume_run_id") != source
                             or data.get("resume_stage") != "resolver" or data.get("confirmed") is not True):
                raise ValueError("后继续接来源不符。")
            agent = data.get("agent")
            scope = (agent, data.get("batch"), data.get("attempt"))
            if kind in ("实际派发", "接续派发"):
                if agent not in _RESTART_STAGES or agent != "resolver" and not resolver_joined:
                    raise ValueError("后继派发阶段不符。")
                dispatched.add(agent)
            elif kind == "阶段汇合" and agent == "resolver":
                resolver_joined = data["status"] == "candidate" and agent in dispatched
            elif kind in ("进入发送", "模型请求", "传输结束"):
                charge = data["charge_id"]
                if (not isinstance(charge, str) or not charge or agent not in dispatched):
                    raise ValueError("后继请求归属不符。")
                if kind == "进入发送" and charge not in entered:
                    key = data.get("request_key")
                    entered[charge] = agent, key if isinstance(key, str) else None
                    send_scopes[charge] = scope
                    last_request[scope] = charge
                elif kind == "模型请求" and send_scopes.get(charge) == scope and charge not in requests:
                    requests[charge] = agent
                elif kind == "传输结束" and send_scopes.get(charge) == scope and charge in requests and charge not in finished:
                    finished.add(charge)
                    if data.get("complete") is not True:
                        incomplete.add(charge)
                else:
                    raise ValueError("后继请求缺少关联或重复。")
            elif kind == "送达终态未明":
                unknown_stages.add(scope)
            elif kind == "受限记录缺口":
                uncertain = True
            elif kind == "构建终态":
                if expected_status not in STOPPED or data["status"] != expected_status:
                    raise ValueError("后继终态与登记不符。")
                failed = True
    if not usage:
        uncertain = True
    else:
        role_counts = {role.agent: role.requests for role in BuildUsage.model_validate_json(usage).roles}
        counted = Counter(requests.values())
        uncertain |= any(counted[role] != count for role, count in role_counts.items())
    stages = [stage for stage in _RESTART_STAGES if stage in dispatched]
    complete_ledger = bool((failed or interrupted) and entered and entered.keys() == requests.keys() == finished
                           and not uncertain)
    settled = complete_ledger and all(last_request.get(scope) in incomplete for scope in unknown_stages)
    if settled and incomplete:
        try:
            proof = _terminal_proof(root, audit, incomplete, entered)
        except _PROOF_ERRORS:
            proof = None
        settled = proof is not None
        if proof is not None:
            stamp.update(proof)
    if complete_ledger and not settled and unknown_stages and audit is not None and usage_log is not None:
        # 旧版渠道编号独立生成。只读验证明确的发前终态和受限流中的逐笔响应号。
        try:
            stamp.update(historical_proof(root, audit, usage_log, entered, send_scopes, incomplete, unknown_stages))
            settled = True
        except _PROOF_ERRORS:
            pass
    return stages, settled, stamp.hexdigest()


def _local_stage_proof(
    db: sqlite3.Connection, store: KnowledgeStore, task: str, source: str, status: str,
) -> tuple[list[str], str]:
    """核对本地执行范围。不把撤权后的未知上游状态用作业务完成证据。"""
    retry_ledger.terminal(db, task)
    stopped = interruption(db, store.path(task))
    tasks: set[str] = set()
    terminal = False
    stamp = sha256()
    with open_verified(store.path(task) / "records/trace.jsonl") as stream:
        for seq, raw in enumerate(stream, 1):
            stamp.update(raw)
            row = json.loads(raw)
            data, kind = row["data"], row["kind"]
            if terminal or row["run_id"] != task or row["seq"] != seq or not raw.endswith(b"\n"):
                raise ValueError("本地后继记录的顺序或归属不符。")
            if seq == 1 and (kind != "构建请求" or data.get("resume_run_id") != source
                             or data.get("resume_stage") != "resolver" or data.get("confirmed") is not True):
                raise ValueError("本地后继来源不符。")
            if kind in ("实际派发", "接续派发", "本地复验整理"):
                if data.get("agent") not in _RESTART_STAGES:
                    raise ValueError("本地后继的派发阶段不符。")
                tasks.add(data["agent"])
            if kind == "构建终态":
                if data["status"] != status:
                    raise ValueError("本地后继的终态不符。")
                terminal = True
    if not (stopped or terminal):
        raise ValueError("本地后继缺少终态或中断凭据。")
    return [stage for stage in _RESTART_STAGES if stage in tasks], stamp.hexdigest()


def _preflight_stamp(db: sqlite3.Connection, store: KnowledgeStore, task: str) -> str:
    """登记为发前失败的段只要出现用量或发送记录，就不能再绑定新动作。"""
    try:
        usage = db.execute("SELECT snapshot_json FROM build_usage WHERE run_id=?", (task,)).fetchone()
        if usage and any(role.requests for role in BuildUsage.model_validate_json(usage[0]).roles):
            raise ChainMismatch
        trace = store.path(task) / "records/trace.jsonl"
        stamp = sha256()
        if trace.exists():
            with open_verified(trace) as stream:
                for line in stream:
                    stamp.update(line)
                    event = json.loads(line)
                    if event["run_id"] != task or event["kind"] in (
                        "进入发送", "模型请求", "回执计量", "传输结束", "解疑逐问提交",
                        "送达终态未明", "受限记录缺口",
                    ):
                        raise ChainMismatch
        return stamp.hexdigest()
    except (*_PROOF_ERRORS, BuildError) as error:
        raise ChainMismatch from error


def _legacy_boundary(
    db: sqlite3.Connection, root: Path, allowed: dict[str, set[str] | None],
) -> tuple[tuple[int, int, float], str]:
    """只在旧发送属于已有提交的步骤时允许下一新轮，并保留历时和用量。"""
    marked: dict[str, tuple[str, str | None]] = {}
    trace = sha256()
    with open_verified(root / "records/trace.jsonl") as stream:
        for seq, line in enumerate(stream, 1):
            trace.update(line)
            row = json.loads(line)
            if row["run_id"] != root.name or row["seq"] != seq or not line.endswith(b"\n"):
                raise ChainMismatch
            kind, data = row["kind"], row["data"]
            if kind in ("送达终态未明", "受限记录缺口"):
                raise ChainMismatch
            if kind == "进入发送":
                agent, batch, key = data["agent"], data.get("batch"), data["request_key"]
                batches = allowed.get(agent)
                if agent not in allowed or (batches is not None and batch not in batches) or key in marked:
                    raise ChainMismatch
                marked[key] = (agent, batch)
    dispatches = db.execute("SELECT request_key,agent,batch,state FROM build_dispatches "
                           "WHERE run_id=? AND state NOT IN ('prepared','unsent')", (root.name,)).fetchall()
    if any(row["state"] != "settled" for row in dispatches) or marked != {
        row["request_key"]: (row["agent"], row["batch"]) for row in dispatches
    }:
        raise ChainMismatch
    usage_row = db.execute("SELECT snapshot_json FROM build_usage WHERE run_id=?", (root.name,)).fetchone()
    usage_json = usage_row[0] if usage_row else ""
    usage = BuildUsage.model_validate_json(usage_json) if usage_json else None
    request_counts = Counter(agent for agent, _ in marked.values())
    recorded_counts = {role.agent: role.requests for role in usage.roles if role.requests} if usage else {}
    if request_counts != recorded_counts:
        raise ChainMismatch
    tokens = sum((role.input_tokens or 0) + (role.output_tokens or 0) + role.estimated_tokens
                 for role in usage.roles) if usage else 0
    seconds = usage.elapsed_ms / 1000 if usage else 0.0
    stamp = digest(json_bytes([marked, usage_json, trace.hexdigest()]))
    return (len(marked), tokens, seconds), stamp


def _inspect(
    store: KnowledgeStore, db: sqlite3.Connection, library: str, source: str, prepare: Prepare, target: str,
    audit: Path | None, usage_log: Path | None = None, trial_resume: str | None = None, *, accept: bool = False,
) -> tuple[dict[str, Any], PreparedRun | None]:
    require_active_library(db, library)
    if run_library(db, source) != library:
        raise BuildError(404, "NOT_FOUND", "构建任务不存在。")
    state = store.find_run(db, source)
    local_route = retry_ledger.protocol(db, source)
    local = local_route is not None
    info = _empty(source)
    derivation = append_metadata(db, source)
    if derivation:
        info.update(derivation)
    check = "原任务的进度与受理登记"

    def restored_input() -> tuple[Any, PreparedRun]:
        manifest, raw = store._sources(db, source)
        restored = restore_append(store, db, library, source, target, manifest, raw) if derivation else None
        return manifest, restored if restored is not None else prepare(target, raw)

    def blocked(reason: str) -> tuple[dict[str, Any], None]:
        info.update(eligible=False, preview_digest=None, reasons=[reason])
        return info, None

    if state.status not in STOPPED or state.finished_at is None:
        return blocked("仅已终止且未发布的任务可以预览恢复。")
    recovery_evidence = None
    child = db.execute("SELECT run_id FROM extraction_resumes WHERE source_id=? AND library_id=?",
                       (source, library)).fetchone()
    if child:
        if run_library(db, child[0]) == library:
            info["successor_run_id"] = child[0]
        return blocked("已有提取后继，请查看该任务继续核对。")
    registered = db.execute("SELECT source_id FROM resolver_resumes WHERE run_id=? AND library_id=?",
                            (source, library)).fetchone()
    if registered:
        original = registered["source_id"]
        if original != source and run_library(db, original) == library:
            info["resume_run_id"] = original
        return blocked("请打开原提取汇合任务，核对最新后继并预览续接。")
    root = store.path(source)
    try:
        chain = resume_chain(db, source, library)
    except ChainMismatch:
        return blocked("续接登记的前驱、同库归属、状态或汇合依据不一致，无法确认最新后继。")
    latest = chain[-1] if chain else None
    prior = latest["run_id"] if latest else source
    evidence: list[tuple[object, ...]] = []
    recent = ""
    organizer_segments: set[str] = set()  # 识别先前整理之后仍派过旧补核的执行段。
    prior_route = retry_ledger.protocol(db, prior)
    if prior_route is not None:
        try:
            recovery_evidence, extras = retry_ledger.snapshot(db, prior, store.recovery_destination)
        except BuildError:
            return blocked("原任务的连接、执行权或本地轮次状态需要核对。")
        info["extra_rounds"] = extras
        info["metering_status"] = "unknown" if retry_ledger.has_unknown_metering(db, prior) else "confirmed"
    transition = store.recovery_destination is not None and prior_route is None

    def bind_legacy(
        confirmation: list[Any], allowed: dict[str, set[str] | None], ancestors: tuple[str, ...],
    ) -> None:
        if not transition:
            return
        if ancestors or trial_resume or any(segment["send_state"] != "preflight_failed" for segment in chain):
            raise ChainMismatch
        budget, stamp = _legacy_boundary(db, root, allowed)
        info["_legacy_baseline"] = budget
        confirmation.extend(["legacy_boundary", store.recovery_destination, stamp])

    if latest:
        info["successor_run_id"] = prior
        if (latest["status"] not in STOPPED or not latest["finished_at"] or run_library(db, prior) != library
                or latest["send_state"] not in ("preflight_failed", "entered") and prior_route is None):
            return blocked("已有续接任务，请查看其实际运行结果。")
    try:
        preceding_route = local_route
        for segment in chain:
            task = segment["run_id"]
            route = retry_ledger.protocol(db, task)
            if route is not None:
                expected_chain = preceding_route["chain_id"] if preceding_route is not None else task
                if route["chain_id"] != expected_chain or route["destination"] != store.recovery_destination:
                    return blocked("本地后继的恢复协议或任务链不一致。")
                preceding_route = route
                stages, proof_stamp = _local_stage_proof(db, store, task, source, segment["status"])
                if stages:
                    recent = task
                    if "organizer" in stages:
                        organizer_segments.add(task)
                    info.update(mode="resolver_restart", executed_stages=stages, restart_stages=list(_RESTART_STAGES),
                                delivery_status="confirmed")
            elif preceding_route is not None:
                return blocked("本地恢复链的后继缺少恢复协议。")
            elif segment["send_state"] == "preflight_failed":
                check = "历次续接的发前用量与请求记录"
                proof_stamp = _preflight_stamp(db, store, task)
            else:
                if active_source(db, task) != library:
                    return blocked("当前授权无法确认，已停止。")
                check = "历次已发送后继的已执行阶段与送达证据"
                segment_root = store.path(task)
                interrupted_segment = bool(interruption(db, segment_root))
                if interrupted_segment and read_restricted_archive(segment_root, expected_version=2, interrupted=True).status != "ready":
                    return blocked("中断后继的请求、传输或正文凭据缺失。")
                usage = db.execute("SELECT snapshot_json FROM build_usage WHERE run_id=?", (task,)).fetchone()
                stages, settled, proof_stamp = _dispatch_proof(
                    segment_root, source, usage[0] if usage else None, audit, usage_log, segment["status"],
                    interrupted=interrupted_segment)
                if not stages:
                    return blocked("后继已进入发送但未证实执行阶段，请查看其实际运行结果。")
                if "organizer" in stages:
                    organizer_segments.add(task)
                recent = task
                settled = settled and info["delivery_status"] != "uncertain"
                info.update(mode="resolver_restart", executed_stages=stages, restart_stages=list(_RESTART_STAGES),
                            delivery_status="confirmed" if settled else "uncertain")
            evidence.append((task, segment["predecessor"], segment["preview_digest"], segment["status"],
                             segment["finished_at"], segment["send_state"], proof_stamp))
        check = "原任务和后继的授权与原笔回执"
        for task in (source, *(row["run_id"] for row in chain)):
            if active_source(db, task) != library:
                return blocked("当前授权无法确认，已停止。")
            stamp = verify_dispatches(db, task, store.path(task), audit,
                                      apply=accept and store.recovery_destination is None)
            if stamp is None:
                info["delivery_status"] = "uncertain"
                if info["mode"] != "resolver_restart":
                    if (db.execute("SELECT 1 FROM build_dispatches WHERE run_id=?", (task,)).fetchone()
                            and read_restricted_archive(store.path(task), expected_version=2).status != "ready"):
                        return blocked("新版受限记录不完整，原请求送达或用量无法核清，已停止。")
                    return blocked("请求送达或用量未明，无法核清，已停止。请核对原请求终态。")
            elif stamp:
                evidence.append((task, "dispatch", stamp))
        check = "进程中断时的登记和最后完整记录"
        stopped = interruption(db, root)
        if stopped and not local and read_restricted_archive(root, expected_version=2, interrupted=True).status != "ready":
            return blocked("中断档案的请求、传输或正文凭据缺失。")
        check = "原任务的进度与受理登记"
        with open_verified(root / "events.jsonl") as stream:
            events = [json.loads(line) for line in stream]
        if events[-1]["status"] != state.status or any(ev["run_id"] != source for ev in events):
            return blocked("原任务进度与终态不符。")
        organizing = any(ev["agent"] == "organizer" for ev in events)
        reviewing = any(ev["agent"] == "analyzer" for ev in events)
        handoff = has_resolution_handoff(events)
        if organizing and not reviewing:
            return blocked("无法核实整理前的核查汇合。")
        if handoff:
            if not any(ev["agent"] == "resolver" for ev in events) or trial_resume:
                return blocked("核查前的解疑汇合不可确认。")
            if not recent:
                recent = source
                completed_stages = 3 if organizing else 2 if reviewing else 1
                info.update(mode="resolver_restart", executed_stages=list(_RESTART_STAGES[:completed_stages]),
                            restart_stages=["analyzer", "organizer"], delivery_status="confirmed")
        if not any(ev["agent"] == "resolver" for ev in events):
            if latest or trial_resume:
                return blocked("请从原提取任务重新预览。")
            check = "原件、分批、规划和提取提交"
            manifest, prepared = restored_input()
            early, completed_batches, proof = previous_steps(
                db, root, replace(prepared, interruption=stopped), events,
            )
            reused_count = len(completed_batches)
            early_confirmation = ["extractor", library, source, state.finished_at, proof, evidence]
            if transition:
                check = "旧档下一未发送轮次与历史用量"
                allowed: dict[str, set[str] | None] = {}
                if not early.planning_required:
                    allowed = {"builder": None, "extractor": set(completed_batches)}
                bind_legacy(early_confirmation, allowed, _ancestors(store, db, library, source))
            if recovery_evidence:
                early_confirmation.extend(["local", recovery_evidence])
            token = digest(json_bytes(early_confirmation))
            info.update(mode="extractor", eligible=True, resume_stage="extractor", preview_digest=token,
                        source_documents=len(manifest.documents), reused_batches=reused_count, pending_checks=len(early.batches),
                        planning_required=early.planning_required, delivery_status="confirmed")
            info["reasons"] = (["尚未取得有效计划，确认后将从规划开始。"] if early.planning_required else
                               [f"计划已核实，复用 {reused_count} 批成功提取，不再请求规划模型。"])
            return info, early
        if state.status not in ("failed", "cancelled") and not handoff:
            return blocked("集中解疑未确认中断。")
        if info["mode"] != "resolver_restart":
            info["mode"] = "resolver"
        check = "原件、登记摘要或分片清单"
        manifest, prepared = restored_input()
        check = "历次续接的来源与同库归属"
        ancestors = _ancestors(store, db, library, source)
        check = "按现行规则重新分片"
        run = replace(prepared, resume_run_id=source, resume_stage="resolver",
                      resume_ancestors=ancestors, review_origin=handoff, interruption=stopped)
        check = "提取汇合的目录、计划、有效回执、修订链或冻结疑问"
        interrupted = None
        if trial_resume is not None:
            if source != trial_resume or latest or len(run.batches) != 5 or not audit or not usage_log:
                return blocked("五批续接的原任务或历史不符。")
            check = "原解疑中断的请求、响应、代理记录及旧名额"
            from .trial_interruption import verify_interruption
            charge, interrupted = verify_interruption(root, audit / "前段", usage_log)
            run = replace(run, held_charge=charge)
            check = "五批提取汇合、冻结疑问与失败隔离"
        checkpoint = None if handoff else submitted(db, source)
        if checkpoint:
            run = replace(run, resume_receipt=checkpoint.receipt)
        local_tools = None
        if local:
            from .operation_receipts import verified_tools
            local_tools = verified_tools(db, source)
        saved, _, issues = load_extraction(root, None, run, general_materials=True,
                                           committed=checkpoint.entries if checkpoint else None, local_tools=local_tools)
        if checkpoint:
            retained = run.derived_base.start_issues(run.run_id)[1] if run.derived_base else frozenset()
            frozen = frozenset(issues.keys() - retained)
            count = checked_count(resolution_groups(issues, frozen))
            goal = len(frozen) if saved.resolution_target is None else saved.resolution_target
            run = replace(run, resume_complete=count >= goal and not saved.resolution_started_issues)
            if run.resume_complete and not recent:
                info["restart_stages"] = ["analyzer", "organizer"]
            remaining = max(0, goal - count, len(saved.resolution_started_issues))
            info["reasons"].append(f"已提交并核实 {count} 项，本轮尚待查证 {remaining} 项。"
                                   + ("解疑仅补本地收尾。" if run.resume_complete else ""))
        if latest and latest["baseline"] != saved.baseline:
            return blocked("原汇合证据与此前的确认不一致。")
        confirmation = ["resolver", 2, library, source, state.finished_at, saved.baseline, prior]
        pending_checks = len(run.batches)
        if recent and info["delivery_status"] == "confirmed":
            check = "后继的逐题提交和核查批次依据"
            overlay = review_source(db, store.path(recent), run)
            if (recent != source and (organizing or organizer_segments - {recent})
                    and "analyzer" in info["executed_stages"] and (not overlay or not overlay.organized)):
                return blocked("旧补核后继虽已核清请求，但缺少能复核的整理提交，无法确认候选继续登记的依据。")
            if overlay:
                initial = {key: item for key, item in overlay.issues.items() if item.stage == "extractor"}
                if initial.keys() != issues.keys() or any(
                    (it.fragment_id, it.doc_id, it.batch_id, it.question, it.citations, it.needed) !=
                    (issues[k].fragment_id, issues[k].doc_id, issues[k].batch_id, issues[k].question,
                     issues[k].citations, issues[k].needed) for k, it in initial.items()
                ):
                    return blocked("后继与原冻结问题身份不一致。")
                if saved.resolution_started and overlay.resolution_target != saved.resolution_target:
                    return blocked("后继与原解疑目标不一致。")
                still_open = {key for key, item in initial.items() if item.outcome == "still_open"}
                if still_open.intersection(saved.resolution_started_issues) - set(overlay.resolution_started_issues):
                    return blocked("后继缺少此前已开始疑问的续接记录。")
                run = replace(run, resume_segment=recent, segment_stamp=overlay.stamp,
                              resumed_checks=tuple(sorted(overlay.checks)), resume_complete=overlay.complete)
                confirmation.extend(["segment", recent, overlay.stamp])
                pending_checks -= len(overlay.checks) + sum(len(reasons) == 2 for reasons in overlay.failures.values())
                if overlay.complete:
                    if not pending_checks and not overlay.checks:
                        return blocked("核查批次均已失败且原尝试已用尽，没有可整理的交付。")
                    info["restart_stages"] = (["analyzer"] if pending_checks else []) + ["organizer"]
                else:
                    info["restart_stages"] = list(_RESTART_STAGES)
                info["reasons"] = [f"已累计查证 {len(initial) - len(still_open)} 项，"
                                   f"复用核查 {len(overlay.checks)} 批，仅执行待补阶段，可能产生新增模型用量。"]
                if overlay.organized and (overlay.organized.sealed or overlay.organized.moves is not None):
                    info.update(local_publish=True, restart_stages=[],
                                reasons=["整理已交付，仅在本机复验候选和登记结果，不再请求模型。"])
            elif handoff or "organizer" in info["executed_stages"]:
                return blocked("核查阶段缺少最新已提交候选，无法确认可复用范围。")
            elif "analyzer" not in info["executed_stages"]:
                return blocked("后继缺少逐题提交凭据，无法确认解疑断点。")
        if transition and not info.get("local_publish"):
            check = "旧档下一未发送轮次与历史用量"
            allowed = {"builder": None, "extractor": set(saved.completed)}
            if run.resume_complete:
                allowed["resolver"] = None
                allowed["analyzer"] = set(run.resumed_checks)
            bind_legacy(confirmation, allowed, ancestors)
        if recovery_evidence:
            confirmation.extend(["local", recovery_evidence])
        if evidence:
            confirmation.extend(["resume_chain", 1, evidence])
        if interrupted:
            confirmation.extend(["held_trial", interrupted, 1, 4])
            info["reasons"].append("原解疑已发送但用量未结，保留一个名额。本次最多四笔在途，重新解疑将产生新用量。请自行查看订阅余量。")
        token = digest(json_bytes(confirmation))
        info.update(eligible=True, preview_digest=token, source_documents=len(manifest.documents),
                    reused_batches=len(saved.completed), frozen_issues=len(issues), isolated_changes=saved.isolated,
                    derived_views=saved.views, pending_checks=pending_checks)
        with open_verified(root / "records/trace.jsonl") as stream:
            version = json.loads(next(stream, b""))["data"].get("archive_version")
        check = "受限档案及任务格式声明"
        archive = read_restricted_archive(root, expected_version=version, interrupted=bool(stopped))
        if archive.status == "legacy" and version is None:
            info["reasons"].append("旧版未采集完整拒绝参数，不影响已核实的提取回执。")
        elif not local and (archive.status != "ready" or version != 2):
            info["preview_digest"] = None
            return blocked("新版受限记录缺失、版本不符或校验失败，不能确认续接。")
        if info["mode"] == "resolver_restart":
            if latest is not None and latest["send_state"] == "preflight_failed":
                info["reasons"].append("最新后继在首次发送前失败，已执行阶段来自最近已发送的后继。")
            if not run.resume_segment:
                info["reasons"].append("重新集中解疑、核查全部批次并整理，可能产生新增模型用量。")
            if info["delivery_status"] == "uncertain":
                info["reasons"].append("续接链中有送达或上游终态未明的请求，请按原渠道核对；当前不能重新受理。")
                info.update(eligible=False, preview_digest=None)
                return info, None
        elif latest:
            info["reasons"].append("上次续接在首次发送前失败，本次须重新确认。")
        return info, replace(run, resume_baseline=saved.baseline)
    except (*_PROOF_ERRORS, BuildError):
        return blocked(f"{check}未通过核对，未自动重建。")


class ResolverResume:
    """只由专用建库入口装配，普通网页和评测无法选择此服务。"""

    def __init__(self, store: KnowledgeStore, *, audit: Path | None = None, usage_log: Path | None = None,
                 trial_resume: str | None = None) -> None:
        self.trial_resume = trial_resume  # 专用五批试跑绑定的历史任务，普通续接为空。
        self.store = store
        self.usage_log = usage_log  # 专用入口注入的只读代理用量日志，旧版请求对照。
        self.audit = audit  # 专用入口传入的受控渠道目录，网页不能自行指定。

    def preview(self, library: str, source: str, prepare: Prepare) -> dict[str, Any]:
        try:
            # 预览可能扫描多段档案，不占用单写连接。受理仍在独占写事务内复核。
            uri = (self.store.data_dir / "knowledge.sqlite").as_uri() + "?mode=ro"
            db = sqlite3.connect(uri, uri=True)
            try:
                db.row_factory = sqlite3.Row
                db.execute("BEGIN")
                info, _ = _inspect(self.store, db, library, source, prepare, "preview",
                                   self.audit, self.usage_log, self.trial_resume)
                info.pop("_legacy_baseline", None)
                return info
            finally:
                db.close()
        except sqlite3.Error:
            raise BuildError(500, "STORAGE_ERROR", "无法核对续接来源。") from None

    def accept(
        self, selection: BuildSelection, key: str, fingerprint: str, prepare: Prepare,
        *, expected_run_id: str | None = None, check_append: Callable[[PreparedRun], None] | None = None,
    ) -> tuple[AcceptedBuild, PreparedRun | None]:
        library, source = selection.library_id, selection.resume_run_id
        if not source or not selection.preview_digest:
            raise BuildError(422, "INVALID_INPUT", "请先预览续接任务。")
        action = digest(key.encode())
        extra_rounds: tuple[str, ...] = getattr(selection, "extra_rounds", ())
        try:
            with self.store.transaction() as db:
                require_active_library(db, library)
                if run_library(db, source) != library:
                    raise BuildError(404, "NOT_FOUND", "构建任务不存在。")
                existing = db.execute(
                    "SELECT * FROM resolver_actions WHERE library_id=? AND action_digest=?", (library, action),
                ).fetchone()
                if expected_run_id and (not existing or existing["run_id"] != expected_run_id):
                    raise ChainMismatch
                if selection.resume_stage == "extractor":
                    entry = db.execute("SELECT * FROM extraction_resumes WHERE library_id=? AND source_id=?",
                                       (library, source)).fetchone()
                    if existing and existing["fingerprint"] != fingerprint:
                        raise BuildError(409, "KEY_CONFLICT", "该动作已用于其他输入。")
                    if entry:
                        if (entry["preview_digest"] != selection.preview_digest
                                or existing and entry["run_id"] != existing["run_id"]
                                or run_library(db, entry["run_id"]) != library):
                            raise ChainMismatch
                        retry_ledger.require_authorization(db, entry["run_id"], extra_rounds)
                        result = self.store.find_run(db, entry["run_id"])
                        early = None
                    else:
                        if existing:
                            raise ChainMismatch
                        if db.execute("SELECT 1 FROM runs WHERE status IN ('queued','running')").fetchone():
                            raise BuildError(409, "BUSY", "已有构建占用执行名额。")
                        target = f"r-{uuid4().hex}"
                        info, early = _inspect(self.store, db, library, source, prepare, target, self.audit,
                                               self.usage_log, self.trial_resume, accept=True)
                        if (not early or info["mode"] != "extractor"
                                or info["preview_digest"] != selection.preview_digest):
                            raise ChainMismatch
                        expected = info.get("extra_rounds", [])
                        retry_ledger.check_authorization(extra_rounds, expected)
                        if early.derived_base is not None and check_append is not None:
                            check_append(early)
                        result = self.store._register_prepared(
                            db, early, library, None, legacy_baseline=info.get("_legacy_baseline"),
                        )
                        copy_derivation(db, source, result.run_id, action, fingerprint)
                        retry_ledger.authorize(db, result.run_id, action, selection.preview_digest, expected)
                        db.execute("INSERT INTO extraction_resumes VALUES(?,?,?,?)",
                                   (source, library, selection.preview_digest, result.run_id))
                    if not existing:
                        db.execute("INSERT INTO resolver_actions VALUES(?,?,?,?)",
                                   (library, action, fingerprint, result.run_id))
                    return AcceptedBuild(result, early is not None), early
                if existing:
                    if existing["fingerprint"] != fingerprint:
                        raise BuildError(409, "KEY_CONFLICT", "该动作已用于其他输入。")
                    if not any(row["run_id"] == existing["run_id"] and row["preview_digest"] == selection.preview_digest
                               for row in resume_chain(db, source, library)):
                        raise ChainMismatch
                    return AcceptedBuild(self.store.find_run(db, existing["run_id"]), False), None
                prior = db.execute(
                    "SELECT run_id FROM resolver_resumes WHERE library_id=? AND source_id=? AND preview_digest=?",
                    (library, source, selection.preview_digest),
                ).fetchone()
                run = None
                if prior:
                    chain = resume_chain(db, source, library)
                    if not chain or prior["run_id"] != chain[-1]["run_id"]:
                        raise ChainMismatch
                    # 末段排队或已完成也不能掩盖早段发前登记与轨迹之间的冲突。
                    for segment in chain:
                        if segment["send_state"] == "preflight_failed":
                            if retry_ledger.protocol(db, segment["run_id"]) is None:
                                _preflight_stamp(db, self.store, segment["run_id"])
                        elif chain[-1]["status"] == "failed":
                            raise ChainMismatch
                    retry_ledger.require_authorization(db, prior["run_id"], extra_rounds)
                    result = self.store.find_run(db, prior["run_id"])
                else:
                    if db.execute("SELECT 1 FROM runs WHERE status IN ('queued','running')").fetchone():
                        raise BuildError(409, "BUSY", "已有构建占用执行名额。")
                    target = f"r-{uuid4().hex}"
                    info, run = _inspect(self.store, db, library, source, prepare, target, self.audit, self.usage_log,
                                         self.trial_resume, accept=True)
                    if run is None or info["mode"] == "extractor" or info["preview_digest"] != selection.preview_digest:
                        raise BuildError(409, "STATE_CHANGED", _CONFLICT)
                    expected = info.get("extra_rounds", [])
                    retry_ledger.check_authorization(extra_rounds, expected)
                    if run.derived_base is not None and check_append is not None:
                        check_append(run)
                    result = self.store._register_prepared(
                        db, run, library, None, recovery_predecessor=info["successor_run_id"],
                        legacy_baseline=info.get("_legacy_baseline"),
                    )
                    copy_derivation(db, source, result.run_id, action, fingerprint)
                    retry_ledger.authorize(db, result.run_id, action, selection.preview_digest, expected)
                    db.execute(
                        "INSERT INTO resolver_resumes(run_id,library_id,source_id,predecessor,preview_digest,"
                        "baseline,summary) VALUES(?,?,?,?,?,?,?)",
                        (target, library, source, info["successor_run_id"] or source, selection.preview_digest,
                         run.resume_baseline, json.dumps({**{k: v for k, v in info.items() if type(v) is int},
                                                         "local_publish": int(info.get("local_publish", False)),
                                                         "local_finish": int(run.resume_complete),
                                                         "only_organize": int(run.resume_complete and info["restart_stages"] == ["organizer"])})),
                    )
                db.execute("INSERT INTO resolver_actions VALUES(?,?,?,?)", (library, action, fingerprint, result.run_id))
                return AcceptedBuild(result, run is not None), run
        except ChainMismatch:
            raise BuildError(409, "STATE_CHANGED", _CONFLICT) from None
        except (OSError, ValueError, sqlite3.Error):
            raise BuildError(500, "STORAGE_ERROR", "续接受理状态待核实，请先查回原任务。") from None
