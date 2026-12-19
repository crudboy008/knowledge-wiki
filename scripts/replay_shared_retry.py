"""只读回放第十五次的提取轨迹。实际数据留在原隔离目录，所有写入只在临时目录。

从项目根目录执行 python -m scripts.replay_shared_retry <原构建目录>。
使用历史任务格式和存档的规划。规范通读末行取当前实际范围。被拒参数已脱敏，用同类错误模拟。
第四批首次收到最后三轮拒绝后模拟传输中断，补跑为脚本应答。
不导入真实网关，不调用模型，不继续解疑、核查、发布或问答。
"""

import asyncio
import json
import sys
from collections import Counter, defaultdict, deque
from collections.abc import AsyncIterator
from pathlib import Path
from tempfile import TemporaryDirectory
from typing import Any

from backend.wiki.application.build_ports import Progress
from backend.wiki.application.build_records import recording
from backend.wiki.domain.materials import PreparedRun, digest
from backend.wiki.domain.preparation import prepare_batches, prepare_document
from backend.wiki.infrastructure.material_files import SourceManifest, read_source, write_preparation
from backend.wiki.runtime.build_graph import BuildGraph
from backend.tests.test_knowledge import LegacyKnowledgeWorker
from backend.wiki.runtime.knowledge_pages import initial_pages, snapshot_bytes
from backend.wiki.runtime.loop import ToolLoop
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, ToolCall, Usage

Row = dict[str, Any]  # 仅测试读取的本机构建档案，包含工具回执或文件变更。
SHARED = "wiki/entities/accel.md"  # 第十五次轨迹中有两批先后写入的冲突页。


def prepare(source: Path, sandbox: Path) -> PreparedRun:
    manifest = SourceManifest.model_validate_json((source / "sources.json").read_bytes())
    documents = tuple(prepare_document(entry.doc_id, read_source(source, entry), batch_chars=entry.batch_chars)
                      for entry in manifest.documents)
    target = documents[0].batch_chars
    assert target and all(doc.batch_chars == target for doc in documents)
    run = prepare_batches(manifest.run_id, documents, batch_chars=target)
    write_preparation(sandbox, run)
    for name in ("sources.json", "batches.json"):
        assert (sandbox / name).read_bytes() == (source / name).read_bytes(), f"重放清单不匹配 {name}"
    assert len(documents) == 10 and len(run.batches) == 4
    print("原始十份资料重新标准化，资料、证据定位和四批清单与档案逐字节一致。")
    return run


def refused(seq: int, row: Row) -> ToolCall:
    """被拒的真实目标和参数未知。只在原轮次触发同类技术错误。"""
    name = row["tool"]
    if row["code"] == "FORBIDDEN":
        args: Row = {"page_id": "_schema", "content": "只读页禁止写入。"}
    elif name == "read_lines":
        args = {"scope": "wiki", "target": "_schema", "start": 999, "end": 999}
    elif name == "write_page":
        args = {"page_id": f"offline-{seq}", "title": f"模拟拒绝{seq}", "content": "缺少引证"}
    else:
        args = {"page_id": "invalid", "content": "模拟缺少必填字段", "unexpected": True}
    return ToolCall(f"denied_{seq}", name, json.dumps(args))


