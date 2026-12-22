"""知识页人工维护。只复制已登记的原件及有据页面，不派模型，不借用旧批次充当执行。"""
import json
import sqlite3
from dataclasses import asdict
import re
from typing import Any
from uuid import uuid4

from ..domain.materials import BuildError, digest
from .knowledge_store import KnowledgeStore, _new_event, now
from .library_repository import require_active_library, run_library
from .maintenance import previous_action, require_maintenance_base
from .material_files import _write, json_bytes, read_verified, report_unchecked, SourceManifest
from .page_history import Pages, ancestry, describe, ensure_baseline, heads, inherit, published, read_revision, reconcile
from .page_manifest import PageEntry, PageManifest, validate_pages


def require_version(store: KnowledgeStore, db: sqlite3.Connection, library: str, run_id: str) -> None:
    require_active_library(db, library)
    if run_library(db, run_id) != library:
        raise BuildError(404, "NOT_FOUND", "找不到该库的版本。")
    store.published_sources(db, run_id)


def list_pages(store: KnowledgeStore, library: str, run_id: str, deleted: bool) -> list[dict[str, Any]]:
    with store.transaction() as db:
        require_version(store, db, library, run_id)
        ensure_baseline(store, db, run_id)
        return [describe(r) for r in heads(db, run_id).values() if deleted or r["sha256"] is not None]


def history(store: KnowledgeStore, library: str, run_id: str, page: str, revision: str | None = None) -> Any:
    with store.transaction() as db:
        require_version(store, db, library, run_id)
        ensure_baseline(store, db, run_id)
        current = heads(db, run_id).get(page)
        if current is None:
            raise BuildError(404, "NOT_FOUND", "此版没有该知识页。")
        rows = ancestry(db, current)
        if revision is None:
            return [describe(r) for r in rows]
        for row in rows:
            if row["revision_id"] == revision:
                entry, content = read_revision(store, row)
                return {**describe(row), "content": content, "evidence": entry.model_dump(mode="json")["evidence"]}
        raise BuildError(404, "NOT_FOUND", "找不到该页的历史修订。")


def _restore_manifest(store: KnowledgeStore, db: sqlite3.Connection, revision: sqlite3.Row,
                      entry: PageEntry) -> PageManifest | None:
    """只使用与所选已发布修订对应的历史清单解释当时的裸名链接。"""
    run = revision["run_id"]
    recorded = db.execute(
        "SELECT v.revision_id,f.sha256 FROM version_pages v LEFT JOIN published_files f "
        "ON v.run_id=f.run_id AND f.relative_path='pages.json' WHERE v.run_id=? AND v.page_id=?",
        (run, revision["page_id"]),
    ).fetchone()
    if recorded is None or recorded["revision_id"] != revision["revision_id"]:
        return None  # 同轮中间稿没有对应该时点的发布清单。
    try:
        if recorded["sha256"] is not None:
            manifest = PageManifest.model_validate_json(read_verified(store.path(run), "pages.json", recorded["sha256"]))
            if manifest.run_id == run and entry in manifest.pages:
                return manifest
    except (OSError, ValueError) as exc:
        raise BuildError(500, "STORAGE_ERROR", "所选修订的历史页面清单无法通过本地校验。") from exc
    raise BuildError(500, "STORAGE_ERROR", "所选修订的历史页面清单无法通过本地校验。")


def clone_sources(store: KnowledgeStore, db: sqlite3.Connection, run: str, base: str,
                  manifest: SourceManifest) -> SourceManifest:
    before, root = store.path(base), store.path(run)
    for doc in manifest.documents:
        for part in (doc.snapshot, doc.zh, doc.en, doc.original):
            if part:
                _write(root, part.path, read_verified(before, part.path, part.sha256))
    new = manifest.model_copy(update={"run_id": run})
    sources = json_bytes(new.model_dump(mode="json"))
    old_hash = db.execute("SELECT batches_sha256 FROM run_packages WHERE run_id=?", (base,)).fetchone()[0]
    batches = json.loads(read_verified(before, "batches.json", old_hash))
    inherited = [*batches.get("inherited_batches", []), *batches["batches"]]
    payload = json_bytes({"run_id": run, "batches": [], "inherited_batches": inherited})
    _write(root, "sources.json", sources)
    _write(root, "batches.json", payload)
    db.execute("INSERT INTO run_packages(run_id,confirmed_at,destination,sources_sha256,batches_sha256) VALUES (?,?,?,?,?)", (run, now(), "人工维护，无外发", digest(sources), digest(payload)))
    db.execute("INSERT INTO documents SELECT ?,doc_id,display_name,source_date,sha256 FROM documents WHERE run_id=?",
               (run, base))
    db.execute("INSERT INTO citations SELECT ?,cid,doc_id,line_start,line_end,original_location,as_of "
               "FROM citations WHERE run_id=?", (run, base))
    return new


