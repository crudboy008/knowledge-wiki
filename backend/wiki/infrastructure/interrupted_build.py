"""服务启动时只登记中断边界。保留旧执行流，不补造正常终态或模型回执。"""
import hashlib
import sqlite3
from pathlib import Path

from ..runtime.knowledge_files import open_verified
from ..runtime.protocol import RuntimeFailure
from . import retry_ledger
from .request_journal import denied


def trace_stamp(root: Path) -> str:
    with open_verified(root / "records/trace.jsonl") as stream:
        digest = hashlib.sha256()
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            digest.update(block)
        return digest.hexdigest()


def note_interruption(db: sqlite3.Connection, root: Path, status: str) -> None:
    try:
        stamp = trace_stamp(root)
    except (OSError, ValueError, RuntimeFailure):
        stamp = ""
    db.execute("INSERT INTO interrupted_builds(run_id,terminal,trace_digest) VALUES(?,?,?)",
               (root.name, status, stamp))
    # 通用协议仅从本地事务判定是否进入过发送。无发送的恢复段仍可重新受理。
    if retry_ledger.protocol(db, root.name) is not None:
        db.execute("UPDATE resolver_resumes SET send_state='preflight_failed' WHERE run_id=? AND send_state='pending' "
                   "AND NOT EXISTS(SELECT 1 FROM model_attempts WHERE task_id=? AND sent_at IS NOT NULL)",
                   (root.name, root.name))
        return
    # 历史已创建但未进入发送的段仍须经原有档案复核。
    db.execute("UPDATE resolver_resumes SET send_state='preflight_failed' WHERE run_id=? AND send_state='pending' "
               "AND EXISTS(SELECT 1 FROM build_dispatches WHERE run_id=? AND state='prepared') "
               "AND NOT EXISTS(SELECT 1 FROM build_dispatches WHERE run_id=? AND state NOT IN ('prepared','unsent'))",
               (root.name, root.name, root.name))


def interruption(db: sqlite3.Connection, root: Path) -> str:
    row = db.execute("SELECT i.terminal,i.trace_digest,r.status FROM interrupted_builds i JOIN runs r USING(run_id) "
                     "WHERE run_id=?", (root.name,)).fetchone()
    if not row:
        return ""
    if row[0] != row[2] or not row[1] or trace_stamp(root) != row[1]:
        raise denied()
    return str(row[0])
