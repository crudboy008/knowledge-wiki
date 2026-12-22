"""构建和资料登记使用的持久库，以及当前连接的临时会话结构。"""

import json
import sqlite3
import sys
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from threading import RLock
from typing import TYPE_CHECKING, BinaryIO

from ..application.build_ports import ReleaseEvidence
from ..model_route import ROUTE_LABEL
from ..domain.materials import (
    DEFAULT_LIBRARY_ID, BuildError, PreparedRun, RunRecord, SourceInput, UncheckedRange, digest, doc_summary,
)
from .library_repository import require_active_library, require_active_run, run_library
from .append_base import DerivedBase, load_append_base, restore_original_names
from .maintenance import derivation_metadata, require_base, require_chat_version, require_derivation_inputs
from . import retry_ledger
from .candidate_journal import replay, verify_candidate
from .request_journal import active_source, denied, require_clear, verify_dispatches
from .resume_history import resume_catalog, resume_paths
from .page_manifest import verify_release
from .material_files import (
    SourceManifest, json_bytes, read_source, read_verified, run_directory,
    write_preparation, write_snapshots,
)

if TYPE_CHECKING:
    from ..original_names import OriginalName

_SCHEMAS = Path(__file__).resolve().parent
_REQUIRED_ARTIFACTS = frozenset({"plan.json", "report.json", "pages.json", "wiki/_index.md"})
_TERMINAL_MESSAGES = {
    "ready": "发布完成。",
    "failed": "构建执行失败。",
    "incomplete": "构建产物校验未通过。",
    "cancelled": "构建已取消。",
}


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="microseconds")


def unavailable() -> BuildError:
    return BuildError(500, "STORAGE_ERROR", "当前版本的资料或知识文件无法通过本地校验。")


@dataclass(frozen=True, kw_only=True)
class _ContinuedRun(RunRecord):
    latest_run_id: str  # 列表中已有明确同库后继的构建对应的最新任务编号。


def _run_record(
    row: sqlite3.Row, unchecked: tuple[UncheckedRange, ...] = (), *, latest_run_id: str | None = None,
) -> RunRecord:
    fields = (row["run_id"], row["status"], row["version_name"], row["phase"],
              row["created_at"], row["finished_at"], bool(row["cancel_requested"]), unchecked)
    if latest_run_id is not None:
        return _ContinuedRun(*fields, latest_run_id=latest_run_id)
    return RunRecord(*fields)


