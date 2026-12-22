"""根据已登记构建的本机档案按页交付追溯视图。"""

from __future__ import annotations

import re
import sqlite3
from collections import Counter, OrderedDict, defaultdict
from collections.abc import Sequence
from dataclasses import asdict, dataclass, replace
from pathlib import Path
from threading import Lock
from typing import Any, Literal

from ..domain.materials import BuildError
from ..domain.preparation import normalize, text_lines
from ..domain.trace_privacy import trace_text
from .knowledge_store import KnowledgeStore
from .material_files import DocumentEntry, read_verified
from .trace_archive import (
    Change, Fact, Merge, PageRef, TraceIndex, changes_between, line_codes, load_index, read_change, trace_path,
)

TraceView = Literal["batches", "documents", "segments", "stage", "compare", "facts", "history", "page", "source", "published"]
TraceObject = dict[str, Any]  # 分页外壳及各只读视图的已投影 JSON 字段。
_DOC_CODE = re.compile(r"^([A-Za-z]+[0-9]+)(?=[_\s.\-]|$)")
_LINE_LIMIT = 8192  # 单行展示的字符上限。
_EVIDENCE_LIMIT = 20  # 单张对照卡或事实卡的证据行上限。
_DIFF_LIMIT = 200  # 每次历史变更可交付的差异行数量。
_DIFF_CHARS = 12_000  # 每次历史变更可交付的差异字符总数。
_SNAPSHOT_LIMIT = 30_000  # 显式定位单次变更时，前后文件各自的字符上限。
_NO_ARCHIVE = "此构建没有可浏览的追溯档案。"
_BROKEN_ARCHIVE = "此构建的追溯档案缺失或无法核验。"
_NO_PUBLICATION = "此构建没有可核验的发布清单，仍可查看提取和文件变更。"


@dataclass(frozen=True)
class TraceQuery:
    view: TraceView  # 当前只读视图。
    batch: int  # 从一开始的输入批次编号，零为全库。
    stage: int  # 从一开始的阶段编号，依次为提取、解疑、核查、整理。
    doc: str  # 同一构建内的资料编号，空表示未选择。
    path: str  # 本次档案登记的相对知识页路径，空表示未选择。
    filter: str  # 当前视图的类型筛选，空表示全部默认类型。
    q: str  # 搜索词，空表示不搜索。
    page: int  # 从一开始的页码。
    size: int  # 每页记录数。
    focus: str  # 当前视图需定位的资料、档案序号或证据编号，空表示按页码读取。