class Replay:
    """按原工具交错顺序放行，不替代真实的候选写入、进展判定和批次调度。"""

    def __init__(self, source: Path, sandbox: Path) -> None:
        self.plan = (source / "plan.json").read_text(encoding="utf-8")
        self.sandbox = sandbox
        self.stop = asyncio.Event()
        self.steps: list[Row] = []
        self.changes: list[Row] = []
        self.turns: dict[tuple[str, int], list[int]] = defaultdict(list)
        trace = source / "records/trace.jsonl"
        with trace.open(encoding="utf-8") as stream:
            for line in stream:
                if not any(f'"kind":"{key}"' in line[:220] for key in ("文件变更", "工具回执", "工具拒绝")):
                    continue
                event = json.loads(line)
                row = dict(event["data"], seq=event["seq"])
                if event["kind"] == "文件变更":
                    self.changes.append(row)
                else:
                    self.turns[row["batch"], row["round"]].append(len(self.steps))
                    self.steps.append(row)
        assert len(self.changes) == 85 and len(self.steps) == 256
        assert sum("code" in row for row in self.steps) == 17
        self.original: dict[str, str] = {}
        for row in self.changes:
            path = row["path"]
            assert row["before"] == self.original.get(path)
            assert row["after_sha256"] == digest(row["after"].encode())
            self.original[path] = row["after"]
        for path, content in self.original.items():
            assert (source / path).read_bytes() == content.encode()
        shared = [r for r in self.changes if r["path"] == SHARED]
        assert [(r["seq"], r["batch"]) for r in shared] == [(368, "b0004"), (580, "b0003")]
        assert [len(r["after"].splitlines()) for r in shared] == [10, 14]
        assert shared[1]["after"].startswith(shared[0]["after"])
        self.turn: Counter[tuple[str, int]] = Counter()
        self.starts: dict[str, Row] = {}
        self.pending: dict[str, deque[int]] = {}
        self.gates = [asyncio.Event() for _ in range(len(self.steps) + 1)]
        self.gates[0].set()
        self.position = 0
        self.ids: dict[str, str] = {}  # 原续页凭据、疑问编号映射到本次新生成的编号。
        self.mutations: list[Row] = []
        self.dispatched: list[tuple[str, int]] = []
        self.done: list[str] = []
        self.failures: list[tuple[str, int, bool]] = []
        self.retry_reads: list[str] = []
        self.joined: list[str] = []
        self.error = ""
        self.confirmed_denials = 0  # 模拟断线前，第四批收到的最后三次拒绝回填数。

    def call(self, i: int) -> ToolCall:
        row = self.steps[i]
        if "code" in row:
            return refused(row["seq"], row)
        name, args = row["tool"], row["arguments"]
        if name == "read_lines" and json.loads(args).get("target") == "_schema":
            # 原档案从首行通读当时的规范。规范已换版，按本次入口通读，不能跳过实际查读。
            assert json.loads(args) == {"scope": "wiki", "target": "_schema", "start": 1, "end": 12}
            args = json.dumps(self.starts[row["batch"]]["规范读取入口"])
        if name in ("list_pages", "finish"):
            obj = json.loads(args)
            if obj.get("cursor"):
                obj["cursor"] = self.ids[obj["cursor"]]
            if obj.get("result", {}).get("issues"):
                obj["result"]["issues"] = [self.ids[key] for key in obj["result"]["issues"]]
            args = json.dumps(obj, ensure_ascii=False)
        return ToolCall(row["call_id"], name, args)

    def check_files(self) -> None:
        assert len(self.mutations) == len(self.changes), f"写入数量异常 {len(self.mutations)}"
        schema = snapshot_bytes(initial_pages()["_schema"])
        for old, new in zip(self.changes, self.mutations, strict=True):
            if old["seq"] == 9:
                # 仅初始化的规范页已换版，原始档案内容已在加载时逐字核验。
                assert old["path"] == "wiki/_schema.md" and old["before"] is None
                assert new["after"].encode() == schema
                old = dict(old, after_sha256=digest(schema))
            for key in ("path", "call_id", "batch", "before_sha256", "after_sha256"):
                assert old[key] == new[key], f"变更不一致，原事件 {old['seq']} 的 {key}"
        for path, content in self.original.items():
            expected = schema if path == "wiki/_schema.md" else content.encode()
            assert (self.sandbox / path).read_bytes() == expected, f"候选不一致 {path}"

    def retry(self, task: Row, turn: int) -> tuple[ToolCall, ...]:
        """仅模拟新一次的提取者决策。重新通读规范、原文及该批已提交的每一页。"""
        pages = [r["path"] for r in self.changes if r["batch"] == "b0004" and r["call_id"]]
        parts = task["本批入口"]
        name = "read_lines"
        if turn == 1:
            self.check_files()
            print("第四批补跑前，84 次变更的前后摘要与原记录一致，初始化规范页与当前规范逐字节一致。")
            args = [task["规范读取入口"]]
        elif turn == 2:
            args = [dict(scope="raw", target=p["doc_id"], start=p["start"], end=p["end"]) for p in parts]
        elif 3 <= turn < 3 + len(pages):
            path = pages[turn - 3]
            args = [dict(scope="wiki", target=Path(path).stem, start=1, end=len(self.original[path].splitlines()))]
        else:
            assert turn == 3 + len(pages)
            name = "finish"
            args = [{"result": {"fragments": [p["fragment_id"] for p in parts]}}]
        return tuple(ToolCall(f"retry_{turn}_{i}", name, json.dumps(a)) for i, a in enumerate(args))

    async def receive(self, request: ModelRequest) -> AsyncIterator[ModelReply]:
        if request.role == "builder":
            yield ModelReply(self.plan, usage=Usage(1, 1))
            return
        assert request.role == "extractor"
        task = json.loads(str(request.messages[1]["content"]))
        batch, attempt = task["当前批次"], task["本次尝试"]
        self.turn[batch, attempt] += 1
        turn = self.turn[batch, attempt]
        if turn == 1:
            assert len(request.messages) == 2
            if attempt == 1:
                self.starts[batch] = task
            else:
                assert batch == "b0004" and attempt == 2
                for key in ("计划中的任务", "当前批次", "本批入口", "规范读取入口"):
                    assert task[key] == self.starts[batch][key], f"补跑输入变化 {key}"
        if attempt == 1:
            if batch == "b0004" and turn == 19:
                # 原档案第 16–18 轮各拒绝一次。确认三次均回到下一次请求，再模拟连接中断。
                assert self.position == len(self.steps)
                receipts = request.messages[-5::2]
                assert len(receipts) == 3
                for message in receipts:
                    assert message["role"] == "tool"
                    result = json.loads(str(message["content"]))
                    assert result["ok"] is False and result["code"] == "FORBIDDEN"
                    self.confirmed_denials += 1
                raise ConnectionError("离线模拟传输中断")
            positions = self.turns[batch, turn]
            self.pending[batch] = deque(positions)
            await self.gates[positions[0]].wait()
            calls = tuple(self.call(i) for i in positions)
        else:
            calls = self.retry(task, turn)
        yield ModelReply(calls=calls, usage=Usage(1, 1))

    def record(self, kind: str, row: Row) -> None:
        if kind == "文件变更":
            self.mutations.append(row)
        elif kind == "实际派发" and row["agent"] == "extractor":
            self.dispatched.append((row["batch"], row["attempt"]))
        elif kind == "尝试失败" and row["agent"] == "extractor":
            self.failures.append((row["batch"], row["attempt"], row["retry"]))
        elif kind == "尝试完成" and row["agent"] == "extractor":
            self.done.append(row["batch"])
        elif kind == "阶段汇合" and row["agent"] == "extractor":
            self.joined = list(row["completed"])
            self.stop.set()  # 本轮只测真实失败所在的提取阶段，汇合后主动结束。
        elif kind in ("工具回执", "工具拒绝"):
            if row["attempt"] == 2:
                if kind == "工具拒绝":
                    self.error = f"补跑工具拒绝 {row.get('tool')} {row['reason']}"
                    self.stop.set()
                elif row["tool"] == "read_lines":
                    self.retry_reads.append(json.loads(row["arguments"])["target"])
                return
            old = self.steps[self.position]
            # 旧档案无拒绝编号。普通失败应保留模拟调用的编号，权限拒绝仍使用安全占位。
            if "code" in old:
                expected = (f"call_denied_{row['round']}_{row['position']}" if old["code"] == "FORBIDDEN"
                            else f"denied_{old['seq']}")
            else:
                expected = old["call_id"]
            if row.get("call_id") != expected or any(
                old.get(k) != row.get(k) for k in ("batch", "round", "tool", "code")
            ):
                self.error = f"事件 {old['seq']} 未复现 {kind} {row.get('tool')} {row.get('reason', '')}"
                self.stop.set()
                return
            if kind == "工具回执":
                for key in ("cursor", "issue_id"):
                    if prior := old["result"]["data"].get(key):
                        self.ids[prior] = row["result"]["data"][key]
            self.position += 1

    async def emit(self, progress: Progress) -> None:
        batch = progress.batch
        if not batch or self.error:
            return
        if progress.tool and progress.attempt == 1:
            active = self.pending[batch]
            i = active.popleft()
            assert i + 1 == self.position
            self.gates[i + 1].set()
            if active:
                await self.gates[active[0]].wait()
        elif progress.batch_state in ("failed", "succeeded"):
            print(progress.message)
            if progress.batch_state == "failed" and (batch != "b0004" or self.position != len(self.steps)):
                self.error = f"意外失败，已回放 {self.position} 个工具结果"
                self.stop.set()


