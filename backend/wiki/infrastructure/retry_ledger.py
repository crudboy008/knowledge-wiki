"""通用建库请求的本地执行权和次数。所有更新由业务库的写事务串行裁决。"""

from __future__ import annotations

import json
import math
import sqlite3
from dataclasses import asdict
from datetime import datetime
from time import time
from typing import Any, cast

from ..domain.materials import BuildError, digest
from ..runtime.archive import RoundStart
from ..runtime.protocol import ModelReply, ToolCall, Usage
from .library_repository import require_active_run, run_library

PROTOCOL = 1
_AUTO_SENDS = 2
_CRASH_WAIT = 2.0


def _changed() -> BuildError:
    return BuildError(409, "STATE_CHANGED", "模型轮次的输入、授权或执行权已变化，请核对断点。")


def protocol(db: sqlite3.Connection, task: str) -> sqlite3.Row | None:
    return cast(sqlite3.Row | None, db.execute(
        "SELECT * FROM build_recovery_protocols WHERE task_id=?", (task,),
    ).fetchone())


def register(
    db: sqlite3.Connection, task: str, predecessor: str | None, destination: str | None,
    *, legacy_baseline: tuple[int, int, float] | None = None,
) -> None:
    parent = protocol(db, predecessor) if predecessor else None
    if destination is None or (predecessor and parent is None and legacy_baseline is None):
        return
    if legacy_baseline is not None and (not predecessor or parent is not None):
        raise _changed()
    if parent and parent["destination"] != destination:
        raise _changed()
    db.execute(
        "INSERT INTO build_recovery_protocols(task_id,chain_id,destination,version) VALUES (?,?,?,?)",
        (task, parent["chain_id"] if parent else task, destination, PROTOCOL),
    )
    if legacy_baseline is not None:
        db.execute("INSERT INTO model_legacy_baselines VALUES(?,?,?,?)", (task, *legacy_baseline))


def _running(db: sqlite3.Connection, task: str) -> sqlite3.Row:
    require_active_run(db, task)
    row = protocol(db, task)
    if (row is None or row["version"] != PROTOCOL or not db.execute(
        "SELECT 1 FROM runs JOIN run_packages USING(run_id) WHERE run_id=? "
        "AND status='running' AND cancel_requested=0 AND confirmed_at IS NOT NULL", (task,),
    ).fetchone()):
        raise _changed()
    return row


