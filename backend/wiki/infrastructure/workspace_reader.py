"""读取工作空间的已发布版本概览、资料和本库会话。"""

import sqlite3
from typing import TypedDict

from ..domain.materials import BuildError, doc_summary
from .chat_repository import Chat, _chat
from .knowledge_store import KnowledgeStore, unavailable
from .library_repository import require_active_library, require_active_run
from .page_manifest import validate_pages

_PREVIEW_LIMIT = 4  # 知识概览首屏展示的资料项目数。


class RunOverview(TypedDict):
    run_id: str  # 已发布构建编号。
    document_count: int  # 该版本确认的资料总数。
    page_count: int  # 与知识目录相同口径的页面总数。
    documents: list[dict[str, object]]  # 沿用构建详情的资料条目，按登记顺序预览。


class RunDocuments(TypedDict):
    run_id: str  # 已发布构建编号。
    documents: list[dict[str, object]]  # 该版本的全部输入资料，按登记顺序排列。


class LibraryChats(TypedDict):
    library_id: str  # 查询的知识库编号。
    chats: list[Chat]  # 可读取的已发布版本会话，按最近更新时间倒序。
    failed_run_ids: list[str]  # 有会话但未通过本地校验的已发布版本编号。


class WorkspaceReader:
    def __init__(self, store: KnowledgeStore) -> None:
        self._store = store  # 与构建、阅读和问答共用的库与版本事务。

    def overview(self, run_id: str) -> RunOverview:
        try:
            with self._store.transaction() as connection:
                require_active_run(connection, run_id)
                retained: dict[str, bytes] = {}
                manifest, sources = self._store.published_sources(
                    connection, run_id, retained=retained,
                    retain_file=lambda path: path == "pages.json" or path.startswith("wiki/"),
                )
                digests = dict(connection.execute(
                    "SELECT relative_path,sha256 FROM published_files WHERE run_id=? AND relative_path LIKE 'wiki/%'",
                    (run_id,),
                ))
                content = retained.pop("pages.json")
                bodies = {path: body.decode("utf-8") for path, body in retained.items()}
                retained.clear()
                pages = validate_pages(self._store.path(run_id), manifest, content, digests, verified_pages=bodies)
                documents = [doc_summary(entry.doc_id, source) for entry, source in zip(
                    manifest.documents[:_PREVIEW_LIMIT], sources[:_PREVIEW_LIMIT], strict=True,
                )]
                return {"run_id": run_id, "document_count": len(manifest.documents),
                        "page_count": len(pages.pages), "documents": documents}
        except (OSError, ValueError, sqlite3.Error):
            raise unavailable() from None

    def documents(self, run_id: str) -> RunDocuments:
        """从发布包读取资料，不加载构建事件或追溯档案。"""
        try:
            with self._store.transaction() as connection:
                require_active_run(connection, run_id)
                manifest, sources = self._store.published_sources(connection, run_id)
                return {
                    "run_id": run_id,
                    "documents": [doc_summary(entry.doc_id, source)
                                  for entry, source in zip(manifest.documents, sources, strict=True)],
                }
        except (OSError, ValueError, sqlite3.Error):
            raise unavailable() from None

    def library_chats(self, library_id: str) -> LibraryChats:
        try:
            with self._store.transaction() as connection:
                require_active_library(connection, library_id)
                rows = connection.execute(
                    """
                    SELECT c.chat_id,c.run_id,c.title,c.updated_at
                    FROM temp.chats AS c
                    JOIN main.wiki_versions AS v ON v.run_id=c.run_id
                    JOIN main.library_run_index AS owner ON owner.run_id=c.run_id
                    WHERE owner.library_id=?
                    ORDER BY c.updated_at DESC,c.chat_id DESC
                    """, (library_id,),
                ).fetchall()
                failed: set[str] = set()
                # 无会话的版本不读盘。每个会话所属版本在同一事务中完整校验一次。
                for run_id in dict.fromkeys(row["run_id"] for row in rows):
                    try:
                        self._store.published_sources(connection, run_id)
                    except BuildError as error:
                        if error.code != "STORAGE_ERROR":
                            raise
                        failed.add(run_id)
                return {"library_id": library_id, "chats": [_chat(row) for row in rows if row["run_id"] not in failed],
                        "failed_run_ids": sorted(failed)}
        except (OSError, ValueError, sqlite3.Error):
            raise unavailable() from None
