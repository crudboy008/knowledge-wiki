"""仅在第三次独立建库的档案副本上接续整理。无原文提交、问答和整库重试入口。"""
from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import tempfile
from collections.abc import AsyncIterator, Callable, Iterator
from contextlib import closing
from dataclasses import asdict
from pathlib import Path
from typing import Any

from backend.wiki.application.build_ports import EventSink, Progress, StageTask
from backend.wiki.application.build_records import record, recording
from backend.wiki.application.build_service import BuildService, _ActiveBuild
from backend.wiki.application.build_trail import BuildTrail
from backend.wiki.application.material_intake import MaterialIntake
from backend.wiki.domain.plan import validate_plan
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.main import _build_worker_loop
from backend.wiki.model_route import BANK_EVAL
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, RuntimeFailure, TextDelta
from scripts.bank_build import BuildChannel, MANIFEST, TARGET, destination
from scripts.bank_channel import now, verify
from scripts.bank_continue import Projection, Remaining, read, require, save

# 本次授权只对应这个中断版本。保留中断传输记录，在失败收尾前分支。
RID = "r-7fbf49f4428e4f3e95a1a2178915bf50"
ROOT = destination(3)
SOURCE = ROOT / "data/runs" / RID
DEST = ROOT / "整理接续"
TRACE_END, EVENTS_END = 26032, 5327
TRACE_SHA = "87a6a8850564603d1d8044076d4f7697c74292c6bd40486390e4ec0012a080ad"
EVENTS_SHA = "eb9dbed92a6316849ee5e5826851ec3ea2165f08f97f08c9b18b259aa24d23e7"


def copy_prefix(name: str, target: Path, end: int, digest: str) -> Iterator[dict[str, Any]]:
    """逐行复核全档摘要，只将接点以内的字节留在独立目录。"""
    path = target / name
    path.parent.mkdir(parents=True, exist_ok=True)
    checksum = hashlib.sha256()
    with (SOURCE / name).open("rb") as source, path.open("xb") as out:
        for seq, line in enumerate(source, 1):
            checksum.update(line)
            row = json.loads(line)
            require(row["run_id"] == RID and row["seq"] == seq, "原档编号或序号错误")
            if seq <= end:
                out.write(line)
                yield row
    require(checksum.hexdigest() == digest, "原始档案已改变")


