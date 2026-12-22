"""将角色的局部编辑请求变为可回读且带行级证据的候选页改动。"""

from __future__ import annotations

import hashlib
import json
import re
from html import escape
from collections import defaultdict
from collections.abc import Callable, Collection, Mapping, Sequence
from pathlib import Path
from typing import Literal, TypeVar

from pydantic import Field, ValidationError

from ..domain.page_names import is_deferred_link_name, markup_view, replace_markers
from .batch_diagnostic import BatchProblem, EditFieldFailure
from .files import Evidence, LookupDenied, MergePlan, NewPage, PageChange, PageInfo, PageSnapshot, Span
from .protocol import Role, RuntimeFailure, parse_object
from .schema import EditPage, EditText, Strict, WritePage

IDENTIFIER = re.compile(r"[a-zA-Z0-9_-]{1,128}\Z")
LINK = re.compile(r"\[\[([a-zA-Z0-9_-]{1,128})\]\]")
CITATION = re.compile(r"(?<!\[)\[([a-zA-Z0-9_-]{1,128})\](?![\](])")
FACT = re.compile(r'<a id="(fact-[a-f0-9]{32})"></a>\Z')
_REVISION_AT = re.compile(r"修订:([1-9][0-9]*)\Z")
ROOT_PATHS = {"_schema": "_schema.md", "_index": "_index.md", "skill": "SKILL.md", "escalations": "escalations.md"}
RISK_SECTION = re.compile(r"escalations-section-[a-z0-9]+(?:-[a-z0-9]+)*\Z")
CATEGORIES = {
    "schema": "知识规范", "index": "知识索引", "guide": "阅读指南", "risks": "风险清单",
    "entities": "实体", "metrics": "指标", "relations": "关系", "open_questions": "构建疑问",
}
HEADER_LINES = 6


class Narrative(Strict):
    text: str  # 有据的事实、风险说明或阅读导航正文。
    links: list[str] = Field(default_factory=list)  # 已有知识页编号，或相应待补页的合法裸名。


class EntityFact(Narrative):
    identity: str | None = None  # 模型提供的身份标识。
    identity_context: str | None = None  # 有据的辖区、业务载体或交易角色，用于暂存同名不同候选。
    aliases: list[str] = Field(default_factory=list)  # 有来源支持的正式名称、简称或译名。
    pending_links: list[str] = Field(default_factory=list)  # 材料未到位的知识节点候选名称。


class ContractClause(Narrative):
    section: str  # 合同条、款、项或定义的位置标识。
    quotation: str  # 原文或校译的完整有效内容，保留定义、条件和例外。
    language: Literal["中文原件", "中文译文"]  # 区分原件和译文。
    status: str  # 模型标注的条款状态。
    pending_links: list[str] = Field(default_factory=list)  # 涉及的尚无合同正文节点。
    omitted: str | None = None  # 原始材料明确缺少的条款、页节或附件，未知时为空。


class MetricFact(Strict):
    name: str  # 指标名称。
    value: str  # 原文金额或数值，保留原精度。
    currency: str  # 原币种，不适用或未披露时明确说明。
    unit: str  # 数值单位及计量基础，例如每股。
    period: str  # 适用或有效时间，未披露时明确说明。
    definition: str  # 适用范围及指标定义。
    nature: str  # 指标的披露、合同约定、估计或交易实际性质。
    links: list[str]  # 该指标对应的实体页编号或待补页裸名。


class RelationFact(Strict):
    subject: str  # 起点的实体编号。
    relation: str  # 从主体指向客体的业务关系。
    object: str  # 终点的实体编号。
    effective: str  # 关系有效区间，未披露时明确说明。
    qualifier: str | None = None  # 关系的不确定边界、限制条件或争议口径。


class Risk(Narrative):
    severity: str  # 模型给出的风险等级。
    importance: str  # 风险重要性的业务原因。
    reason: str  # 当前未解决或不足以判断的原因。


class Navigation(Strict):
    topic: str  # 模型编写的导读主题。
    links: list[str]  # 通向现有知识页的编号，至少一个。


_Content = TypeVar("_Content", bound=Strict)


def parse_content(text: str, kind: type[_Content]) -> _Content:
    try:
        return kind.model_validate(parse_object(text))
    except (ValidationError, ValueError, RecursionError):
        raise RuntimeFailure("INVALID_ARGUMENT") from None


def plain(text: str, limit: int = 1800) -> str:
    value = text.strip()
    if (not value or len(value) > limit or not all(char.isprintable() for char in value)
            or any(char in value for char in "[]<>\\`*") or "://" in value):
        raise RuntimeFailure("INVALID_ARGUMENT")
    return value


