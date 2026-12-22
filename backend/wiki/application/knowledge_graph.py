"""从已核验的发布页投影图谱，保留正文声明和导航链接的区别。"""

from __future__ import annotations

import re
from collections.abc import Iterator, Mapping
from typing import TYPE_CHECKING, Literal, NotRequired, TypedDict

from ..domain.page_names import markup_view
from ..runtime.markdown_edit import PageTextError, frontmatter

if TYPE_CHECKING:
    from .reader import PublishedPage


class GraphMetric(TypedDict):
    value: str  # 按发布行保留数值原文和精度。
    currency: NotRequired[str]  # 指标行明确单列的币种。
    unit: NotRequired[str]  # 仅在指标行明确单列时提供。
    period: NotRequired[str]  # 发布行中的期间。
    definition: NotRequired[str]  # 发布行中的定义或口径。
    nature: NotRequired[str]  # 指标行明确单列的事实性质，如披露或约定。


class GraphNode(TypedDict):
    id: str  # 单次发布范围内的节点编号。
    title: str  # 页面标题或发布行中的指标名称。
    kind: Literal["entity", "metric", "document", "page"]  # 实体、指标、文档或普通知识页。
    page_id: str  # 同版本详情入口的页面编号。
    entity_type: NotRequired[str]  # 实体页首登记的类型，未登记时省略。
    citation_ids: NotRequired[list[str]]  # 页节点为页内引用，指标节点为本指标行引用。
    metric: NotRequired[GraphMetric]  # 有据指标的结构化详情。


class GraphEdge(TypedDict):
    id: str  # 单次发布范围内的有向边编号。
    source: str  # 主体、指标主体或链接来源节点。
    target: str  # 客体、指标或链接目标节点。
    kind: Literal["relation", "metric", "link"]  # 业务关系、指标归属或知识页链接。
    label: NotRequired[str]  # 正文中的业务关系或用于区分边的名称。
    page_id: NotRequired[str]  # 同版本的关系、指标或导航来源页编号。
    citation_ids: NotRequired[list[str]]  # 与业务边同一事实行的引用。
    effective: NotRequired[str]  # 中文字段式关系行中的原有效区间。
    valid_from: NotRequired[str]  # 分列关系行中的有效起始日期原文。
    valid_to: NotRequired[str]  # 分列关系行中的有效截止日期原文。
    qualifier: NotRequired[str]  # 中文字段式关系行中声明的限制或争议口径。


class KnowledgeGraph(TypedDict):
    nodes: list[GraphNode]  # 同版本知识页和可回查的指标。
    edges: list[GraphEdge]  # 业务事实及可跳转的页间链接。


_PAGE_KINDS: Mapping[str, Literal["entity", "document"]] = {
    "实体": "entity", "文档": "document", "资料": "document",
}
_ID = r"[a-zA-Z0-9_-]{1,128}"
_WIKI_LINK = rf"\[\[({_ID})\]\]"
_LINK = re.compile(_WIKI_LINK)
_QUALIFIED_METRIC = re.compile(rf"{_WIKI_LINK}\s*的\s*(.+)")
_RELATION = re.compile(
    rf"主体：{_WIKI_LINK}；关系：(.+?)；客体：{_WIKI_LINK}；生效：(.+?)"
    r"(?:。\s*限定：(.+?))?。"
)
_METRIC = re.compile(
    r"([^：；]+)：([^：；]+)；币种：(.+?)；单位：(.+?)；期间：(.+?)；口径：(.+?)；性质：(.+?)；主体：(.+?)。"
)
_CITATION = re.compile(r"\[(d[0-9]+-c[0-9]+)\]")
_CITATION_SUFFIX = re.compile(
    r"(?P<citations>(?:\s*\[d[0-9]+-c[0-9]+\])+)"
    r"(?:\s+\[(?:source|来源)\s*[:：][^\]]+\])?\s*\|?\s*\Z", re.IGNORECASE,
)
_FENCE = re.compile(
    r"(?P<indent> {0,3})(?P<list_marker>(?:[-+*]|[0-9]{1,9}[.)]) +)?(?P<marker>\x60{3,}|~{3,})(?P<suffix>.*)"
)
_QUOTE = re.compile(r" {0,3}> ?(.*)")
_BLOCK_START = re.compile(r" {0,3}(?:#{1,6}(?:\s|$)|(?:[-+*]|1[.)]) +\S|(?:-{3,}|\*{3,}|_{3,}) *$)")
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_PIPE = re.compile(r"(?<!\\)\|")
_BULLET = re.compile(r"^[-+*]\s+")