class OrganizerState(Projection):
    """复用原接续调度器。只导入原受理信息和已提交的可信前缀，不覆盖原任务终态。"""

    def __init__(self, root: Path, store: KnowledgeStore) -> None:
        self.store, self.repo = store, BuildRepository(store)
        self.organizing = True
        self.target = target = store.path(RID)
        target.mkdir(parents=True, exist_ok=False)
        for name in ("selection.json", "plan.json", "sources.json", "batches.json"):
            shutil.copy2(SOURCE / name, target / name)
        for name in ("source", "text"):
            shutil.copytree(SOURCE / name, target / name)
        events = list(copy_prefix("events.jsonl", target, EVENTS_END, EVENTS_SHA))
        before = events[-1]
        require(before["status"] == "running" and before["agent"] == "organizer"
                and events[3]["message"] == "构建计划已通过校验。", "中断进度不符")
        journal = read(ROOT / "构建提交.json")
        accepted = journal["受理回执"]
        uri = (ROOT / "data/knowledge.sqlite").as_uri() + "?mode=ro&immutable=1"
        with closing(sqlite3.connect(uri, uri=True)) as old, store.transaction() as conn:
            (row,) = old.execute("SELECT run_id,status,version_name,created_at FROM runs").fetchall()
            require(row == (RID, "failed", accepted["version_name"], accepted["created_at"])
                    and accepted["run_id"] == journal["版本编号"] == RID and journal["构建终态"] == "failed"
                    and not old.execute("SELECT 1 FROM published_files").fetchone(), "原库受理或未发布状态不符")
            conn.execute("INSERT INTO runs(run_id,status,phase,version_name,created_at) VALUES (?,?,?,?,?)",
                         (RID, before["status"], before["phase"], row[2], row[3]))
            for table in ("run_packages", "documents", "citations"):
                saved = old.execute("SELECT * FROM " + table + " WHERE run_id=?", (RID,)).fetchall()
                placeholders = ",".join("?" for _ in saved[0])
                conn.executemany(f"INSERT INTO {table} VALUES ({placeholders})", saved)
            manifest, inputs = store._sources(conn, RID)
            used = json.loads(old.execute("SELECT snapshot_json FROM build_usage WHERE run_id=?", (RID,)).fetchone()[0])
        require(used == read(ROOT / "构建详情.json")["usage"], "原耗时与用量不匹配")
        self.seconds = (used["time_limit_ms"] - used["elapsed_ms"]) / 1000
        require(0 < self.seconds <= 1966.172, "无有效剩余时间")
        require(len(inputs) == 50 and {x.display_name: hashlib.sha256(x.zh_bytes).hexdigest()
                for x in inputs} == read(MANIFEST), "50 份资料指纹不一致")
        docs = tuple(prepare_document(e.doc_id, doc, batch_chars=TARGET)
                     for e, doc in zip(manifest.documents, inputs, strict=True))
        self.run = prepare_batches(RID, docs, batch_chars=TARGET)
        batches = tuple(b.batch_id for b in self.run.batches)
        self.plan = validate_plan((target / "plan.json").read_text("utf8"), batches)
        require(len(self.plan.steps) == 4 and len(batches) == 25, "原计划阶段或批次数不一致")
        self.attempts = {("organizer", None): 1}
        self.completed = []
        self.reviewed = []
        sink = self.repo.records(RID)
        replay = True

        def output(kind: str, data: dict[str, object]) -> None:
            if not replay:
                sink(kind, data)

        self.trail = BuildTrail(output)
        for rec in copy_prefix("records/trace.jsonl", target, TRACE_END, TRACE_SHA):
            data = rec["data"]
            if rec["kind"] == "阶段汇合":
                data["expected"] = tuple(data["expected"])
                if data["agent"] == "extractor":
                    self.completed = data["completed"]
                if data["agent"] == "analyzer":
                    self.reviewed = data["completed"]
            self.trail(rec["kind"], data)
        require(set(self.completed) == set(self.reviewed) == set(batches), "提取或核查未完整汇合")
        sink._seq = TRACE_END
        replay = False
        self.history = [Progress(e["phase"], e["message"], e["agent"], e["batch"], e["elapsed_ms"], e["tool"],
                          self.plan.as_payload() if e["seq"] == 4 else None,
                          attempt=e.get("attempt"), batch_state=e.get("batch_state")) for e in events[2:]]
        self.active = _ActiveBuild(phase=before["phase"], plan_sha=hashlib.sha256((target / "plan.json").read_bytes()).hexdigest())
        save(root / "构建状态.json", asdict(self.repo.current(RID)))

    def restore(self, loop: ToolLoop, emit: EventSink) -> KnowledgeWorker:
        worker = KnowledgeWorker(loop, self.run, self.target / "text", self.target / "wiki", emit)
        worker.restore_organizing(SOURCE)
        require(len(worker._checked) == len(worker._extracted) == 50 and worker._organizer_handoff is not None
                and worker._organizer_handoff.sequence == TRACE_END, "整理接点或覆盖异常")
        return worker


class OnlyOrganizer(BuildChannel):
    async def receive_with_send(self, request: ModelRequest, on_send: Callable[[], None] | None
                                ) -> AsyncIterator[ModelReply | TextDelta | None]:
        if request.role != "organizer":
            self.halt("仅允许原任务整理接续")
            raise RuntimeFailure("FORBIDDEN")
        async for part in super().receive_with_send(request, on_send):
            yield part


