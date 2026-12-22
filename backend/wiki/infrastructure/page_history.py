"""同一版以页号定位，跨版本沿已登记的父修订追溯，不按标题拼接。"""
import json
import os
import sqlite3
from collections.abc import Mapping
from typing import Any
from uuid import uuid4

from ..domain.materials import BuildError, digest
from ..runtime.files import PageSnapshot
from ..runtime.knowledge_editor import CATEGORIES, link_page_id, links_for, path_for
from ..runtime.knowledge_pages import snapshot_bytes
from .knowledge_store import KnowledgeStore, now, unavailable
from .library_repository import run_library
from .material_files import read_verified
from .page_manifest import PageEntry, PageEvidence, PageManifest

Pages = dict[str, tuple[PageEntry, str]]
_MODEL_RENAME = "重命名与重定向"


def published(store: KnowledgeStore, db: sqlite3.Connection, run_id: str) -> tuple[PageManifest, Pages]:
    root = store.path(run_id)
    hashes = dict(db.execute("SELECT relative_path,sha256 FROM published_files WHERE run_id=?", (run_id,)))
    try:
        manifest = PageManifest.model_validate_json(read_verified(root, "pages.json", hashes["pages.json"]))
        if manifest.run_id != run_id:
            raise unavailable()
        return manifest, {p.page_id: (p, read_verified(root, p.path, hashes[p.path]).decode()) for p in manifest.pages}
    except (KeyError, ValueError, OSError) as exc:
        raise unavailable() from exc


def heads(db: sqlite3.Connection, run_id: str) -> dict[str, sqlite3.Row]:
    library = run_library(db, run_id)
    rows = db.execute(
        "SELECT p.*,v.page_id AS version_page_id,origin.library_id AS origin_library "
        "FROM version_pages v LEFT JOIN page_revisions p ON v.revision_id=p.revision_id "
        "LEFT JOIN library_run_index origin ON p.run_id=origin.run_id WHERE v.run_id=?", (run_id,),
    ).fetchall()
    result: dict[str, sqlite3.Row] = {}
    for row in rows:
        if row["page_id"] != row["version_page_id"] or row["library_id"] != library or row["origin_library"] != library:
            raise unavailable()
        result[row["page_id"]] = row
    return result


def read_revision(store: KnowledgeStore, row: sqlite3.Row) -> tuple[PageEntry, str | None]:
    entry = PageEntry.model_validate_json(row["entry"])
    if row["sha256"] is None:
        return entry, None
    try:
        data = read_verified(store.data_dir, f'revisions/{row["revision_id"]}.md', row["sha256"])
        return entry, data.decode()
    except (OSError, ValueError) as exc:
        raise BuildError(500, "STORAGE_ERROR", "所选历史修订的完整正文缺失或无法通过本地校验。") from exc


def describe(row: sqlite3.Row) -> dict[str, Any]:
    entry = PageEntry.model_validate_json(row["entry"])
    result = {k: row[k] for k in ("page_id", "revision_id", "parent_revision_id", "run_id", "action",
                                  "created_at", "actor", "restore_from")}
    return dict(result, title=entry.title, path=entry.path, deleted=row["sha256"] is None)


def ancestry(db: sqlite3.Connection, row: sqlite3.Row) -> list[sqlite3.Row]:
    chain = []
    seen = set()
    while row is not None:
        if row["revision_id"] in seen:
            raise unavailable()
        seen.add(row["revision_id"])
        chain.append(row)
        if row["parent_revision_id"] is None:
            break
        parent = db.execute("SELECT p.* FROM page_revisions p JOIN library_run_index origin "
                            "ON p.run_id=origin.run_id AND p.library_id=origin.library_id "
                            "WHERE p.library_id=? AND p.revision_id=?",
                            (row["library_id"], row["parent_revision_id"])).fetchone()
        if parent is None:
            raise unavailable()
        if parent["page_id"] != row["page_id"] and (row["actor"], row["action"]) != ("model", _MODEL_RENAME):
            raise unavailable()
        row = parent
    return chain