def _entity_type(page: PublishedPage) -> str | None:
    """沿用知识页写入与继承读取的页首校验，只交付 metadata.type。"""
    lines = page.markdown.removeprefix("\ufeff").splitlines()
    try:
        metadata = frontmatter(lines, page.page_id).get("metadata")
    except PageTextError:
        return None
    value = metadata.get("type") if isinstance(metadata, dict) else None
    return (value.strip() or None) if isinstance(value, str) else None

def _visible_lines(lines: list[str], start: int) -> Iterator[tuple[int, str]]:
    fence = ""
    list_indent = 0
    quoted_paragraph = False
    for line_no, line in enumerate(lines[start:], start + 1):
        if "\x00" in line:
            continue
        block = line.expandtabs(4)
        indent = len(block) - len(block.lstrip(" "))
        if list_indent and block.strip() and indent < list_indent:
            fence = ""
            list_indent = 0
        relative = block[list_indent:]
        if marker := _FENCE.fullmatch(relative):
            if not fence:
                fence = marker["marker"]
                if list_marker := marker["list_marker"]:
                    list_indent = len(marker["indent"]) + len(list_marker)
                quoted_paragraph = False
            elif not marker["list_marker"] and marker["marker"].startswith(fence) and not marker["suffix"].strip():
                fence = ""
                list_indent = 0
            continue
        if fence:
            continue
        if quote := _QUOTE.fullmatch(block):
            content = quote[1].strip()
            quoted_paragraph = bool(content and not _FENCE.fullmatch(content))
            continue
        if not block.strip() or _BLOCK_START.match(block):
            quoted_paragraph = False
        if not quoted_paragraph and indent < 4:
            yield line_no, line


def _fact_rows(page: PublishedPage) -> Iterator[tuple[int, str, list[str]]]:
    if not page.citations:
        return
    body = _COMMENT.sub(lambda match: "\x00" + "\n\x00" * match[0].count("\n"), page.markdown)
    lines = body.splitlines()
    start = 0
    if lines and lines[0].removeprefix("\ufeff").strip() == "---":
        start = next((index + 1 for index, line in enumerate(lines[1:], 1) if line.strip() == "---"), len(lines))
    legacy = bool(start) and any(line.strip() == "url_markers: legacy" for line in lines[1:start - 1])
    registered = set(page.citations)
    for line_no, line in _visible_lines(lines, start):
        view = markup_view(line, legacy=legacy)
        match = _CITATION_SUFFIX.search(view)
        if match is None:
            continue
        ids = list(dict.fromkeys(_CITATION.findall(match["citations"])))
        if all(cid in registered for cid in ids):
            fact = _BULLET.sub("", line[:match.start()].strip())
            if fact:
                yield line_no, fact, ids


def _columns(fact: str) -> list[str]:
    if not fact.endswith("|"):
        return []
    return [column.strip().replace(r"\|", "|") for column in _PIPE.split(fact.removeprefix("|")[:-1])]


