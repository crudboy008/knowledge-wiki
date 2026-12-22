"""建库请求的持久占位与终态。事务由知识库连接的调用方持有。"""

import json
import sqlite3
from pathlib import Path
from hashlib import sha256

from ..domain.build_usage import BUILD_ROLES
from ..domain.materials import BuildError
from ..model_route import ROUTE_LABEL
from ..runtime.archive import PhysicalRequest
from ..runtime.protocol import RuntimeFailure
from . import retry_ledger
from .dispatch_proof import _terminal_proof
from .library_repository import require_active_run, run_library


def denied() -> BuildError:
    return BuildError(409, "STATE_CHANGED", "构建授权、请求归属或送达证据不一致，已停止。")


def active_source(db: sqlite3.Connection, task: str) -> str:
    """每次重新查库归属及已确认的用途。旧预览不能替代当前授权。"""
    require_active_run(db, task)
    row = db.execute("SELECT destination,confirmed_at FROM run_packages WHERE run_id=?", (task,)).fetchone()
    if not row or row["destination"] != ROUTE_LABEL or not row["confirmed_at"]:
        raise denied()
    return run_library(db, task)


def _running(db: sqlite3.Connection, task: str) -> str:
    library = active_source(db, task)
    if not db.execute("SELECT 1 FROM runs WHERE run_id=? AND status='running' AND cancel_requested=0",
                      (task,)).fetchone():
        raise denied()
    if db.execute("SELECT 1 FROM build_dispatches WHERE run_id=? AND "
                  "(state='conflict' OR (state='sent' AND transport_ended=1)) LIMIT 1", (task,)).fetchone():
        raise denied()
    return library


def require_clear(db: sqlite3.Connection, task: str) -> None:
    """仅允许已核清或已证实未发的记录。旧档没有此表的行，仍走既有档案核验。"""
    if retry_ledger.protocol(db, task) is not None:
        retry_ledger.terminal(db, task)
        return
    if db.execute("SELECT 1 FROM build_dispatches WHERE run_id=? AND state IN ('sent','conflict') LIMIT 1",
                  (task,)).fetchone():
        raise BuildError(409, "STATE_CHANGED", "请求送达或计量无法核清，已停止。请核对原请求终态。")


def prepare(db: sqlite3.Connection, task: str, data: dict[str, object], physical: PhysicalRequest | None) -> None:
    library = _running(db, task)
    if (not physical or not physical.conversation or not physical.charge_id
            or data.get("agent") not in BUILD_ROLES or data.get("request_key") != physical.request_key
            or data.get("charge_id") != physical.charge_id):
        raise denied()
    session = sha256(physical.conversation.encode()).hexdigest()
    if physical.previous_request:
        prior = db.execute("SELECT * FROM build_dispatches WHERE request_key=? AND run_id=?",
                           (physical.previous_request, task)).fetchone()
        if (not prior or prior["state"] not in ("settled", "unsent") or prior["session_digest"] != session
                or prior["round_number"] != physical.round or prior["agent"] != data["agent"]
                or prior["physical_attempt"] + 1 != physical.physical_attempt):
            raise denied()
    elif physical.physical_attempt != 1:
        raise denied()
    db.execute(
        "INSERT INTO build_dispatches(request_key,charge_id,run_id,library_id,agent,batch,attempt,round_number,"
        "physical_attempt,session_digest,input_hold,output_hold,state) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,'prepared')",
        (physical.request_key, physical.charge_id, task, library, data["agent"], data.get("batch"), data["attempt"],
         physical.round, physical.physical_attempt, session, data["input_hold"], data["output_hold"]),
    )


def enter(db: sqlite3.Connection, task: str, data: dict[str, object]) -> None:
    library = _running(db, task)
    changed = db.execute(
        "UPDATE build_dispatches SET state='sent' WHERE run_id=? AND library_id=? AND state='prepared' "
        "AND request_key=? AND charge_id=? AND agent=? AND batch IS ? AND attempt=? AND round_number=?",
        (task, library, data["request_key"], data["charge_id"], data["agent"], data.get("batch"),
         data["attempt"], data["round"]),
    )
    if changed.rowcount != 1:
        raise denied()


def settle(db: sqlite3.Connection, task: str, key: str, charge: str,
           incoming: object, outgoing: object) -> bool:
    """返回假时调用方须先提交冲突标记再报错，不可回滚至可续接状态。"""
    if any(value is not None and (type(value) is not int or value < 0) for value in (incoming, outgoing)):
        raise denied()
    row = db.execute("SELECT * FROM build_dispatches WHERE run_id=? AND request_key=? AND charge_id=?",
                     (task, key, charge)).fetchone()
    if not row or row["library_id"] != run_library(db, task):
        raise denied()
    if row["state"] not in ("sent", "settled") or any(
        old is not None and new is not None and old != new
        for old, new in ((row["input_tokens"], incoming), (row["output_tokens"], outgoing))
    ):
        db.execute("UPDATE build_dispatches SET state='conflict' WHERE request_key=?", (key,))
        return False
    if (row["state"] == "sent" or (incoming is not None and row["input_tokens"] is None)
            or (outgoing is not None and row["output_tokens"] is None)):
        db.execute("UPDATE build_dispatches SET state='settled',input_tokens=COALESCE(input_tokens,?),"
                   "output_tokens=COALESCE(output_tokens,?) WHERE request_key=?", (incoming, outgoing, key))
    return True


def verify_dispatches(
    db: sqlite3.Connection, task: str, root: Path, audit: Path | None, *, apply: bool = False,
    finished_only: bool = False,
) -> str | None:
    """仅核对原笔。预览只返回证据摘要，受理或在途对账在调用方的事务内结算。"""
    if retry_ledger.protocol(db, task) is not None:
        try:
            retry_ledger.terminal(db, task)
        except BuildError:
            return None
        return ""
    rows = db.execute(
        "SELECT * FROM build_dispatches WHERE run_id=? AND (state='conflict' OR "
        "(state='sent' AND (transport_ended=1 OR ?=0)) OR (terminal_stamp IS NOT NULL AND ?=0)) "
        "ORDER BY request_key", (task, finished_only, finished_only),
    ).fetchall()
    if not rows:
        return ""
    if any(row["state"] == "conflict" for row in rows):
        return None
    entered = {row["charge_id"]: (row["agent"], row["request_key"]) for row in rows}
    try:
        proof = _terminal_proof(root, audit, set(entered), entered, live=finished_only)
        if not proof:
            return None
        receipts = json.loads(proof)
        updates = []
        for row in rows:
            route, status, local, counts = receipts[row["request_key"]]
            stamp = sha256(json.dumps([route, status, local]).encode()).hexdigest()
            if row["terminal_stamp"] not in (None, stamp):
                return None
            for k, column in (("in", "input_tokens"), ("out", "output_tokens")):
                if k in counts and (type(counts[k]) is not int or counts[k] < 0 or row[column] not in (None, counts[k])):
                    return None
            updates.append((row, counts, stamp))
        if apply:
            for row, counts, stamp in updates:
                if not settle(db, task, row["request_key"], row["charge_id"], counts.get("in"), counts.get("out")):
                    raise denied()
                db.execute("UPDATE build_dispatches SET terminal_stamp=? WHERE request_key=? AND terminal_stamp IS NULL",
                           (stamp, row["request_key"]))
        return sha256(proof).hexdigest()
    except (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError, RuntimeFailure, RecursionError):
        return None
