"""从本机专用网页收尾档案读取提取断点，只输出数量与标准批号。"""

from __future__ import annotations

import argparse
import json
import re
import sqlite3
from collections import Counter
from contextlib import closing
from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from typing import Never

from backend.wiki.domain.materials import BuildError, PreparedRun, digest
from backend.wiki.domain.plan import validate_plan
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.candidate_journal import replay
from backend.wiki.infrastructure.dispatch_proof import _terminal_proof
from backend.wiki.infrastructure.interrupted_build import interruption
from backend.wiki.infrastructure.material_files import SourceManifest, read_source, read_verified, run_directory
from backend.wiki.infrastructure.request_journal import active_source, verify_dispatches
from backend.wiki.runtime.extraction_reuse import SavedExtraction, _rows, _same_inputs, load_extraction
from backend.wiki.runtime.knowledge_files import read_bytes
from backend.wiki.runtime.operation_journal import unpack
from backend.wiki.runtime.protocol import RuntimeFailure

_EVIDENCE_ERRORS = (OSError, ValueError, KeyError, TypeError, IndexError, AttributeError,
                    RecursionError, RuntimeFailure, BuildError)
_NOTE = "仅核对原段证据。已交卷批和现存候选页以正式档案校验为准，请求仍按原续接受理门槛核对。"


class _InputMismatch(Exception):
    """入库登记、原件摘要或分批快照未通过本地复核。"""


class _Arguments(argparse.ArgumentParser):
    def error(self, message: str) -> Never:
        self.exit(2, "参数无效，请使用 --help 查看命令格式。\n")


def _prepared(db: sqlite3.Connection, source: Path) -> PreparedRun:
    package = db.execute("SELECT sources_sha256,batches_sha256 FROM run_packages WHERE run_id=?",
                         (source.name,)).fetchone()
    if not package or not package[0] or not package[1]:
        raise ValueError
    manifest = SourceManifest.model_validate_json(read_verified(source, "sources.json", package[0]))
    read_verified(source, "batches.json", package[1])
    targets = {d.batch_chars for d in manifest.documents}
    if manifest.run_id != source.name or not manifest.confirmed or len(targets) != 1:
        raise ValueError
    batch_chars = targets.pop()
    if batch_chars is None:
        raise ValueError
    inputs = tuple(read_source(source, item) for item in manifest.documents)
    expected_docs = {(d.doc_id, d.name, d.date, digest(raw.zh_bytes))
                     for d, raw in zip(manifest.documents, inputs, strict=True)}
    expected_citations = {(c.cid, d.doc_id, *c.zh, json.dumps(c.en) if c.en is not None else None)
                          for d in manifest.documents for c in d.citations}
    docs = {tuple(row) for row in db.execute(
        "SELECT doc_id,display_name,source_date,sha256 FROM documents WHERE run_id=?", (source.name,))}
    citations = {tuple(row) for row in db.execute(
        "SELECT cid,doc_id,line_start,line_end,original_location FROM citations WHERE run_id=?", (source.name,))}
    if docs != expected_docs or citations != expected_citations:
        raise ValueError
    prepared_docs = tuple(prepare_document(f"d{index:04d}", raw, batch_chars=batch_chars)
                          for index, raw in enumerate(inputs, 1))
    run = replace(prepare_batches("diagnostic", prepared_docs, batch_chars=batch_chars),
                  resume_run_id=source.name, resume_stage="extractor")
    _same_inputs(source, None, run)
    return run


def _saved_extraction(db: sqlite3.Connection, source: Path, run: PreparedRun) -> SavedExtraction:
    stopped = interruption(db, source)
    saved, pages, issues = load_extraction(source, None, replace(run, interruption=stopped), general_materials=True)
    if stopped:
        state = replay(db, source.name)
        restored, current, _, _ = unpack(state.entries)
        if not state.receipt or restored != pages or issues != {
            key: replace(issue, version_id=run.run_id) for key, issue in current.items()
        }:
            raise ValueError
    return saved


def _individual_terminal(source: Path, audit: Path, row: sqlite3.Row) -> tuple[bool, str | None]:
    charge, key = row["charge_id"], row["request_key"]
    try:
        proof = _terminal_proof(source, audit, {charge}, {charge: (row["agent"], key)})
        if proof is None:
            return False, None
        route, status, local, counts = json.loads(proof)[key]
        stamp = sha256(json.dumps([route, status, local]).encode()).hexdigest()
        # 路由已被该笔声明，即使其计量或登记戳未核符，也要参与重复路由核对。
        if row["state"] == "conflict" or row["terminal_stamp"] not in (None, stamp):
            return False, route
        for metric, column in (("in", "input_tokens"), ("out", "output_tokens")):
            if metric in counts and (type(counts[metric]) is not int or counts[metric] < 0
                                     or row[column] not in (None, counts[metric])):
                return False, route
        return True, route
    except _EVIDENCE_ERRORS:
        return False, None


def _request_summary(rows: list[sqlite3.Row], confirmed: set[str]) -> dict[str, object]:
    entered = [r for r in rows if r["state"] != "prepared"]
    last = max(entered, key=lambda r: (r["attempt"], r["round_number"], r["physical_attempt"]), default=None)
    pending = [r for r in rows if r["state"] in ("sent", "conflict")]
    proven = sum(r["request_key"] in confirmed for r in pending)
    return {
        "登记请求数": len(rows),
        "末笔逻辑尝试": None if last is None else last["attempt"],
        "末笔模型轮次": None if last is None else last["round_number"],
        "待核中可证实终态数": proven,
        "仍未核清数": len(pending) - proven,
    }