async def check(root: Path) -> None:
    class Offline:
        calls = 0

        def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply | TextDelta | None]:
            raise AssertionError("预检禁止外发")

        async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
            self.calls += 1
            require(stage.agent == "organizer" and list(stage.analyzed) == state.reviewed, "不允许重做已完成阶段")

    with closing(KnowledgeStore(root / "data")) as store:
        state = OrganizerState(root, store)

        async def emit(event: Progress) -> None:
            state.repo.progress(state.run, event)
            state.history.append(event)

        stub = Offline()
        with recording(state.trail):
            worker = state.restore(_build_worker_loop(stub), emit)
            result = await Remaining(state, stub).run(state.run, stub, emit, asyncio.Event())
            require(stub.calls == 1 and result.status == "candidate" and len(result.analyzed) == 25
                    and state.trail.matches(state.run, state.history, result.analyzed)
                    and not state.trail.matches(state.run, state.history[:-1], ())
                    and not (state.target / "pages.json").exists(), "接续轨迹不符合预期")
            print("离线恢复通过，核查批次", len(result.analyzed), "候选页", len(worker._pages),
                  "疑问", len(worker._issues), "剩余秒数", state.seconds, "仅模拟派发一次整理", flush=True)


async def live() -> None:
    require(BANK_EVAL and DEST.resolve() == DEST and not DEST.exists(), "通道不符或已经接续，不得重复提交")
    with tempfile.TemporaryDirectory() as tmp:
        preflight = Path(tmp)
        verify(preflight)
        DEST.mkdir(exist_ok=False)
        for name in ("渠道核验.jsonl", "订阅额度.jsonl"):
            shutil.copy2(preflight / name, DEST / name)
    logging.basicConfig(filename=DEST / "运行.log", encoding="utf8", level=logging.WARNING,
                        format="%(asctime)s %(name)s %(message)s")
    logging.getLogger("backend.wiki.runtime.gateway").setLevel(logging.INFO)
    info: dict[str, Any] = {"开始时间": now(), "版本编号": RID, "前段终态": "failed", "进程": os.getpid(),
                            "档案接点": TRACE_END, "进度接点": EVENTS_END, "前段档案摘要": TRACE_SHA}
    save(DEST / "接续记录.json", info)
    with closing(KnowledgeStore(DEST / "data")) as store:
        state = OrganizerState(DEST, store)
        model = OnlyOrganizer(DEST)
        with recording(state.trail):
            record("整理接续", source=RID, original_terminal="failed", trace_position=TRACE_END,
                   event_position=EVENTS_END, original_trace_digest=TRACE_SHA,
                   previous_events_digest=EVENTS_SHA, reason="原整理因代理暂态转交被停止，仅继续整理。")
            service = BuildService(MaterialIntake(store, {}, batch_chars=TARGET), state.repo, Remaining(state, model),
                                   lambda run, emit: state.restore(_build_worker_loop(model), emit))
            await service._execute(RID, state.active, state.trail, checkpoint=(state.run, state.history))
            final = state.repo.current(RID)
            record("构建终态", status=final.status, report=state.active.report.payload(), snapshot="wiki/",
                   usage=state.active.usage.model_dump(mode="json") if state.active.usage else None)
            save(DEST / "构建状态.json", asdict(final))
            save(DEST / "构建详情.json", state.repo.detail(RID))
            info.update({"结束时间": now(), "接续终态": final.status, "本段可用秒数": state.seconds})
            save(DEST / "接续记录.json", info)
            print("接续终态", final.status, flush=True)
            if final.status == "ready":
                with store.transaction() as conn:
                    store.published_sources(conn, RID)
            require(final.status == "ready", "未通过正常发布，保留接续现场")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--check", action="store_true")
    mode.add_argument("--live", action="store_true")
    args = parser.parse_args()
    with tempfile.TemporaryDirectory() as tmp:
        asyncio.run(check(Path(tmp) / "整理预检"))
    if args.live:
        asyncio.run(live())