async def run_replay(source: Path, sandbox: Path) -> None:
    run = prepare(source, sandbox)
    replay = Replay(source, sandbox)
    loop = ToolLoop(replay)
    worker = LegacyKnowledgeWorker(loop, run, sandbox / "text", sandbox / "wiki", replay.emit)
    with recording(replay.record):
        await BuildGraph(loop).run(run, worker, replay.emit, replay.stop)
    assert not replay.error, replay.error
    assert replay.position == len(replay.steps), f"工具轨迹提前结束于 {replay.position}"
    assert replay.confirmed_denials == 3, "传输中断前未收到最后三轮拒绝"
    expected = [b.batch_id for b in run.batches]
    assert Counter(replay.dispatched) == Counter([(b, 1) for b in expected] + [("b0004", 2)])
    assert replay.failures == [("b0004", 1, True)]
    assert sorted(replay.done) == sorted(replay.joined) == expected
    assert worker.audit().extracted == {part.fragment_id for b in run.batches for part in b.fragments}
    assert replay.retry_reads == (["_schema"] + [p.doc_id for p in run.batches[-1].fragments] +
                                  [Path(r["path"]).stem for r in replay.changes if r["batch"] == "b0004" and r["call_id"]])
    replay.check_files()
    print("调度记录", replay.dispatched, "提取完成顺序", replay.joined)
    print("成功工具 239 次按历史次序回放，四批规范通读使用现行末行，续页凭据和疑问编号按本次回执替换。")
    print("原 17 次拒绝缺少参数，按相同错误类别模拟。第四批收到最后三次只读页拒绝后，下一请求模拟传输中断。")
    print("第四批第 2 次按原任务和相同输入重新读取规范、4 份原文及 16 个当前页面，未重复写入。")
    print("第三批在第 580 条追加的 4 行与第四批第 368 条写入的 10 行均保留。共享页摘要",
          digest((sandbox / SHARED).read_bytes()))
    print("提取四批汇合，10 个片段实际通过。按验证范围停止，未做后续阶段、真实模型调用及发布。")


if __name__ == "__main__":
    if len(sys.argv) != 2 or not __debug__:
        raise SystemExit("请提供第十五次的原构建目录，且不要关闭断言。")
    with TemporaryDirectory(prefix="wiki-replay-") as temp:
        asyncio.run(run_replay(Path(sys.argv[1]), Path(temp)))