def _fact_text(text: str, field: str, *, limit: int = 1800, problem: BatchProblem = BatchProblem.TEXT) -> str:
    try:
        return plain(text, limit)
    except RuntimeFailure:
        raise EditFieldFailure(field, problem) from None


def safe_label(text: str) -> str:
    """把登记材料的原有显示名安全放入 Markdown 行。"""
    return "".join(char if char.isprintable() else " " for char in text).translate(
        str.maketrans("[]<>`\\", "［］＜＞｀＼"),
    )


def path_for(info: PageInfo, source: str | None) -> Path:
    if info.id in ROOT_PATHS:
        return Path(ROOT_PATHS[info.id])
    if info.file_name is not None:
        if (info.category not in {"entities", "metrics", "relations", "open_questions"}
                or not IDENTIFIER.fullmatch(info.file_name) or not IDENTIFIER.fullmatch(info.id)):
            raise RuntimeFailure("INVALID_RESULT")
        return Path(info.category, info.file_name + ".md")
    if info.category == "risks" and RISK_SECTION.fullmatch(info.id) and IDENTIFIER.fullmatch(info.id) and source is None:
        return Path(info.id + ".md")
    if info.category not in {"entities", "metrics", "relations", "open_questions"}:
        raise RuntimeFailure("INVALID_RESULT")
    prefixes = {"metrics": "metrics-", "relations": "relations-", "open_questions": "questions-"}
    name = info.id if info.category == "entities" or info.id.startswith(prefixes[info.category]) else source
    if name is None or not IDENTIFIER.fullmatch(name) or not IDENTIFIER.fullmatch(info.id):
        raise RuntimeFailure("INVALID_RESULT")
    return Path(info.category, name + ".md")


def header(info: PageInfo) -> tuple[str, ...]:
    metadata = () if info.entity_type is None else (
        "metadata: " + json.dumps({"type": info.entity_type}, ensure_ascii=False),
    )
    return (
        "---", f"name: {info.id}", f"description: {json.dumps(info.title if info.description is None else info.description, ensure_ascii=False)}",
        f"aliases: {json.dumps(info.aliases, ensure_ascii=False)}", *metadata, "---", f"# {info.title}",
    )


def frontmatter_end(lines: Sequence[str]) -> int:
    """返回页首结束后的偏移，也是结束分隔线的一基行号。"""
    if lines and lines[0] == "---":
        return next((index for index, line in enumerate(lines[1:], 2) if line == "---"), 0)
    return 0


def references(lines: Sequence[str], *, body_only: bool = False) -> tuple[Evidence, ...]:
    start = 0 if body_only else frontmatter_end(lines)
    return tuple(Evidence(cid, Span(row, row)) for row, line in enumerate(lines[start:], start + 1)
                 for cid in CITATION.findall(markup_view(line)))


