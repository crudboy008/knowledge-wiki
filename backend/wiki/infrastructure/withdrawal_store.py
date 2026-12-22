"""单件原件撤回的本地登记、范围复核与候选发布。"""

import json
import sqlite3
from collections.abc import Callable
from dataclasses import asdict, replace
from typing import Any

from ..application.build_ports import ReleaseEvidence
from ..domain.materials import BuildError, PreparedRun, RunRecord, UncheckedRange, digest
from ..runtime.knowledge_pages import issue_summaries, snapshot_bytes
from .append_base import DerivedBase, read_batches
from .knowledge_store import KnowledgeStore, _new_event, now
from .library_repository import require_active_library, run_library
from .maintenance import previous_action, require_maintenance_base
from .material_files import SourceManifest, _write, json_bytes, read_verified
from .page_history import ancestry, heads, inherit, published, reconcile, snapshot_entry
from .page_manifest import PageManifest, _SYSTEM, validate_pages, verify_withdrawal_release

_VERSION_NAME = "原件撤回"
_SCOPE_FIELDS = ("affected_doc_ids", "late_doc_ids", "retired_page_ids", "rebuild_page_ids", "unresolved")


def reserve_withdrawal(
    store: KnowledgeStore, run_id: str, *, library_id: str, base_run_id: str, doc_id: str,
    action_key: str, fingerprint: str, check_manifest: Callable[[PreparedRun], None] | None,
) -> tuple[RunRecord, PreparedRun | None]:
    from ..application.withdrawal import prepare_withdrawal
    from ..application.withdrawal_plan import plan_withdrawal

    try:
        with store.transaction() as db:
            require_active_library(db, library_id)
            previous = previous_action(db, library_id, "withdraw_source", action_key, fingerprint)
            if previous:
                return store.find_run(db, previous), None
            if run_library(db, base_run_id) != library_id:
                raise BuildError(404, "NOT_FOUND", "该库没有所选基础版。")
            require_maintenance_base(db, library_id, base_run_id)
            documents = {row[0] for row in db.execute("SELECT doc_id FROM documents WHERE run_id=?", (base_run_id,))}
            if doc_id not in documents:
                raise BuildError(404, "NOT_FOUND", "本版找不到所选原件。")
            if len(documents) == 1:
                raise BuildError(409, "STATE_CHANGED",
                                 "最后一份原件不能撤回，当前版本仍在使用。如需暂停问答，请手动下架知识库。")

            details: dict[str, Any] = {"doc_id": doc_id, **dict.fromkeys(_SCOPE_FIELDS)}
            try:
                base = store.derived_base(db, base_run_id)
                plan = plan_withdrawal(base, doc_id)
                details = asdict(plan)
                candidate = prepare_withdrawal(run_id, base, plan)
            except (BuildError, OSError, ValueError, RuntimeError) as error:
                reason = str(error) if isinstance(error, BuildError) else "不能核实撤回关系或准备候选资料。"
                record = _fail_preparation(store, db, run_id, library_id, reason)
                prepared: PreparedRun | None = None
            else:
                prepared = candidate
                if check_manifest is not None and prepared.batches:
                    check_manifest(prepared)
                record = store._register_prepared(db, prepared, library_id, _VERSION_NAME)
                inherit(store, db, run_id, base_run_id)
            db.execute(
                "INSERT INTO run_derivations(run_id,library_id,operation,base_run_id,action_key,origin_run_id,"
                "fingerprint,inherited_count,new_count,selection,details) VALUES(?,?,'withdraw_source',?,?,?,?,?,0,'[]',?)",
                (run_id, library_id, base_run_id, action_key, run_id, fingerprint, len(documents) - 1,
                 json_bytes(details).decode()),
            )
            return record, prepared
    except (OSError, sqlite3.Error, ValueError) as error:
        raise BuildError(500, "STORAGE_ERROR", "撤回登记写入失败，请读取任务列表核实状态。") from error


