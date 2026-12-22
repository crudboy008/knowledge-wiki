"""专用桌面网页的原上传文件名显示。对照文件可独立移除。"""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Literal

from fastapi import Request, Response
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from .domain.materials import BuildError
from .domain.page_names import URL_PATTERN, replace_markers
from .infrastructure.knowledge_store import KnowledgeStore
from .infrastructure.library_repository import require_active_run, run_library
from .infrastructure.material_files import SourceManifest, read_verified
from .infrastructure.page_manifest import PageManifest
from .infrastructure.resume_history import _head
from .runtime.knowledge_editor import safe_label
from .runtime.knowledge_files import open_verified
from .runtime.protocol import RuntimeFailure

_TABLE = "original-names.json"
_TABLE_LIMIT = 1024 * 1024
_RUN_ROUTE = re.compile(
    r"/api/v1/runs/([a-z][a-z0-9-]*)(?:/(overview|documents|pages|graph|trace|citations)(?:/([a-zA-Z0-9_-]+))?)?"
)
_ITEM_SECTIONS = {"documents": "document", "pages": "page", "citations": "citation"}
_CHAT_SOURCES = re.compile(r"/api/v1/chats/([a-f0-9]{32})/sources")
_FENCE = re.compile(r" {0,3}(" + chr(96) + r"{3,}|~{3,})(.*)")
_SOURCE = re.compile(r"\[(?:source|来源)\s*[:：]\s*([^\]|\n]+?)(?=\s*(?:\||\]))", re.IGNORECASE)
_LINK = re.compile(r"\[\[([a-zA-Z0-9_-]+)\]\]")
_RISK_NAME = re.compile(r"(?<![\w-])(d[0-9]+)（[^（）\n]*?，登记名称 ([^（）\n]+)）")