def _new_event(run: RunRecord, sequence: int, message: str) -> bytes:
    event = {
        "run_id": run.run_id, "seq": sequence, "status": run.status, "phase": run.phase,
        "agent": None, "batch": None, "doc_ids": [], "message": message, "tool": None,
        "elapsed_ms": None, "at": run.finished_at or now(),
    }
    return (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8")


def mark_preflight_failure(db: sqlite3.Connection, run_id: str) -> None:
    """仅正常收尾且未跨过同步发送标记时可重新确认。崩溃恢复不调用。"""
    db.execute("UPDATE resolver_resumes SET send_state='preflight_failed' "
               "WHERE run_id=? AND send_state='pending'", (run_id,))


def _take_runtime_lease(directory: Path) -> BinaryIO:
    """同库通用执行者退出前，另一进程不能回收其轮次或传输名额。"""
    path = directory / "knowledge.runtime.lock"
    if path.is_symlink():
        raise unavailable()
    lease = path.open("a+b")
    try:
        lease.seek(0)
        if sys.platform == "win32":
            import msvcrt

            msvcrt.locking(lease.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl

            fcntl.flock(lease.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        return lease
    except OSError:
        lease.close()
        raise BuildError(409, "BUSY", "当前数据目录仍由另一构建服务占用。") from None


class KnowledgeStore:
    """单进程复用一条业务连接，写事务在同一把锁下串行执行。"""

    def __init__(self, data_dir: Path, *, audit: Path | None = None,
                 recovery_destination: str | None = None, original_names_table: Path | None = None) -> None:
        self.recovery_destination = recovery_destination
        self.original_names_table = original_names_table
        self.audit = audit  # 专用网页注入的本机回执目录，普通入口为空。
        self.data_dir = data_dir.resolve()
        self.data_dir.mkdir(parents=True, exist_ok=True)
        database = self.data_dir / "knowledge.sqlite"
        run_root = self.data_dir / "runs"
        if not database.exists() and run_root.exists() and any(run_root.iterdir()):
            raise unavailable()
        self._lock = RLock()
        self._unchecked: dict[str, tuple[UncheckedRange, ...]] = {}  # 从已校验的发布报告恢复，版本不可变。
        self._runtime_lease = _take_runtime_lease(self.data_dir) if recovery_destination is not None else None
        try:
            self._connection = sqlite3.connect(database, check_same_thread=False, isolation_level=None)
        except BaseException:
            if self._runtime_lease is not None:
                self._runtime_lease.close()
            raise
        try:
            connection = self._connection
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys=ON")
            connection.execute("PRAGMA temp_store=MEMORY")
            if connection.execute("PRAGMA foreign_keys").fetchone()[0] != 1:
                raise RuntimeError("SQLite 业务连接未启用外键检查。")
            connection.executescript((_SCHEMAS / "knowledge_schema.sql").read_text(encoding="utf-8"))
            connection.executescript((_SCHEMAS / "conversation_schema.sql").read_text(encoding="utf-8"))
            connection.executescript((_SCHEMAS / "maintenance.sql").read_text(encoding="utf-8"))
            with self.transaction() as db:
                columns = {row["name"] for row in db.execute("PRAGMA table_info(run_derivations)")}
                if "operation" not in columns:
                    db.execute("ALTER TABLE run_derivations ADD COLUMN operation TEXT NOT NULL DEFAULT 'append' "
                               "CHECK(operation IN ('append','page_change','withdraw_source'))")
                if "details" not in columns:
                    db.execute("ALTER TABLE run_derivations ADD COLUMN details TEXT NOT NULL DEFAULT '{}' "
                               "CHECK(json_valid(details))")
            self._recover()
        except BaseException:
            self.close()
            raise

    def close(self) -> None:
        with self._lock:
            self._connection.close()
            if self._runtime_lease is not None:
                self._runtime_lease.close()

    @contextmanager
    def transaction(self) -> Iterator[sqlite3.Connection]:
        """为构建和后续会话服务提供同连接、同锁的业务事务。"""
        with self._lock:
            connection = self._connection
            connection.execute("BEGIN IMMEDIATE")
            try:
                yield connection
                connection.commit()
            except BaseException:
                connection.rollback()
                raise

    def _recover(self) -> None:
        with self.transaction() as connection:
            self.recovered_runs = tuple(
                _run_record(row) for row in connection.execute(
                    "SELECT * FROM runs WHERE status IN ('queued','running')"
                )
            )  # 本次启动收尾前记录的遗留活动任务，用于排查进程中断。
            from .interrupted_build import note_interruption
            if self._runtime_lease is None and any(
                retry_ledger.protocol(connection, run.run_id) is not None for run in self.recovered_runs
            ):
                raise unavailable()
            for run in self.recovered_runs:
                status = "cancelled" if run.cancel_requested else "failed"
                note_interruption(connection, self.path(run.run_id), status)
                retry_ledger.recover(connection, run.run_id, cancelled=run.cancel_requested)
                failures = [] if run.cancel_requested else [
                    {"phase": run.phase or "准备资料", "batch": None, "reason": "上次服务中断，构建未完成。"},
                ]
                connection.execute(
                    "UPDATE runs SET status=?, phase=NULL, finished_at=?, failures_json=? WHERE run_id=?",
                    (status, now(), json.dumps(failures, ensure_ascii=False), run.run_id),
                )
            if self._runtime_lease is not None:
                retry_ledger.recover_closed_tasks(connection)
            # 进入发送的标记先于传输提交。仅登记而未进入发送的旧笔才可撤销预留。
            connection.execute("UPDATE build_dispatches SET state='unsent' WHERE state='prepared'")
            for row in connection.execute("SELECT run_id FROM wiki_versions"):
                run_id: str = row[0]
                try:
                    self._verify_published(connection, run_id)
                except BuildError:
                    continue  # 保留历史登记，当前版本访问时显式报错。
                self._register_keys(connection, run_id)
            terminal = tuple(
                _run_record(row) for row in connection.execute("SELECT * FROM runs WHERE finished_at IS NOT NULL")
            )
        errors: list[str] = []
        for run in terminal:
            try:
                self._reconcile_terminal_event(run)
            except (OSError, ValueError):
                errors.append(run.run_id)
        self.recovery_event_errors = tuple(errors)  # 重启时事件文件校验失败的任务编号，交由运行器报告。

    def _reconcile_terminal_event(self, run: RunRecord) -> None:
        """按已提交终态补齐事件，识别一次尚未写完的末行。"""
        path = self.path(run.run_id) / "events.jsonl"
        if path.resolve() != path:
            raise ValueError("构建事件路径存在不可用的链接。")
        with path.open("r+b") as file:
            count = 0
            terminal = False
            while True:
                line_start = file.tell()
                line = file.readline()
                if not line:
                    break
                if not line.endswith(b"\n"):
                    file.seek(line_start)
                    file.truncate()
                    break
                entry = json.loads(line)
                count += 1
                if (not isinstance(entry, dict) or entry.get("run_id") != run.run_id
                        or type(entry.get("seq")) is not int or entry["seq"] != count or terminal):
                    raise ValueError("当前任务事件中的编号不连续或终态重复。")
                status = entry.get("status")
                if not isinstance(status, str):
                    raise ValueError("构建事件缺少有效的状态。")
                if status in _TERMINAL_MESSAGES:
                    if status != run.status or entry.get("phase") is not None:
                        raise ValueError("终态事件与已提交状态不一致。")
                    terminal = True
            if not terminal:
                file.write(_new_event(run, count + 1, _TERMINAL_MESSAGES[run.status]))

    @staticmethod
    def _register_keys(connection: sqlite3.Connection, run_id: str) -> None:
        connection.execute("INSERT INTO published_keys VALUES (?)", (run_id,))
        connection.execute(
            "INSERT INTO doc_keys SELECT run_id,doc_id FROM documents WHERE run_id=?", (run_id,),
        )
        connection.execute(
            "INSERT INTO citation_keys SELECT run_id,doc_id,cid FROM citations WHERE run_id=?", (run_id,),
        )

    def path(self, run_id: str) -> Path:
        """由服务端版本编号生成该次任务的目录。"""
        return run_directory(self.data_dir, run_id)

    def find_run(self, connection: sqlite3.Connection, run_id: str) -> RunRecord:
        row = connection.execute("SELECT * FROM runs WHERE run_id=?", (run_id,)).fetchone()
        if row is None:
            raise BuildError(404, "NOT_FOUND", "构建任务不存在。")
        return _run_record(row, self._unchecked.get(run_id, ()))

    def get_run(self, run_id: str) -> RunRecord:
        with self._lock:
            return self.find_run(self._connection, run_id)

    def require_active_run(self, run_id: str) -> None:
        with self._lock:
            require_active_run(self._connection, run_id)

    def trace_package(self, run_id: str) -> tuple[RunRecord, dict[str, str]]:
        """以同一连接的只读查询取得构建状态和三个追溯清单的登记摘要。"""
        with self._lock:
            require_active_run(self._connection, run_id)
            run = self.find_run(self._connection, run_id)
            row = self._connection.execute(
                "SELECT sources_sha256,batches_sha256 FROM run_packages WHERE run_id=?", (run_id,),
            ).fetchone()
            if run.finished_at is None or row is None or not all(row):
                return run, {}
            files: dict[str, str] = {"sources.json": row[0], "batches.json": row[1]}
            if run.status == "ready":
                published = self._connection.execute(
                    "SELECT sha256 FROM published_files WHERE run_id=? AND relative_path='pages.json'", (run_id,),
                ).fetchone()
                if published is not None:
                    files["pages.json"] = published[0]
            return run, files

    def trace_page_digests(self, run_id: str) -> dict[str, str]:
        """追溯索引首次读取时取得冻结的发布页摘要。"""
        with self._lock:
            return dict(self._connection.execute(
                "SELECT relative_path,sha256 FROM published_files WHERE run_id=? AND relative_path LIKE 'wiki/%'", (run_id,),
            ))

    def list_runs(self) -> tuple[RunRecord, ...]:
        with self._lock:
            query = "SELECT * FROM runs ORDER BY created_at DESC, run_id DESC"
            rows = [(row, self._unchecked.get(row["run_id"], ())) for row in self._connection.execute(query)]
            catalog = resume_catalog(self._connection)
        paths, _, _, latest_unverified = resume_paths(catalog, self)
        result: list[RunRecord] = []
        for row, unchecked in rows:
            task = row["run_id"]
            path = paths.get(task) if task not in latest_unverified else None
            latest = path[-1] if path is not None and path[-1] != task else None
            result.append(_run_record(row, unchecked, latest_run_id=latest))
        return tuple(result)

    def require_active_library(self, library_id: str) -> None:
        with self._lock:
            require_active_library(self._connection, library_id)

    def derivation(self, run_id: str) -> dict[str, object] | None:
        with self._lock:
            return derivation_metadata(self._connection, run_id)

    def derived_base(self, connection: sqlite3.Connection, run_id: str) -> DerivedBase:
        manifest, sources = self.published_sources(connection, run_id)
        digests = dict(connection.execute(
            "SELECT relative_path,sha256 FROM published_files WHERE run_id=?", (run_id,),
        ))
        digests["batches.json"] = connection.execute(
            "SELECT batches_sha256 FROM run_packages WHERE run_id=?", (run_id,),
        ).fetchone()[0]
        from .page_history import heads

        base = load_append_base(self.path(run_id), manifest, sources, digests)
        if base.issues:
            from ..runtime.operation_journal import unpack
            _, stored, _, _ = unpack(replay(connection, run_id).entries)
            declared = {item.id for item in base.issues}
            if stored and (stored.keys() != declared or any(item.version_id != run_id for item in stored.values())):
                raise ValueError("基础版的疑问视图与有效提交不一致。")
            if stored:
                # 正文可见状态和有效处置仍由发布视图确认。日志补回真实的查读与调用号。
                base = replace(base, issues=tuple(
                    replace(item, resolution_calls=stored[item.id].resolution_calls,
                            resolution_facts=stored[item.id].resolution_facts)
                    for item in base.issues
                ))
        deleted = frozenset(key for key, row in heads(connection, run_id).items()
                            if row["sha256"] is None and row["action"] == "delete" and row["actor"] == "human")
        return restore_original_names(
            replace(base, deleted_page_ids=deleted), self._original_name_entries(connection, run_id),
        )

    def _original_name_entries(self, connection: sqlite3.Connection, run_id: str) -> dict[str, "OriginalName"]:
        if self.original_names_table is None:
            return {}
        from ..original_names import _load_table, effective_entries

        return effective_entries(self, connection, run_id, _load_table(self.original_names_table))

    def reserve_append(
        self, version_name: str | None, prepare: Callable[[DerivedBase], PreparedRun],
        *, library_id: str, base_run_id: str, action_key: str, fingerprint: str,
    ) -> tuple[RunRecord, PreparedRun | None]:
        try:
            with self.transaction() as db:
                require_active_library(db, library_id)
                action_key = "append:" + digest(action_key.encode())
                previous = db.execute(
                    "SELECT run_id,fingerprint FROM run_derivations WHERE library_id=? AND action_key=?",
                    (library_id, action_key),
                ).fetchone()
                if previous is not None:
                    if previous["fingerprint"] != fingerprint:
                        raise BuildError(409, "KEY_CONFLICT", "该动作去重键已经用于其他内容。")
                    return self.find_run(db, previous["run_id"]), None
                require_base(db, library_id, base_run_id)
                if db.execute("SELECT 1 FROM runs WHERE status IN ('queued','running')").fetchone():
                    raise BuildError(409, "BUSY", "已有构建占用执行名额。")
                try:
                    base = self.derived_base(db, base_run_id)
                except (BuildError, OSError, ValueError) as error:
                    raise BuildError(409, "BASE_UNAVAILABLE", "无法核实基版资料，未受理追加。") from error
                last = db.execute(
                    "SELECT MAX(CAST(substr(doc_id,2) AS INTEGER)) FROM documents "
                    "JOIN library_run_index USING(run_id) WHERE library_id=?", (library_id,),
                ).fetchone()[0]
                # 已受理但未写入 documents 的中断任务仍占用其已分配编号。
                reserved = db.execute(
                    "SELECT MAX(CAST(substr(json_extract(item.value,'$[0]'),2) AS INTEGER)) "
                    "FROM run_derivations, json_each(selection) AS item WHERE library_id=?", (library_id,),
                ).fetchone()[0]
                prepared = prepare(replace(base, next_doc_number=max(last or 0, reserved or 0) + 1))
                run = self._register_prepared(db, prepared, library_id, version_name)
                new = prepared.documents[len(base.documents):]
                db.execute(
                    "INSERT INTO run_derivations(run_id,library_id,base_run_id,origin_run_id,action_key,"
                    "fingerprint,inherited_count,new_count,selection) VALUES(?,?,?,?,?,?,?,?,?)",
                    (run.run_id, library_id, base_run_id, run.run_id, action_key, fingerprint,
                     len(base.documents), len(new),
                     json.dumps([(doc.doc_id, doc.source.display_name, digest(doc.source.zh_bytes)) for doc in new],
                                ensure_ascii=False)),
                )
                from .page_history import inherit

                inherit(self, db, run.run_id, base_run_id)
                return run, prepared
        except (OSError, ValueError, sqlite3.Error) as error:
            raise BuildError(500, "STORAGE_ERROR", "无法准备追加版本，请核对任务列表。") from error

    def reserve_withdrawal(
        self, run_id: str, *, library_id: str, base_run_id: str, doc_id: str, action_key: str, fingerprint: str,
        check_manifest: Callable[[PreparedRun], None] | None = None,
    ) -> tuple[RunRecord, PreparedRun | None]:
        from .withdrawal_store import reserve_withdrawal

        return reserve_withdrawal(self, run_id, library_id=library_id, base_run_id=base_run_id, doc_id=doc_id,
                                  action_key=action_key, fingerprint=fingerprint, check_manifest=check_manifest)

    def reserve(
        self, run_id: str, version_name: str | None,
        prepare: Callable[[Callable[[str], dict[str, SourceInput]]], PreparedRun],
        *, library_id: str = DEFAULT_LIBRARY_ID, resume_run_id: str | None = None,
    ) -> tuple[RunRecord, PreparedRun]:
        """在串行写事务中复用已发布资料并登记排队任务和输入快照。"""
        try:
            with self.transaction() as connection:
                require_active_library(connection, library_id)
                if connection.execute("SELECT 1 FROM runs WHERE status IN ('queued','running')").fetchone():
                    raise BuildError(409, "BUSY", "已有构建占用执行名额。")

                def lookup(base_run_id: str) -> dict[str, SourceInput]:
                    if run_library(connection, base_run_id) != library_id:
                        raise BuildError(409, "STATE_CHANGED", "构建只能复用本知识库的版本。")
                    if resume_run_id is not None:
                        if (base_run_id != resume_run_id
                                or self.find_run(connection, base_run_id).status not in ("failed", "cancelled")):
                            raise BuildError(409, "STATE_CHANGED", "只能继续本库提取失败或已取消的任务。")
                        if connection.execute("SELECT 1 FROM extraction_resumes WHERE source_id=?",
                                              (base_run_id,)).fetchone():
                            raise denied()
                        if derivation_metadata(connection, base_run_id) is not None:
                            raise BuildError(409, "STATE_CHANGED", "追加续接必须先核对原任务的恢复预览。")
                        active_source(connection, base_run_id)
                        if verify_dispatches(connection, base_run_id, self.path(base_run_id), self.audit, apply=True) is None:
                            raise denied()
                        require_clear(connection, base_run_id)
                        manifest, sources = self._sources(connection, base_run_id)
                    else:
                        require_chat_version(connection, base_run_id)
                        manifest, sources = self.published_sources(connection, base_run_id)
                        names = self._original_name_entries(connection, base_run_id)
                        sources = tuple(
                            replace(source, display_name=entry.original_name)
                            if (entry := names.get(document.doc_id)) is not None
                            and (entry.name, entry.sha256) == (document.name, document.snapshot.sha256)
                            else source
                            for document, source in zip(manifest.documents, sources, strict=True)
                        )
                    return {entry.doc_id: source for entry, source in zip(manifest.documents, sources, strict=True)}

                prepared = prepare(lookup)
                run = self._register_prepared(connection, prepared, library_id, version_name)
                if resume_run_id is not None:
                    connection.execute("INSERT INTO extraction_resumes VALUES(?,?,?,?)",
                                       (resume_run_id, library_id, "", run_id))
        except (ValueError, OSError, sqlite3.Error) as error:
            # 提交结果可能不明时保留隔离目录和数据库状态，供当前版本核实。
            raise BuildError(500, "STORAGE_ERROR", "受理写入失败，请重新读取构建列表核实状态。") from error
        return run, prepared

    def _register_prepared(
        self, connection: sqlite3.Connection, prepared: PreparedRun, library_id: str, version_name: str | None,
        *, recovery_predecessor: str | None = None, legacy_baseline: tuple[int, int, float] | None = None,
    ) -> RunRecord:
        """用调用方持有的串行事务写入排队记录与输入快照。"""
        run_id = prepared.run_id
        created_at = now()
        connection.execute(
            "INSERT INTO runs (run_id,status,version_name,created_at) VALUES (?,'queued',?,?)",
            (run_id, version_name, created_at),
        )
        connection.execute("INSERT INTO library_run_membership VALUES (?,?)", (run_id, library_id))
        run = self.find_run(connection, run_id)
        connection.execute(
            "INSERT INTO run_packages (run_id,confirmed_at,destination) VALUES (?,?,?)",
            (run_id, created_at, "本地撤回，无外发" if prepared.withdrawal is not None and not prepared.batches else ROUTE_LABEL),
        )
        retry_ledger.register(connection, run_id, recovery_predecessor or prepared.resume_run_id,
                              self.recovery_destination, legacy_baseline=legacy_baseline)
        directory = self.path(run_id)
        directory.mkdir(parents=True)
        write_snapshots(directory, prepared)
        (directory / "selection.json").write_bytes(json_bytes([
            doc_summary(doc.doc_id, doc.source) for doc in prepared.documents
        ]))
        (directory / "events.jsonl").write_bytes(_new_event(run, 1, "已确认资料并受理构建。"))
        return run

    def terminate_dispatch(self, run_id: str) -> None:
        """调度入口抛错时释放排队名额，不能覆盖已经开始或取消的任务。"""
        with self._lock:
            with self.transaction() as connection:
                state = self.find_run(connection, run_id)
                if state.status != "queued":
                    return
                failures = [] if state.cancel_requested else [
                    {"phase": "排队", "batch": None, "reason": "无法启动构建调度。"},
                ]
                connection.execute(
                    "UPDATE runs SET status=?,finished_at=?,failures_json=? WHERE run_id=? AND status='queued'",
                    ("cancelled" if state.cancel_requested else "failed", now(),
                     json.dumps(failures, ensure_ascii=False), run_id),
                )
                if not state.cancel_requested:
                    mark_preflight_failure(connection, run_id)
                terminal = self.find_run(connection, run_id)
            self._reconcile_terminal_event(terminal)

    def begin(self, run: PreparedRun) -> None:
        """通过排队边界切入运行态，固化标准文本、批次和证据。"""
        with self._lock:
            self._begin_locked(run)

    def _begin_locked(self, run: PreparedRun) -> None:
        try:
            with self.transaction() as connection:
                state = self.find_run(connection, run.run_id)
                if state.status != "queued" or state.cancel_requested:
                    raise BuildError(409, "STATE_CHANGED", "构建状态已经改变，无法开始执行。")
                directory = self.path(run.run_id)
                sources_sha, batches_sha = write_preparation(directory, run)
                self.record_preparation(connection, run, sources_sha, batches_sha)
                self._sources(connection, run.run_id)
                connection.execute("UPDATE runs SET status='running',phase=? WHERE run_id=?",
                                   ("准备资料", run.run_id))
                if run.withdrawal is not None:
                    assert run.derived_base is not None
                    connection.execute(
                        "UPDATE citations AS current SET as_of=(SELECT prior.as_of FROM citations AS prior "
                        "WHERE prior.run_id=? AND prior.cid=current.cid AND prior.doc_id=current.doc_id) "
                        "WHERE current.run_id=?", (run.derived_base.run_id, run.run_id),
                    )
                    if run.batches:
                        from .withdrawal_store import record_model_seed
                        record_model_seed(self, connection, run)
                running = self.find_run(connection, run.run_id)
            with (directory / "events.jsonl").open("ab") as events:
                events.write(_new_event(running, 2, "已整理中文标准文本和有序批次。"))
        except (OSError, ValueError, sqlite3.Error) as error:
            # 构建协调器按当前业务状态收尾，错误仅影响当前版本。
            raise BuildError(500, "STORAGE_ERROR", "构建资料准备失败，请核实任务状态。") from error

    def _sources(self, connection: sqlite3.Connection, run_id: str) -> tuple[SourceManifest, tuple[SourceInput, ...]]:
        row = connection.execute(
            "SELECT sources_sha256,batches_sha256 FROM run_packages WHERE run_id=?", (run_id,),
        ).fetchone()
        if row is None or row[0] is None or row[1] is None:
            raise unavailable()
        try:
            root = self.path(run_id)
            manifest = SourceManifest.model_validate_json(read_verified(root, "sources.json", row[0]))
            read_verified(root, "batches.json", row[1])
            if manifest.run_id != run_id or not manifest.confirmed or not manifest.documents:
                raise ValueError("来源清单的构建编号或确认状态无效。")
            documents = tuple(read_source(root, document) for document in manifest.documents)
            expected_documents = {
                (item.doc_id, item.name, item.date, digest(source.zh_bytes))
                for item, source in zip(manifest.documents, documents, strict=True)
            }
            actual_documents = {tuple(record) for record in connection.execute(
                "SELECT doc_id,display_name,source_date,sha256 FROM documents WHERE run_id=?", (run_id,),
            )}
            expected_citations = {
                (item.cid, document.doc_id, *item.zh, json.dumps(item.en) if item.en is not None else None)
                for document in manifest.documents for item in document.citations
            }
            actual_citations = {tuple(record) for record in connection.execute(
                "SELECT cid,doc_id,line_start,line_end,original_location FROM citations WHERE run_id=?", (run_id,),
            )}
            if actual_documents != expected_documents or actual_citations != expected_citations:
                raise ValueError("来源清单与知识登记库不一致。")
        except (OSError, ValueError):
            raise unavailable() from None
        return manifest, documents

    def _verify_published(
        self, connection: sqlite3.Connection, run_id: str, *,
        retained: dict[str, bytes] | None = None,
        retain_file: Callable[[str], bool] | None = None,
    ) -> tuple[SourceManifest, tuple[SourceInput, ...]]:
        manifest, sources = self._sources(connection, run_id)
        try:
            registered = dict(connection.execute(
                "SELECT relative_path,sha256 FROM published_files WHERE run_id=?", (run_id,),
            ))
            derived = derivation_metadata(connection, run_id)
            required = _REQUIRED_ARTIFACTS
            if derived and (derived["operation"] == "page_change"
                            or derived["operation"] == "withdraw_source" and not derived.get("affected_doc_ids")):
                required = required - {"plan.json"}
            if not required.issubset(registered):
                raise ValueError("版本缺少必要的知识文件登记。")
            for relative, expected in registered.items():
                if relative not in {"plan.json", "report.json", "pages.json"} and (
                    not relative.startswith("wiki/") or not relative.endswith(".md")
                ):
                    raise ValueError("发布清单包含不可登记的文件类型。")
                # 从存储根一次解析完整路径，每个文件仍独立检查版本目录和文件路径及摘要。
                content = read_verified(self.data_dir, f"runs/{run_id}/{relative}", expected)
                if relative == "report.json" and run_id not in self._unchecked:
                    report = json.loads(content)
                    self._unchecked[run_id] = tuple(
                        UncheckedRange(**part)
                        for part in (*report.get("append", report.get("withdrawal", {})).get("inherited_unchecked", []), *report.get("unchecked", []))
                    )
                if retained is not None and retain_file is not None and retain_file(relative):
                    retained[relative] = content
        except (OSError, ValueError):
            raise unavailable() from None
        return manifest, sources

    def published_sources(
        self, connection: sqlite3.Connection, run_id: str, *,
        retained: dict[str, bytes] | None = None,
        retain_file: Callable[[str], bool] | None = None,
    ) -> tuple[SourceManifest, tuple[SourceInput, ...]]:
        """核验整版，可将本次读取所需的已核验字节交给同事务的调用方。"""
        if self.find_run(connection, run_id).status != "ready":
            raise BuildError(409, "RUN_NOT_READY", "此构建尚未发布。")
        return self._verify_published(connection, run_id, retained=retained, retain_file=retain_file)

    @staticmethod
    def record_preparation(
        connection: sqlite3.Connection, run: PreparedRun, sources_sha: str, batches_sha: str,
    ) -> None:
        for document in run.documents:
            source = document.source
            connection.execute(
                "INSERT INTO documents VALUES (?,?,?,?,?)",
                (run.run_id, document.doc_id, source.display_name, source.source_date, digest(source.zh_bytes)),
            )
            connection.executemany(
                "INSERT INTO citations (run_id,cid,doc_id,line_start,line_end,original_location) VALUES (?,?,?,?,?,?)",
                ((run.run_id, item.cid, document.doc_id, *item.zh, json.dumps(item.en) if item.en is not None else None)
                 for item in document.citations),
            )
        connection.execute(
            "UPDATE run_packages SET sources_sha256=?,batches_sha256=? WHERE run_id=?",
            (sources_sha, batches_sha, run.run_id),
        )

    def publish_maintained(self, run: PreparedRun) -> RunRecord:
        from .withdrawal_store import publish_local_withdrawal

        with self._lock:
            return publish_local_withdrawal(self, run)

    def publish(self, run_id: str, proof: ReleaseEvidence) -> RunRecord:
        """复验本轮受审文件与实际覆盖，在同一事务内冻结版本与临时键。"""
        proof = ReleaseEvidence(proof.run_id, proof.extracted, proof.checked, proof.analyzed, proof.digests.copy())
        with self.transaction() as connection:
            run = self.find_run(connection, run_id)
            if run.status != "running" or run.cancel_requested:
                raise BuildError(409, "STATE_CHANGED", "构建状态已经改变，无法提交发布。")
            active_source(connection, run_id)
            require_clear(connection, run_id)
            retry_ledger.require_complete(connection, run_id)
            manifest, _ = self._sources(connection, run_id)
            derived = derivation_metadata(connection, run_id)
            row = connection.execute("SELECT batches_sha256 FROM run_packages WHERE run_id=?", (run_id,)).fetchone()
            try:
                root = self.path(run_id)
                verify_candidate(connection, run_id, proof.digests)
                batches = read_verified(root, "batches.json", row[0])
                base = None
                if derived is not None and derived["operation"] == "append":
                    base = self.derived_base(connection, derived["base_run_id"])
                    require_derivation_inputs(connection, manifest, batches, base)
                if derived is not None:
                    from .page_history import record_model_history

                    record_model_history(self, connection, run_id)
                if derived is not None and derived["operation"] == "withdraw_source":
                    from .withdrawal_store import verify_model_withdrawal

                    unchecked = verify_model_withdrawal(self, connection, manifest, batches, proof, derived)
                else:
                    unchecked = verify_release(root, manifest, batches, proof, base=base)
                    if base is not None:
                        unchecked = (*base.unchecked, *unchecked)
                records = [(run_id, path, expected) for path, expected in proof.digests.items()]
            except OSError:
                raise unavailable() from None
            except (ValueError, TypeError, KeyError):
                raise BuildError(409, "STATE_CHANGED", "构建产物未通过发布复验。") from None
            connection.executemany("INSERT INTO published_files VALUES (?,?,?)", records)
            if derived is not None:
                from .page_history import published, reconcile

                _, pages = published(self, connection, run_id)
                reconcile(self, connection, run_id, pages, "追加发布" if derived["operation"] == "append" else "原件撤回")
            row = connection.execute(
                "UPDATE runs SET status='ready',phase=NULL,finished_at=? WHERE run_id=? AND status='running' "
                "AND cancel_requested=0 RETURNING *", (now(), run_id),
            ).fetchone()
            if row is None:
                raise BuildError(409, "STATE_CHANGED", "构建状态已经改变，无法提交发布。")
            self._register_keys(connection, run_id)
            if derived is None:
                connection.execute(
                    "UPDATE libraries SET current_run_id=? WHERE library_id=? AND current_run_id IS NULL",
                    (run_id, run_library(connection, run_id)),
                )
            self._unchecked[run_id] = unchecked
            return _run_record(row, unchecked)