def _relation(fact: str, page_id: str, line_no: int, citations: list[str]) -> GraphEdge | None:
    effective = qualifier = ""
    dates: dict[str, str] = {}
    if match := _RELATION.fullmatch(fact):
        source, label, target, effective, qualifier = match.groups()
    else:
        columns = _columns(fact)
        if len(columns) < 3:
            return None
        left, label, right, *interval = columns
        subject, object_ = _LINK.fullmatch(left), _LINK.fullmatch(right)
        if not (subject and label and object_):
            return None
        source, target = subject[1], object_[1]
        for field in interval:
            name, _, value = field.partition("=")
            if name not in ("valid_from", "valid_to") or name in dates or not value.strip():
                return None
            dates[name] = value.strip()
    edge: GraphEdge = {
        "id": f"relation:{page_id}:{line_no}", "source": source, "target": target,
        "kind": "relation", "label": label, "page_id": page_id, "citation_ids": citations,
    }
    if effective:
        edge["effective"] = effective
    if qualifier:
        edge["qualifier"] = qualifier
    if "valid_from" in dates:
        edge["valid_from"] = dates["valid_from"]
    if "valid_to" in dates:
        edge["valid_to"] = dates["valid_to"]
    return edge


def _metric(fact: str) -> tuple[str, GraphMetric, list[str]] | None:
    if match := _METRIC.fullmatch(fact):
        title, value, currency, unit, period, definition, nature, owners = match.groups()
        explicit = [item[1] for owner in owners.split("、") if (item := _LINK.fullmatch(owner.strip()))]
        return title, {
            "value": value, "currency": currency, "unit": unit,
            "period": period, "definition": definition, "nature": nature,
        }, explicit
    columns = _columns(fact)
    if len(columns) != 4 or not all(columns[:2]):
        return None
    title, value, definition, period = columns
    metric: GraphMetric = {"value": value}
    if definition:
        metric["definition"] = definition
    if period:
        metric["period"] = period
    if qualified := _QUALIFIED_METRIC.fullmatch(title):
        return qualified[2], metric, [qualified[1]]
    return title, metric, []


def build_graph(pages: tuple[PublishedPage, ...]) -> KnowledgeGraph:
    nodes: dict[str, GraphNode] = {}
    for page in pages:
        kind: Literal["entity", "document", "page"] = _PAGE_KINDS.get(page.category, "page")
        node: GraphNode = {"id": page.page_id, "title": page.title, "kind": kind, "page_id": page.page_id}
        if kind == "entity" and (entity_type := _entity_type(page)):
            node["entity_type"] = entity_type
        if page.citations:
            node["citation_ids"] = list(page.citations)
        nodes[page.page_id] = node

    edges: list[GraphEdge] = []
    for page in pages:
        page_id = page.page_id
        for target in page.links:
            if target in nodes:
                edges.append({
                    "id": f"link:{page_id}:{target}", "source": page_id, "target": target,
                    "kind": "link", "label": "页面关联", "page_id": page_id,
                })
        if page.category not in ("指标", "关系"):
            continue
        endpoints = {
            target for target in page.links
            if target in nodes and nodes[target]["kind"] in ("entity", "document")
        }
        for line_no, fact, citations in _fact_rows(page):
            if page.category == "关系":
                relation = _relation(fact, page_id, line_no, citations)
                if relation and relation["source"] in endpoints and relation["target"] in endpoints:
                    edges.append(relation)
            elif measure := _metric(fact):
                title, metric, subjects = measure
                metric_id = f"metric:{page_id}:{line_no}"
                nodes[metric_id] = {
                    "id": metric_id, "title": title, "kind": "metric", "page_id": page_id,
                    "citation_ids": citations, "metric": metric,
                }
                for subject in dict.fromkeys(subjects):
                    if subject in endpoints:
                        edges.append({
                            "id": f"{metric_id}:{subject}", "source": subject, "target": metric_id,
                            "kind": "metric", "label": "指标归属", "page_id": page_id, "citation_ids": citations,
                        })
    return {"nodes": list(nodes.values()), "edges": edges}