def _fail_preparation(
    store: KnowledgeStore, db: sqlite3.Connection, run_id: str, library_id: str, reason: str,
) -> RunRecord:
    created = now()
    failures = [{"phase": "准备资料", "batch": None, "reason": reason}]
    db.execute(
        "INSERT INTO runs(run_id,status,created_at,finished_at,version_name,failures_json) VALUES (?,'failed',?,?,?,?)",
        (run_id, created, created, _VERSION_NAME, json.dumps(failures, ensure_ascii=False)),
    )
    db.execute("INSERT INTO library_run_membership VALUES (?,?)", (run_id, library_id))
    record = store.find_run(db, run_id)
    root = store.path(run_id)
    _write(root, "selection.json", json_bytes([]))  # 受理时未取得可核实的候选清单。
    _write(root, "events.jsonl", _new_event(record, 1, reason))
    _write(root, "report.json", json_bytes({
        "expected": 0, "covered": 0, "failures": [reason], "checks": [], "issues": [],
    }))
    return record


def _verify_inputs(
    sources: SourceManifest, batches: bytes, base: DerivedBase, details: dict[str, Any],
) -> tuple[UncheckedRange, ...]:
    retired_doc = details["doc_id"]
    docs = {doc.doc_id for doc in base.manifest.documents}
    if retired_doc not in docs or sources.documents != tuple(
        doc for doc in base.manifest.documents if doc.doc_id != retired_doc
    ):
        raise ValueError("撤回的存续原件或引证登记与基础版不一致。")
    current, mounted = read_batches(batches, sources.run_id)
    dispatched = (*details["affected_doc_ids"], *details["late_doc_ids"])
    base_parts = {part.fragment_id: part for batch in base.batches for part in batch.fragments
                  if part.doc_id != retired_doc}
    current_docs = {part.doc_id for batch in current for part in batch.fragments}
    mounted_docs = {part.doc_id for batch in mounted for part in batch.fragments}
    combined = (*current, *mounted)
    pieces = [part for batch in combined for part in batch.fragments]
    if (not pieces or len(base_parts) != len(pieces)
            or {part.fragment_id: part for part in pieces} != base_parts
            or any(not batch.fragments for batch in combined)
            or len({batch.batch_id for batch in combined}) != len(combined)
            or len(set(dispatched)) != len(dispatched) or set(dispatched) != current_docs
            or mounted_docs != docs - current_docs - {retired_doc}):
        raise ValueError("撤回的实际执行与继承分片登记不一致。")

    inherited = {part.fragment_id: batch.batch_id for batch in mounted for part in batch.fragments}
    return tuple(
        UncheckedRange(part.doc_id, part.name, inherited[part.fragment_id], part.fragment_id, part.start, part.end)
        for part in base.unchecked if part.fragment_id in inherited
    )



def _verify_page_scope(candidate: PageManifest, details: dict[str, Any]) -> None:
    if not any(page.evidence for page in candidate.pages
               if page.path not in _SYSTEM and not page.path.startswith("wiki/open_questions/")):
        raise BuildError(409, "STATE_CHANGED", "撤回后没有可查证的业务内容，当前版本未切换。")
    present = {page.page_id for page in candidate.pages}
    if present.intersection(details["retired_page_ids"]):
        raise BuildError(409, "STATE_CHANGED", "候选中仍有应随原件退出的页面。")
    if not set(details["rebuild_page_ids"]) <= present:
        raise BuildError(409, "STATE_CHANGED", "有共享页未完成重写，当前版本未切换。")


def verify_model_withdrawal(
    store: KnowledgeStore, db: sqlite3.Connection, sources: SourceManifest, batches: bytes,
    proof: ReleaseEvidence, details: dict[str, Any],
) -> tuple[UncheckedRange, ...]:
    base = store.derived_base(db, details["base_run_id"])
    inherited = _verify_inputs(sources, batches, base, details)
    root = store.path(sources.run_id)
    result = verify_withdrawal_release(root, sources, batches, proof, inherited)
    candidate = PageManifest.model_validate_json(read_verified(root, "pages.json", proof.digests["pages.json"]))
    _verify_page_scope(candidate, details)

    rebuild = set(details["rebuild_page_ids"])
    if rebuild:
        previous = heads(db, base.run_id)
        observed = heads(db, sources.run_id)
        for page in candidate.pages:
            if page.page_id not in rebuild:
                continue
            before, after = previous.get(page.page_id), observed.get(page.page_id)
            chain = ancestry(db, after) if after else []
            if (not before or not after or after["sha256"] != proof.digests[page.path]
                    or not any(row["revision_id"] == before["revision_id"] for row in chain)
                    or not any(row["run_id"] == sources.run_id and row["actor"] == "model" and row["sha256"]
                               for row in chain)):
                raise BuildError(409, "STATE_CHANGED", "共享页缺少本轮重写及父修订记录，当前版本未切换。")
    return (*inherited, *result)


