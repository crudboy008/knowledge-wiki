"""候选操作的本机提交凭据。由调用方在知识库事务内串行执行。"""

import json
import sqlite3
from dataclasses import dataclass
from hashlib import sha256
from typing import Any

from . import retry_ledger
from .library_repository import require_active_run, run_library
from .request_journal import _running, active_source, denied


@dataclass(frozen=True)
class CandidateState:
    entries: dict[str, str]  # 仅已生效的页和问题，值为带修订号的完整快照。
    receipt: str  # 最近一次已生效凭据，尚未提交时为空串。
    pending: str | None  # 中断的末组编号，已全部提交时为空。
    historical: str | None = None  # 仅定位由读取凭据绑定的已提交历史快照。


def _candidate_source(db: sqlite3.Connection, task: str) -> str:
    route = retry_ledger.protocol(db, task)
    if route is None:
        return active_source(db, task)
    require_active_run(db, task)
    if route["version"] != retry_ledger.PROTOCOL or not db.execute(
        "SELECT 1 FROM run_packages WHERE run_id=? AND confirmed_at IS NOT NULL", (task,),
    ).fetchone():
        raise denied()
    return run_library(db, task)


def _candidate_running(db: sqlite3.Connection, task: str) -> str:
    route = retry_ledger.protocol(db, task)
    if route is None:
        return _running(db, task)
    retry_ledger._running(db, task)
    return run_library(db, task)


def _encode(data: object) -> str:
    return json.dumps(data, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False)


def _digest(text: str) -> str:
    return sha256(text.encode()).hexdigest()


def _head(db: sqlite3.Connection, task: str) -> tuple[str, dict[str, str]]:
    row = db.execute("SELECT receipt,versions FROM candidate_heads WHERE run_id=?", (task,)).fetchone()
    return (row[0], json.loads(row[1])) if row else ("", {})


def _advance(versions: dict[str, str], data: dict[str, Any]) -> None:
    old, new = data["before"], data["after"]
    if (old == {} and new == {} and data.get("agent") == "organizer" and data.get("operation") == "整理交付"
            and isinstance(data.get("moves"), dict) and versions):
        return  # 无正文改动的交付点也须进入同一条凭据链。
    if not isinstance(old, dict) or not isinstance(new, dict) or not (old or new):
        raise denied()
    for key in old.keys() | new.keys():
        if versions.get(key) != (_digest(old[key]) if key in old else None):
            raise denied()
        if key in new:
            versions[key] = _digest(new[key])
        else:
            del versions[key]


def _receipt(task: str, ordinal: int, parent: str, payload: str) -> str:
    return _digest(_encode([task, ordinal, parent, payload]))


def begin_group(db: sqlite3.Connection, task: str, data: dict[str, Any]) -> None:
    _candidate_running(db, task)
    parent, versions = _head(db, task)
    last = db.execute("SELECT ordinal,receipt,committed FROM candidate_groups WHERE run_id=? "
                      "ORDER BY ordinal DESC LIMIT 1", (task,)).fetchone()
    if last and (not last[2] or last[1] != parent) or not last and parent:
        raise denied()
    _advance(versions, data)
    ordinal = last[0] + 1 if last else 1
    payload = _encode(data)
    db.execute("INSERT INTO candidate_groups(run_id,ordinal,group_id,payload,receipt) VALUES(?,?,?,?,?)",
               (task, ordinal, data["group_id"], payload, _receipt(task, ordinal, parent, payload)))


def finish_group(db: sqlite3.Connection, task: str, key: str) -> None:
    _candidate_running(db, task)
    parent, versions = _head(db, task)
    row = db.execute("SELECT ordinal,payload,receipt FROM candidate_groups WHERE run_id=? AND group_id=? "
                     "AND committed=0", (task, key)).fetchone()
    if not row or row[2] != _receipt(task, row[0], parent, row[1]):
        raise denied()
    data = json.loads(row[1])
    if data["group_id"] != key:
        raise denied()
    _advance(versions, data)
    db.execute("UPDATE candidate_groups SET committed=1 WHERE run_id=? AND group_id=?", (task, key))
    db.execute("INSERT INTO candidate_heads VALUES(?,?,?) ON CONFLICT(run_id) DO UPDATE SET "
               "receipt=excluded.receipt,versions=excluded.versions", (task, row[2], _encode(versions)))