def prepare(db: sqlite3.Connection, task: str, data: dict[str, object], start: RoundStart) -> None:
    route = _running(db, task)
    if route["destination"] != start.destination:
        raise _changed()
    agent, batch, attempt = data.get("agent"), data.get("batch"), data.get("attempt")
    if agent is None or not isinstance(attempt, int):
        raise _changed()
    step = _encode([agent, batch, attempt, start.purpose])
    chain_id = route["chain_id"]
    round_id = digest(_encode([run_library(db, task), chain_id, step, start.round]).encode("utf-8"))
    row = db.execute("SELECT * FROM model_rounds WHERE round_id=?", (round_id,)).fetchone()
    if row is None:
        db.execute(
            "INSERT INTO model_rounds(round_id,chain_id,step,round_no,input_digest,input_snapshot,destination,active_task) "
            "VALUES(?,?,?,?,?,?,?,?)",
            (round_id, chain_id, step, start.round, start.input_digest, start.input_snapshot, start.destination, task),
        )
        row = db.execute("SELECT * FROM model_rounds WHERE round_id=?", (round_id,)).fetchone()
    stored = row["input_snapshot"]
    if (row["destination"] != start.destination or digest(stored.encode("utf-8")) != row["input_digest"]):
        raise _changed()
    prior_task = row["active_task"]
    if row["input_digest"] != start.input_digest:
        if not _resume_compatible(json.loads(stored), json.loads(start.input_snapshot)):
            raise _changed()
        start.restored_snapshot = stored
    if prior_task != task:
        # 接管只允许已经结束且同链的前驱。旧工作者不能转回更新当前代次。
        parent = protocol(db, prior_task)
        if (parent is None or parent["chain_id"] != chain_id or not db.execute(
            "SELECT 1 FROM runs WHERE run_id=? AND finished_at IS NOT NULL", (prior_task,),
        ).fetchone()):
            raise _changed()
        if row["active_request"] is not None:
            pending = _attempt(db, row["active_request"])
            if pending["state"] != "prepared":
                raise _changed()
            grant = None
            if pending["ordinal"] > _AUTO_SENDS:
                grant = db.execute(
                    "SELECT rowid FROM model_extra_authorizations WHERE round_id=? AND task_id=? AND consumed_by IS NULL",
                    (round_id, task),
                ).fetchone()
                if grant is None:
                    start.blocked = True
                    return
            db.execute("UPDATE model_attempts SET task_id=?,extra_grant=? WHERE request_key=?",
                       (task, grant[0] if grant else None, pending["request_key"]))
        db.execute("UPDATE model_rounds SET active_task=?,blocked_reason=NULL WHERE round_id=?", (task, round_id))

    start.round_id = round_id
    start.task_id = task
    selected = row["selected_request"]
    if selected is not None:
        chosen = _attempt(db, selected)
        start.request_key = selected
        start.ordinal = chosen["ordinal"]
        start.selected_reply = _decode_reply(chosen["reply"], chosen["reply_digest"])
        return
    if (prior_task == task and row["blocked_reason"] is not None) or db.execute(
        "SELECT 1 FROM model_attempts WHERE round_id=? AND cleanup_pending=1 LIMIT 1", (round_id,),
    ).fetchone():
        start.blocked = True
        return
    active = row["active_request"]
    if active is not None:
        prepared = _attempt(db, active)
        if prepared["state"] != "prepared":
            raise _changed()
        start.request_key = active
        start.ordinal = prepared["ordinal"]
    else:
        sends = row["send_count"]
        extra = None
        if sends >= _AUTO_SENDS:
            extra = db.execute(
                "SELECT rowid FROM model_extra_authorizations "
                "WHERE round_id=? AND task_id=? AND consumed_by IS NULL",
                (round_id, task),
            ).fetchone()
            if extra is None:
                start.blocked = True
                return
        db.execute(
            "INSERT INTO model_attempts(request_key,round_id,task_id,ordinal,state,extra_grant) "
            "VALUES(?,?,?,?,'prepared',?)",
            (start.request_key, round_id, task, sends + 1, extra[0] if extra else None),
        )
        db.execute("UPDATE model_rounds SET active_request=? WHERE round_id=?", (start.request_key, round_id))
        start.ordinal = sends + 1
    start.ready_after = row["ready_after"]


_RESUME_METADATA = frozenset({
    "本轮已有有效处置数", "本轮剩余名额", "原轮续接", "原段已开始且仍待查的编号",
    "前次已写入的相关页", "前次本批已登记的疑问编号", "复测指引",
    "前次失败续作", "接续整理", "同一整理尝试接续",
})


def _resume_compatible(old: dict[str, Any], new: dict[str, Any]) -> bool:
    """只接受已由续接受理复验的补充指引变化。工具读回、角色和任务正文仍必须一致。"""
    before, after = old.pop("messages"), new.pop("messages")
    if old != new or len(before) != len(after) or len(before) < 2 or before[0] != after[0] or before[2:] != after[2:]:
        return False
    try:
        old_task = json.loads(before[1]["content"])
        new_task = json.loads(after[1]["content"])
    except (TypeError, ValueError, KeyError):
        return False
    return (isinstance(old_task, dict) and isinstance(new_task, dict)
            and {key: value for key, value in old_task.items() if key not in _RESUME_METADATA}
            == {key: value for key, value in new_task.items() if key not in _RESUME_METADATA})