def record_model_seed(store: KnowledgeStore, db: sqlite3.Connection, run: PreparedRun) -> None:
    """登记本地清理实际改动的页；暂不覆盖已从工作副本移出的历史页头。"""
    base = run.derived_base
    if base is None:
        raise ValueError("撤回缺少候选页面底稿。")
    _, pages = published(store, db, base.run_id)
    links, splits = dict(base.page_links), dict(base.page_splits)
    for page in base.pages:
        key = page.info.id
        entry, _ = pages[key]
        parsed = snapshot_entry(page)
        entry = entry.model_copy(update={
            "links": links.get(key, ()), "split_pages": splits.get(key, ()),
            "evidence": parsed.evidence, "source_doc_id": parsed.source_doc_id,
        })
        pages[key] = entry, snapshot_bytes(page).decode("utf-8")
    reconcile(store, db, run.run_id, pages, "撤回候选准备")


def publish_local_withdrawal(store: KnowledgeStore, run: PreparedRun) -> RunRecord:
    """从原基版生成无模型候选，只在读回、证据和历史通过后登记终态。"""
    from ..application.withdrawal import maintained_pages

    root = store.path(run.run_id)
    with store.transaction() as db:
        state = store.find_run(db, run.run_id)
        details = store.derivation(run.run_id)
        if (state.status != "running" or state.cancel_requested or details is None
                or details["operation"] != "withdraw_source" or run.withdrawal is None
                or run.batches or details["affected_doc_ids"] or details["late_doc_ids"]):
            raise BuildError(409, "STATE_CHANGED", "本次撤回不能作为本地维护发布。")
        try:
            base = store.derived_base(db, details["base_run_id"])
            sources, _ = store._sources(db, run.run_id)
            batch_sha = db.execute("SELECT batches_sha256 FROM run_packages WHERE run_id=?", (run.run_id,)).fetchone()[0]
            inherited = _verify_inputs(sources, read_verified(root, "batches.json", batch_sha), base, details)
            before, original = published(store, db, base.run_id)
            pages = maintained_pages(base, run.withdrawal, original)
            candidate = before.model_copy(update={
                "run_id": run.run_id, "pages": tuple(entry for entry, _ in pages.values()), "stable_link_ids": True,
            })
            _verify_page_scope(candidate, details)
            data = json_bytes(candidate.model_dump(mode="json", exclude_unset=True))
            checksums: dict[str, str] = {}
            for entry, content in pages.values():
                raw = content.encode()
                _write(root, entry.path, raw)
                checksums[entry.path] = digest(raw)
            validate_pages(root, sources, data, checksums, publishing=True)
            if run.derived_base is None:
                raise ValueError("撤回候选缺少已核实的存续关系。")
            issues = {item.id: item for item in run.derived_base.issues}
            report = json_bytes({
                "expected": 0, "covered": 0, "issues": list(issue_summaries(issues, frozenset(issues))),
                "failures": [],
                "checks": ["本地维护已复核目录、链接、存续原件和引证。本轮未派发提取、核查或模型整理。"],
                "withdrawal": {"inherited_unchecked": [asdict(part) for part in inherited]},
            })
            for relative, raw in (("pages.json", data), ("report.json", report)):
                _write(root, relative, raw)
                checksums[relative] = digest(raw)
                read_verified(root, relative, checksums[relative])
            db.executemany(
                "INSERT INTO published_files VALUES (?,?,?)",
                ((run.run_id, relative, sha) for relative, sha in checksums.items()),
            )
            reconcile(store, db, run.run_id, pages, _VERSION_NAME)
            db.execute("UPDATE runs SET status='ready',phase=NULL,finished_at=? WHERE run_id=?", (now(), run.run_id))
            store._register_keys(db, run.run_id)
            record = replace(store.find_run(db, run.run_id), unchecked=inherited)
        except (TypeError, ValueError, KeyError) as error:
            raise BuildError(409, "STATE_CHANGED", "撤回候选未通过本地发布复验，当前版本未切换。") from error

    store._unchecked[run.run_id] = inherited
    return record
