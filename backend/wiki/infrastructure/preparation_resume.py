"""预览规划和提取之间的断点。只认可受理登记、归档和实际计划一致的步骤。"""

import json
import sqlite3
from dataclasses import replace
from pathlib import Path
from typing import Any

from ..domain.materials import PreparedRun, digest
from ..domain.plan import validate_plan
from ..runtime.extraction_reuse import _rows, _same_inputs, load_extraction
from ..runtime.knowledge_files import read_bytes
from . import retry_ledger
from .material_files import json_bytes
from .request_journal import denied


def previous_steps(db: sqlite3.Connection, root: Path, run: PreparedRun,
                   events: list[dict[str, Any]]) -> tuple[PreparedRun, tuple[str, ...], str]:
    run = replace(run, resume_run_id=root.name, resume_stage="extractor")
    if any(e.get("agent") == "extractor" for e in events):
        local_tools = local_candidate = None
        if retry_ledger.protocol(db, root.name) is not None:
            from .candidate_journal import replay
            from .operation_receipts import verified_tools
            local_tools = verified_tools(db, root.name)
            local_candidate = replay(db, root.name).entries
        saved, pages, issues = load_extraction(root, None, run, general_materials=True,
                                               local_tools=local_tools, local_candidate=local_candidate)
        if run.interruption and local_tools is None:
            from .candidate_journal import replay
            from ..runtime.operation_journal import unpack
            state = replay(db, root.name)
            restored, current, _, _ = unpack(state.entries)
            if not state.receipt or restored != pages or issues != {
                key: replace(issue, version_id=run.run_id) for key, issue in current.items()
            }:
                raise denied()
        return replace(run, resume_baseline=saved.baseline), tuple(saved.completed), saved.baseline
    _same_inputs(root, None, run)
    if db.execute("SELECT 1 FROM candidate_groups WHERE run_id=?", (root.name,)).fetchone():
        raise denied()
    trace = root / "records" / "trace.jsonl"
    plan: str | None = None
    confirmed = False
    if trace.exists():
        for row in _rows(root, "records/trace.jsonl"):
            kind, data = row["kind"], row["data"]
            if row["seq"] == 1:
                confirmed = kind == "构建请求" and data.get("confirmed") is True
            if data.get("agent") not in (None, "builder") and kind != "未启动":
                raise denied()
            if kind == "规划通过":
                if plan is not None:
                    raise denied()
                plan = json.dumps(data["plan"], ensure_ascii=False, sort_keys=True)
                checked = validate_plan(plan, tuple(b.batch_id for b in run.batches))
                if checked.as_payload() != data["plan"]:
                    raise denied()
                if "output" in data and checked != validate_plan(data["output"], tuple(b.batch_id for b in run.batches)):
                    raise denied()
            if kind in ("受限记录缺口", "实际派发", "接续派发", "复用核对"):
                raise denied()
    requests = db.execute("SELECT COUNT(*) FROM build_dispatches WHERE run_id=?", (root.name,)).fetchone()[0]
    if not confirmed or any(e.get("agent") not in (None, "builder") for e in events):
        raise denied()
    requests += db.execute("SELECT COUNT(*) FROM model_attempts WHERE task_id=? AND sent_at IS NOT NULL",
                           (root.name,)).fetchone()[0]
    if not requests and any(r["kind"] == "进入发送" for r in _rows(root, "records/trace.jsonl")):
        raise denied()
    recorded = [e["plan"] for e in events if e.get("plan") is not None]
    if recorded and (plan is None or recorded != [json.loads(plan)]):
        raise denied()
    if (root / "plan.json").exists():
        if plan is None or json.loads(read_bytes(root / "plan.json")) != json.loads(plan):
            raise denied()
    elif recorded:
        raise denied()
    stamp = digest(json_bytes([root.name, plan, digest(read_bytes(trace)), digest(read_bytes(root / "events.jsonl"))]))
    return replace(run, planning_required=plan is None, validated_plan=plan), (), stamp