def _attempt(db: sqlite3.Connection, key: str) -> sqlite3.Row:
    row = db.execute("SELECT * FROM model_attempts WHERE request_key=?", (key,)).fetchone()
    if row is None:
        raise _changed()
    return cast(sqlite3.Row, row)


def enter(
    db: sqlite3.Connection, task: str, key: str, charge: str | None, input_hold: int, output_hold: int,
) -> None:
    _running(db, task)
    attempt = _attempt(db, key)
    current = db.execute(
        "SELECT send_count,ready_after FROM model_rounds WHERE round_id=? AND active_task=? "
        "AND active_request=? AND selected_request IS NULL AND blocked_reason IS NULL",
        (attempt["round_id"], task, key),
    ).fetchone()
    now = time()
    if (not current or attempt["task_id"] != task or attempt["state"] != "prepared"
            or attempt["ordinal"] != current["send_count"] + 1 or now < current["ready_after"]):
        raise _changed()
    if current["send_count"] >= _AUTO_SENDS:
        grant = db.execute(
            "UPDATE model_extra_authorizations SET consumed_by=? WHERE rowid=? AND task_id=? "
            "AND round_id=? AND consumed_by IS NULL",
            (key, attempt["extra_grant"], task, attempt["round_id"]),
        )
        if grant.rowcount != 1:
            raise _changed()
    db.execute(
        "UPDATE model_attempts SET state='sent',charge_id=?,sent_at=?,input_hold=?,output_hold=? WHERE request_key=?",
        (charge, now, input_hold, output_hold, key),
    )
    db.execute(
        "UPDATE model_rounds SET send_count=send_count+1,ready_after=? WHERE round_id=?",
        (now + _CRASH_WAIT, attempt["round_id"]),
    )


def revoke(
    db: sqlite3.Connection, task: str, key: str, *, reason: str, retryable: bool,
    ready_after: float, stop_automatic: bool = False, cleanup_pending: bool = False,
) -> bool:
    attempt = _attempt(db, key)
    row = db.execute("SELECT * FROM model_rounds WHERE round_id=?", (attempt["round_id"],)).fetchone()
    if (row["active_task"] != task or row["active_request"] != key
            or row["selected_request"] is not None or attempt["task_id"] != task):
        return False
    if attempt["state"] == "prepared":
        if not retryable and not stop_automatic:
            return False  # 已证明零发送且允许续接，保留当前登记及名额。
        db.execute("DELETE FROM model_attempts WHERE request_key=?", (key,))
    elif attempt["state"] == "sent":
        db.execute("UPDATE model_attempts SET state='revoked',failure=?,cleanup_pending=? WHERE request_key=?",
                   (reason, int(cleanup_pending), key))
    else:
        return False
    db.execute(
        "UPDATE model_rounds SET active_request=NULL,ready_after=?,blocked_reason=? WHERE round_id=?",
        (ready_after, reason if stop_automatic else None, attempt["round_id"]),
    )
    return True


def select(db: sqlite3.Connection, task: str, key: str, reply: ModelReply) -> None:
    _running(db, task)
    attempt = _attempt(db, key)
    if attempt["task_id"] != task or attempt["state"] != "sent" or attempt["cleanup_pending"]:
        raise _changed()
    payload = _encode({
        "content": reply.content, "calls": [asdict(call) for call in reply.calls],
        "usage": asdict(reply.usage), "reported_effort": reply.reported_effort,
    })
    changed = db.execute(
        "UPDATE model_rounds SET selected_request=?,active_request=NULL "
        "WHERE round_id=? AND active_task=? AND active_request=? AND selected_request IS NULL",
        (key, attempt["round_id"], task, key),
    )
    if changed.rowcount != 1:
        raise _changed()
    db.execute(
        "UPDATE model_attempts SET state='selected',reply=?,reply_digest=? WHERE request_key=?",
        (payload, digest(payload.encode("utf-8")), key),
    )


