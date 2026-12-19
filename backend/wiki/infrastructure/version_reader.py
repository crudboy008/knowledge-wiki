"""根据持久登记和文件摘要读取已发布版本，仅使用本机存储。"""

import json
import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass

from pydantic import TypeAdapter

from ..application.reader import Evidence, Gap, Language, Locator, MaterialText, PublishedPage
from ..domain.materials import Batch, BuildError, Fragment, LineRange, SourceInput
from ..domain.preparation import normalize, text_lines
from .knowledge_store import KnowledgeStore, unavailable
from .library_repository import require_active_run
from .material_files import DocumentEntry, SourceManifest, read_verified
from .page_manifest import PageEvidence, delivery_text, validate_pages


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


def _locator(content: bytes, span: LineRange) -> Locator:
    lines = text_lines(normalize(content))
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
        self, run_id: str,
    ) -> Iterator[tuple[sqlite3.Connection, SourceManifest, tuple[SourceInput, ...]]]:
        try:
            with self._store.transaction() as connection:
                require_active_run(connection, run_id)
                manifest, sources = self._store.published_sources(connection, run_id)
                yield connection, manifest, sources
        except (OSError, ValueError, sqlite3.Error):
            raise unavailable() from None

    def read_pages(self, run_id: str) -> tuple[PublishedPage, ...]:
        return tuple(item.page for item in self.read_inquiry_pages(run_id, for_display=True))

    def read_inquiry_pages(self, run_id: str, *, for_display: bool = False) -> tuple[InquiryPage, ...]:
        with self._published(run_id) as (connection, sources, _):
            root = self._store.path(run_id)
            digests = dict(connection.execute(
                "SELECT relative_path, sha256 FROM published_files WHERE run_id=? AND "
                "(relative_path='pages.json' OR relative_path LIKE 'wiki/%')", (run_id,),
            ))
            pages_digest = digests.pop("pages.json", None)
            if pages_digest is None:
                raise unavailable()
            content = read_verified(root, "pages.json", pages_digest)
            pages = validate_pages(root, sources, content, digests)
            source_index = {} if for_display else {
                item.cid: InquirySource(item.cid, doc.doc_id, item.zh, item.en)
                for doc in sources.documents for item in doc.citations
            }
            return tuple(
                InquiryPage(
                    PublishedPage(
                        page.page_id, page.title, page.category, page.aliases,
                        (delivery_text(body, page, pages) if for_display else body), page.links,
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
                for body in (read_verified(root, page.path, digests[page.path]).decode("utf-8"),)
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
            for batch in _BATCHES.validate_python(data.get("batches")):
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
                    original = _locator(source.en_bytes, citation.en)
                file = standard[doc_id]
                text = read_verified(self._store.path(run_id), file.path, file.sha256)
                result.append({"cid": cid, "doc_id": doc_id, "zh": _locator(text, citation.zh),
                               "original": original, "as_of": dates[cid] or None, "basis": None})
            return tuple(result)

    def read_gaps(self, run_id: str) -> list[Gap]:
        with self._published(run_id) as (connection, _, _):
            row = connection.execute(
                "SELECT sha256 FROM published_files WHERE run_id=? AND relative_path='report.json'", (run_id,),
            ).fetchone()
            if row is None:
                raise unavailable()
            report = json.loads(read_verified(self._store.path(run_id), "report.json", row[0]))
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