class OriginalName(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: str = Field(pattern=r"^[a-z][a-z0-9-]*$")
    doc_id: str = Field(pattern=r"^d[0-9]+$")
    name: str = Field(min_length=1)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")
    original_name: str = Field(min_length=1, max_length=255)


class _Table(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    version: Literal[1]
    documents: list[OriginalName]


def _load_table(path: Path) -> tuple[str, dict[str, OriginalName]] | None:
    try:
        with open_verified(path) as stream:
            raw = stream.read(_TABLE_LIMIT + 1)
        if len(raw) > _TABLE_LIMIT:
            return None
        entries = _Table.model_validate_json(raw.removeprefix(b"\xef\xbb\xbf")).documents
    except (OSError, ValueError, RuntimeFailure):
        return None
    if not entries:
        return None
    run_id = entries[0].run_id
    result: dict[str, OriginalName] = {}
    for entry in entries:
        name = entry.original_name
        if (entry.run_id != run_id or entry.doc_id in result or name.strip() != name or name in {".", ".."}
                or not name.isprintable() or any(char in name for char in '/\\:*?"<>|')):
            return None
        result[entry.doc_id] = entry
    return run_id, result


def effective_entries(
    store: KnowledgeStore, connection: sqlite3.Connection, run_id: str,
    table: tuple[str, dict[str, OriginalName]] | None,
) -> dict[str, OriginalName]:
    """沿已发布重建的有序保留清单恢复实名，新增件不参与继承。"""
    if table is None:
        return {}
    if table[0] == run_id:
        return dict(table[1])
    try:
        library_id = run_library(connection, run_id)
    except BuildError:
        return {}
    seen = {run_id}
    chain: list[tuple[str, str, list[str], list[str]]] = []
    current = run_id
    parent: dict[str, OriginalName] | None = None
    while True:
        if len(chain) >= 64:
            return {}
        try:
            head = _head(store.path(current), limit=256 * 1024)
        except (OSError, RuntimeFailure, ValueError, TypeError, KeyError, RecursionError):
            return {}
        base = head.get("base_run_id")
        keep_ids = head.get("keep_ids")
        files = head.get("files")
        if (head.get("confirmed") is not True or head.get("sample_id") is not None
                or head.get("resume_run_id") is not None or head.get("operation") is not None
                or not isinstance(base, str) or not base or base in seen
                or not isinstance(keep_ids, list) or not keep_ids or not isinstance(files, list)
                or any(not isinstance(item, str) or not item for item in keep_ids + files)
                or len(keep_ids) != len(set(keep_ids))):
            return {}
        try:
            if run_library(connection, base) != library_id:
                return {}
        except BuildError:
            return {}
        published = connection.execute(
            "SELECT 1 FROM wiki_versions JOIN runs USING(run_id) WHERE run_id=? AND runs.status='ready'", (base,),
        ).fetchone()
        if published is None:
            return {}
        seen.add(base)
        chain.append((current, base, keep_ids, files))
        if base == table[0]:
            parent = dict(table[1])
            break
        current = base
    if parent is None:
        return {}
    for child, parent_id, keep_ids, files in reversed(chain):
        p_row = connection.execute("SELECT sources_sha256 FROM run_packages WHERE run_id=?", (parent_id,)).fetchone()
        c_row = connection.execute("SELECT sources_sha256 FROM run_packages WHERE run_id=?", (child,)).fetchone()
        if not p_row or not p_row[0] or not c_row or not c_row[0]:
            return {}
        try:
            p_root, c_root = store.path(parent_id), store.path(child)
            p_man = SourceManifest.model_validate_json(read_verified(p_root, "sources.json", p_row[0]))
            c_man = SourceManifest.model_validate_json(read_verified(c_root, "sources.json", c_row[0]))
        except (OSError, ValueError):
            return {}
        if (p_man.run_id != parent_id or not p_man.confirmed
                or c_man.run_id != child or not c_man.confirmed):
            return {}
        if len(c_man.documents) != len(keep_ids) + len(files):
            return {}
        if [d.name for d in c_man.documents[len(keep_ids):]] != files:
            return {}
        p_by_id = {d.doc_id: d for d in p_man.documents}
        result: dict[str, OriginalName] = {}
        for idx, doc_id in enumerate(keep_ids):
            p_doc = p_by_id.get(doc_id)
            c_doc = c_man.documents[idx]
            entry = parent.get(doc_id)
            if p_doc is None or (c_doc.name, c_doc.snapshot.sha256) != (p_doc.name, p_doc.snapshot.sha256):
                return {}
            if entry is not None:
                if (entry.name, entry.sha256) != (p_doc.name, p_doc.snapshot.sha256):
                    return {}
                result[c_doc.doc_id] = entry.model_copy(update={"run_id": child, "doc_id": c_doc.doc_id})
        parent = result
    return parent


@dataclass(frozen=True)
class _Display:
    documents: dict[str, OriginalName]
    pages: PageManifest | None
    source_labels: dict[str, str]

    def document(self, item: dict, *, trace: bool = False, require_digest: bool = True) -> bool:
        entry = self.documents.get(item.get("id" if trace else "doc_id"))
        if not entry or item.get("name") != entry.name or entry.name == entry.original_name:
            return False
        if not trace and item.get("sha256", None if require_digest else entry.sha256) != entry.sha256:
            return False
        item["name"] = entry.original_name
        return True

    def page_names(self) -> dict[str, tuple[str, str]]:
        if self.pages is None:
            return {}
        result = {}
        for page in self.pages.pages:
            entry = self.documents.get(page.source_doc_id)
            if entry is None:
                continue
            old, new = safe_label(entry.name), safe_label(entry.original_name)
            pattern = rf"{URL_PATTERN.pattern}|(?P<name>(?<![\w./\\-]){re.escape(old)}(?![\w./\\-]))"
            if page.category in {"文档", "资料"} and page.title == entry.doc_id:
                title = f"{new}（{entry.doc_id}）"
            else:
                title = re.sub(pattern, lambda match: new if match["name"] is not None else match[0], page.title)
            if title != page.title:
                result[page.page_id] = (page.title, title)
        return result


def _read_display(
    store: KnowledgeStore, run_id: str, table: tuple[str, dict[str, OriginalName]], *, pages: bool,
    citation_id: str | None = None,
) -> _Display:
    with store.transaction() as connection:
        require_active_run(connection, run_id)
        if store.find_run(connection, run_id).status != "ready":
            return _Display({}, None, {})
        entries = effective_entries(store, connection, run_id, table)
        if not entries:
            return _Display({}, None, {})
        root = store.path(run_id)
        registered = connection.execute("SELECT sources_sha256 FROM run_packages WHERE run_id=?", (run_id,)).fetchone()
        if not registered or not registered[0]:
            return _Display({}, None, {})
        manifest = SourceManifest.model_validate_json(read_verified(root, "sources.json", registered[0]))
        if manifest.run_id != run_id or not manifest.confirmed:
            return _Display({}, None, {})
        verified = {}
        for document in manifest.documents:
            if citation_id is not None and all(citation.cid != citation_id for citation in document.citations):
                continue
            entry = entries.get(document.doc_id)
            if entry and document.name == entry.name and document.snapshot.sha256 == entry.sha256:
                read_verified(root, document.snapshot.path, entry.sha256)
                verified[entry.doc_id] = entry

        page_manifest = None
        if verified and pages:
            expected = connection.execute(
                "SELECT sha256 FROM published_files WHERE run_id=? AND relative_path='pages.json'", (run_id,),
            ).fetchone()
            if expected:
                parsed = PageManifest.model_validate_json(read_verified(root, "pages.json", expected[0]))
                if parsed.run_id == run_id:
                    page_manifest = parsed

    owners: dict[str, list[str]] = {}
    for document in manifest.documents:
        owners.setdefault(safe_label(document.name), []).append(document.doc_id)
    labels = {
        name: safe_label(verified[ids[0]].original_name)
        for name, ids in owners.items() if len(ids) == 1 and ids[0] in verified
    }
    return _Display(verified, page_manifest, labels)


def _title(item: dict, titles: dict[str, tuple[str, str]]) -> None:
    match = titles.get(item.get("page_id"))
    if match:
        for key in ("title", "description"):
            if item.get(key) == match[0]:
                item[key] = match[1]


def _page_markdown(body: str, page_id: str, titles: dict[str, tuple[str, str]], display: _Display) -> str:
    if page_id in {"_schema", "skill"}:
        return body
    fence = ""
    front_matter = body.startswith(("---\n", "---\r\n", "\ufeff---\n", "\ufeff---\r\n"))
    result = []
    for number, line in enumerate(body.splitlines(keepends=True)):
        if front_matter:
            if number and line.strip() == "---":
                front_matter = False
            if page_id in titles and line.startswith("description: "):
                old, new = titles[page_id]
                declared = line.rstrip("\r\n").removeprefix("description: ")
                if declared == json.dumps(old, ensure_ascii=False):
                    ending = line[len(line.rstrip("\r\n")):]
                    line = "description: " + json.dumps(new, ensure_ascii=False) + ending
            result.append(line)
            continue
        if marker := _FENCE.fullmatch(line.rstrip("\r\n")):
            if not fence:
                fence = marker[1]
            elif marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            result.append(line)
            continue
        if fence or line.startswith(("    ", "\t")):
            result.append(line)
            continue
        if page_id in titles:
            old, new = titles[page_id]
            heading = re.fullmatch(r"(#{1,6} +)" + re.escape(old) + r"([ \t]*[\r\n]*)", line)
            if heading:
                line = heading[1] + new + heading[2]
        link = _LINK.search(line)
        if link and link[1] in titles:
            old, new = titles[link[1]]
            catalog_label = re.fullmatch(r"([ \t]*[-*+] +)" + re.escape(old) + r"( +)", line[:link.start()])
            if catalog_label:
                line = catalog_label[1] + new + catalog_label[2] + line[link.start():]
        if page_id == "escalations" or page_id.startswith("escalations-section-"):
            line = _RISK_NAME.sub(lambda match: _risk_name(match, display.documents), line)
        line = replace_markers(
            _SOURCE, line, lambda match: match[0][:match.start(1) - match.start()]
            + display.source_labels.get(match[1], match[1]),
        )
        result.append(line)
    return "".join(result)


def _risk_name(match: re.Match[str], documents: dict[str, OriginalName]) -> str:
    entry = documents.get(match[1])
    if not entry or match[2] != safe_label(entry.name):
        return match[0]
    prefix = match[0][:match.start(2) - match.start()]
    return prefix + safe_label(entry.original_name) + "）"


def _page_search(
    payload: list[dict], query: str, pages: PageManifest, titles: dict[str, tuple[str, str]],
) -> None:
    keyword = re.compile(re.escape(" ".join(query.split())), re.IGNORECASE)
    existing = {item["page_id"] for item in payload}
    for page in pages.pages:
        title = titles.get(page.page_id)
        if not title:
            continue
        if (hit := keyword.search(title[1])) is None or page.page_id in existing:
            continue
        start, end = max(0, hit.start() - 24), min(len(title[1]), hit.end() + 48)
        snippet = ("…" if start else "") + title[1][start:end] + ("…" if end < len(title[1]) else "")
        item = {"page_id": page.page_id, "title": title[1], "category": page.category, "snippet": snippet}
        if page.description:
            item["description"] = title[1] if page.description == title[0] else page.description
        payload.append(item)


def _project(payload, section: str, display: _Display, request: Request, item_id: str | None) -> bool:
    if section in {"overview", "documents", "detail"}:
        for document in payload.get("documents", []):
            display.document(document)
    elif section in {"document", "citation"}:
        key = "doc_id" if section == "document" else "cid"
        # 原文与引证目前按 doc_id 查资料清单，只有原合同提供的名称才会替换。
        return payload.get(key) == item_id and display.document(payload, require_digest=False)
    elif section == "chat":
        for item in payload.get("items", []):
            display.document(item["document"])
    elif section == "trace":
        view = request.query_params.get("view", "batches")
        rows = payload.get("items", [])
        if view in {"documents", "segments"}:
            for document in rows:
                display.document(document, trace=True)
        elif view == "batches":
            for row in rows:
                for document in row.get("docs", []):
                    display.document(document, trace=True)
        elif view == "source":
            entry = display.documents.get(request.query_params.get("doc"))
            summary = payload.get("summary", {})
            if entry and summary.get("title") == entry.name:
                summary["title"] = entry.original_name
    elif section in {"pages", "page", "graph"}:
        titles = display.page_names()
        if section == "pages":
            for item in payload:
                _title(item, titles)
            if titles and display.pages is not None and (query := request.query_params.get("q")):
                _page_search(payload, query, display.pages, titles)
        elif section == "graph":
            for item in payload["nodes"]:
                if item.get("kind") != "metric":
                    _title(item, titles)
        else:
            for key in ("links", "backlinks", "split_pages"):
                for item in payload[key]:
                    _title(item, titles)
            page = payload["page"]
            _title(page, titles)
            payload["markdown"] = _page_markdown(payload["markdown"], page["page_id"], titles, display)
    return True


def _chat_run(database: KnowledgeStore, chat_id: str) -> str | None:
    with database.transaction() as connection:
        row = connection.execute("SELECT run_id FROM temp.chats WHERE chat_id=?", (chat_id,)).fetchone()
        return row[0] if row else None


def original_names_middleware(audit: Path, get_store: Callable[[], KnowledgeStore | None]):
    """只处理已授权的桌面 JSON 读取，流式事件及模型调用继续使用原服务。"""
    table_path = audit / _TABLE

    async def display_original_names(request: Request, call_next) -> Response:
        path = request.url.path
        response = await call_next(request)
        if request.method != "GET" or response.status_code != 200:
            return response
        route, chat = _RUN_ROUTE.fullmatch(path), _CHAT_SOURCES.fullmatch(path)
        if not (route or chat) or response.headers.get("content-type", "").partition(";")[0] != "application/json":
            return response
        table = await run_in_threadpool(_load_table, table_path)
        database = get_store()
        if not table or database is None:
            return response
        item = None
        try:
            if route:
                run_id, section, item = route.groups()
                section = _ITEM_SECTIONS.get(section) if item else section or "detail"
                if section in {None, "citations"}:
                    return response
            else:
                run_id, section = await run_in_threadpool(_chat_run, database, chat[1]), "chat"
            if run_id is None:
                return response
            display = await run_in_threadpool(
                _read_display, database, run_id, table, pages=section in {"pages", "page", "graph"},
                citation_id=item if section == "citation" else None,
            )
        except (BuildError, OSError, ValueError, sqlite3.Error):
            return response
        if not display.documents:
            return response
        body = b"".join([chunk async for chunk in response.body_iterator])
        try:
            payload = json.loads(body)
            if _project(payload, section, display, request, item):
                projected = JSONResponse(payload, background=response.background)
                if projected.body != body:
                    projected.raw_headers = [
                        (key, value) for key, value in response.raw_headers
                        if key not in {b"content-length", b"cache-control"}
                    ]
                    projected.headers["content-length"] = str(len(projected.body))
                    projected.headers["cache-control"] = "no-store"
                    return projected
        except (AttributeError, IndexError, KeyError, TypeError, ValueError, RecursionError):
            # 原读取已成功；显示适配异常时返回原始字节和响应头。
            pass
        original = Response(body, status_code=response.status_code, background=response.background)
        original.raw_headers = response.raw_headers
        return original

    return display_original_names