def _encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"), sort_keys=True, allow_nan=False)


def _decode_reply(payload: str, expected: str) -> ModelReply:
    if digest(payload.encode("utf-8")) != expected:
        raise _changed()
    row = json.loads(payload)
    return ModelReply(
        content=row["content"], calls=tuple(ToolCall(**call) for call in row["calls"]),
        usage=Usage(**row["usage"]), reported_effort=row["reported_effort"],
    )


def recover(db: sqlite3.Connection, task: str, *, cancelled: bool) -> None:
    if protocol(db, task) is None:
        return
    for row in db.execute(
        "SELECT request_key, sent_at FROM model_attempts WHERE task_id=? AND state='sent'", (task,),
    ).fetchall():
        revoke(db, task, row["request_key"], reason="CANCELLED" if cancelled else "INTERRUPTED",
               retryable=True, ready_after=max(row["sent_at"] + _CRASH_WAIT, time() + _CRASH_WAIT))
    db.execute("UPDATE model_attempts SET cleanup_pending=0 WHERE task_id=? AND state='revoked'", (task,))


def recover_closed_tasks(db: sqlite3.Connection) -> None:
    db.execute("UPDATE model_attempts SET cleanup_pending=0 WHERE state='revoked' AND cleanup_pending=1 "
               "AND task_id IN (SELECT run_id FROM runs WHERE finished_at IS NOT NULL)")


def closed(db: sqlite3.Connection, task: str, key: str) -> None:
    """迟到的本地收尾仅取消占用标记，不改变送达记录或业务执行权。"""
    db.execute(
        "UPDATE model_attempts SET cleanup_pending=0 WHERE task_id=? AND request_key=? AND state='revoked'",
        (task, key),
    )


def terminal(db: sqlite3.Connection, task: str) -> None:
    if protocol(db, task) is not None and db.execute(
        "SELECT 1 FROM model_attempts WHERE task_id=? AND state='sent' LIMIT 1", (task,),
    ).fetchone():
        raise _changed()


def require_complete(db: sqlite3.Connection, task: str) -> None:
    route = protocol(db, task)
    if route and db.execute(
        "SELECT 1 FROM model_rounds WHERE chain_id=? AND selected_request IS NULL LIMIT 1", (route["chain_id"],),
    ).fetchone():
        raise BuildError(409, "STATE_CHANGED", "存在未获得完整结果的建库轮次，不能发布。")


def snapshot(db: sqlite3.Connection, task: str, destination: str | None) -> tuple[str, list[str]]:
    route = protocol(db, task)
    if route is None or route["destination"] != destination or route["version"] != PROTOCOL:
        raise _changed()
    rows = db.execute(
        "SELECT round_id,active_task,active_request,selected_request,send_count,ready_after,blocked_reason "
        "FROM model_rounds WHERE chain_id=? ORDER BY round_id", (route["chain_id"],),
    ).fetchall()
    if any(not math.isfinite(row["ready_after"]) for row in rows) or db.execute(
        "SELECT 1 FROM model_attempts a JOIN model_rounds r ON r.round_id=a.round_id "
        "WHERE r.chain_id=? AND (a.cleanup_pending=1 OR a.state='sent') LIMIT 1", (route["chain_id"],),
    ).fetchone():
        raise _changed()
    extras = [
        row["round_id"] for row in rows
        if row["selected_request"] is None and row["send_count"] >= _AUTO_SENDS
    ]
    return digest(_encode([route["chain_id"], destination, [tuple(row) for row in rows]]).encode("utf-8")), extras


def check_authorization(supplied: tuple[str, ...], expected: list[str]) -> None:
    if len(supplied) != len(expected) or set(supplied) != set(expected):
        raise BuildError(422, "INVALID_INPUT", "请逐项确认待补轮次的新增发送及可能重复计费。")