def links_for(lines: Sequence[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(key for line in lines[frontmatter_end(lines):] for key in LINK.findall(markup_view(line))))


def redirect_name(line: str, old: str, new: str) -> str:
    return replace_markers(LINK, line, lambda match: f"[[{new}]]" if match[1] == old else match[0])


def link_page_id(name: str) -> str:
    """阅读指南沿用官方文件名，只在页面清单中使用本地编号。"""
    return "skill" if name == "SKILL" else name


def _notation(citations: Sequence[str]) -> str:
    return " ".join(f"[{cid}]" for cid in sorted(citations))


def _links(
    links: Sequence[str], allowed: Mapping[str, PageInfo], *, entities: bool = False, field: str = "links",
) -> str:
    for key in links:
        target = allowed.get(link_page_id(key))
        if target is None and not is_deferred_link_name(key):
            raise EditFieldFailure(field, BatchProblem.CONSTRAINT)
        if entities and target is not None and target.category != "entities":
            raise EditFieldFailure(field, BatchProblem.NON_ENTITY_PAGE_LINK)
    return "、".join(f"[[{key}]]" for key in dict.fromkeys(links))


def _pending(names: Sequence[str]) -> str:
    if not names:
        return ""
    return "；待补链接：" + "、".join(dict.fromkeys(plain(name, 180) for name in names))


def _append(page: PageSnapshot, line: str, *, fact: bool = False) -> PageChange:
    if fact:
        key = hashlib.sha256(line.encode()).hexdigest()[:32]
        marker = f'<a id="fact-{key}"></a>'
        target = f"{page.info.id}#fact-{key}"
        lines = (marker, line)
        if marker in page.lines:
            start = page.lines.index(marker) + 1
            if page.lines[start] != line:
                raise RuntimeFailure("INVALID_RESULT")
            return PageChange(page.info.id, start, start + 2, lines, references(lines), target)
        start = len(page.lines) + 1
        return PageChange(page.info.id, start, start, lines, references(lines), target)
    start = len(page.lines) + 1
    if line in page.lines:
        row = page.lines.index(line) + 1
        return PageChange(page.info.id, row, row + 1, (line,))
    return PageChange(page.info.id, start, start, (line,))


class KnowledgeEditor:
    """模型组织正文与来源，程序管理知识边界、文件元数据和版本。"""

    def __init__(
        self, pages: Sequence[PageInfo], source_names: dict[str, str],
        evidence_text: dict[str, tuple[str, str]],
    ) -> None:
        self._pages = {page.id: page for page in pages}  # 当前尝试链接目标的元数据，只在尝试内存活。
        self._source_names = source_names  # 已确认的本版资料显示名。
        self._evidence_text = evidence_text  # 证据编号对应资料及已核对行文字。
        self.merged_into: dict[str, str] = {}  # 已规划的合并映射，仅在工具最终确认删除后使用。

    def set_pages(self, pages: Sequence[PageInfo]) -> None:
        self._pages = {page.id: page for page in pages}

    @property
    def source_names(self) -> Mapping[str, str]:
        return self._source_names

    @property
    def evidence_ids(self) -> Collection[str]:
        return self._evidence_text.keys()

    def write_text(
        self, info: PageInfo, owner: str | None, args: WritePage, evidence: Collection[str],
    ) -> PageChange:
        from .markdown_edit import create_text

        return create_text(info, owner, args, self._pages, evidence).change

    def edit_text(
        self, page: PageSnapshot, args: EditText, role: Role, evidence: Collection[str], read_ranges: Sequence[Span],
    ) -> PageChange:
        from .markdown_edit import compose_text

        return compose_text(page, args, role, self._pages, evidence, read_ranges)

    def create(self, page_id: str, args: EditPage, existing: tuple[PageInfo, ...]) -> NewPage | PageInfo:
        group, _, value = args.anchor.partition(":")
        category = {"实体": "entities", "指标": "metrics", "关系": "relations", "合同": "entities",
                    "修订合同": "entities"}.get(group)
        if category is None:
            raise EditFieldFailure("anchor", BatchProblem.PAGE_KIND)
        self._pages = {page.id: page for page in existing}
        source: str | None = None
        source_segment: int | None = None
        if group == "实体":
            title = plain(value, 180)
            identity = parse_content(args.content, EntityFact)
            aliases = tuple(dict.fromkeys(plain(name, 180) for name in identity.aliases))
        else:
            source, _, segment = value.partition(":")
            if source not in self._source_names:
                raise EditFieldFailure("source", BatchProblem.SOURCE)
            title = f"{group} · {safe_label(self._source_names[source])}（{source}）"
            if segment:
                if group not in ("合同", "修订合同") or not segment.isascii() or not segment.isdigit():
                    raise RuntimeFailure("INVALID_ARGUMENT")
                source_segment = int(segment)
                title += f" · 第 {source_segment} 段"
            for page in existing:
                if page.category == category and page.title == title:
                    return page
            aliases = ()
            if category in ("metrics", "relations"):
                page_id = f"{category}-{source}"
        info = PageInfo(page_id, category, title, aliases, source_segment)
        start_lines = header(info)
        fact = self._fact(PageSnapshot(info, start_lines, (), source), args)
        lines = (*start_lines, *fact.lines)
        self._pages[page_id] = info
        return NewPage(info, PageChange(page_id, 1, 1, lines, references(lines), fact.fact_target), source)

    def edit(self, page: PageSnapshot, args: EditPage, role: Role) -> PageChange:
        category = page.info.category
        if (revision := _REVISION_AT.fullmatch(args.anchor)) and role in ("analyzer", "organizer"):
            return self._replace_fact(page, args, int(revision.group(1)))
        if category in ("entities", "metrics", "relations") and role != "organizer":
            if self._source_entity(page) and args.anchor == "追加条款":
                return self._fact(page, args)
            if args.anchor not in ("追加事实", f"{CATEGORIES[category]}:{page.source_doc_id}"):
                problem = BatchProblem.APPEND_CLAUSE if self._source_entity(page) else BatchProblem.APPEND_FACT
                raise EditFieldFailure("anchor", problem)
            return self._fact(page, args)
        if category == "risks" and args.anchor == "追加风险":
            return self._risk(page, args)
        if category in ("index", "guide") and role in ("analyzer", "organizer") and args.anchor == "追加导航":
            if args.citations:
                raise EditFieldFailure("citations", BatchProblem.NAVIGATION)
            try:
                navigation = parse_content(args.content, Navigation)
            except RuntimeFailure as failure:
                if failure.code != "INVALID_ARGUMENT":
                    raise
                raise EditFieldFailure("content", BatchProblem.NAVIGATION) from None
            if not navigation.links or page.info.id in navigation.links:
                raise EditFieldFailure("links", BatchProblem.NAVIGATION)
            if any(key not in self._pages for key in navigation.links):
                raise EditFieldFailure("links", BatchProblem.UNKNOWN_PAGE_LINK)
            named = "、".join(f"{self._pages[key].title} [[{key}]]" for key in dict.fromkeys(navigation.links))
            return _append(page, f"- {plain(navigation.topic)}：{named}。")
        if role == "organizer":
            raise LookupDenied("organizer_edit")
        raise RuntimeFailure("FORBIDDEN")

    @staticmethod
    def _source_entity(page: PageSnapshot) -> bool:
        return page.info.category == "entities" and page.source_doc_id is not None

    def _replace_fact(self, page: PageSnapshot, args: EditPage, line: int) -> PageChange:
        if (page.info.category not in ("entities", "metrics", "relations", "risks") or line <= len(header(page.info)) + 1
                or line > len(page.lines) or not FACT.fullmatch(page.lines[line - 2]) or not page.lines[line - 1].startswith("- ")):
            raise RuntimeFailure("INVALID_ARGUMENT")
        # 旧引证可错误。保留原快照与变更记录，正文只登记本次实际核对的依据。
        substitute = (self._risk(page, args).lines[-1] if page.info.category == "risks"
                       else self._fact_line(page, args))
        marker = page.lines[line - 2]
        return PageChange(page.info.id, line - 1, line + 1, (marker, substitute),
                          references((marker, substitute)))

    def _fact(self, page: PageSnapshot, args: EditPage) -> PageChange:
        return _append(page, self._fact_line(page, args), fact=True)

    def _fact_line(self, page: PageSnapshot, args: EditPage) -> str:
        self._require_evidence(args)
        if self._source_entity(page):
            clause = parse_content(args.content, ContractClause)
            quotation = " ".join(clause.quotation.split())
            excerpts: defaultdict[str, list[str]] = defaultdict(list)
            for cid in sorted(args.citations):
                doc, text = self._evidence_text[cid]
                excerpts[doc].append(" ".join(text.split()))
            if not quotation or not any(quotation in " ".join(lines) for lines in excerpts.values()):
                raise EditFieldFailure("quotation", BatchProblem.CONTRACT_TEXT)
            checked_quote = escape(quotation).replace("[", "&#91;").replace("]", "&#93;")
            line = (f"- {plain(clause.section, 180)}【{clause.language} · {plain(clause.status)}】：“{checked_quote}”"
                    f"；{plain(clause.text)}")
            if related := _links(clause.links, self._pages):
                line += f"；关联节点：{related}"
            if clause.omitted is not None:
                line += f"；节选范围缺口：{plain(clause.omitted)}"
            line += _pending(clause.pending_links)
        elif page.info.category == "entities":
            entity = parse_content(args.content, EntityFact)
            line = f"- {_fact_text(entity.text, 'text')}"
            related = _links(entity.links, self._pages)
            if related:
                line += f"；关联节点：{related}。"
            if entity.identity is not None:
                line += f"；身份标识：{plain(entity.identity, 180)}"
            if entity.identity_context is not None:
                line += f"；身份区分：{plain(entity.identity_context)}"
            line += _pending(entity.pending_links)
        elif page.info.category == "metrics":
            metric = parse_content(args.content, MetricFact)
            related = _links(metric.links, self._pages, entities=True)
            if not related:
                raise RuntimeFailure("INVALID_ARGUMENT")
            line = (
                f"- {_fact_text(metric.name, 'name')}：{_fact_text(metric.value, 'value')}；"
                f"币种：{_fact_text(metric.currency, 'currency')}；单位：{_fact_text(metric.unit, 'unit')}；"
                f"期间：{_fact_text(metric.period, 'period')}；口径：{_fact_text(metric.definition, 'definition')}；"
                f"性质：{_fact_text(metric.nature, 'nature')}；主体：{related}。"
            )
        else:
            relation = parse_content(args.content, RelationFact)
            subject = _links((relation.subject,), self._pages, entities=True, field="subject")
            target = _links((relation.object,), self._pages, entities=True, field="object")
            line = (f"- 主体：{subject}；关系：{_fact_text(relation.relation, 'relation')}；"
                    f"客体：{target}；生效：{_fact_text(relation.effective, 'effective')}。")
            if relation.qualifier is not None:
                line += f" 限定：{plain(relation.qualifier)}。"
        return f"{line} {_notation(args.citations)}"

    def _require_evidence(self, args: EditPage) -> None:
        if not args.citations or not all(cid in self._evidence_text for cid in args.citations):
            raise RuntimeFailure("INVALID_ARGUMENT")

    def _risk(self, page: PageSnapshot, args: EditPage) -> PageChange:
        self._require_evidence(args)
        risk = parse_content(args.content, Risk)
        targets = _links(risk.links, self._pages, entities=True)
        if not targets:
            raise RuntimeFailure("INVALID_ARGUMENT")
        line = (
            f"- 【{plain(risk.severity)}】{plain(risk.text)}；重要性：{plain(risk.importance)}；"
            f"受影响主体：{targets}；未解决原因：{plain(risk.reason)}。 {_notation(args.citations)}"
        )
        return _append(page, line, fact=True)

    def merge(
        self, survivor: PageSnapshot, duplicate: PageSnapshot, basis: str,
        allowed: tuple[PageInfo, ...], read_page: Callable[[str], PageSnapshot],
    ) -> MergePlan:
        if any(page.info.category != "entities" or self._source_entity(page) for page in (survivor, duplicate)):
            raise RuntimeFailure("INVALID_ARGUMENT")
        # 同一身份由整理者判断。工具只确认操作对象、说明及两页证据均存在。
        if not basis.strip() or any(not page.evidence or any(
            item.id not in self._evidence_text for item in page.evidence
        ) for page in (survivor, duplicate)):
            raise RuntimeFailure("INVALID_ARGUMENT")
        kept, removed = survivor.info.id, duplicate.info.id

        def redirect(line: str) -> str:
            return redirect_name(line, removed, kept)

        # 保留页和入链使用运行时当前快照；同次尝试前一次合并的结果也能参与下一次。
        from .knowledge_pages import _contents, _continuation_links, _generated

        original, generated = _contents(survivor)
        following, extra = _contents(duplicate)
        combined = [*header(survivor.info), *original]
        # 原样迁移标题及其下的全部事实。相同标题可能位于不同位置，不能全页逐行去重。
        # 后半页若没有起始主题，保留其原标题作为边界，避免挂到前一页末尾主题之下。
        if following and any(line.startswith("## ") for line in original) and not following[0].startswith("## "):
            combined.append(f"## {duplicate.info.title}")
        markers = {line for line in original if FACT.fullmatch(line)}
        for offset, line in enumerate(following):
            if FACT.fullmatch(line) and (line in markers or offset == len(following) - 1):
                raise RuntimeFailure("INVALID_RESULT")
            combined.append(line)
        # 两页系统回链不随业务正文迁移。长页的连续阅读入口独立保留，其余由整理重新生成。
        missing = [key for key in _continuation_links(extra)
                   if key not in _continuation_links(generated) and key not in (kept, removed)]
        if missing:
            new_links = "、".join(f"[[{key}]]" for key in missing)
            if "## 连续阅读" in generated:
                offset = generated.index("## 连续阅读") + 1
                generated = (*generated[:offset], "- " + new_links, *generated[offset:])
            else:
                generated = (*generated, "", "## 连续阅读", "- " + new_links)
        combined.extend(_generated(generated))
        combined_lines = tuple(map(redirect, combined))
        changes = [PageChange(kept, 1, len(survivor.lines) + 1, combined_lines, references(combined_lines))]
        redirects: list[str] = []
        conflicts: list[str] = []
        aliases = {value.casefold() for value in (survivor.info.title, duplicate.info.title,
                                                 *survivor.info.aliases, *duplicate.info.aliases)}
        for info in allowed:
            if info.id in (kept, removed) or info.category == "open_questions":
                continue
            page = read_page(info.id)
            redirected = tuple(map(redirect, page.lines))
            if page.lines != redirected and info.category != "schema":
                redirects.append(info.id)
                changes.append(PageChange(info.id, 1, len(page.lines) + 1, redirected, references(redirected)))
            if info.category == "entities":
                conflicts.extend(name for name in (info.title, *info.aliases) if name.casefold() in aliases)
        self._pages.pop(removed, None)
        self.merged_into[removed] = kept
        return MergePlan(tuple(changes), tuple(redirects), tuple(dict.fromkeys(conflicts)))
