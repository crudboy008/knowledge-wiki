"""构建状态、事件日志、报告和发布候选文件的持久化适配。"""

import json
import logging
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import asdict, dataclass
from os import replace
from pathlib import Path
from tempfile import NamedTemporaryFile
from typing import BinaryIO, cast

from pydantic import ValidationError

from ..application.build_records import RecordSink
from ..application.build_ports import Progress, ReleaseEvidence
from ..application.build_service import BuildFailure, BuildReport, EventBatch, EventData, FailureStatus
from ..domain.build_usage import BuildUsage
from ..domain.materials import BuildError, PreparedRun, RunRecord, digest, doc_summary
from ..runtime.archive import ArchiveFailure, RESTRICTED_EVENT, RoundStart, current_request
from ..runtime.protocol import ModelReply
from . import candidate_journal, request_journal, retry_ledger
from .maintenance import derivation_metadata
from .knowledge_store import KnowledgeStore, mark_preflight_failure, now, unavailable
from .library_repository import require_active_run
from .build_records import LocalRecords
from .resume_history import history, history_rows, progress_history, resume_catalog, resume_paths
from .material_files import _safe_path, json_bytes

_LOG = logging.getLogger(__name__)
_ACTIVE = {"queued", "running"}
_TERMINAL = {"ready", "failed", "incomplete", "cancelled"}
_EVENT_CACHE_BYTES = 4 * 1024 * 1024  # 每个仓库仅保留最近读取的一份验证前缀。
_EVENT_CACHE_COUNT = 4096  # 限制原始日志较短但解析对象较多时的内存。
_EVENT_KEYS = {
    "run_id", "seq", "status", "phase", "agent", "batch", "doc_ids", "message", "tool", "elapsed_ms", "at",
}


@contextmanager
def _local_storage() -> Iterator[None]:
    try:
        yield
    except (OSError, sqlite3.Error, ValueError):
        raise unavailable() from None


def _check_attempt(event: EventData) -> None:
    if "attempt" not in event and "batch_state" not in event:
        return  # 旧版及全局事件没有尝试字段。
    attempt = event.get("attempt")
    if (event["status"] != "running" or type(attempt) is not int or attempt not in (1, 2)
            or not isinstance(event["batch"], str) or not event["batch"]
            or (event["agent"], event["phase"]) not in (("extractor", "提取"), ("analyzer", "核查"))
            or ("batch_state" in event and (event["tool"] is not None or event["batch_state"] not in
                                             ("started", "succeeded", "failed", "interrupted")))):
        raise ValueError("批次事件不符合尝试、阶段或状态约束。")


@dataclass(frozen=True)
class _EventPrefix:
    path: Path  # 校验过的当前日志路径。
    run_id: str  # 此前逐条校验过的所属构建任务编号。
    raw: bytes  # 实际文件前缀，读取时重新逐字节核对。
    events: tuple[EventData, ...]  # 由对应字节逐条校验的事件，接口取得独立副本。