def authorize(db: sqlite3.Connection, task: str, action: str, preview: str, expected: list[str]) -> None:
    db.executemany(
        "INSERT INTO model_extra_authorizations(round_id,task_id,action_digest,preview_digest) VALUES (?,?,?,?)",
        ((round_id, task, action, preview) for round_id in expected),
    )


def settle(
    db: sqlite3.Connection, task: str, charge: str, incoming: object, outgoing: object,
) -> bool:
    if any(item is not None and (type(item) is not int or item < 0) for item in (incoming, outgoing)):
        raise _changed()
    attempt = db.execute(
        "SELECT * FROM model_attempts WHERE task_id=? AND charge_id=? AND state IN ('sent','selected','revoked')",
        (task, charge),
    ).fetchone()
    if attempt is None:
        raise _changed()
    if any(old is not None and new is not None and old != new for old, new in (
        (attempt["input_tokens"], incoming), (attempt["output_tokens"], outgoing),
    )):
        db.execute("UPDATE model_attempts SET metering_conflict=1 WHERE charge_id=?", (charge,))
        return False
    db.execute(
        "UPDATE model_attempts SET input_tokens=COALESCE(input_tokens,?),output_tokens=COALESCE(output_tokens,?) "
        "WHERE charge_id=?", (incoming, outgoing, charge),
    )
    return True


def prior_budget(db: sqlite3.Connection, task: str) -> tuple[int, int, float]:
    route = protocol(db, task)
    if route is None:
        return 0, 0, 0.0
    row = db.execute(
        "SELECT COUNT(*),COALESCE(SUM(COALESCE(a.input_tokens,a.input_hold,0)+"
        "COALESCE(a.output_tokens,a.output_hold,0)),0) FROM model_attempts a "
        "JOIN model_rounds r ON r.round_id=a.round_id "
        "WHERE r.chain_id=? AND a.task_id<>? AND a.sent_at IS NOT NULL", (route["chain_id"], task),
    ).fetchone()
    now = time()
    db.execute("UPDATE build_recovery_protocols SET started_at=COALESCE(started_at,?) WHERE task_id=?", (now, task))
    seconds = sum(
        max(0.0, datetime.fromisoformat(end.replace("Z", "+00:00")).timestamp() - start)
        for start, end in db.execute(
            "SELECT p.started_at,r.finished_at FROM build_recovery_protocols p JOIN runs r ON r.run_id=p.task_id "
            "WHERE p.chain_id=? AND p.task_id<>? AND p.started_at IS NOT NULL AND r.finished_at IS NOT NULL",
            (route["chain_id"], task),
        )
    )
    legacy = db.execute("SELECT requests,tokens,seconds FROM model_legacy_baselines WHERE chain_id=?",
                        (route["chain_id"],)).fetchone()
    if legacy:
        return row[0] + legacy[0], row[1] + legacy[1], seconds + legacy[2]
    return row[0], row[1], seconds


def has_unknown_metering(db: sqlite3.Connection, task: str) -> bool:
    route = protocol(db, task)
    return route is not None and bool(db.execute(
        "SELECT 1 FROM model_attempts a JOIN model_rounds r ON r.round_id=a.round_id "
        "WHERE r.chain_id=? AND a.sent_at IS NOT NULL "
        "AND (a.input_tokens IS NULL OR a.output_tokens IS NULL OR a.metering_conflict=1) LIMIT 1",
        (route["chain_id"],),
    ).fetchone())


def require_authorization(db: sqlite3.Connection, task: str, supplied: tuple[str, ...]) -> None:
    confirmed = {row[0] for row in db.execute(
        "SELECT round_id FROM model_extra_authorizations WHERE task_id=?", (task,),
    )}
    if len(supplied) != len(confirmed) or set(supplied) != confirmed:
        raise BuildError(409, "KEY_CONFLICT", "该续接已按其他确认范围受理。")