def save(store: KnowledgeStore, db: sqlite3.Connection, run_id: str, changes: Mapping[str, tuple[PageEntry, str | None]],
         actor: str, action: str, *, expected: dict[str, str | None], restored: str | None = None,
         target: str | None = None, call_id: str | None = None,
         renamed: Mapping[str, str] | None = None) -> None:
    """调用者持有写事务。文件先落地，只有事务提交后的页版本映射可见。"""
    library = run_library(db, run_id)
    current = heads(db, run_id)
    if not changes:
        return
    origins = renamed or {}
    if call_id:
        fp = digest(json.dumps([(k, origins.get(k), entry.model_dump(), body) for k, (entry, body) in sorted(changes.items())],
                               sort_keys=True).encode())
        saved = db.execute("SELECT fingerprint FROM revision_actions WHERE run_id=? AND action_key=?",
                           (run_id, call_id)).fetchone()
        if saved:
            if saved[0] != fp:
                raise BuildError(409, "STATE_CHANGED", "修改动作与上次内容不一致。")
            return
        db.execute("INSERT INTO revision_actions VALUES (?,?,?)", (run_id, call_id, fp))
    if actor != "baseline" and store.find_run(db, run_id).status != "running":
        raise BuildError(409, "STATE_CHANGED", "当前版本不可编辑。")
    if expected.keys() != changes.keys():
        raise BuildError(409, "STATE_CHANGED", "修改范围与预期修订不一致。")
    for key, rev in expected.items():
        origin = origins.get(key, key)
        if origin != key and (key in current or origin not in current):
            raise BuildError(409, "STATE_CHANGED", "改名来源已变化或目标已使用。")
        if (current[origin]["revision_id"] if origin in current else None) != rev:
            raise BuildError(409, "STATE_CHANGED", "页面已变化，请对照最新内容后再提交。")
        if rev and current[origin]["sha256"] is None and changes[key][1] is not None and action != "restore":
            raise BuildError(409, "STATE_CHANGED", "新页面须使用独立编号，已删除页面仅能通过历史恢复。")
    db.executemany("DELETE FROM version_pages WHERE run_id=? AND page_id=?",
                   ((run_id, prior) for prior in origins.values()))
    db.executemany("UPDATE version_pages SET path=NULL WHERE run_id=? AND page_id=?",
                   ((run_id, key) for key in changes))
    for key, (entry, body) in changes.items():
        revision = uuid4().hex
        parent = expected[key]
        sha = None
        if body is not None:
            directory = store.data_dir / "revisions"
            directory.mkdir(exist_ok=True)
            if directory.resolve() != directory:
                raise unavailable()
            raw = body.encode()
            sha = digest(raw)
            temp = directory / (revision + ".tmp")
            stream = temp.open("xb")
            try:
                with stream:
                    stream.write(raw)
                    stream.flush()
                    os.fsync(stream.fileno())
                os.link(temp, directory / (revision + ".md"))
            finally:
                temp.unlink()
            read_verified(store.data_dir, f"revisions/{revision}.md", sha)
        db.execute(
            "INSERT INTO page_revisions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            (revision, library, key, run_id, parent, restored if key == target else None,
             "system" if target and key != target else actor, action, now(), entry.model_dump_json(), sha),
        )
        try:
            db.execute("INSERT INTO version_pages VALUES (?,?,?,?) ON CONFLICT(run_id,page_id) DO UPDATE SET "
                       "revision_id=excluded.revision_id,path=excluded.path",
                       (run_id, key, revision, entry.path if body is not None else None))
        except sqlite3.IntegrityError as exc:
            raise BuildError(409, "STATE_CHANGED", "页面路径已被占用。") from exc


def ensure_baseline(store: KnowledgeStore, db: sqlite3.Connection, run_id: str) -> None:
    if db.execute("SELECT 1 FROM version_pages WHERE run_id=?", (run_id,)).fetchone():
        return
    store.published_sources(db, run_id)
    _, pages = published(store, db, run_id)
    save(store, db, run_id, pages, "baseline", "baseline", expected=dict.fromkeys(pages))


def inherit(store: KnowledgeStore, db: sqlite3.Connection, run_id: str, base: str) -> None:
    ensure_baseline(store, db, base)
    db.execute("INSERT INTO version_pages SELECT ?,page_id,revision_id,path FROM version_pages WHERE run_id=?",
               (run_id, base))


def reconcile(store: KnowledgeStore, db: sqlite3.Connection, run_id: str, pages: Pages,
              action: str, target: str | None = None, restored: str | None = None) -> None:
    old = heads(db, run_id)
    changes: dict[str, tuple[PageEntry, str | None]] = {}
    for key, row in old.items():
        entry = PageEntry.model_validate_json(row["entry"])
        if key not in pages:
            if row["sha256"]:
                changes[key] = (entry, None)
        elif pages[key][0] != entry or digest(pages[key][1].encode()) != row["sha256"]:
            changes[key] = pages[key]
    changes.update({k: v for k, v in pages.items() if k not in old})
    expected = {k: old[k]["revision_id"] if k in old else None for k in changes}
    save(store, db, run_id, changes, "human" if target else "system", action, expected=expected,
         target=target, restored=restored)


