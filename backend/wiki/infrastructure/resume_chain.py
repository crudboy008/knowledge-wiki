"""同库续接登记的只读核对。以受理时的前驱关系为准，不依赖数据库物理行序。"""

import sqlite3


STOPPED = frozenset({"failed", "cancelled", "incomplete"})  # 已终止且未发布，仍需核实实际阶段与提交。


class ChainMismatch(ValueError):
    """归属或前驱不完整时，不能推断哪个任务可以继续。"""


def resume_chain(db: sqlite3.Connection, source: str, library: str) -> tuple[sqlite3.Row, ...]:
    """返回从原任务之后到最新受理动作的所有后继，包含尚未结束的末段。"""
    rows = db.execute(
        "SELECT r.run_id,r.predecessor,r.source_id,r.library_id,r.send_state,r.baseline,r.preview_digest,"
        "s.status,s.finished_at,i.library_id AS owner FROM resolver_resumes r "
        "LEFT JOIN runs s ON s.run_id=r.run_id LEFT JOIN library_run_index i ON i.run_id=r.run_id "
        "WHERE r.source_id=? OR r.predecessor=? OR r.predecessor IN "
        "(SELECT run_id FROM resolver_resumes WHERE source_id=?)",
        (source, source, source),
    )
    links: dict[str, sqlite3.Row] = {}
    for row in rows:
        if (row["source_id"] != source or row["library_id"] != library or row["owner"] != library
                or not row["status"] or row["run_id"] == source or row["predecessor"] in links):
            raise ChainMismatch
        links[row["predecessor"]] = row
    ordered: list[sqlite3.Row] = []
    current = source
    while links:
        row = links.pop(current, None)
        if row is None:
            raise ChainMismatch
        if links and (row["status"] not in STOPPED or not row["finished_at"]
                      or row["send_state"] not in ("entered", "preflight_failed")):
            raise ChainMismatch
        if ordered and row["baseline"] != ordered[0]["baseline"]:
            raise ChainMismatch
        ordered.append(row)
        current = row["run_id"]
    return tuple(ordered)
