"""只读历史提取失败档案，以脚本模型在临时目录验证同输入复测，止于提取汇合。"""

from __future__ import annotations

import argparse
import asyncio
import json
from collections import Counter
from collections.abc import AsyncIterator
from dataclasses import replace
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from backend.wiki.application.build_ports import Progress
from backend.wiki.application.build_records import recording
from backend.wiki.domain.materials import digest
from backend.wiki.infrastructure.material_files import write_preparation, write_snapshots
from backend.wiki.main import _build_worker_loop
from backend.wiki.runtime.build_graph import BuildGraph
from backend.wiki.runtime.knowledge import KnowledgeWorker
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, ToolCall, Usage
from scripts.replay_shared_retry import prepare


def hashes(root: Path) -> dict[str, str]:
    return {p.relative_to(root).as_posix(): digest(p.read_bytes()) for p in root.rglob("*") if p.is_file()}


class Recheck:
    """模拟查读和确认，不向提取者提供答案，不合成缺失事实。"""

    def __init__(self, source: Path) -> None:
        self.stop = asyncio.Event()
        self.turns: Counter[str] = Counter()
        self.reads: Counter[str] = Counter()
        self.local: list[str] = []
        self.sent: list[str] = []
        self.done: list[str] = []
        self.issues: list[str] = []
        self.sizes = {p.read_text("utf-8").splitlines()[1].removeprefix("name: "):
                      len(p.read_text("utf-8").splitlines()) for p in (source / "wiki").rglob("*.md")}
        self.expected: dict[str, list[str]] = {}
        self.edits = 0

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        assert request.role == "extractor", "复用计划或提取汇合范围错误"
        task = json.loads(str(request.messages[1]["content"]))
        batch = task["当前批次"]
        assert task["本次尝试"] == 1
        self.turns[batch] += 1
        turn = self.turns[batch]
        pages = [page["page_id"] for page in task["前次已写入的相关页"]]
        assert all(self.sizes[p["page_id"]] == p["line_count"] for p in task["前次已写入的相关页"])
        self.expected[batch] = pages
        parts = task["本批入口"]
        name = "read_lines"
        if turn == 1:
            assert len(request.messages) == 2
            args = [task["规范读取入口"]]
        elif turn == 2:
            args = [dict(scope="raw", target=p["doc_id"], start=p["start"], end=p["end"]) for p in parts]
        elif turn == 3 and pages:
            # 使用任务给出的实际页号和行数，同轮读取互不依赖的短页。
            args = [dict(scope="wiki", target=p["page_id"], start=1, end=p["line_count"])
                    for p in task["前次已写入的相关页"]]
        else:
            assert turn == (4 if pages else 3), "已存内容不能仅凭复核通过，需由模型补缺"
            name = "finish"
            args = [{"result": {"fragments": [p["fragment_id"] for p in parts]}}]
        calls = tuple(ToolCall(f"recheck_{batch}_{turn}_{i}", name, json.dumps(a)) for i, a in enumerate(args))
        yield ModelReply(calls=calls, usage=Usage(1, 1))

    def record(self, kind: str, row: dict[str, Any]) -> None:
        if kind == "复用候选":
            self.issues = [q["id"] for q in row["issues"]]
        elif kind == "复用核对":
            self.local.append(row["batch"])
        elif kind == "实际派发":
            self.sent.append(row["batch"])
        elif kind == "文件变更" and row.get("call_id"):
            self.edits += 1
        elif kind == "工具回执" and row.get("tool") == "read_lines" and row["result"]["ok"]:
            self.reads[row["batch"]] += 1
        elif kind == "阶段汇合" and row["agent"] == "extractor":
            self.done = row["completed"]
            self.stop.set()  # 验证到此为止，不派发解疑或其后的阶段。

    async def emit(self, event: Progress) -> None:
        if event.batch_state in ("failed", "succeeded") or event.phase == "规划":
            print(event.message)


async def replay(source: Path, sandbox: Path) -> None:
    before = hashes(source)
    run = replace(prepare(source, sandbox / "check"), run_id="r-offline-recheck")
    target = sandbox / run.run_id
    write_snapshots(target, run)
    write_preparation(target, run)
    model = Recheck(source)
    loop = _build_worker_loop(model)
    worker = KnowledgeWorker(loop, run, target / "text", target / "wiki", model.emit)
    with recording(model.record):
        result = await BuildGraph(loop, retry_from=source).run(run, worker, model.emit, model.stop)
    assert not result.failures, result.failures
    assert before == hashes(source), "原始任务发生变化"
    assert hashes(source / "wiki") == hashes(target / "wiki"), "提取快照与档案不符"
    assert model.edits == 0
    assert model.local == ["b0001"] and sorted(model.sent) == sorted(model.turns) == ["b0002", "b0003", "b0004"]
    assert len(model.issues) == 2 and len(model.sizes) == 42
    assert sorted(model.done) == sorted(batch.batch_id for batch in run.batches), model.done
    assert worker.audit().extracted == {p.fragment_id for b in run.batches for p in b.fragments}
    for b in run.batches:
        if b.batch_id in model.sent:
            assert model.reads[b.batch_id] == 1 + len(b.fragments) + len(model.expected[b.batch_id])
    print("本地复用计划和已完成批次", model.local, "模拟提取派发", model.sent)
    print("保留页面", len(model.sizes), "保留疑问", len(model.issues), "新建或改写页面", model.edits)
    print("各批复读历史页数", {name: len(keys) for name, keys in model.expected.items()})
    print("各批模拟请求数", dict(model.turns), "完整确认片段", len(worker.audit().extracted))
    print("原包逐文件摘要不变。只验证提取汇合，未调用真实模型、未发布、未问答。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, help="第十六次隔离实测原任务目录")
    with TemporaryDirectory() as temp:
        asyncio.run(replay(parser.parse_args().source, Path(temp)))