def snapshot_entry(page: PageSnapshot) -> PageEntry:
    info = page.info
    return PageEntry(page_id=info.id, path="wiki/" + path_for(info, page.source_doc_id).as_posix(),
                     source_doc_id=page.source_doc_id, category=CATEGORIES[info.category], title=info.title,
                     aliases=info.aliases, description=info.description,
                     links=tuple(dict.fromkeys(map(link_page_id, links_for(page.lines)))),
                     evidence=tuple(PageEvidence(cid=e.id, start=e.span.start, end=e.span.end) for e in page.evidence))


def model_write(store: KnowledgeStore, run_id: str,
                changes: Mapping[str, tuple[PageSnapshot | None, PageSnapshot | None]],
                operation: str, call_id: str | None) -> None:
    with store.transaction() as db:
        current = heads(db, run_id)
        expected: dict[str, str | None] = {}
        edits: dict[str, tuple[PageEntry, str | None]] = {}
        renamed: dict[str, str] = {}
        for key, (before, after) in changes.items():
            if before is None and after is None:
                continue
            if before is not None and before.info.id != key:
                if operation != _MODEL_RENAME or not after or after.renamed_from != before.info.id:
                    raise BuildError(409, "STATE_CHANGED", "改名缺少原入口。")
                renamed[key] = before.info.id
            row = current.get(renamed.get(key, key))
            expected[key] = row["revision_id"] if row else None
            version = after or before
            assert version is not None
            edits[key] = snapshot_entry(version), snapshot_bytes(after).decode() if after else None
        # 先处理已提交动作的回执重取。正常提交仍逐页比对写入前的完整正文。
        replay = call_id and db.execute("SELECT 1 FROM revision_actions WHERE run_id=? AND action_key=?",
                                        (run_id, call_id)).fetchone()
        if not replay:
            for key, (before, _) in changes.items():
                if key not in edits:
                    continue
                row = current.get(renamed.get(key, key))
                if before is not None:
                    if (not row or digest(snapshot_bytes(before)) != row["sha256"]
                            or snapshot_entry(before).path != PageEntry.model_validate_json(row["entry"]).path):
                        raise BuildError(409, "STATE_CHANGED", "工作副本已变化。")
                elif row is not None and row["sha256"] is not None:
                    # 撤回重写的工作副本不挂旧正文，但首笔写入仍须接在已登记的基版页头上。
                    derivation = store.derivation(run_id)
                    inherited = None
                    if derivation and derivation["operation"] == "withdraw_source" and key in derivation["rebuild_page_ids"]:
                        inherited = db.execute("SELECT revision_id FROM version_pages WHERE run_id=? AND page_id=?",
                                               (derivation["base_run_id"], key)).fetchone()
                    if not inherited or inherited["revision_id"] != row["revision_id"]:
                        raise BuildError(409, "STATE_CHANGED", "工作副本已变化。")
        save(store, db, run_id, edits, "model", operation, expected=expected, call_id=call_id, renamed=renamed)



def record_model_history(store: KnowledgeStore, db: sqlite3.Connection, run_id: str) -> None:
    """按发布事务已复核的候选回执重放页面历史。"""
    from ..runtime.operation_journal import unpack

    rows = db.execute("SELECT payload FROM candidate_groups WHERE run_id=? AND committed=1 ORDER BY ordinal", (run_id,))
    superseded: set[str] = set()
    for row in rows:
        group = json.loads(row["payload"])
        operation = group["operation"]
        before, _, _, _ = unpack({k: v for k, v in group["before"].items() if k.startswith("page:")})
        after, _, _, _ = unpack({k: v for k, v in group["after"].items() if k.startswith("page:")})
        current = heads(db, run_id)
        if operation == "装入已核实的基础版":
            initialized = {key: (snapshot_entry(page), snapshot_bytes(page).decode()) for key, page in after.items()}
            changes = {key: value for key, value in initialized.items()
                       if key not in current or current[key]["sha256"] != digest(value[1].encode())}
            save(store, db, run_id, changes, "system", operation,
                 expected={key: current[key]["revision_id"] if key in current else None for key in changes})
            continue
        renames = {key: page.renamed_from for key, page in after.items()
                   if operation == _MODEL_RENAME and page.renamed_from and key not in current}
        changes = {key: (snapshot_entry(page), snapshot_bytes(page).decode()) for key, page in after.items()}
        changes.update({key: (snapshot_entry(page), None) for key, page in before.items()
                        if key not in after and key not in superseded and key not in renames.values()})
        expected = {}
        for key in changes:
            origin = renames.get(key, key)
            current_head = current.get(origin)
            expected[key] = current_head["revision_id"] if current_head is not None else None
        save(store, db, run_id, changes, "model", operation, expected=expected, renamed=renames)
        superseded.update(renames.values())
