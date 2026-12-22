"""知识库登记、构建归属与当前版本指针。"""

import sqlite3
from dataclasses import dataclass
from typing import TYPE_CHECKING, cast
from uuid import uuid4

from ..domain.materials import BuildError

if TYPE_CHECKING:
    from .knowledge_store import KnowledgeStore


@dataclass(frozen=True)
class Library:
    library_id: str  # 知识库编号。
    name: str  # 知识库名称。
    description: str  # 知识库描述，未填写为空字符串。
    favorite: bool  # 是否收藏。
    archived: bool  # 是否下架。
    current_run_id: str | None  # 当前已发布版本编号，尚无发布时为空。
    run_ids: tuple[str, ...]  # 本库所有构建，按创建时间由新到旧。
    evaluation: bool  # 是否存在可按实际版本核对的既有评测登记。
    evaluation_run_id: str | None  # 原始评测档案对应的已发布版本编号，未匹配时为空。
    candidate_run_ids: tuple[str, ...] = ()  # 已完成且尚未启用的追加候选。
    discarded_run_ids: tuple[str, ...] = ()  # 已人工放弃的追加候选。


def _row(connection: sqlite3.Connection, library_id: str) -> sqlite3.Row:
    row = connection.execute("SELECT * FROM libraries WHERE library_id=?", (library_id,)).fetchone()
    if row is None:
        raise BuildError(404, "NOT_FOUND", "知识库不存在。")
    return cast(sqlite3.Row, row)


def _active(archived: int | bool) -> None:
    if archived:
        raise BuildError(409, "STATE_CHANGED", "知识库已下架，请先重新上架。")


def require_active_library(connection: sqlite3.Connection, library_id: str) -> None:
    _active(_row(connection, library_id)["archived"])


def run_library(connection: sqlite3.Connection, run_id: str) -> str:
    row = connection.execute("SELECT library_id FROM library_run_index WHERE run_id=?", (run_id,)).fetchone()
    if row is None:
        raise BuildError(404, "NOT_FOUND", "构建任务不存在。")
    return cast(str, row["library_id"])


def require_active_run(connection: sqlite3.Connection, run_id: str) -> None:
    row = connection.execute(
        "SELECT archived FROM library_run_index JOIN libraries USING(library_id) WHERE run_id=?", (run_id,),
    ).fetchone()
    if row is None:
        raise BuildError(404, "NOT_FOUND", "构建任务不存在。")
    _active(row["archived"])


def _library(connection: sqlite3.Connection, row: sqlite3.Row) -> Library:
    run_ids = tuple(item[0] for item in connection.execute(
        "SELECT runs.run_id FROM runs JOIN library_run_index USING(run_id) WHERE library_id=? "
        "ORDER BY created_at DESC, run_id DESC", (row["library_id"],),
    ))
    evaluation = connection.execute(
        "SELECT evaluated.run_id FROM library_evaluation_runs AS evaluated JOIN library_run_index AS owner "
        "ON evaluated.run_id=owner.run_id AND evaluated.library_id=owner.library_id "
        "JOIN wiki_versions ON evaluated.run_id=wiki_versions.run_id WHERE evaluated.library_id=? "
        "ORDER BY published_at, evaluated.run_id LIMIT 1",
        (row["library_id"],),
    ).fetchone()
    derived = dict(connection.execute(
        "SELECT run_id,disposition FROM run_derivations JOIN wiki_versions USING(run_id) WHERE library_id=?",
        (row["library_id"],),
    ))
    return Library(row["library_id"], row["name"], row["description"], bool(row["favorite"]),
                   bool(row["archived"]), row["current_run_id"], run_ids, evaluation is not None,
                   evaluation["run_id"] if evaluation is not None else None,
                   tuple(r for r in run_ids if derived.get(r) == "candidate"),
                   tuple(r for r in run_ids if derived.get(r) == "discarded"))


def _name_key(connection: sqlite3.Connection, name: str, library_id: str) -> str:
    key = name.casefold()
    if connection.execute("SELECT 1 FROM libraries WHERE name_key=? AND library_id<>?", (key, library_id)).fetchone():
        raise BuildError(409, "STATE_CHANGED", "已有同名知识库。")
    return key


class LibraryRepository:
    def __init__(self, store: "KnowledgeStore") -> None:
        self._store = store  # 与构建受理及发布共用写事务。

    def list(self) -> list[Library]:
        with self._store.transaction() as connection:
            rows = connection.execute("SELECT * FROM libraries ORDER BY rowid").fetchall()
            return [_library(connection, row) for row in rows]

    def create(self, name: str, description: str) -> Library:
        library_id = f"l-{uuid4().hex}"
        with self._store.transaction() as connection:
            key = _name_key(connection, name, library_id)
            connection.execute(
                "INSERT INTO libraries (library_id,name,name_key,description) VALUES (?,?,?,?)",
                (library_id, name, key, description),
            )
            return _library(connection, _row(connection, library_id))

    def update(self, library_id: str, changes: dict[str, str | bool | None]) -> Library:
        with self._store.transaction() as connection:
            row = _row(connection, library_id)
            name = changes.get("name", row["name"])
            archived = changes.get("archived", row["archived"])
            current = changes.get("current_run_id", row["current_run_id"])
            if archived and not row["archived"] and connection.execute(
                "SELECT 1 FROM runs JOIN library_run_index USING(run_id) WHERE library_id=? "
                "AND status IN ('queued','running')", (library_id,),
            ).fetchone():
                raise BuildError(409, "BUSY", "有构建正在执行，结束后才能下架。")
            expected = "expected_current_run_id" in changes
            if expected and changes["expected_current_run_id"] != row["current_run_id"]:
                raise BuildError(409, "STATE_CHANGED", "当前版本已变化，请刷新后重新选择。")
            if current != row["current_run_id"]:
                _active(archived)
                if current is None:
                    raise BuildError(409, "STATE_CHANGED", "已有当前版本，请选择本库的已发布版本。")
                if run_library(connection, current) != library_id:
                    raise BuildError(409, "STATE_CHANGED", "当前版本必须属于本知识库。")
                if self._store.find_run(connection, current).status != "ready":
                    raise BuildError(409, "RUN_NOT_READY", "只有已发布版本可以设为当前。")
                from .maintenance import activate
                assert isinstance(current, str)
                activate(self._store, connection, library_id, current, row["current_run_id"], expected=expected,
                         confirm_unresolved=bool(changes.get("confirm_unresolved")))
            key = _name_key(connection, name, library_id)
            connection.execute(
                "UPDATE libraries SET name=?,name_key=?,description=?,favorite=?,archived=?,current_run_id=? "
                "WHERE library_id=?", (name, key, changes.get("description", row["description"]),
                                       changes.get("favorite", row["favorite"]), archived, current, library_id),
            )
            return _library(connection, _row(connection, library_id))
