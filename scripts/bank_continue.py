"""只接续一次已受理、在核查中因本地误判中断的独立评测。无资料受理或重建入口。"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import shutil
import socket
import sqlite3
import tempfile
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from typing import Any

import uvicorn
from starlette.requests import Request
from starlette.responses import Response

from backend.wiki.application.build_ports import EventSink, GraphResult, Progress, StageTask, StageWorker
from backend.wiki.application.build_records import record, recording
from backend.wiki.application.build_service import BuildService, _ActiveBuild
from backend.wiki.application.build_trail import BuildTrail
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.materials import PreparedRun
from backend.wiki.domain.plan import Plan, validate_plan
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.main import create_app, _build_worker_loop
from backend.wiki.runtime.build_graph import BuildGraph, _GraphProgress
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.limits import BuildLimits, BuildMeter
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import Model, ModelReply, ModelRequest, RuntimeFailure, TextDelta
from backend.wiki.model_route import BANK_EVAL, ROOT
from scripts.bank_channel import RUN, Channel, append, now, quota, verify
from scripts.bank_eval import TARGET
from scripts.bank_pack import load_pack
from scripts.bank_run import _lock, _run_locked
from scripts.bank_trace import bank_observers

RID = "r-585ac75f8a20431581d838f87af550dd"
SOURCE = RUN / "data/runs" / RID
REVIEW = RUN / "核查接续"
REVIEW_SOURCE = REVIEW / "data/runs" / RID
REVIEW_SHA = "0b756034fd7118119cd931d094a3c5d0a70ba7737505f16a4d2f223a29a0cd4b"
DEST = RUN / "整理接续"
MANIFEST_SHA = "aaaa6378ec87564ec60cc504211b7c1706473a2cbe8cd28609f8783fbb4787a1"


LEGACY_PACK = "1892dd836c60759002640f90313c6cbacc75cc6cdbdf13164cfc4fe048c11b0a"
PACK = ROOT / "benchmarks/银行制度14份81题"
OLD = ROOT / "artifacts/verification/串行联调1215/第十七次/实测/隔离/runs/r-3523aca1312d4f7db06d03ab11b1b471"
FROZEN = ROOT / "artifacts/verification/自然回答与独立对照1216/实测前发布库.sha256"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_inputs() -> dict[str, int]:
    suite = load_pack(PACK)
    if suite.fingerprint != LEGACY_PACK:
        raise ValueError("历史接续的原始评测包有变更")
    frozen = FROZEN.read_text("utf-8-sig").splitlines()
    for line in frozen:
        expected, path = line.split("  ", 1)
        if sha(OLD / path) != expected:
            raise ValueError("历史库与冻结清单不一致")
    return {"评测包匹配": len(read(PACK / "评测包.json")["文件指纹"]), "旧库匹配": len(frozen), "正文篇数": len(suite.documents),
            "字符数": sum(len(body.decode("utf-8")) for body in suite.documents.values()), "批次软目标": TARGET}


def read(path: Path) -> Any:
    return json.loads(path.read_bytes())


def save(path: Path, obj: Any) -> None:
    data = json.dumps(obj, ensure_ascii=False, indent=2, allow_nan=False)
    pending = path.with_suffix(".tmp")
    pending.write_text(data, encoding="utf8")
    pending.replace(path)


def require(value: object, message: str) -> None:
    if not value:
        raise ValueError(message)


def verify_source() -> dict[str, int]:
    manifest = RUN / "中断证据.sha256"
    require(sha(manifest) == MANIFEST_SHA, "中断证据清单已变化")
    rows = manifest.read_text("utf8").splitlines()
    for row in rows:
        digest, name = row.split("  ", 1)
        path = RUN / name
        require(path.resolve() == path and path.is_relative_to(RUN) and sha(path) == digest, "原始证据有变更")
    result = {**check_inputs(), "首段证据匹配": len(rows)}
    if REVIEW.exists():
        other = REVIEW / "整理中断证据.sha256"
        require(sha(other) == REVIEW_SHA, "核查段清单已变化")
        frozen = other.read_text("utf8").splitlines()
        for row in frozen:
            digest, name = row.split("  ", 1)
            path = REVIEW / name
            require(
                path.resolve() == path and path.is_relative_to(REVIEW) and sha(path) == digest, "核查段证据有变更"
            )
        result["核查段证据匹配"] = len(frozen)
    return result


def prefix(path: Path, size: int, total: int) -> tuple[bytes, list[dict[str, Any]]]:
    lines = path.read_bytes().splitlines(keepends=True)
    rows = [json.loads(line) for line in lines]
    require(
        len(rows) == total and all(r["run_id"] == RID and r["seq"] == i for i, r in enumerate(rows, 1)),
        "源档案不连续或版本不符",
    )
    return b"".join(lines[:size]), rows


class Projection:
    """用解疑完成后的真实提交、失败和取消前的在途批次生成接续段。不变更原库终态。"""

    def __init__(self, root: Path, store: KnowledgeStore, *, organizing: bool = False) -> None:
        self.organizing = organizing
        original = REVIEW_SOURCE if organizing else SOURCE
        event_pos, trace_pos = (1044, 3123) if organizing else (625, 1788)
        terminal = "incomplete" if organizing else "failed"
        self.store = store
        self.repo = BuildRepository(store)
        target = store.path(RID)
        self.target = target
        target.mkdir(parents=True, exist_ok=False)
        for name in ("selection.json", "sources.json", "batches.json", "plan.json"):
            shutil.copy2(original / name, target / name)
        for name in ("source", "text"):
            shutil.copytree(original / name, target / name)
        raw, events = prefix(original / "events.jsonl", event_pos, 1046 if organizing else 631)
        before = events[event_pos - 1]
        require(
            before["status"] == "running"
            and events[624]["agent"] == "analyzer"
            and events[624]["batch_state"] == "failed"
            and events[624]["attempt"] == 1
            and events[406]["message"] == "解疑已完成。"
            and events[-1]["status"] == terminal
            and (
                (organizing and before["agent"] == "organizer" and events[1044]["agent"] == "organizer")
                or (not organizing and all(e["batch_state"] == "interrupted" for e in events[625:630]))
            ),
            "进度锚点错误",
        )
        (target / "events.jsonl").write_bytes(raw)
        journal = read(RUN / "构建提交.json")
        source = ((REVIEW if organizing else RUN) / "data/knowledge.sqlite").as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(source, uri=True)) as old, store.transaction() as conn:
            (row,) = old.execute("SELECT run_id,status,version_name,created_at FROM runs").fetchall()
            accepted = journal["受理回执"]
            require(
                row == (RID, terminal, accepted["version_name"], accepted["created_at"])
                and accepted["run_id"] == journal["版本编号"] == RID
                and journal["构建终态"] == "failed"
                and not old.execute("SELECT 1 FROM published_files").fetchone(),
                "原任务终态不符",
            )
            conn.execute(
                "INSERT INTO runs(run_id,status,phase,version_name,created_at) VALUES (?,?,?,?,?)",
                (RID, before["status"], before["phase"], row[2], row[3]),
            )
            for table in ("run_packages", "documents", "citations"):
                saved = old.execute("SELECT * FROM " + table + " WHERE run_id=?", (RID,)).fetchall()
                placeholders = ",".join("?" for _ in saved[0])
                conn.executemany(f"INSERT INTO {table} VALUES ({placeholders})", saved)
            manifest, inputs = store._sources(conn, RID)
            used = json.loads(
                old.execute("SELECT snapshot_json FROM build_usage WHERE run_id=?", (RID,)).fetchone()[0]
            )
        self.seconds = (used["time_limit_ms"] - used["elapsed_ms"]) / 1000
        docs = tuple(
            prepare_document(entry.doc_id, source_doc, batch_chars=TARGET)
            for entry, source_doc in zip(manifest.documents, inputs, strict=True)
        )
        self.run = prepare_batches(RID, docs, batch_chars=TARGET)
        require(
            read(target / "batches.json")
            == json.loads(json.dumps({"run_id": RID, "batches": [asdict(b) for b in self.run.batches]})),
            "原装批与资料不一致",
        )
        self.plan = validate_plan(
            (target / "plan.json").read_text("utf8"), tuple(b.batch_id for b in self.run.batches)
        )
        trace, records = prefix(original / "records/trace.jsonl", trace_pos, 3127 if organizing else 1797)
        require(
            records[990]["kind"] == records[1135]["kind"] == "阶段汇合"
            and all(records[n]["data"]["status"] == "candidate" for n in (990, 1135))
            and records[1782]["kind"] == "尝试失败"
            and records[1782]["data"]["batch"] == events[624]["batch"]
            and all(r["kind"] == "传输结束" for r in records[1783:1788]),
            "核查中断档案与进度不符",
        )
        self.completed = records[990]["data"]["completed"]
        self.attempts: dict[tuple[str, str | None], int] = {}
        self.reviewed: list[str] = []
        if organizing:
            self.reviewed = records[2873]["data"]["completed"]
            require(
                records[2873]["kind"] == "阶段汇合"
                and records[2873]["data"]["status"] == "candidate"
                and records[2873]["data"]["agent"] == "analyzer"
                and len(self.reviewed) == 6
                and set(self.reviewed) == set(self.plan.steps[2].inputs)
                and self.reviewed
                == [
                    r["data"]["batch"]
                    for r in records
                    if r["kind"] == "尝试完成" and r["data"]["agent"] == "analyzer"
                ]
                and records[2874]["kind"] == "实际派发"
                and records[2874]["data"]["agent"] == "organizer"
                and records[3122]["kind"] == "传输结束"
                and records[3123]["kind"] == "尝试失败"
                and records[3123]["data"]["agent"] == "organizer"
                and records[3123]["data"]["attempt"] == 1
                and records[3126]["data"]["status"] == "incomplete",
                "缺少整理中断前真实派发或核查完成证据",
            )
            self.attempts[("organizer", None)] = 1
        else:
            stopped = {r["data"]["batch"] for r in records[1788:1793]}
            self.attempts.update({("analyzer", batch): 1 for batch in stopped})
            self.attempts[("analyzer", before["batch"])] = 2
            require(
                all(r["kind"] == "尝试中断" for r in records[1788:1793])
                and records[1793]["data"]["completed"] == []
                and records[1793]["data"]["status"] == "failed"
                and stopped == {e["batch"] for e in events[625:630]}
                and len(stopped) == 5
                and set(self.completed) == set(self.plan.steps[2].inputs) == stopped | {before["batch"]},
                "未完成批次不符",
            )
        sink = self.repo.records(RID)
        sink._path.write_bytes(trace)
        sink._seq = trace_pos
        replay = True

        def output(kind: str, data: dict[str, object]) -> None:
            if not replay:
                sink(kind, data)

        self.trail = BuildTrail(output)
        for rec in records[:trace_pos]:
            data = rec["data"]
            if rec["kind"] == "阶段汇合":
                data["expected"] = tuple(data["expected"])
            self.trail(rec["kind"], data)
        replay = False
        self.history = [
            Progress(
                e["phase"],
                e["message"],
                e["agent"],
                e["batch"],
                e["elapsed_ms"],
                e["tool"],
                self.plan.as_payload() if e["seq"] == 4 else None,
                attempt=e.get("attempt"),
                batch_state=e.get("batch_state"),
            )
            for e in events[2:event_pos]
        ]
        require(events[3]["message"] == "构建计划已通过校验。", "规划位置错误")
        self.active = _ActiveBuild(phase=before["phase"], plan_sha=sha(target / "plan.json"))
        journal["中断前终态"] = journal.pop("构建终态")
        if organizing:
            journal["核查段终态"] = terminal
        journal["中断前观测耗时毫秒"] = journal.pop("观测耗时毫秒")
        journal["来源"] = "沿用上级目录唯一提交与受理回执。首段失败及中断结尾原样保留。"
        save(root / "构建提交.json", journal)
        save(root / "构建状态.json", asdict(self.repo.current(RID)))

    def restore(self, loop: ToolLoop, emit: EventSink) -> KnowledgeWorker:
        worker = KnowledgeWorker(loop, self.run, self.target / "text", self.target / "wiki", emit)
        if self.organizing:
            worker.restore_organizing(REVIEW_SOURCE)
        else:
            worker.restore_resolved(SOURCE)
        require(
            len(worker._checked) == (14 if self.organizing else 0) and len(worker._extracted) == 14, "恢复覆盖异常"
        )
        return worker


class Remaining(BuildGraph):
    def __init__(self, state: Projection, model: Model) -> None:
        super().__init__(ToolLoop(model), limits=BuildLimits(seconds=state.seconds))
        self.state = state

    async def _run(
        self,
        run: PreparedRun,
        worker: StageWorker,
        emit: EventSink,
        stop: asyncio.Event,
        meter: BuildMeter,
        progress: _GraphProgress,
    ) -> GraphResult:
        progress.completed["extractor"] = list(self.state.completed)
        if self.state.organizing:
            progress.completed["analyzer"] = list(self.state.reviewed)
            progress.state["analyzed"] = list(self.state.reviewed)
        progress.resume_attempts.update(self.state.attempts)
        start = 3 if self.state.organizing else 2
        result = await self._run_plan(
            Plan(self.state.plan.steps[start:]), run.run_id, worker, emit, stop, meter, progress
        )
        if result["status"] == "candidate":
            meter.checkpoint()
        return GraphResult(
            "cancelled" if stop.is_set() else result["status"],
            tuple(result["failures"]),
            tuple(result["analyzed"]),
            tuple(result["warnings"]),
        )


class RemainingChannel(Channel):
    async def receive_with_send(
        self, request: ModelRequest, on_send: Callable[[], None] | None
    ) -> AsyncIterator[ModelReply | TextDelta | None]:
        if request.role not in {"organizer", "analyst"}:
            self.halt("已完成阶段和原文对照不得再调用")
            raise RuntimeFailure("FORBIDDEN")
        async for part in super().receive_with_send(request, on_send):
            yield part


def offline(root: Path, *, organizing: bool = False) -> dict[str, Any]:
    """在临时副本中只模拟调度事件，确认原轨迹检查可正确处理跨段执行，不作发布。"""
    check: dict[str, Any] = verify_source()
    require(not root.resolve().is_relative_to(RUN) and not root.exists(), "离线检查只能用独立空目录")

    class Offline:
        def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply | TextDelta | None]:
            raise AssertionError("离线验收不得调用模型")

        async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
            require(stage.agent in ("analyzer", "organizer"), "不应重做已完成的阶段")
            if organizing:
                require(
                    stage.agent == "organizer" and list(stage.analyzed) == state.reviewed,
                    "仅可接续整理并保留核查结果",
                )

    with closing(KnowledgeStore(root / "data")) as store:
        state = Projection(root, store, organizing=organizing)

        async def emit(event: Progress) -> None:
            state.repo.progress(state.run, event)
            state.history.append(event)

        stub = Offline()
        with recording(state.trail):
            worker = state.restore(_build_worker_loop(stub), emit)
            require(not any(store.path(RID).glob("pages.json")), "不得提前发布")
            result = asyncio.run(Remaining(state, stub).run(state.run, stub, emit, asyncio.Event()))
            matched = state.trail.matches(state.run, state.history, result.analyzed)
            require(
                matched
                and not state.trail.matches(state.run, state.history[:-1], ())
                and result.status == "candidate"
                and len(result.analyzed) == 6,
                "调度轨迹预检未通过",
            )
        check.update(
            {
                "源状态": "incomplete" if organizing else "failed",
                "原始序号": 3123 if organizing else 1788,
                "保留提取": len(state.completed),
                "核查覆盖": len(worker._checked),
                "轨迹预检": matched,
                "原候选页": len(worker._pages),
                "原始剩余秒": state.seconds,
            }
        )
    verify_source()
    return check


async def build(model: Channel) -> None:
    info = {
        "开始时间": now(),
        "版本编号": RID,
        "前段终态": "incomplete",
        "档案接点": 3123,
        "进度接点": 1044,
        "前段证据清单摘要": REVIEW_SHA,
        "接续理由": "代理本机拦截重复编辑。保留整理前二十轮的档案与已提交操作，修正通用工具反馈后换上下文继续未完成的整理。",
    }
    save(DEST / "接续记录.json", info)
    with closing(KnowledgeStore(DEST / "data")) as store:
        state = Projection(DEST, store, organizing=True)
        with recording(state.trail):
            record(
                "整理接续",
                source=RID,
                original_terminal="incomplete",
                trace_position=3123,
                event_position=1044,
                original_trace_digest=sha(REVIEW_SOURCE / "records/trace.jsonl"),
                previous_events_digest=sha(REVIEW_SOURCE / "events.jsonl"),
                reason=info["接续理由"],
            )
            service = BuildService(
                MaterialIntake(store, {}, batch_chars=TARGET),
                state.repo,
                Remaining(state, model),
                lambda run, emit: state.restore(_build_worker_loop(model), emit),
            )
            await service._execute(RID, state.active, state.trail, checkpoint=(state.run, state.history))
            final = state.repo.current(RID)
            record(
                "构建终态",
                status=final.status,
                report=state.active.report.payload(),
                snapshot="wiki/",
                usage=state.active.usage.model_dump(mode="json") if state.active.usage else None,
            )
            save(DEST / "构建状态.json", asdict(final))
            save(DEST / "构建详情.json", state.repo.detail(RID))
            info.update({"结束时间": now(), "接续终态": final.status})
            save(DEST / "接续记录.json", info)
            print("同一构建接续终态", final.status, flush=True)
            require(final.status == "ready", "未通过正常发布，停止问答")
            with store.transaction() as conn:
                store.published_sources(conn, RID)


async def answers(model: Channel) -> None:
    require(
        read(DEST / "构建状态.json")["status"] == "ready" and read(DEST / "构建提交.json")["版本编号"] == RID,
        "未确认发布，不执行问答",
    )
    application = create_app(
        data_dir=DEST / "data", sample_root=DEST / "空样例", retry_from=None, bank_channel=model,
        bank_observer=bank_observers(DEST),
    )

    @application.middleware("http")
    async def disable_build(request: Request, call_next: Callable[[Request], Awaitable[Response]]) -> Response:
        if request.method != "GET" and "runs" in request.url.path.split("/"):
            return Response(status_code=403)
        return await call_next(request)

    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        config = uvicorn.Config(application, host="127.0.0.1", port=port, log_config=None, access_log=False)
        server = uvicorn.Server(config)
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            while not server.started:
                if task.done():
                    await task
                    raise RuntimeError("问答服务未启动")
                await asyncio.sleep(0.1)
            append(DEST / "隔离核验.jsonl", {"专属端口": port, "执行进程": os.getpid(), "只读构建": True})
            suite = load_pack(PACK)
            if suite.fingerprint != LEGACY_PACK:
                raise ValueError("历史接续只允许原批次冻结的评测包")
            lock = DEST / "评测包锁定.json"
            if not lock.exists():
                save(lock, {"评测包指纹": suite.fingerprint, "指定已发布版本": None})
            # 只有上述冻结指纹的旧批次允许按原口径接续，不能补填本期分母。
            with _lock(DEST):
                await asyncio.to_thread(_run_locked, f"http://127.0.0.1:{port}", DEST, suite,
                                        resume=True, published_id=None)
        finally:
            server.should_exit = True
            await task


async def execute(resume: bool) -> None:
    require(
        BANK_EVAL
        and all(p.resolve() == p for p in (DEST, DEST / "data", DEST / "空样例"))
        and not (DEST / "停止.json").exists(),
        "进程、路径或订阅检查未通过",
    )
    before = verify_source()
    if not resume:
        DEST.mkdir(exist_ok=False)
        (DEST / "空样例").mkdir()
    require(not any((DEST / "空样例").iterdir()), "样例须为空")
    os.environ["WIKI_BATCH_CHARS"] = str(TARGET)
    logging.basicConfig(
        filename=DEST / "运行.log",
        encoding="utf8",
        level=logging.INFO,
        format="%(asctime)s %(name)s %(levelname)s %(message)s",
    )
    logging.getLogger("httpx").setLevel(logging.WARNING)
    append(DEST / "隔离核验.jsonl", {**before, "进程": os.getpid(), "仅恢复问答": resume})
    verify(DEST)
    model = RemainingChannel(DEST)
    try:
        if not resume:
            await build(model)
        append(DEST / "隔离核验.jsonl", {**verify_source(), "阶段": "问答前"})
        await answers(model)
    finally:
        model.collect()
        append(DEST / "隔离核验.jsonl", {**verify_source(), "执行收尾": True})
        quota(DEST)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--continue-organizer", action="store_true")
    mode.add_argument("--answers", action="store_true")
    args = parser.parse_args()
    if not args.answers:
        with tempfile.TemporaryDirectory() as tmp:
            print(offline(Path(tmp) / "临时接续检查", organizing=True), flush=True)
    if not args.check:
        asyncio.run(execute(args.answers))