def replay(
    db: sqlite3.Connection, task: str, *, history: tuple[str, str] | None = None,
) -> CandidateState:
    """串行复核全部前态和提交链。未提交尾组保留定位，不改旧候选。"""
    _candidate_source(db, task)
    parent = ""
    pending = historical = None
    entries: dict[str, str] = {}
    versions: dict[str, str] = {}
    rows = db.execute("SELECT * FROM candidate_groups WHERE run_id=? ORDER BY ordinal", (task,))
    for index, row in enumerate(rows, 1):
        if pending or index != row["ordinal"] or row["receipt"] != _receipt(task, index, parent, row["payload"]):
            raise denied()
        data = json.loads(row["payload"])
        if row["group_id"] != data["group_id"]:
            raise denied()
        if not row["committed"]:
            pending = row["group_id"]
            _advance(versions.copy(), data)
            continue
        _advance(versions, data)
        for key in data["before"]:
            entries.pop(key, None)
        entries.update(data["after"])
        if history is not None:
            key, expected = history
            value = data["after"].get(key)
            if value is not None and _digest(value) == expected:
                historical = value
        parent = row["receipt"]
    if (parent, versions) != _head(db, task):
        raise denied()
    return CandidateState(entries, parent, pending, historical)


def verify_candidate(db: sqlite3.Connection, task: str, digests: dict[str, str]) -> None:
    """发布时将实际复验文件与同段最后提交比对。兼容不使用候选工具的旧引擎。"""
    from ..domain.materials import digest
    from ..runtime.knowledge_pages import candidate_bytes
    from ..runtime.operation_journal import unpack
    from ..runtime.protocol import RuntimeFailure

    from .operation_receipts import verified_tools

    verified_tools(db, task)
    state = replay(db, task)
    if state.pending:
        raise denied()
    if not state.receipt:
        return
    try:
        pages, _, _, _ = unpack(state.entries)
        files = candidate_bytes(pages)
        expected = {f"wiki/{path.as_posix()}": digest(content) for path, content in files.items()}
        if len(files) != len(pages) or expected != {k: v for k, v in digests.items() if k.startswith("wiki/")}:
            raise denied()
    except RuntimeFailure:
        raise denied() from None


def submitted(db: sqlite3.Connection, task: str) -> CandidateState | None:
    """识别本段已落盘的逐题处置，旧档不可仅凭正文推定已解。"""
    state = replay(db, task)
    if state.pending:
        raise denied()
    if db.execute("SELECT 1 FROM candidate_groups WHERE run_id=? AND committed=1 "
                  "AND json_extract(payload,'$.operation')='解疑处置生效' LIMIT 1", (task,)).fetchone():
        return state
    return None


def save_review(db: sqlite3.Connection, task: str, data: dict[str, Any]) -> None:
    _candidate_running(db, task)
    batch, attempt = data["batch"], data["attempt"]
    parent = _head(db, task)[0]
    if not parent or data.get("agent") != "analyzer" or not batch or attempt not in (1, 2):
        raise denied()
    payload = _encode(data["proof"])
    receipt = _digest(_encode([task, batch, attempt, parent, payload]))
    db.execute("INSERT INTO review_proofs VALUES(?,?,?,?,?,?)", (task, batch, attempt, parent, payload, receipt))


def load_reviews(db: sqlite3.Connection, task: str) -> dict[tuple[str, int], dict[str, Any]]:
    """调用方已复核提交链。只有图确认成功且原件和逐行依赖仍有效的批次可以使用。"""
    _candidate_source(db, task)
    result = {}
    parents = {r[0] for r in db.execute("SELECT receipt FROM candidate_groups WHERE run_id=? AND committed=1", (task,))}
    for row in db.execute("SELECT * FROM review_proofs WHERE run_id=?", (task,)):
        batch, attempt, parent, payload = row["batch_id"], row["attempt"], row["parent"], row["payload"]
        if parent not in parents or row["receipt"] != _digest(_encode([task, batch, attempt, parent, payload])):
            raise denied()
        result[batch, attempt] = json.loads(payload)
    return result
