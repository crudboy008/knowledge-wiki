"""知识浏览服务，只依赖版本读取协议。"""

import re
from collections.abc import Iterator
from dataclasses import dataclass
from itertools import chain
from typing import Literal, NotRequired, Protocol, TypedDict, runtime_checkable

from ..domain.materials import BuildError
from .issue_reader import RunIssues, read_issues
from .knowledge_graph import KnowledgeGraph, build_graph

Language = Literal["zh", "en"]  # 中文标准文本或经过校译的英文定位文本。


@dataclass(frozen=True)
class PublishedPage:
    page_id: str  # 本版本内页面编号。
    title: str  # 页面中文标题。
    category: str  # 页面中文分类。
    aliases: tuple[str, ...]  # 已核验的页面别名。
    markdown: str  # 通过发布摘要核对的中文正文。
    links: tuple[str, ...]  # 本版已登记的关联页编号。
    citations: tuple[str, ...]  # 本版与正文相符的引用编号，保持出现顺序。
    description: str | None = None  # 版本原有的页面用途，不推测摘要。
    split_pages: tuple[str, ...] = ()  # 已登记的拆分来源或去向。


class PageLink(TypedDict):
    page_id: str  # 本版页面编号。
    title: str  # 页面中文标题。
    category: str  # 页面中文分类。
    snippet: str | None  # 搜索命中附近的中文片段，目录与详情为空。
    description: NotRequired[str]  # 页面用途说明，旧档未登记时省略。


class Page(TypedDict):
    page: PageLink  # 当前页面信息。
    markdown: str  # 知识正文，渲染前须净化。
    links: list[PageLink]  # 同版本的交叉跳转入口。
    aliases: list[str]  # 当前知识页已登记的别名。
    backlinks: list[PageLink]  # 同版本的实际入链。
    split_pages: list[PageLink]  # 同版本的已知拆分关系。
    citations: list[str]  # 可回查的同版本引用编号。


class Locator(TypedDict):
    start: int  # 起始物理行，从一开始。
    end: int  # 结束物理行，包含末行。
    excerpt: str  # 保持行间换行的实际定位片段。


class Evidence(TypedDict):
    cid: str  # 本版引用编号。
    doc_id: str  # 本版资料编号。
    zh: Locator  # 中文标准文本定位。
    original: Locator | None  # 独立英文文本定位，无映射时为空。
    as_of: str | None  # 已登记的事实截至日期，未知为空。
    basis: str | None  # 已登记的统计口径，不适用或未知为空。


class MaterialText(TypedDict):
    doc_id: str  # 两种语言共享的本版资料编号。
    lang: Language  # 当前正文语言。
    lines: list[str]  # 保留空行的物理行序，首项为第一行。
    url: str | None  # 已登记的公开来源地址，缺失时为空。


class Gap(TypedDict):
    origin: Literal["build", "chat"]  # 构建发现或会话发现。
    message: str  # 未决问题与待补材料提示。
    chat_id: str | None  # 会话回跳编号，构建发现为空。
    turn_no: int | None  # 会话内轮次，从一开始，构建发现为空。


class PublishedReading(Protocol):
    def read_pages(self, run_id: str) -> tuple[PublishedPage, ...]: ...

    def read_citation(self, run_id: str, cid: str) -> Evidence: ...

    def read_document(self, run_id: str, doc_id: str, lang: Language) -> MaterialText: ...

    def read_gaps(self, run_id: str) -> list[Gap]: ...


@runtime_checkable
class PublishedCatalogReading(Protocol):
    def read_page_catalog(self, run_id: str, page_id: str | None = None) -> tuple[PublishedPage, ...]: ...


def _link(page: PublishedPage, snippet: str | None = None) -> PageLink:
    item: PageLink = {"page_id": page.page_id, "title": page.title, "category": page.category, "snippet": snippet}
    if page.description:
        item["description"] = page.description
    return item


def _search_body(page: PublishedPage) -> Iterator[str]:
    yield " ".join(page.markdown.split())


def _snippet(page: PublishedPage, keyword: re.Pattern[str]) -> str | None:
    for text in chain((page.title, *page.aliases, page.category), _search_body(page)):
        match = keyword.search(text)
        if match:
            start = max(0, match.start() - 24)
            end = min(len(text), match.end() + 48)
            return ("…" if start else "") + text[start:end] + ("…" if end < len(text) else "")
    return None


class ReadingService:
    def __init__(self, reader: PublishedReading) -> None:
        self._reader = reader  # 已发布版本读取边界，返回校验后的内容。

    def _catalog(self, run_id: str, page_id: str | None = None) -> tuple[PublishedPage, ...]:
        if isinstance(self._reader, PublishedCatalogReading):
            return self._reader.read_page_catalog(run_id, page_id)
        return self._reader.read_pages(run_id)

    def pages(self, run_id: str, query: str | None) -> list[PageLink]:
        if query is None:
            return [_link(page) for page in self._catalog(run_id)]
        query = " ".join(query.split())
        if not query:
            raise BuildError(422, "INVALID_INPUT", "请输入要查找的关键词。", ("q",))
        keyword = re.compile(re.escape(query), re.IGNORECASE)
        found: list[PageLink] = []
        for page in self._reader.read_pages(run_id):
            snippet = _snippet(page, keyword)
            if snippet is not None:
                found.append(_link(page, snippet))
        return found

    def page(self, run_id: str, page_id: str) -> Page:
        by_id = {page.page_id: page for page in self._catalog(run_id, page_id)}
        page = by_id.get(page_id)
        if page is None:
            raise BuildError(404, "NOT_FOUND", "此版本没有该知识页面。")
        return {
            "page": _link(page), "markdown": page.markdown,
            "links": [_link(by_id[target]) for target in page.links], "citations": list(page.citations),
            "aliases": list(page.aliases),
            "backlinks": [_link(other) for other in by_id.values()
                          if other.page_id != page_id and page_id in other.links],
            "split_pages": [_link(by_id[target]) for target in page.split_pages if target in by_id and target != page_id],
        }

    def citation(self, run_id: str, cid: str) -> Evidence:
        return self._reader.read_citation(run_id, cid)

    def document(self, run_id: str, doc_id: str, lang: Language) -> MaterialText:
        return self._reader.read_document(run_id, doc_id, lang)

    def gaps(self, run_id: str) -> list[Gap]:
        return self._reader.read_gaps(run_id)

    def graph(self, run_id: str) -> KnowledgeGraph:
        return build_graph(self._reader.read_pages(run_id))

    def issues(self, run_id: str) -> RunIssues:
        """已发布版本各轮集中解疑与当前疑问状态，只读已复验的发布内容。"""
        return read_issues(self._reader, run_id)