def publish_pages(store: KnowledgeStore, db: sqlite3.Connection, run: str, base: str,
                  sources: SourceManifest, manifest: PageManifest, pages: Pages,
                  action: str, target: str, restore: str | None) -> None:
    root = store.path(run)
    candidate = manifest.model_copy(update={
        "run_id": run, "pages": tuple(entry for entry, _ in pages.values()), "stable_link_ids": True,
    })
    body = json_bytes(candidate.model_dump(mode="json", exclude_none=False, exclude_unset=True))
    checksums: dict[str, str] = {}
    for entry, text in pages.values():
        _write(root, entry.path, text.encode())
        checksums[entry.path] = digest(text.encode())
    validate_pages(root, sources, body, checksums, publishing=True)
    old_hash = db.execute("SELECT sha256 FROM published_files WHERE run_id=? AND relative_path='report.json'",
                          (base,)).fetchone()[0]
    old = json.loads(read_verified(store.path(base), "report.json", old_hash))
    unchecked = [asdict(item) for item in report_unchecked(old)]
    issues = list(old.get("issues", []))
    if action == "delete":
        for entry, text in pages.values():
            if entry.category != "构建疑问":
                continue
            for section in re.split(r"(?m)(?=^## )", text):
                issue = re.search(r"(?m)^- 疑问编号：(\S+)", section)
                reason = re.search(r"(?m)^- 待复核：([^\r\n]+)", section)
                if issue and reason and f"- 原知识页回链（失效）：{target}" in section:
                    for index, label in enumerate(issues):
                        if label.startswith(f"已解决 · {issue[1]} · "):
                            issues[index] = f"待复核 · {issue[1]} · {section.splitlines()[0][3:]} · {reason[1]}"
    report = {"expected": 0, "covered": 0, "failures": [], "issues": issues,
              "checks": ["人工修订，未发起提取或核查。未核范围继承自基础版。"], "unchecked": unchecked}
    for file, raw in (("pages.json", body), ("report.json", json_bytes(report))):
        _write(root, file, raw)
        checksums[file] = digest(raw)
    db.executemany("INSERT INTO published_files VALUES (?,?,?)", ((run, k, v) for k, v in checksums.items()))
    reconcile(store, db, run, pages, action, target, restore)
    db.execute("UPDATE runs SET status='ready',finished_at=? WHERE run_id=?", (now(), run))
    store.published_sources(db, run)
    store._register_keys(db, run)
    _write(root, "events.jsonl", _new_event(store.find_run(db, run), 1, "人工修订已登记，等待启用。"))


def change_page(store: KnowledgeStore, library: str, page: str, key: str, data: dict[str, Any]) -> str:
    from ..application.page_edit import apply_edit

    action, base = data["action"], data["base_run_id"]
    fingerprint = digest(json.dumps([page, data], sort_keys=True).encode())
    with store.transaction() as db:
        require_active_library(db, library)
        previous = previous_action(db, library, "page_change", key, fingerprint)
        if previous:
            return previous
        require_maintenance_base(db, library, base)
        sources, _ = store.published_sources(db, base)
        manifest, pages = published(store, db, base)
        ensure_baseline(store, db, base)
        row = heads(db, base).get(page)
        if row is None:
            raise BuildError(404, "NOT_FOUND", "当前版中没有该知识页。")
        if row["revision_id"] != data["expected_revision_id"]:
            raise BuildError(409, "STATE_CHANGED", "页面已变化，请保留输入并对照最新版本。")
        restore = None
        restore_manifest = None
        if action == "restore":
            target = next((r for r in ancestry(db, row) if r["revision_id"] == data["revision_id"]), None)
            if not target or not target["sha256"]:
                raise BuildError(409, "STATE_CHANGED", "所选修订没有可恢复正文。")
            entry, content = read_revision(store, target)
            assert content is not None
            if entry.links:
                restore_manifest = _restore_manifest(store, db, target, entry)
            entry = entry.model_copy(update={"page_id": page})  # 仅沿已核实的父修订找回改名前的正文。
            if row["sha256"] is None:
                entry = entry.model_copy(update={"path": json.loads(row["entry"])["path"]})
            restore = (entry, content)
        result = apply_edit(pages, page, action, content=data.get("content"),
                            name=data.get("restore_name") or data.get("name"), restore=restore,
                            restore_manifest=restore_manifest, stable_link_ids=manifest.stable_link_ids)
        if result == pages:
            raise BuildError(409, "STATE_CHANGED", "内容没有变化。")
        if action == "edit" and result[page][0].category == "构建疑问":
            from .append_base import check_question_edit

            sha = db.execute("SELECT batches_sha256 FROM run_packages WHERE run_id=?", (base,)).fetchone()[0]
            # 旧页正文已在本次编辑快照中。只比对其他疑问标题下的编号，不重新核验旧页内容或原件。
            occupied = {identifier for key, (other, text) in pages.items()
                        if key != page and other.category == "构建疑问"
                        for identifier in re.findall(r"(?m)^## [^\r\n]*\r?\n- 疑问编号：([^\r\n]+)", text)}
            check_question_edit(*result[page], sources, read_verified(store.path(base), "batches.json", sha), occupied)
        run = "r-" + uuid4().hex
        db.execute("INSERT INTO runs(run_id,status,created_at,version_name) VALUES (?,'running',?,?)",
                   (run, now(), "知识页修订"))
        db.execute("INSERT INTO library_run_membership VALUES (?,?)", (run, library))
        db.execute("INSERT INTO run_derivations(run_id,library_id,operation,base_run_id,action_key,origin_run_id,fingerprint,"
                   "inherited_count,new_count,selection) VALUES(?,?,'page_change',?,?,?,?,?,0,'[]')",
                   (run, library, base, key, run, fingerprint, len(sources.documents)))
        inherit(store, db, run, base)
        store.path(run).mkdir(parents=True)
        copied = clone_sources(store, db, run, base, sources)
        publish_pages(store, db, run, base, copied, manifest, result, action, page, data.get("revision_id"))
        return run