class _EventLog:
    """复用日志解析结果，仍检查磁盘前缀、连续序号和完整末行。"""

    def __init__(self) -> None:
        self._prefix: _EventPrefix | None = None  # 由现有仓库事务锁保护。

    def _load(self, stream: BinaryIO, path: Path, run: RunRecord) -> tuple[tuple[EventData, ...], bytes | None]:
        cached = self._prefix
        if cached is not None and (cached.path != path or cached.run_id != run.run_id):
            cached = None
        if cached is not None and stream.read(len(cached.raw)) != cached.raw:
            stream.seek(0)
            cached = None
        prefix = cached.events if cached is not None else ()
        raw: bytes | None = cached.raw if cached is not None else b""
        suffix: list[EventData] = []
        new_bytes = bytearray()
        terminal = bool(prefix) and prefix[-1]["status"] in _TERMINAL
        for sequence, line in enumerate(stream, len(prefix) + 1):
            if not line.endswith(b"\n"):
                raise ValueError("进度事件末行写入不完整。")
            event = json.loads(line)
            if (not isinstance(event, dict) or set(event) - {"usage", "attempt", "batch_state"} != _EVENT_KEYS
                    or event["run_id"] != run.run_id or type(event["seq"]) is not int or event["seq"] != sequence
                    or not isinstance(event["status"], str) or event["status"] not in _ACTIVE | _TERMINAL or terminal):
                raise ValueError("进度事件的字段、编号或顺序无效。")
            _check_attempt(event)
            if event.get("usage") is not None:
                try:
                    BuildUsage.model_validate(event["usage"])
                except ValidationError:
                    event.pop("usage")  # 可选用量损坏时保留原有事件编号。
            suffix.append(event)
            terminal = event["status"] in _TERMINAL
            if raw is not None:
                if len(raw) + len(new_bytes) + len(line) > _EVENT_CACHE_BYTES or sequence > _EVENT_CACHE_COUNT:
                    raw = None
                    new_bytes.clear()
                else:
                    new_bytes.extend(line)
        events = (*prefix, *suffix) if suffix else prefix
        if not events or (terminal and events[-1]["status"] != run.status):
            raise ValueError("进度事件与任务登记状态不一致。")
        if raw is not None and new_bytes:
            raw += new_bytes
        return events, raw

    def _remember(self, path: Path, run_id: str, events: tuple[EventData, ...], raw: bytes | None) -> None:
        self._prefix = None if raw is None else _EventPrefix(path, run_id, raw, events)

    def read(self, path: Path, run: RunRecord, after: int) -> tuple[tuple[EventData, ...], int, bool]:
        with path.open("rb") as stream:
            events, raw = self._load(stream, path, run)
        self._remember(path, run.run_id, events, raw)
        last = events[-1]
        sealed = last["status"] in _TERMINAL and last["phase"] is None
        return deepcopy(events[after:]), len(events), sealed

    def append(self, path: Path, run: RunRecord, progress: Progress, docs: list[str] | None = None) -> None:
        # 在同一文件句柄上检查并追加，避免前缀和追加落到两个不同文件。
        with path.open("r+b") as stream:
            events, raw = self._load(stream, path, run)
            event: EventData = {
                "run_id": run.run_id, "seq": len(events) + 1, "status": run.status, "phase": run.phase,
                "agent": progress.agent, "batch": progress.batch, "doc_ids": docs or [], "message": progress.message,
                "tool": progress.tool, "elapsed_ms": progress.elapsed_ms, "at": now(),
            }
            if progress.attempt is not None:
                event["attempt"] = progress.attempt
            if progress.batch_state is not None:
                event["batch_state"] = progress.batch_state
            _check_attempt(event)
            if progress.usage is not None:
                event["usage"] = progress.usage.model_dump(mode="json")
            encoded = (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")
            stream.write(encoded)
        if raw is not None and len(raw) + len(encoded) <= _EVENT_CACHE_BYTES and len(events) < _EVENT_CACHE_COUNT:
            # 调用者的资料列表与缓存中的响应对象保持隔离。
            event["doc_ids"] = list(cast(list[str], event["doc_ids"]))
            self._remember(path, run.run_id, (*events, event), raw + encoded)
        else:
            self._prefix = None


def _read_usage(connection: sqlite3.Connection, run_id: str) -> BuildUsage | None:
    row = connection.execute("SELECT snapshot_json FROM build_usage WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        return None
    try:
        return BuildUsage.model_validate_json(row[0])
    except ValidationError:
        return None  # 损坏的可选快照不影响任务状态、报告和订阅。


def _write_usage(connection: sqlite3.Connection, run_id: str, usage: BuildUsage | None) -> None:
    if usage is not None:
        connection.execute(
            "INSERT INTO build_usage (run_id, snapshot_json) VALUES (?, ?) "
            "ON CONFLICT(run_id) DO UPDATE SET snapshot_json=excluded.snapshot_json "
            "WHERE build_usage.snapshot_json <> excluded.snapshot_json",
            (run_id, usage.model_dump_json()),
        )


def _write_artifact(path: Path, data: bytes) -> str:
    """完整写入临时文件后替换，避免快照观察到半个 JSON。"""
    temporary_path = None
    try:
        with NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}-", delete=False) as temporary:
            temporary_path = Path(temporary.name)
            temporary.write(data)
        replace(temporary_path, path)
    finally:
        if temporary_path is not None:
            temporary_path.unlink(missing_ok=True)
    return digest(data)


class BuildRepository:
    def __init__(self, store: KnowledgeStore) -> None:
        self._store = store  # 与资料入库和发布复用同一写事务及本机连接。
        self._event_log = _EventLog()  # 仅复用已核对的进度事件解析，不改变日志格式。

    def records(self, run_id: str) -> RecordSink:
        with self._store.transaction() as db:
            resolving = db.execute("SELECT 1 FROM resolver_resumes WHERE run_id=?", (run_id,)).fetchone() is not None
            local_recovery = retry_ledger.protocol(db, run_id) is not None
            sealed = self._store.find_run(db, run_id).status not in ("queued", "running")
            output = None if sealed else LocalRecords(self._store.path(run_id))

        def guarded(kind: str, data: dict[str, object]) -> None:
            nonlocal sealed
            if sealed and kind not in ("回执计量", "本地传输已收尾"):
                raise ArchiveFailure()
            try:
                if kind in ("读取选定工具", "提交选定工具", "读取业务动作"):
                    from . import operation_receipts
                    handler = {
                        "读取选定工具": operation_receipts.load,
                        "提交选定工具": operation_receipts.commit,
                        "读取业务动作": operation_receipts.load_key,
                    }[kind]
                    with self._store.transaction() as connection:
                        handler(connection, run_id, data)
                    return
                if kind == "恢复预算":
                    if local_recovery:
                        with self._store.transaction() as connection:
                            cast(list[float], data["result"]).extend(retry_ledger.prior_budget(connection, run_id))
                    return
                if kind == "登记逻辑轮":
                    if not local_recovery:
                        raise request_journal.denied()
                    with self._store.transaction() as connection:
                        retry_ledger.prepare(connection, run_id, data, cast(RoundStart, data["start"]))
                    return
                if kind == "撤销请求写权":
                    with self._store.transaction() as connection:
                        retry_ledger.revoke(
                            connection, run_id, str(data["request_key"]), reason=str(data["reason"]),
                            retryable=data["retryable"] is True, ready_after=cast(float, data["ready_after"]),
                            stop_automatic=data.get("stop_automatic") is True,
                            cleanup_pending=data.get("cleanup_pending") is True,
                        )
                    return
                if kind == "本地传输已收尾":
                    with self._store.transaction() as connection:
                        retry_ledger.closed(connection, run_id, str(data["request_key"]))
                    return
                if kind == "选定模型结果":
                    with self._store.transaction() as connection:
                        retry_ledger.select(connection, run_id, str(data["request_key"]), cast(ModelReply, data["reply"]))
                    return
                if kind == "整理交付":
                    from uuid import uuid4
                    group = uuid4().hex
                    with self._store.transaction() as connection:
                        candidate_journal.begin_group(connection, run_id, {
                            "group_id": group, "agent": data["agent"], "operation": kind,
                            "before": {}, "after": {}, "moves": data["moves"],
                        })
                        candidate_journal.finish_group(connection, run_id, group)
                    return
                if kind == "核查提交依据":
                    with self._store.transaction() as connection:
                        candidate_journal.save_review(connection, run_id, data)
                    return
                if kind in ("暂存候选操作", "提交候选操作"):
                    with self._store.transaction() as connection:
                        if kind == "暂存候选操作":
                            candidate_journal.begin_group(connection, run_id, data)
                        else:
                            candidate_journal.finish_group(connection, run_id, str(data["group_id"]))
                    return  # 前后正文和回链不进入普通执行日志。
                if not local_recovery and kind == RESTRICTED_EVENT and data.get("action") == "计量预留":
                    with self._store.transaction() as connection:
                        request_journal.verify_dispatches(connection, run_id, self._store.path(run_id),
                                                          self._store.audit, apply=True, finished_only=True)
                        request_journal.prepare(connection, run_id, data, current_request.get())
                elif kind == "进入发送":
                    with self._store.transaction() as connection:
                        if local_recovery:
                            retry_ledger.enter(
                                connection, run_id, str(data["request_key"]), cast(str | None, data.get("charge_id")),
                                cast(int, data["input_hold"]), cast(int, data["output_hold"]),
                            )
                        else:
                            request_journal.enter(connection, run_id, data)
                        if resolving:
                            if data.get("agent") in ("builder", "extractor"):
                                raise ValueError("续接不允许再次规划或提取。")
                            changed = connection.execute(
                                "UPDATE resolver_resumes SET send_state='entered' WHERE run_id=? "
                                "AND COALESCE(json_extract(summary,'$.local_publish'),0)=0 "
                                "AND (send_state='entered' OR (send_state='pending' AND "
                                "?=CASE WHEN json_extract(summary,'$.only_organize')=1 THEN 'organizer' "
                                "WHEN json_extract(summary,'$.local_finish')=1 THEN 'analyzer' ELSE 'resolver' END))",
                                (run_id, data.get("agent")),
                            )
                            if changed.rowcount != 1:
                                raise ValueError("首次发送与已核准的续接步骤不符。")
                elif not local_recovery and kind == "传输结束" and not data.get("complete"):
                    with self._store.transaction() as connection:
                        connection.execute("UPDATE build_dispatches SET transport_ended=1 WHERE run_id=? "
                                           "AND charge_id=? AND state='sent'", (run_id, data["charge_id"]))
                        request_journal.verify_dispatches(connection, run_id, self._store.path(run_id),
                                                          self._store.audit, apply=True, finished_only=True)
                elif not local_recovery and kind == RESTRICTED_EVENT and data.get("action") in ("轮次请求失败", "轮次请求中断"):
                    with self._store.transaction() as connection:
                        connection.execute("UPDATE build_dispatches SET state='unsent' WHERE run_id=? "
                                           "AND request_key=? AND state='prepared'", (run_id, data.get("request_key")))
                elif kind == "回执计量":
                    with self._store.transaction() as connection:
                        if local_recovery:
                            ok = retry_ledger.settle(connection, run_id, str(data["charge_id"]),
                                                     data.get("input_tokens"), data.get("output_tokens"))
                        else:
                            row = connection.execute("SELECT request_key FROM build_dispatches WHERE run_id=? AND charge_id=?",
                                                     (run_id, data["charge_id"])).fetchone()
                            if not row:
                                raise request_journal.denied()
                            ok = request_journal.settle(connection, run_id, row[0], str(data["charge_id"]),
                                                        data.get("input_tokens"), data.get("output_tokens"))
                        closed = self._store.find_run(connection, run_id).status != "running"
                    if not ok:
                        raise request_journal.denied()
                    if closed:
                        return
            except (BuildError, sqlite3.Error, KeyError, ValueError, TypeError):
                raise ArchiveFailure() from None
            if output is None:
                raise ArchiveFailure()
            output(kind, data)
            if kind == "构建终态":
                sealed = True

        return guarded

    def reconcile(self, run_id: str, key: str, charge: str, incoming: int | None, outgoing: int | None) -> None:
        """只接受渠道核实过的终态。不启动执行器，也不把新回执追写进封存档。"""
        with self._store.transaction() as db:
            ok = request_journal.settle(db, run_id, key, charge, incoming, outgoing)
        if not ok:
            raise request_journal.denied()

    def current(self, run_id: str) -> RunRecord:
        with _local_storage():
            return self._store.get_run(run_id)
        raise AssertionError("无法取得构建状态。")

    def require_access(self, run_id: str) -> None:
        with _local_storage():
            self._store.require_active_run(run_id)

    def _snapshot_events(
        self, run: RunRecord, usage: BuildUsage | None = None, *, after: int = 0,
    ) -> tuple[tuple[EventData, ...], int]:
        path = _safe_path(self._store.path(run.run_id), "events.jsonl")
        if run.status in _TERMINAL:
            try:
                events, count, sealed = self._event_log.read(path, run, after)
            except ValueError:
                sealed = False  # 终态仍按原规则修复半写末行，并对整份日志复验。
            if not sealed:
                self._store._reconcile_terminal_event(run)
                events, count, _ = self._event_log.read(path, run, after)
            if events and usage is not None:
                # 终态事件的原序号与文件保留，接口补入同一事务读取的权威快照。
                events[-1]["usage"] = usage.model_dump(mode="json")
        else:
            events, count, _ = self._event_log.read(path, run, after)
        return events, count

    def detail(self, run_id: str, *, progress_only: bool = False) -> dict[str, object]:
        with _local_storage(), self._store.transaction() as connection:
            require_active_run(connection, run_id)
            run = self._store.find_run(connection, run_id)
            root = self._store.path(run_id)
            usage = _read_usage(connection, run_id)
            events, last_seq = self._snapshot_events(run, usage)
            package = connection.execute(
                "SELECT sources_sha256 FROM run_packages WHERE run_id=?", (run_id,),
            ).fetchone()
            derived = derivation_metadata(connection, run_id)
            if run.status == "ready" or (package is not None and package[0] is not None):
                lookup = self._store.published_sources if run.status == "ready" else self._store._sources
                manifest, sources = lookup(connection, run_id)
                documents = [doc_summary(entry.doc_id, source) for entry, source
                             in zip(manifest.documents, sources, strict=True)]
            else:
                documents = json.loads(_safe_path(root, "selection.json").read_bytes())
                failed_withdrawal = (derived is not None and derived["operation"] == "withdraw_source"
                                     and run.status == "failed" and package is None)
                if not isinstance(documents, list) or not documents and not failed_withdrawal:
                    raise ValueError("选材快照缺少已确认的资料。")
            rows = history_rows(connection, run_id)
            catalog = resume_catalog(connection) if progress_only else None
            detail: dict[str, object] = {
                "run": {**asdict(run), **(derived or {})}, "documents": documents, "plan": self._optional_json(root, "plan.json"),
                "report": self._optional_json(root, "report.json"), "events": events, "last_seq": last_seq,
                "usage": None if usage is None else usage.model_dump(mode="json"),
            }
        if catalog is not None:
            paths, unverified, gaps, latest_unverified = resume_paths(
                catalog, self._store, library_id=catalog.owners[run_id],
            )
            detail.update(progress_history(rows, run_id, paths, unverified, gaps, latest_unverified))
        else:
            detail.update(history(self._store, rows, run_id))
        return detail

    @staticmethod
    def _optional_json(root: Path, name: str) -> dict[str, object] | None:
        try:
            data = json.loads(_safe_path(root, name).read_bytes())
        except FileNotFoundError:
            return None
        if not isinstance(data, dict):
            raise ValueError("构建快照内容不是有效的对象。")
        return data

    def rename(self, run_id: str, name: str) -> RunRecord:
        name = name.strip()
        if not name:
            raise BuildError(422, "INVALID_INPUT", "新名称不能为空。")
        with _local_storage(), self._store.transaction() as connection:
            require_active_run(connection, run_id)
            state = self._store.find_run(connection, run_id)
            if state.status != "ready":
                raise BuildError(409, "RUN_NOT_READY", "只有已发布版本可以修改名称。")
            connection.execute("UPDATE runs SET version_name=? WHERE run_id=? AND status='ready'", (name, run_id))
            return self._store.find_run(connection, run_id)
        raise AssertionError("无法读取修改名称后的构建状态。")

    def request_cancel(self, run_id: str) -> RunRecord:
        with _local_storage(), self._store.transaction() as connection:
            require_active_run(connection, run_id)
            state = self._store.find_run(connection, run_id)
            if state.status not in _ACTIVE or state.cancel_requested:
                raise BuildError(409, "STATE_CHANGED", "当前任务已进入取消处理或已经结束。")
            connection.execute("UPDATE runs SET cancel_requested=1 WHERE run_id=? AND status=? AND cancel_requested=0",
                               (run_id, state.status))
            current = self._store.find_run(connection, run_id)
            try:
                path = _safe_path(self._store.path(run_id), "events.jsonl")
                self._event_log.append(path, current, Progress(state.phase or "准备资料", "已接受取消，将在安全边界停止。"))
            except (OSError, ValueError):
                _LOG.error("构建 %s 的取消事件写入异常，取消标记仍按业务登记生效。", run_id)
            return current
        raise AssertionError("无法读取请求取消后的构建状态。")

    def events(self, run_id: str, after: int) -> EventBatch:
        with _local_storage(), self._store.transaction() as connection:
            require_active_run(connection, run_id)
            run = self._store.find_run(connection, run_id)
            terminal = run.status in _TERMINAL
            usage = _read_usage(connection, run_id) if terminal else None
            events, last_seq = self._snapshot_events(run, usage, after=after)
            if after > last_seq:
                raise BuildError(409, "STATE_CHANGED", "构建事件游标已越界，请重新读取快照。")
            return EventBatch(events, last_seq, terminal)
        raise AssertionError("无法取得构建事件。")

    def progress(self, run: PreparedRun, progress: Progress) -> str | None:
        with _local_storage(), self._store.transaction() as connection:
            status = self._store.find_run(connection, run.run_id)
            if progress.batch is not None and progress.batch not in {b.batch_id for b in run.batches}:
                raise ValueError("构建事件指向了未分派批次。")
            if status.status != "running" or (status.cancel_requested and progress.batch_state != "interrupted"):
                raise BuildError(409, "STATE_CHANGED", "当前构建已停止接收执行进度。")
            root = self._store.path(run.run_id)
            plan_sha = None
            if progress.plan is not None:
                path = _safe_path(root, "plan.json")
                if progress.late_doc_ids and run.withdrawal is not None:
                    from .material_files import _write, preparation_bytes, read_verified

                    row = connection.execute("SELECT batches_sha256 FROM run_packages WHERE run_id=?", (run.run_id,)).fetchone()
                    number = len(run.withdrawal.late_doc_ids)
                    _write(root, f"plan-before-{number}.json", path.read_bytes())
                    _write(root, f"batches-before-{number}.json", read_verified(root, "batches.json", row[0]))
                    updated = _write_artifact(_safe_path(root, "batches.json"), preparation_bytes(run)[1])
                    connection.execute("UPDATE run_packages SET batches_sha256=? WHERE run_id=?", (updated, run.run_id))
                    connection.execute("UPDATE run_derivations SET details=? WHERE run_id=? AND operation='withdraw_source'",
                                       (json_bytes(asdict(run.withdrawal)).decode(), run.run_id))
                elif path.exists():
                    raise ValueError("本次构建已经登记过实际计划。")
                plan_sha = _write_artifact(path, json_bytes(progress.plan))
            docs = list(dict.fromkeys(
                fragment.doc_id for batch in run.batches if batch.batch_id == progress.batch
                for fragment in batch.fragments
            ))
            connection.execute("UPDATE runs SET phase=? WHERE run_id=?", (progress.phase, run.run_id))
            _write_usage(connection, run.run_id, progress.usage)
            current = self._store.find_run(connection, run.run_id)
            self._event_log.append(_safe_path(root, "events.jsonl"), current, progress, docs)
            return plan_sha
        raise AssertionError("无法登记构建进度。")

    def write_candidate(self, run_id: str, report: BuildReport, pages: bytes) -> dict[str, str]:
        with _local_storage(), self._store.transaction() as connection:
            state = self._store.find_run(connection, run_id)
            if state.status != "running" or state.cancel_requested:
                raise BuildError(409, "STATE_CHANGED", "当前构建已停止写入发布候选。")
            root = self._store.path(run_id)
            return {
                "report.json": _write_artifact(_safe_path(root, "report.json"), json_bytes(report.payload())),
                "pages.json": _write_artifact(_safe_path(root, "pages.json"), pages),
            }
        raise AssertionError("无法写入发布候选。")

    def publish_maintained(self, run: PreparedRun) -> RunRecord:
        with _local_storage():
            published = self._store.publish_maintained(run)
            with self._store.transaction():
                self._store._reconcile_terminal_event(published)
            return published
        raise AssertionError("无法读取撤回发布结果。")

    def publish(self, run_id: str, proof: ReleaseEvidence) -> RunRecord:
        with _local_storage():
            run = self._store.publish(run_id, proof)
            with self._store.transaction():
                self._store._reconcile_terminal_event(run)
            return run
        raise AssertionError("无法读取发布结果。")

    def finish(self, run_id: str, status: FailureStatus, report: BuildReport, usage: BuildUsage | None = None) -> RunRecord:
        with _local_storage():
            with self._store.transaction() as connection:
                state = self._store.find_run(connection, run_id)
                if state.status not in _ACTIVE:
                    return state
                terminal = "cancelled" if state.cancel_requested else status
                failures = report.failures
                try:
                    target = _safe_path(self._store.path(run_id), "report.json")
                    _write_artifact(target, json_bytes(report.payload()))
                except (OSError, ValueError):
                    if not state.cancel_requested:
                        terminal = "failed"
                        failures = (*failures, BuildFailure(state.phase or "准备资料", None, "构建报告无法完整写入。"))
                    _LOG.error("构建 %s 的诊断报告写入异常。", run_id)
                _write_usage(connection, run_id, usage)
                connection.execute(
                    "UPDATE runs SET status=?,phase=NULL,finished_at=?,failures_json=? "
                    "WHERE run_id=? AND status=? AND cancel_requested=?",
                    (terminal, now(), json.dumps([asdict(item) for item in failures], ensure_ascii=False), run_id,
                     state.status, state.cancel_requested),
                )
                if terminal == "failed":
                    mark_preflight_failure(connection, run_id)
                finished = self._store.find_run(connection, run_id)
            with self._store.transaction():
                self._store._reconcile_terminal_event(finished)
            return finished
        raise AssertionError("无法读取构建收尾结果。")