def _inspect(root: Path, task: str) -> dict[str, object]:
    if (not re.fullmatch(r"r-[0-9a-f]{32}", task) or not root.is_absolute()
            or root.resolve(strict=True) != root):
        raise ValueError
    data, audit = root / "data", root / "audit"
    database = data / "knowledge.sqlite"
    if (any(path.resolve(strict=True) != path for path in (data, audit, database))
            or not data.is_dir() or not audit.is_dir() or not database.is_file()):
        raise ValueError
    source = run_directory(data, task)
    with closing(sqlite3.connect(database.as_uri() + "?mode=ro", uri=True, timeout=2)) as db:
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        library = active_source(db, task)
        state = db.execute("SELECT status,finished_at FROM runs WHERE run_id=?", (task,)).fetchone()
        if not state or state["status"] not in ("failed", "cancelled") or state["finished_at"] is None:
            raise ValueError
        events = list(_rows(source, "events.jsonl"))
        if (not events or events[-1]["status"] != state["status"]
                or any(e["agent"] not in (None, "builder", "extractor") for e in events)):
            raise ValueError
        try:
            run = _prepared(db, source)
        except (*_EVIDENCE_ERRORS, sqlite3.Error):
            raise _InputMismatch from None
        requests = db.execute("SELECT * FROM build_dispatches WHERE run_id=?", (task,)).fetchall()
        batches = tuple(batch.batch_id for batch in run.batches)
        if (any(batch != f"b{index:04d}" for index, batch in enumerate(batches, 1))
                or any(r["library_id"] != library or not (
                    r["agent"] == "builder" and r["batch"] is None or
                    r["agent"] == "extractor" and r["batch"] in batches) for r in requests)):
            raise ValueError
        delivered = verify_dispatches(db, task, source, audit, apply=False)
        pending = [r for r in requests if r["state"] in ("sent", "conflict") or r["terminal_stamp"] is not None]
        terminals = {r["request_key"]: _individual_terminal(source, audit, r) for r in pending}
        routes = Counter(route for _, route in terminals.values() if route is not None)
        confirmed = {key for key, (valid, route) in terminals.items() if valid and (route is None or routes[route] == 1)}

        plan_status = "未通过"
        extraction_status = "因计划未通过而未核对"
        check = "计划文件缺失或未通过阶段、依赖与批次规则"
        saved = None
        try:
            plan = validate_plan(read_bytes(source / "plan.json").decode("utf-8"), batches)
            check = "原段确认或归档规划记录缺失或不一致"
            trace = iter(_rows(source, "records/trace.jsonl"))
            first = next(trace, None)
            if not first or first["kind"] != "构建请求" or first["data"].get("confirmed") is not True:
                raise ValueError
            recorded = [row["data"]["plan"] for row in trace if row["kind"] == "规划通过"]
            progress_plans = [event["plan"] for event in events if event.get("plan") is not None]
            if recorded != [plan.as_payload()]:
                raise ValueError
            check = "进度中另存的计划与原规划记录不一致"
            if any(item != plan.as_payload() for item in progress_plans):
                raise ValueError
            plan_status = "通过"
            check = "正式提取校验未通过，需核对交卷、覆盖、提交凭据及候选页"
            extraction_status = "未通过"
            saved = _saved_extraction(db, source, run)
            extraction_status = "通过"
            check = "计划与提取档案均已核实"
        except _EVIDENCE_ERRORS:
            pass

        summaries = []
        for batch in batches:
            completed = None if saved is None else batch in saved.completed
            summaries.append({
                "批号": batch,
                "本地核实已交卷": completed,
                "现存可恢复页数": None if saved is None or completed else len(set(saved.touched[batch])),
                **_request_summary([r for r in requests if r["batch"] == batch], confirmed),
            })
        return {
            "提示": _NOTE,
            "计划核验": plan_status,
            "提取档案核验": extraction_status,
            "断点核验说明": check,
            "整体请求核对": ("未见待核登记" if not pending else "通过") if delivered is not None else "未通过",
            "本地核实已交卷批数": None if saved is None else len(saved.completed),
            "全部登记请求": _request_summary(requests, confirmed),
            "规划登记请求": _request_summary([r for r in requests if r["agent"] == "builder"], confirmed),
            "批次": summaries,
        }


def main(argv: list[str] | None = None) -> int:
    parser = _Arguments(description=__doc__)
    parser.add_argument("--root", required=True, type=Path, help="含数据及审计目录的本机绝对路径。")
    parser.add_argument("--run", required=True, help="已终止的原提取任务编号。")
    args = parser.parse_args(argv)
    try:
        report = _inspect(args.root, args.run)
    except _InputMismatch:
        print(json.dumps({"提示": "原件登记、输入摘要或分批清单未通过核对。"}, ensure_ascii=False))
        return 2
    except (*_EVIDENCE_ERRORS, sqlite3.Error):
        print(json.dumps({"提示": "无法核实指定任务的本机档案或提取阶段。"}, ensure_ascii=False))
        return 2
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
