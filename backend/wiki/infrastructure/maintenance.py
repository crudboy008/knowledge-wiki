"""追加候选的资料归属、历史比较和启用约束。"""

import json
import sqlite3
from dataclasses import asdict
from typing import TYPE_CHECKING

from ..domain.materials import BuildError, PreparedRun, SourceInput
from .append_base import DerivedBase, read_batches, read_documents
from .library_repository import require_active_run, run_library
from .material_files import SourceManifest, read_verified
from .page_manifest import PageEntry, validate_pages

if TYPE_CHECKING:
    from .knowledge_store import KnowledgeStore


def append_metadata(db: sqlite3.Connection, run_id: str) -> dict[str, object] | None:
    row = db.execute(
        "SELECT base_run_id,inherited_count,new_count FROM run_derivations WHERE run_id=? AND operation='append'", (run_id,),
    ).fetchone()
    return {"operation": "append", **dict(row)} if row else None


def derivation_metadata(db: sqlite3.Connection, run_id: str) -> dict[str, object] | None:
    row = db.execute(
        "SELECT operation,base_run_id,inherited_count,new_count,details FROM run_derivations WHERE run_id=?", (run_id,),
    ).fetchone()
    if row is None:
        return None
    metadata = dict(row)
    details = metadata.pop("details")
    if row["operation"] == "withdraw_source":
        metadata.update(json.loads(details))
    return metadata


def previous_action(db: sqlite3.Connection, library_id: str, operation: str, key: str, fingerprint: str) -> str | None:
    if not key.strip():
        raise BuildError(422, "INVALID_INPUT", "请提供本次操作编号。")
    row = db.execute("SELECT run_id,operation,fingerprint FROM run_derivations WHERE library_id=? AND action_key=?",
                     (library_id, key)).fetchone()
    if row is None:
        return None
    if row["operation"] != operation or row["fingerprint"] != fingerprint:
        raise BuildError(409, "KEY_CONFLICT", "该动作去重键已用于不同内容。")
    return str(row["run_id"])


def require_base(db: sqlite3.Connection, library_id: str, base_run_id: str) -> None:
    row = db.execute("SELECT current_run_id FROM libraries WHERE library_id=?", (library_id,)).fetchone()
    if row is None or row[0] != base_run_id or run_library(db, base_run_id) != library_id:
        raise BuildError(409, "STATE_CHANGED", "当前版本已变化，请刷新并重新选择追加资料。")
    require_chat_version(db, base_run_id)


def require_maintenance_base(db: sqlite3.Connection, library_id: str, base_run_id: str) -> None:
    require_base(db, library_id, base_run_id)
    if db.execute("SELECT 1 FROM runs WHERE status IN ('queued','running')").fetchone():
        raise BuildError(409, "BUSY", "已有构建占用执行名额。")


def require_chat_version(db: sqlite3.Connection, run_id: str) -> None:
    require_active_run(db, run_id)
    row = db.execute("SELECT disposition FROM run_derivations WHERE run_id=?", (run_id,)).fetchone()
    if row is not None and row[0] != "enabled":
        raise BuildError(409, "RUN_NOT_READY", "该候选版本未启用，不能用于问答。")


def require_derivation_inputs(
    db: sqlite3.Connection, manifest: SourceManifest, data: bytes, base: DerivedBase, *, source_id: str | None = None,
) -> None:
    row = db.execute("SELECT * FROM run_derivations WHERE run_id=?", (source_id or manifest.run_id,)).fetchone()
    origin = db.execute("SELECT * FROM run_derivations WHERE run_id=?", (row["origin_run_id"],)).fetchone()
    fixed = ("library_id", "base_run_id", "origin_run_id", "inherited_count", "new_count", "selection")
    if (origin is None or any(row[key] != origin[key] for key in fixed)
            or row["base_run_id"] != base.run_id or row["library_id"] != run_library(db, manifest.run_id)):
        raise ValueError("派生任务的原始登记与基版不一致。")
    old = manifest.documents[:row["inherited_count"]]
    new = manifest.documents[row["inherited_count"]:]
    selection = [[doc.doc_id, doc.name, doc.snapshot.sha256] for doc in new]
    current, inherited = read_batches(data, manifest.run_id)
    new_ids = {doc.doc_id for doc in new}
    old_ids = {doc.doc_id for doc in old}
    mounted = (*inherited, *current)
    batch_ids = [batch.batch_id for batch in mounted]
    fragment_ids = [part.fragment_id for batch in mounted for part in batch.fragments]
    if (old != base.manifest.documents or len(new) != row["new_count"] or selection != json.loads(row["selection"])
            or not new_ids or len(new_ids) != len(new) or old_ids & new_ids or inherited != base.batches
            or {part.doc_id for batch in current for part in batch.fragments} != new_ids
            or len(set(batch_ids)) != len(batch_ids) or len(set(fragment_ids)) != len(fragment_ids)):
        raise ValueError("已确认的新增原件或执行清单与原登记不一致。")