def _response(query: TraceQuery, rows: Sequence[Any], summary: TraceObject | None = None, *,
              position: int | None = None) -> TraceObject:
    page = position // query.size + 1 if position is not None else query.page
    page = min(page, max(1, (len(rows) + query.size - 1) // query.size))
    start = (page - 1) * query.size
    result: TraceObject = {"available": True, "reason": "", "page": page, "size": query.size, "total": len(rows),
                           "items": rows[start:start + query.size]}
    if summary is not None:
        result["summary"] = summary
    return result


def _unavailable(query: TraceQuery, reason: str) -> TraceObject:
    return {**_response(query, []), "available": False, "reason": reason}


def _clean(text: str, limit: int = _LINE_LIMIT) -> str:
    value = trace_text(text)
    return value if len(value) <= limit else value[:limit] + "…【已截断】"


def _page(ref: PageRef) -> TraceObject:
    return {**asdict(ref), "title": _clean(ref.title, 500)}


def _matches(query: str, *values: object) -> bool:
    return not query or any(query.casefold() in str(value).casefold() for value in values)


def _need_doc(index: TraceIndex, doc_id: str) -> DocumentEntry:
    document = next((doc for doc in index.sources.documents if doc.doc_id == doc_id), None)
    if document is None:
        raise BuildError(404, "NOT_FOUND", "本构建没有该资料。")
    return document


def _need_page(index: TraceIndex, path: str) -> PageRef:
    page = index.pages.get(path)
    if page is None:
        raise BuildError(404, "NOT_FOUND", "本构建没有该档案页面。")
    return page


def _domain_documents(index: TraceIndex, query: TraceQuery, *, show_counts: bool = False) -> dict[str, TraceObject]:
    memberships: dict[str, int] = {}
    for batch, fragments in index.batches.items():
        if query.batch and query.batch != batch:
            continue
        for fragment in fragments:
            memberships.setdefault(fragment["doc_id"], batch)
    result: dict[str, TraceObject] = {}
    for doc in index.sources.documents:
        if doc.doc_id not in memberships:
            continue
        name = _clean(doc.name, 500)
        code = _DOC_CODE.match(name)
        item = {"id": doc.doc_id, "name": name, "code": code[1].upper() if code else doc.doc_id,
                "batch": memberships[doc.doc_id]}
        if show_counts:
            item["extracted"] = len(index.extraction.get(doc.doc_id, {}))
            if index.published_available:
                item["published"] = len(index.publication.get(doc.doc_id, {}))
        result[doc.doc_id] = item
    return result


def _batch_items(index: TraceIndex, query: TraceQuery) -> TraceObject:
    documents = _domain_documents(index, replace(query, batch=0))
    pages = _stage_pages(index, stage=1)
    pages_by_batch: Counter[int] = Counter(batch for changes in pages.values() for batch in {c.batch for c in changes})
    rows: list[TraceObject] = []
    focus = None
    selected = None
    batch_search = re.fullmatch(r"(?:第\s*|b)?([0-9]+)\s*(?:批)?", query.q, flags=re.IGNORECASE)
    exact = {doc["id"] for doc in documents.values() if query.q.casefold() in (doc["id"].casefold(), doc["code"].casefold())}
    for batch, fragments in index.batches.items():
        docs = [{**documents[doc], "batch": batch} for doc in dict.fromkeys(part["doc_id"] for part in fragments)
                if doc in documents]
        hits = [doc for doc in docs if doc["id"] in exact] if exact else [
            doc for doc in docs if _matches(query.q, doc["id"], doc["code"], doc["name"])]
        if query.q and ((int(batch_search[1]) != batch) if batch_search else not hits):
            continue
        focused = next((doc for doc in docs if doc["id"] == query.focus), None)
        if focused is not None and focus is None:
            focus = len(rows)
        if batch == query.batch:
            selected = len(rows)
        ranked = {doc["id"]: doc for doc in ([focused] if focused else []) + hits + docs}
        shown = list(ranked.values())[:4 if len(docs) <= 4 else 3]
        rows.append({"batch": batch, "count": len(docs), "pages": pages_by_batch[batch], "docs": shown})
    return _response(query, rows, {"batches": len(index.batches), "documents": len(documents)},
                     position=selected if selected is not None else focus)


def _document_items(index: TraceIndex, query: TraceQuery) -> TraceObject:
    segments = query.view == "segments"
    documents = _domain_documents(index, query, show_counts=not segments)
    if segments:
        rows: list[TraceObject] = []
        for batch, fragments in index.batches.items():
            if query.batch and query.batch != batch:
                continue
            for part in fragments:
                doc = documents.get(part["doc_id"])
                if doc is not None:
                    segment = part.get("segment", 1)
                    count = part.get("segment_count", 1)
                    label = f"第 {segment} 段 / 共 {count} 段"
                    rows.append({**doc, "batch": batch, "segment": label, "fragment_id": part["fragment_id"],
                                 "start": part["start"], "end": part["end"]})
    else:
        rows = list(documents.values())
    found = [row for row in rows if _matches(query.q, row["id"], row["code"], row["name"], row.get("segment", ""),
                                           row.get("fragment_id", ""))]
    focus = next((i for i, row in enumerate(found) if row["id"] == query.focus), None)
    pages = _stage_pages(index, stage=1, batch=query.batch)
    return _response(query, found, {"documents": len(documents), "pages": len(pages)}, position=focus)


def _batch_paths(index: TraceIndex, batch: int) -> set[str]:
    docs = {part["doc_id"] for part in index.batches.get(batch, ())}
    return set(_stage_pages(index, stage=1, batch=batch)).union(*(index.publication.get(doc, {}) for doc in docs))


def _stage_pages(index: TraceIndex, *, stage: int, batch: int = 0) -> dict[str, list[Change]]:
    related = _batch_paths(index, batch) if batch and stage == 4 else None
    return {path: selected for path, changes in index.changes.items()
            if (related is None or path in related)
            and (selected := [change for change in changes if change.stage == stage and change.op != "初始化候选"
                              and (not batch or stage in (2, 4) or change.batch == batch)])}


def _stage_item(index: TraceIndex, path: str, kind: str, **extra: Any) -> TraceObject:
    ref = index.pages.get(path)
    return {"path": path, "title": _page(ref)["title"] if ref else kind, "kind": kind, "changes": 1,
            "published": path in index.published, **extra}


def _stage_items(index: TraceIndex, query: TraceQuery) -> TraceObject:
    if query.batch and query.batch not in index.batches:
        return _response(query, [], {"counts": {}})
    pages = _stage_pages(index, stage=query.stage, batch=query.batch)
    rows = [_stage_item(index, path, "共享页面" if query.stage == 2 else index.pages[path].kind, changes=len(changes),
                        seq=changes[0].seq) for path, changes in pages.items()]
    default_hidden = {2: {"共享页面"}, 3: {"核查异常"}, 4: {"实体合并"}}.get(query.stage, set())
    if query.stage == 2:
        documents = _domain_documents(index, query)
        for issue in index.issues:
            if query.batch and issue.batch != query.batch:
                continue
            path = index.resolve_page(issue.target)
            document = documents.get(issue.doc_id, {})
            title = f"第 {issue.batch:02d} 批 · {document.get('name', issue.doc_id)}"
            rows.append(_stage_item(index, path, issue.kind, title=title, description=_clean(issue.question),
                                    detail=_clean(issue.detail), seq=issue.seq, codes=list(issue.codes)))
    if query.stage == 3:
        for seq, batch, retry in index.check_failures:
            if query.batch and query.batch != batch:
                continue
            action = "本次安排重试。" if retry else "本次尝试已结束。"
            completed = "档案有后续核查完成记录。" if index.checked_batches.get(batch, 0) > seq else ""
            rows.append(_stage_item(index, "", "核查异常", title=f"第 {batch:02d} 批核查尝试失败",
                                    detail=action + completed, seq=seq))
    if query.stage == 4:
        related = _batch_paths(index, query.batch) if query.batch else None
        for merge in index.merges.values():
            if merge.origin not in index.pages or merge.target not in index.pages:
                continue
            if related is not None and not ({merge.origin, merge.target} & related):
                continue
            origin = _clean(index.pages[merge.origin].title, 500)
            target = _clean(index.pages[merge.target].title, 500)
            target_change = {"seq": merge.seq} if merge.seq is not None else {}
            proof = {"receipt": merge.receipt} if merge.receipt is not None else {"marker": merge.marker}
            rows.append(_stage_item(index, merge.target, "实体合并", description=origin, detail=target,
                                    **proof, **target_change))
    counts = Counter(row["kind"] for row in rows)
    rows = [row for row in rows if ((row["kind"] == query.filter) if query.filter else row["kind"] not in default_hidden)
            and _matches(query.q, row["title"], row["kind"], row["path"], row.get("description", ""), row.get("detail", ""))]
    focus = next((i for i, row in enumerate(rows) if str(row.get("seq")) == query.focus), None)
    summary: TraceObject = {"counts": dict(counts)}
    if query.stage == 3:
        summary["checked_batches"] = sorted(index.checked_batches.keys() & ({query.batch} if query.batch else index.batches.keys()))
    return _response(query, rows, summary, position=focus)


def _published_facts(index: TraceIndex, doc: str, path: str) -> list[Fact]:
    if path == "wiki/_schema.md":
        return []
    rows = index.publication[doc][path]
    lines = text_lines(trace_text(normalize(read_verified(index.root, path, index.published[path]))))
    if any(line < 1 or line > len(lines) for line in rows):
        raise ValueError("发布知识页证据位置无效。")
    return [Fact(lines[line - 1], rows[line], line) for line in list(rows)[:_EVIDENCE_LIMIT + 1]]


def _evidence(index: TraceIndex, items: list[Fact], origin: Literal["archive", "published"]) -> TraceObject:
    return {"evidence": [{"text": _clean(fact.text, 2000), "codes": list(fact.codes), "line": fact.line,
                          "origin": origin, "ranges": {cid: index.citation_ranges[cid] for cid in fact.codes}}
                         for fact in items[:_EVIDENCE_LIMIT]],
            **({"evidence_truncated": True} if len(items) > _EVIDENCE_LIMIT else {})}


def _merge_chain(index: TraceIndex, origin: str) -> list[Merge]:
    seen = {origin}
    current = origin
    chain: list[Merge] = []
    while current in index.merges:
        merge = index.merges[current]
        current = merge.target
        if current in seen:
            return []
        seen.add(current)
        chain.append(merge)
    return chain


def _compare(index: TraceIndex, query: TraceQuery) -> TraceObject:
    _need_doc(index, query.doc)
    if not index.published_available:
        return _unavailable(query, _NO_PUBLICATION)
    extracted = index.extraction.get(query.doc, {})
    published = index.publication.get(query.doc, {})
    groups: dict[str, list[TraceObject]] = {kind: [] for kind in ("merged", "added", "lost", "kept")}
    for path in extracted:
        before = _page(index.pages[path])
        if path in published:
            groups["kept"].append({"type": "kept", "before": before, "after": before})
        elif chain := _merge_chain(index, path):
            last = chain[-1]
            target = last.target
            after = _page(index.pages[target]) if target in published else None
            row: TraceObject = {"type": "merged", "before": before, "after": after, "stage": 4}
            if chain[0].receipt is not None:
                row["receipt"] = chain[0].receipt
            if chain[0].marker is not None:
                row["marker"] = chain[0].marker
            if after and last.seq is not None and any(change.seq == last.seq for change in index.changes.get(target, ())):
                row["seq"] = last.seq
            if len(chain) > 1:
                row["via"] = [step.target for step in chain[:-1]]
            groups["merged"].append(row)
        else:
            groups["lost"].append({"type": "lost", "before": before, "after": None})
    for path in published:
        if path in extracted:
            continue
        first = index.first_refs.get((query.doc, path))
        row = {"type": "added", "before": None, "after": _page(index.pages[path])}
        if first is not None:
            row.update(seq=first.seq, stage=first.stage)
        groups["added"].append(row)
    rows = [row for kind, group in groups.items() if not query.filter or query.filter == kind for row in group
            if _matches(query.q, *(page[key] for page in (row["before"], row["after"]) if page
                                   for key in ("title", "path")))]
    focus = next((i for i, row in enumerate(rows) if str(row.get("seq")) == query.focus), None)
    result = _response(query, rows, {"extracted": len(extracted), "published": len(published),
                                    **{kind: len(group) for kind, group in groups.items()}}, position=focus)
    for row in result["items"]:
        after = row["after"]["path"] if row["after"] else None
        before_path = row["before"]["path"] if row["before"] else ""
        # 同一页可能先后由多个批次写入，只指向包含本资料证据的首次提取。
        if before_path and extracted.get(before_path):
            row["extract_seq"] = extracted[before_path][0].line
        if after in published:
            row.update(_evidence(index, _published_facts(index, query.doc, after), "published"))
        else:
            row.update(_evidence(index, extracted.get(before_path, []), "archive"))
    return result


def _facts(index: TraceIndex, query: TraceQuery) -> TraceObject:
    _need_doc(index, query.doc)
    published = query.filter == "发布"
    if published and not index.published_available:
        return _unavailable(query, _NO_PUBLICATION)
    extracted = index.extraction.get(query.doc, {})
    paths = index.publication.get(query.doc, {}) if published else extracted
    rows = [_page(index.pages[path]) for path in paths]
    counts = Counter(row["kind"] for row in rows)
    rows = [row for row in rows if (published or not query.filter or row["kind"] == query.filter)
            and _matches(query.q, row["title"], row["kind"], row["path"])]
    result = _response(query, rows, {"counts": dict(counts)})
    for row in result["items"]:
        path = row["path"]
        if published:
            row.update(_evidence(index, _published_facts(index, query.doc, path), "published"))
        else:
            row.update(_evidence(index, extracted[path], "archive"))
    return result


def _history(index: TraceIndex, query: TraceQuery) -> TraceObject:
    ref = _need_page(index, query.path)
    if query.doc:
        _need_doc(index, query.doc)
    changes = [item for item in index.changes.get(ref.path, ()) if _matches(query.q, item.op, item.seq)]
    focus = next((i for i, item in enumerate(changes) if str(item.seq) == query.focus), None)
    summary: TraceObject = {"title": _page(ref)["title"], "published": ref.path in index.published}
    if (chain := _merge_chain(index, ref.path)) and (target := chain[-1].target) in index.published:
        if not query.doc or target in index.publication.get(query.doc, {}):
            summary["destination"] = _page(index.pages[target])
    result = _response(query, changes, summary, position=focus)
    rows = []
    with trace_path(index.root).open("rb") as stream:
        for item in result["items"]:
            row: TraceObject = {"seq": item.seq, "stage": item.stage, "batch": item.batch, "op": item.op, "diff": []}
            if ref.path != "wiki/_schema.md":
                before, after = read_change(stream, index.run_id, ref.path, item)
                chars = 0
                for sign, line, text in changes_between(before, after):
                    if len(row["diff"]) >= _DIFF_LIMIT or chars + len(text) > _DIFF_CHARS:
                        row["diff_truncated"] = True
                        break
                    row["diff"].append([sign, line, _clean(text)])
                    chars += len(text)
                if str(item.seq) == query.focus:
                    if before is not None:
                        row["before"] = _clean(before, _SNAPSHOT_LIMIT)
                    if after is not None:
                        row["after"] = _clean(after, _SNAPSHOT_LIMIT)
                    if max(len(before or ""), len(after or "")) > _SNAPSHOT_LIMIT:
                        row["snapshot_truncated"] = True
                visible = [line for _, _, line in row["diff"]]
                visible.extend(row[key] for key in ("before", "after") if key in row)
                codes = list(dict.fromkeys(cid for text in visible for cid in line_codes(text, index.citation_ranges)))
                if codes:
                    row["codes"] = codes
            rows.append(row)
    return {**result, "items": rows}


def _text_view(index: TraceIndex, query: TraceQuery) -> TraceObject:
    refs: dict[int, list[str]] = defaultdict(list)
    hit_start = hit_end = 0
    if query.view == "source":
        doc = _need_doc(index, query.doc)
        title, path, checksum = doc.name, doc.zh.path, doc.zh.sha256
        if path != f"text/{doc.doc_id}.txt":
            raise ValueError("资料路径与登记不符。")
        for item in doc.citations:
            refs[item.zh[0]].append(item.cid)
            if item.cid == query.focus:
                hit_start, hit_end = item.zh
        if query.focus and not hit_start:
            raise BuildError(404, "NOT_FOUND", "此资料没有该证据编号。")
    else:
        page = _need_page(index, query.path)
        title, path = page.title, page.path
        if path not in index.published:
            return _unavailable(query, "此档案页面没有可展示的发布正文。")
        checksum = index.published[path]
        for publications in index.publication.values():
            for line, codes in publications.get(path, {}).items():
                refs[line].extend(codes)
    lines = text_lines(trace_text(normalize(read_verified(index.root, path, checksum))))
    if hit_end > len(lines):
        raise ValueError("资料证据的定位超出正文范围。")
    entries = [(n, line) for n, line in enumerate(lines, 1) if _matches(query.q, line)]
    position = next((i for i, (n, _) in enumerate(entries) if n == hit_start), None)
    summary: TraceObject = {"title": _clean(title, 500)}
    if hit_start:
        summary["range"] = (hit_start, hit_end)
    result = _response(query, entries, summary, position=position)
    result["items"] = [{"line": n, "text": _clean(line), **({"codes": refs[n]} if n in refs else {}),
                        **({"hit": True} if hit_start <= n <= hit_end else {})} for n, line in result["items"]]
    return result


def _published(index: TraceIndex, query: TraceQuery) -> TraceObject:
    if not index.published_available:
        return _unavailable(query, _NO_PUBLICATION)
    rows = [_page(index.pages[path]) for path in index.published]
    return _response(query, [row for row in rows if _matches(query.q, row["title"], row["kind"], row["path"])])


_VIEWS = {"batches": _batch_items, "documents": _document_items, "segments": _document_items, "stage": _stage_items,
          "compare": _compare, "facts": _facts, "history": _history, "page": _text_view, "source": _text_view,
          "published": _published}


class TraceReader:
    def __init__(self, store: KnowledgeStore, *, max_file_bytes: int | None = None) -> None:
        self._store = store  # 与当前服务共用的构建登记库，不对档案写入。
        self._max_file_bytes = max_file_bytes  # 私用独立服务可指定扫描总字节上限。
        self._lock = Lock()  # 并行请求共享已构建索引，不重复扫描大档案。
        self._cache: OrderedDict[tuple[Path, int, int, int, tuple[tuple[str, str], ...]], TraceIndex] = OrderedDict()

    def _index(self, root: Path, run_id: str, files: dict[str, str]) -> TraceIndex:
        stat = trace_path(root).stat()
        key = root, stat.st_size, stat.st_mtime_ns, stat.st_ino, tuple(sorted(files.items()))
        with self._lock:
            if key not in self._cache:
                pages = self._store.trace_page_digests(run_id) if "pages.json" in files else {}
                self._cache[key] = load_index(root, run_id, {**files, **pages}, max_file_bytes=self._max_file_bytes)
                if len(self._cache) > 2:
                    self._cache.popitem(last=False)
            self._cache.move_to_end(key)
            return self._cache[key]

    def read(self, run_id: str, query: TraceQuery) -> TraceObject:
        try:
            run, files = self._store.trace_package(run_id)
            if run.finished_at is None:
                return _unavailable(query, "构建进行中，结束后可以查看已保存的追溯档案。")
            if not files:
                return _unavailable(query, _NO_ARCHIVE)
            root = self._store.path(run_id)
            if not trace_path(root).is_file():
                return _unavailable(query, _NO_ARCHIVE)
            return _VIEWS[query.view](self._index(root, run_id, files), query)
        except (OSError, ValueError, TypeError, KeyError, RecursionError, sqlite3.Error):
            return _unavailable(query, _BROKEN_ARCHIVE)
