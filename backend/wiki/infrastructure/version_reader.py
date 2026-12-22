"""根据持久登记和文件摘要读取已发布版本，仅使用本机存储。"""

import json
import sqlite3
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from pydantic import TypeAdapter

from ..application.reader import Evidence, Gap, Language, Locator, MaterialText, PublishedPage
from ..domain.materials import Batch, BuildError, Fragment, LineRange, SourceInput
from ..domain.preparation import normalize, text_lines
from .knowledge_store import KnowledgeStore, unavailable
from .library_repository import require_active_run
from .material_files import DocumentEntry, SourceManifest, read_verified
from .page_manifest import PageEvidence, PageNames, delivery_text, validate_pages


@dataclass(frozen=True)
class InquirySource:
    cid: str  # 版本内登记的证据编号。
    doc_id: str  # 证据所属资料。
    zh: LineRange  # 中文标准文本中包含起止行的范围。
    original: LineRange | None  # 独立英文定位，缺失时为空。


@dataclass(frozen=True)
class InquiryPage:
    page: PublishedPage  # 当前发布版已验证的知识页和目录信息。
    evidence: tuple[PageEvidence, ...]  # 页内引用所覆盖的实际物理行段。
    is_index: bool  # 此页是否是发布登记指定的版内导航入口。
    path: str = ""  # 发布登记中的相对知识文件路径。
    sources: tuple[InquirySource, ...] = ()  # 页面证据到版本来源的已登记映射。


@dataclass(frozen=True)
class InquiryDocument:
    doc_id: str  # 本版资料编号。
    lines: tuple[str, ...]  # 摘要校验后的中文标准文本物理行。
    fragments: tuple[Fragment, ...]  # 核心片段与辅助行，均来自已登记批次。
    citations: tuple[tuple[str, LineRange], ...]  # 证据编号和中文定位，不含英文位置。
    file_name: str = ""  # 标准中文文本文件名。
    sources: tuple[InquirySource, ...] = ()  # 文档证据到版本来源的已登记映射。


_BATCHES = TypeAdapter(tuple[Batch, ...])


def _source(
    manifest: SourceManifest, sources: tuple[SourceInput, ...], doc_id: str,
) -> tuple[DocumentEntry, SourceInput]:
    for document, source in zip(manifest.documents, sources, strict=True):
        if document.doc_id == doc_id:
            return document, source
    raise BuildError(404, "NOT_FOUND", "此版本没有该资料。")


def _locator_from_lines(lines: list[str], span: LineRange) -> Locator:
    start, end = span
    if not 1 <= start <= end <= len(lines):
        raise unavailable()
    excerpt = "\n".join(lines[start - 1:end])
    if not excerpt.strip():
        raise unavailable()
    return {"start": start, "end": end, "excerpt": excerpt}