def restore_append(store: "KnowledgeStore", db: sqlite3.Connection, library: str, source: str, target: str,
                   manifest: SourceManifest, sources: tuple[SourceInput, ...]) -> PreparedRun | None:
    row = db.execute("SELECT * FROM run_derivations WHERE run_id=?", (source,)).fetchone()
    if row is None:
        return None
    if row["library_id"] != library or row["disposition"] != "candidate":
        raise ValueError("原追加任务登记不一致。")
    require_base(db, library, row["base_run_id"])
    base = store.derived_base(db, row["base_run_id"])
    registered = db.execute("SELECT batches_sha256 FROM run_packages WHERE run_id=?", (source,)).fetchone()[0]
    root = store.path(source)
    batch_data = read_verified(root, "batches.json", registered)
    require_derivation_inputs(db, manifest, batch_data, base)
    current, inherited = read_batches(batch_data, source)
    return PreparedRun(target, read_documents(root, manifest, sources), current,
                       derived_base=base, inherited_batches=inherited)


def copy_derivation(db: sqlite3.Connection, source: str, target: str, action: str, fingerprint: str) -> None:
    db.execute(
        "INSERT INTO run_derivations(run_id,library_id,base_run_id,origin_run_id,action_key,"
        "fingerprint,inherited_count,new_count,selection) "
        "SELECT ?,library_id,base_run_id,origin_run_id,?,?,inherited_count,new_count,selection "
        "FROM run_derivations WHERE run_id=?",
        (target, "resume:" + action, fingerprint, source),
    )


def activate(store: "KnowledgeStore", db: sqlite3.Connection, library_id: str,
             target: str, current: str | None, *, expected: bool, confirm_unresolved: bool = False) -> None:
    row = db.execute("SELECT base_run_id,disposition,details FROM run_derivations WHERE run_id=?", (target,)).fetchone()
    if row is None or row["disposition"] == "enabled":
        return
    if row["disposition"] != "candidate" or current != row["base_run_id"] or not expected:
        raise BuildError(409, "STATE_CHANGED", "候选已放弃、当前版发生变化或切换前未确认所见版本。")
    if json.loads(row["details"]).get("unresolved") and not confirm_unresolved:
        raise BuildError(409, "STATE_CHANGED", "请确认当前候选列出的存疑范围。")
    store.published_sources(db, target)
    db.execute("UPDATE run_derivations SET disposition='enabled' WHERE run_id=? AND library_id=?", (target, library_id))


def _published(store: "KnowledgeStore", db: sqlite3.Connection, run_id: str
               ) -> tuple[set[str], dict[str, tuple[PageEntry, str]]]:
    manifest, _ = store.published_sources(db, run_id)
    digests = dict(db.execute("SELECT relative_path,sha256 FROM published_files WHERE run_id=?", (run_id,)))
    root = store.path(run_id)
    content = read_verified(root, "pages.json", digests["pages.json"])
    pages = validate_pages(root, manifest, content, {k: v for k, v in digests.items() if k.startswith("wiki/")})
    return ({doc.doc_id for doc in manifest.documents},
            {page.page_id: (page, digests[page.path]) for page in pages.pages})


def preview(store: "KnowledgeStore", run_id: str) -> dict[str, object]:
    with store.transaction() as db:
        require_active_run(db, run_id)
        library = run_library(db, run_id)
        current = db.execute("SELECT current_run_id FROM libraries WHERE library_id=?", (library,)).fetchone()[0]
        meta = db.execute("SELECT base_run_id,disposition,operation,details FROM run_derivations WHERE run_id=?", (run_id,)).fetchone()
        base = meta["base_run_id"] if meta else None
        after_docs, after = _published(store, db, run_id)
        before_docs, before = _published(store, db, base) if base else (set(), {})
        state = "current" if current == run_id else "historical"
        if meta and meta["disposition"] != "enabled":
            state = meta["disposition"]
        common = before.keys() & after.keys()
        details = json.loads(meta["details"]) if meta else {}
        return {
            "run_id": run_id, "library_id": library, "base_run_id": base, "status": state,
            "operation": meta["operation"] if meta else "build",
            **{key: details[key] for key in ("doc_id", "affected_doc_ids", "late_doc_ids") if key in details},
            "added_doc_ids": sorted(after_docs - before_docs), "removed_doc_ids": sorted(before_docs - after_docs),
            "retired_page_ids": sorted(before.keys() - after.keys()), "added_page_ids": sorted(after.keys() - before.keys()),
            "changed_page_ids": sorted(key for key in common if after[key] != before[key]),
            "citation_changed_page_ids": sorted(key for key in common if after[key][0].evidence != before[key][0].evidence),
            "rebuild_page_ids": details.get("rebuild_page_ids", []), "unresolved": details.get("unresolved", []),
            "unchecked": [asdict(item) for item in store.find_run(db, run_id).unchecked],
        }


def discard(store: "KnowledgeStore", run_id: str, action_key: str) -> None:
    with store.transaction() as db:
        require_active_run(db, run_id)
        row = db.execute(
            "SELECT disposition,discard_key FROM run_derivations JOIN wiki_versions USING(run_id) WHERE run_id=?",
            (run_id,),
        ).fetchone()
        if not row or row["disposition"] == "enabled":
            raise BuildError(409, "STATE_CHANGED", "只能放弃尚未启用的成功候选。")
        if row["disposition"] == "discarded" and row["discard_key"] != action_key:
            raise BuildError(409, "STATE_CHANGED", "此候选已经放弃。")
        db.execute("UPDATE run_derivations SET disposition='discarded',discard_key=? WHERE run_id=?",
                   (action_key, run_id))
