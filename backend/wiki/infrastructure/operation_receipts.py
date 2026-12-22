"""选定模型结果的工具回执，与候选提交使用同一知识库事务。"""

from __future__ import annotations

import json
import sqlite3
from typing import Any

from ..runtime.operation_journal import arguments_digest
from . import retry_ledger
from .candidate_journal import (
    _candidate_running, _candidate_source, _digest, _encode, _head, begin_group, finish_group, replay,
)
from .request_journal import denied

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS build_tool_receipts (
        round_id TEXT NOT NULL, position INTEGER NOT NULL CHECK(position > 0),
        request_key TEXT NOT NULL, library_id TEXT NOT NULL, run_id TEXT NOT NULL,
        name TEXT NOT NULL, arguments_digest TEXT NOT NULL,
        payload TEXT NOT NULL, receipt TEXT NOT NULL,
        PRIMARY KEY(round_id, position)
    )""",
    """CREATE TABLE IF NOT EXISTS build_tool_heads (
        round_id TEXT PRIMARY KEY, next_position INTEGER NOT NULL CHECK(next_position > 1),
        receipt TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS build_operation_keys (
        library_id TEXT NOT NULL, chain_id TEXT NOT NULL, identity TEXT NOT NULL,
        value TEXT NOT NULL, revision INTEGER NOT NULL CHECK(revision > 0),
        round_id TEXT NOT NULL, position INTEGER NOT NULL,
        PRIMARY KEY(library_id, chain_id, identity),
        FOREIGN KEY(round_id, position) REFERENCES build_tool_receipts(round_id, position)
    )""",
)


def _identity(db: sqlite3.Connection, run: str, data: dict[str, Any]) -> tuple[str, str]:
    library = _candidate_running(db, run)
    row = db.execute(
        "SELECT r.chain_id,a.reply,a.reply_digest FROM model_rounds r "
        "JOIN model_attempts a ON a.round_id=r.round_id AND a.request_key=r.selected_request "
        "AND a.state='selected' WHERE r.round_id=? AND r.active_task=? AND r.selected_request=?",
        (data["round_id"], run, data["request_key"]),
    ).fetchone()
    if not row or not row[0] or data["task_id"] != run:
        raise denied()
    position = data["position"]
    calls = retry_ledger._decode_reply(row["reply"], row["reply_digest"]).calls
    if type(position) is not int or not 1 <= position <= len(calls):
        raise denied()
    call = calls[position - 1]
    if call.name != data["tool"] or arguments_digest(call.arguments) != data["arguments_digest"]:
        raise denied()
    for statement in _SCHEMA:
        db.execute(statement)
    return library, str(row[0])


def _cursor(db: sqlite3.Connection, round_id: str) -> tuple[int, str]:
    row = db.execute("SELECT next_position,receipt FROM build_tool_heads WHERE round_id=?", (round_id,)).fetchone()
    return (row[0], row[1]) if row else (1, "")


def _stamp(
    identity: tuple[object, ...], payload: str, parent: str,
) -> str:
    return _digest(_encode([*identity, payload, parent]))


def _snapshot(db: sqlite3.Connection, data: dict[str, Any], library: str) -> dict[str, Any] | None:
    round_id, position = data["round_id"], data["position"]
    if type(position) is not int or position <= 0:
        raise denied()
    cursor, head = _cursor(db, round_id)
    if position > cursor:
        raise denied()
    row = db.execute("SELECT * FROM build_tool_receipts WHERE round_id=? AND position=?", (round_id, position)).fetchone()
    if row is None:
        if position != cursor:
            raise denied()
        return None
    if (position >= cursor or row["request_key"] != data["request_key"] or row["library_id"] != library
            or row["name"] != data["tool"] or row["arguments_digest"] != data["arguments_digest"]):
        raise denied()
    last = db.execute("SELECT receipt FROM build_tool_receipts WHERE round_id=? AND position=?", (round_id, cursor - 1))
    tail = last.fetchone()
    if not tail or tail[0] != head:
        raise denied()
    parent = db.execute("SELECT receipt FROM build_tool_receipts WHERE round_id=? AND position=?",
                        (round_id, position - 1)).fetchone()
    if position > 1 and not parent:
        raise denied()
    expected = _stamp(
        (round_id, position, row["request_key"], library, row["run_id"], row["name"], row["arguments_digest"]),
        row["payload"], parent[0] if parent else "",
    )
    if row["receipt"] != expected:
        raise denied()
    payload = json.loads(row["payload"])
    if not isinstance(payload, dict):
        raise denied()
    for group, receipt in payload["groups"]:
        stored = db.execute("SELECT receipt FROM candidate_groups WHERE run_id=? AND group_id=? AND committed=1",
                            (row["run_id"], group)).fetchone()
        if not stored or stored[0] != receipt:
            raise denied()
    return payload


def load(db: sqlite3.Connection, run: str, data: dict[str, Any]) -> None:
    """通过调用方提供的容器返回原回执，空容器代表尚未提交。"""
    library, _ = _identity(db, run, data)
    result = _snapshot(db, data, library)
    if result is not None:
        data["reply"].update(result)
        if data.get("historical_read"):
            proof = result.get("read_proof")
            if proof is None:
                raise denied()
            source = db.execute("SELECT run_id FROM build_tool_receipts WHERE round_id=? AND position=?",
                                (data["round_id"], data["position"])).fetchone()
            if source is None:
                raise denied()
            historical = replay(db, source[0], history=("page:" + proof["key"], proof["snapshot"])).historical
            if historical is None:
                raise denied()
            data["reply"]["historical"] = historical
    data["reply"]["checked"] = True


def load_key(db: sqlite3.Connection, run: str, data: dict[str, Any]) -> None:
    library, chain = _identity(db, run, data)
    row = db.execute(
        "SELECT k.value,k.revision,r.* FROM build_operation_keys k "
        "JOIN build_tool_receipts r ON r.round_id=k.round_id AND r.position=k.position "
        "WHERE k.library_id=? AND k.chain_id=? AND k.identity=?",
        (library, chain, data["identity"]),
    ).fetchone()
    data["reply"]["checked"] = True
    if row is None:
        return
    payload = _snapshot(db, {
        "round_id": row["round_id"], "position": row["position"], "request_key": row["request_key"],
        "tool": row["name"], "arguments_digest": row["arguments_digest"],
    }, library)
    if payload is None or [data["identity"], row["value"], row["revision"]] not in payload["keys"]:
        raise denied()
    data["reply"].update(value=row["value"], revision=row["revision"], result=payload["result"])


def commit(db: sqlite3.Connection, run: str, data: dict[str, Any]) -> None:
    """游标、工具结果、自然键和多对象快照在调用方同一个短事务内生效。"""
    library, chain = _identity(db, run, data)
    round_id, position = data["round_id"], data["position"]
    previous = _snapshot(db, data, library)
    if previous is not None:
        # 回包丢失时由调用方重读凭据。这里即使结果文字相同也不能执行第二次提案。
        raise denied()
    groups = []
    for staged in data["groups"]:
        group = {**staged, "agent": data["agent"], "batch": data.get("batch"), "attempt": data["attempt"]}
        begin_group(db, run, group)
        finish_group(db, run, group["group_id"])
        receipt = db.execute("SELECT receipt FROM candidate_groups WHERE run_id=? AND group_id=? AND committed=1",
                             (run, group["group_id"])).fetchone()
        if not receipt:
            raise denied()
        groups.append((group["group_id"], receipt[0]))
    effects = data["effects"]
    natural = data["keys"]
    proof = data.get("read_proof")
    if proof is not None:
        if groups or effects or natural or data["state"] or data["tool"] not in ("read", "read_lines"):
            raise denied()
        # 并行写入或未提交的解疑草稿可能已改变读取版本。这类读取仍可正常交付，
        # 但不能以当前候选提交链为证据恢复历史页。
        if _head(db, run)[1].get("page:" + proof["key"]) != proof["snapshot"]:
            proof = None
    payload = _encode({
        "read_proof": proof, "result": data["result"], "has_writes": bool(groups or effects or data["state"]), "groups": groups, "effects": effects,
        "keys": [(key, value, expected + 1) for key, value, expected in natural], "state": data["state"],
    })
    _, parent = _cursor(db, round_id)
    identity = (round_id, position, data["request_key"], library, run, data["tool"], data["arguments_digest"])
    receipt = _stamp(identity, payload, parent)
    db.execute("INSERT INTO build_tool_receipts VALUES(?,?,?,?,?,?,?,?,?)", (*identity, payload, receipt))
    for key, value, expected in natural:
        if expected:
            changed = db.execute(
                "UPDATE build_operation_keys SET value=?,revision=?,round_id=?,position=? "
                "WHERE library_id=? AND chain_id=? AND identity=? AND revision=?",
                (value, expected + 1, round_id, position, library, chain, key, expected),
            )
            if changed.rowcount != 1:
                raise denied()
        else:
            db.execute("INSERT INTO build_operation_keys VALUES(?,?,?,?,?,?,?)",
                       (library, chain, key, value, 1, round_id, position))
    if position == 1:
        db.execute("INSERT INTO build_tool_heads VALUES(?,?,?)", (round_id, 2, receipt))
    else:
        changed = db.execute(
            "UPDATE build_tool_heads SET next_position=?,receipt=? WHERE round_id=? AND next_position=? AND receipt=?",
            (position + 1, receipt, round_id, position, parent),
        )
        if changed.rowcount != 1:
            raise denied()
    data["reply"]["receipt"] = receipt


def verified_tools(db: sqlite3.Connection, run: str) -> dict[tuple[str, str | None, int], list[dict[str, Any]]]:
    """只读新格式完整前缀。位置缺失只允许发生在当前游标之后。"""
    route = retry_ledger.protocol(db, run)
    if route is None or not db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='build_tool_receipts'",
    ).fetchone():
        return {}
    library = _candidate_source(db, run)
    verified: dict[tuple[str, str | None, int], list[dict[str, Any]]] = {}
    rows = db.execute(
        "SELECT r.round_id,r.step,r.selected_request,a.task_id,a.reply,a.reply_digest FROM model_rounds r "
        "JOIN model_attempts a ON a.request_key=r.selected_request AND a.round_id=r.round_id AND a.state='selected' "
        "WHERE r.chain_id=? AND (r.active_task=? OR a.task_id=? OR EXISTS "
        "(SELECT 1 FROM build_tool_receipts t WHERE t.round_id=r.round_id AND t.run_id=?)) "
        "ORDER BY r.step,r.round_no",
        (route["chain_id"], run, run, run),
    )
    for row in rows:
        if not row["reply"] or not row["reply_digest"]:
            raise denied()
        reply = retry_ledger._decode_reply(row["reply"], row["reply_digest"])
        role, batch, attempt, _ = json.loads(row["step"])
        cursor, _ = _cursor(db, row["round_id"])
        actual = db.execute("SELECT count(*) FROM build_tool_receipts WHERE round_id=?", (row["round_id"],)).fetchone()[0]
        if actual != cursor - 1 or actual > len(reply.calls):
            raise denied()
        results = verified.setdefault((role, batch, attempt), [])
        for position, call in enumerate(reply.calls[:actual], 1):
            saved = _snapshot(db, {"round_id": row["round_id"], "position": position,
                                  "request_key": row["selected_request"], "tool": call.name,
                                  "arguments_digest": arguments_digest(call.arguments)}, library)
            if saved is None:
                raise denied()
            stored = db.execute("SELECT run_id FROM build_tool_receipts WHERE round_id=? AND position=?",
                                (row["round_id"], position)).fetchone()
            if stored is None:
                raise denied()
            source = stored[0]
            changes = []
            for group, stamp in saved["groups"]:
                detail = db.execute("SELECT payload FROM candidate_groups WHERE run_id=? AND group_id=? "
                                    "AND committed=1 AND receipt=?", (source, group, stamp)).fetchone()
                if detail is None:
                    raise denied()
                changes.append(json.loads(detail[0]))
            results.append({**saved, "tool": call.name, "call_id": call.id, "changes": changes, "source": source})
    return verified