class VersionReader:
    def __init__(self, store: KnowledgeStore) -> None:
        self._store = store  # 与发布事务和临时会话共用的业务连接入口。

    @contextmanager
    def _published(
        self, run_id: str, *, retained: dict[str, bytes] | None = None,
        retain_file: Callable[[str], bool] | None = None,
    ) -> Iterator[tuple[sqlite3.Connection, SourceManifest, tuple[SourceInput, ...]]]:
        try:
            with self._store.transaction() as connection:
                require_active_run(connection, run_id)
                manifest, sources = self._store.published_sources(
                    connection, run_id, retained=retained, retain_file=retain_file,
                )
                yield connection, manifest, sources
        except (OSError, ValueError, sqlite3.Error):
            raise unavailable() from None

    def read_pages(self, run_id: str) -> tuple[PublishedPage, ...]:
        return tuple(item.page for item in self.read_inquiry_pages(run_id, for_display=True))

    def read_page_catalog(self, run_id: str, page_id: str | None = None) -> tuple[PublishedPage, ...]:
        """目录只装配摘要，单页请求只转换目标正文。"""
        return tuple(item.page for item in self._read_pages(
            run_id, for_display=True, catalog=True, page_id=page_id,
        ))

    def read_inquiry_pages(self, run_id: str, *, for_display: bool = False) -> tuple[InquiryPage, ...]:
        return self._read_pages(run_id, for_display=for_display)

    def _read_pages(
        self, run_id: str, *, for_display: bool, catalog: bool = False, page_id: str | None = None,
    ) -> tuple[InquiryPage, ...]:
        retained: dict[str, bytes] = {}
        with self._published(
            run_id, retained=retained, retain_file=lambda path: path == "pages.json" or path.startswith("wiki/"),
        ) as (connection, sources, _):
            root = self._store.path(run_id)
            digests = dict(connection.execute(
                "SELECT relative_path, sha256 FROM published_files WHERE run_id=? AND relative_path LIKE 'wiki/%'",
                (run_id,),
            ))
            content = retained.pop("pages.json")
            bodies = {path: body.decode("utf-8") for path, body in retained.items()}
            retained.clear()
            pages = validate_pages(root, sources, content, digests, verified_pages=bodies)
            names = PageNames(pages) if for_display and (not catalog or page_id is not None) else None
            source_index = {} if for_display else {
                item.cid: InquirySource(item.cid, doc.doc_id, item.zh, item.en)
                for doc in sources.documents for item in doc.citations
            }
            return tuple(
                InquiryPage(
                    PublishedPage(
                        page.page_id, page.title, page.category, page.aliases,
                        (delivery_text(body, page, pages, names=names) if for_display and body else body), page.links,
                        tuple(dict.fromkeys(item.cid for item in sorted(page.evidence, key=lambda item: item.start))),
                        description=page.description, split_pages=page.split_pages,
                    ),
                    page.evidence,
                    page.path == "wiki/_index.md",
                    page.path,
                    tuple(source_index[cid] for cid in dict.fromkeys(item.cid for item in page.evidence)
                          if cid in source_index),
                )
                for page in pages.pages
                for body in (bodies[page.path] if not catalog or page.page_id == page_id else "",)
            )

    def read_inquiry_documents(self, run_id: str) -> tuple[InquiryDocument, ...]:
        with self._published(run_id) as (connection, manifest, _):
            root = self._store.path(run_id)
            row = connection.execute("SELECT batches_sha256 FROM run_packages WHERE run_id=?", (run_id,)).fetchone()
            if row is None or row[0] is None:
                raise unavailable()
            data = json.loads(read_verified(root, "batches.json", row[0]))
            if not isinstance(data, dict) or data.get("run_id") != run_id:
                raise unavailable()
            grouped: dict[str, list[Fragment]] = {}
            for batch in (*_BATCHES.validate_python(data.get("inherited_batches", [])),
                          *_BATCHES.validate_python(data.get("batches"))):
                for fragment in batch.fragments:
                    grouped.setdefault(fragment.doc_id, []).append(fragment)
            return tuple(
                InquiryDocument(
                    doc.doc_id, tuple(text_lines(read_verified(root, doc.zh.path, doc.zh.sha256).decode("utf-8"))),
                    tuple(grouped.get(doc.doc_id, ())), tuple((item.cid, item.zh) for item in doc.citations),
                    doc.zh.path.rsplit("/", 1)[-1],
                    tuple(InquirySource(item.cid, doc.doc_id, item.zh, item.en) for item in doc.citations),
                )
                for doc in manifest.documents
            )

    def read_document(self, run_id: str, doc_id: str, lang: Language) -> MaterialText:
        with self._published(run_id) as (_, manifest, sources):
            document, source = _source(manifest, sources, doc_id)
            content = (read_verified(self._store.path(run_id), document.zh.path, document.zh.sha256)
                       if lang == "zh" else source.en_bytes)
            if content is None:
                raise BuildError(404, "NOT_FOUND", "此资料未登记可阅读的英文正文。")
            return {"doc_id": doc_id, "lang": lang, "lines": text_lines(normalize(content)),
                    "url": document.source_url}

    def read_citation(self, run_id: str, cid: str) -> Evidence:
        return self.read_inquiry_citations(run_id, (cid,))[0]

    def read_inquiry_citations(self, run_id: str, citations: tuple[str, ...]) -> tuple[Evidence, ...]:
        with self._published(run_id) as (connection, manifest, sources):
            dates = dict(connection.execute("SELECT cid,as_of FROM main.citations WHERE run_id=?", (run_id,)))
            standard = {doc.doc_id: doc.zh for doc in manifest.documents}
            by_cid = {
                item.cid: (doc.doc_id, source, item)
                for doc, source in zip(manifest.documents, sources, strict=True)
                for item in doc.citations
            }
            result: list[Evidence] = []
            zh_lines: dict[str, list[str]] = {}
            en_lines: dict[str, list[str]] = {}
            root = self._store.path(run_id)
            for cid in citations:
                if cid not in dates:
                    raise BuildError(404, "NOT_FOUND", "此版本没有该引用。")
                if cid not in by_cid:
                    raise unavailable()
                doc_id, source, citation = by_cid[cid]
                original = None
                if citation.en is not None:
                    if source.en_bytes is None:
                        raise unavailable()
                    if doc_id not in en_lines:
                        en_lines[doc_id] = text_lines(normalize(source.en_bytes))
                    original = _locator_from_lines(en_lines[doc_id], citation.en)
                if doc_id not in zh_lines:
                    file = standard[doc_id]
                    zh_lines[doc_id] = text_lines(normalize(read_verified(root, file.path, file.sha256)))
                result.append({"cid": cid, "doc_id": doc_id, "zh": _locator_from_lines(zh_lines[doc_id], citation.zh),
                               "original": original, "as_of": dates[cid] or None, "basis": None})
            return tuple(result)

    def read_gaps(self, run_id: str) -> list[Gap]:
        retained: dict[str, bytes] = {}
        with self._published(run_id, retained=retained, retain_file=lambda path: path == "report.json") as (connection, _, _):
            report = json.loads(retained["report.json"])
            if not isinstance(report, dict):
                raise unavailable()
            issues = report.get("issues")
            if not isinstance(issues, list) or any(not isinstance(issue, str) for issue in issues):
                raise unavailable()
            gaps: list[Gap] = [
                {"origin": "build", "message": issue, "chat_id": None, "turn_no": None}
                for issue in issues if issue.startswith(("未处理", "当前材料不足"))
            ]
            rows = connection.execute(
                """
                SELECT t.chat_id, t.turn_no, t.gap
                FROM temp.chats c
                JOIN temp.turns t ON t.chat_id=c.chat_id
                JOIN temp.answers wiki ON wiki.chat_id=t.chat_id AND wiki.turn_no=t.turn_no AND wiki.mode='wiki'
                WHERE c.run_id=? AND wiki.status='done' AND wiki.evidence IN ('partial','missing')
                  AND t.gap IS NOT NULL
                ORDER BY c.updated_at DESC, c.chat_id, t.turn_no
                """, (run_id,),
            )
            for turn in rows:
                # 一行一个实际未找到项，原文对照不会改写知识侧的缺口。
                for item in turn["gap"].splitlines():
                    if item.strip():
                        gaps.append({"origin": "chat", "message": item.strip(),
                                     "chat_id": turn["chat_id"], "turn_no": turn["turn_no"]})
            return gaps
