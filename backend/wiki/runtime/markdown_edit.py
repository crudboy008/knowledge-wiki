"""候选知识的整块写入和局部编辑。保留逐行引证，不向模型暴露系统元数据的生成方式。"""

from __future__ import annotations

import re
from collections.abc import Collection, Hashable, Sequence
from dataclasses import replace
from typing import Any, cast
from unicodedata import category, normalize

import yaml

from ..domain.page_names import is_deferred_link_name as is_deferred_link_name
from ..domain.page_names import URL_PATTERN, WIKI_MARKER, markup_view, page_name_error, replace_markers
from ..domain.record_privacy import safe_to_echo
from ..domain.wiki_layout import fact_key
from .files import NewPage, PageChange, PageInfo, PageSnapshot, Span, _covered
from .knowledge_editor import CITATION, FACT, LINK, RISK_SECTION, frontmatter_end, header, link_page_id, plain, references
from .protocol import Role, RuntimeFailure
from .schema import EditText, WritePage

# 只接收裸页名。文件位置由应用按分类导出，不让模型指定系统路径。
_SOURCE = re.compile(r"(metrics|relations|contract|amendment)-(d[0-9]+)(?:-part-([1-9][0-9]*))?\Z")
_SECTION_SEPARATOR = "-section-"  # 主题续页沿用基页的来源编号与原文分段。
_HEADING = re.compile(r" {0,3}#{1,6}(?:[ \t]+(.*)|\Z)")
_CLOSING_HASHES = re.compile(r"(?:\A|[ \t]+)#+\Z")
_LIST_MARKER = re.compile(r"\A(?:[-+*]|[0-9]{1,9}[.)])[ \t]+")
_PROVENANCE = re.compile(
    r"\[\s*(?:source|来源)\s*[:：]\s*[^\[\]|｜]+"
    r"(?:[|｜]\s*(?:as-of|截至)(?:\s*[:：]\s*|\s+)[^\[\]]+)?\]",
    re.IGNORECASE,
)
_SPACED_CITATION = re.compile(r"(?<!\[)\[\s*([a-zA-Z0-9_-]{1,128})\s*\](?![\](])")
_CITATION_SHAPE = re.compile(r"(?<!\[)\[\s*[dD]\s*[0-9]+\s*[-－–—:：]?\s*[cC]\s*[0-9]+\s*\](?![\](])")
_EMBED = re.compile(
    r"!\[|\]\(|<!--|<!\[|<![A-Z]|<\?|</?[A-Za-z][A-Za-z0-9-]*(?=[ \t/>])[^<>]*>"
    r"|<(?:[a-zA-Z][a-zA-Z0-9+.-]{1,31}:[^<>\s]*|[^<>\s@]+@[^<>\s@]+)>"
    r"|^\[[^\[\]]+\]:[ \t]*(?:[a-z][a-z0-9+.-]*://|(?:javascript|data|vbscript):|[.]{0,2}/)",
    re.IGNORECASE,
)


class _FrontmatterLoader(yaml.SafeLoader):
    def construct_mapping(self, node: yaml.MappingNode, deep: bool = False) -> dict[Hashable, Any]:
        keys = [self.construct_object(key, deep=deep) for key, _ in node.value]
        if any(not isinstance(key, str) for key in keys) or len(keys) != len(set(keys)):
            raise ValueError("Invalid frontmatter keys")
        return super().construct_mapping(node, deep=deep)


class PageTextError(RuntimeFailure):
    """需模型调整的写法。只传固定说明，不回显模型或资料内容。"""

    def __init__(self, detail: str) -> None:
        self.detail = detail  # 固定安全提示
        super().__init__("INVALID_ARGUMENT")


class DraftTextError(PageTextError):
    """正文结构或引证写法可以就地修正，原稿能否回带另由工具核对授权。"""


def check_name(key: str, *, entity: bool = True, writing: bool = False) -> None:
    problem = page_name_error(key)
    if problem is None and key.startswith("questions-"):
        problem = "占用了构建疑问页的保留前缀。"
    if problem is None and entity and key.startswith(("metrics-", "relations-", "contract-", "amendment-")):
        problem = "使用了来源页专用前缀，请按实际资料编号填写来源页名称，或为普通主体使用其他名称。"
    if problem is None:
        return
    if writing:
        raise PageTextError(f"文件规范名（末级文件名中 .md 之前的部分）{problem}请继续提交完整文件路径，仅修正该规范名。")
    raise PageTextError(f"新的页面规范名{problem}请仅提交修正后的裸名。")


def knowledge_section_base(key: str) -> str | None:
    if RISK_SECTION.fullmatch(key):
        return "escalations"
    base, _, topic = key.partition(_SECTION_SEPARATOR)
    return base if topic and _SOURCE.fullmatch(base) else None


def source_of(key: str) -> tuple[str, str | None, int | None]:
    base = knowledge_section_base(key)
    if base == "escalations":
        check_name(key, entity=False, writing=True)
        return "risks", None, None
    match = _SOURCE.fullmatch(base or key)
    if not match:
        check_name(key, writing=True)
        return "entities", None, None
    check_name(key, entity=False, writing=True)
    prefix, source, part = match.groups()
    category = prefix if prefix in ("metrics", "relations") else "entities"
    return category, source, int(part) if part else None


def new_info(
    args: WritePage, existing: Sequence[PageInfo], category: str, segment: int | None,
) -> tuple[PageInfo, bool]:
    for info in existing:
        if info.id == args.page_id:
            return info, False
    if args._frontmatter is not None:
        info = page_info(PageInfo(args.page_id, category, args.page_id, source_segment=segment),
                         (*args._frontmatter, *args.content.split("\n")))
        return info, True
    if knowledge_section_base(args.page_id) is not None:
        raise PageTextError("主题续页请通过整理阶段的正式文件工具创建。")
    title = plain(args.title, 180)
    aliases = tuple(dict.fromkeys(plain(name, 180) for name in args.aliases if name.strip() and name.strip() != title))
    return PageInfo(args.page_id, category, title, aliases, segment), True


def page_title(lines: Sequence[str], fallback: str) -> str:
    for line in lines:
        if (heading := _HEADING.fullmatch(line.rstrip(" \t"))) and re.match(r" {0,3}#(?:[ \t]|$)", line):
            title = _CLOSING_HASHES.sub("", (heading[1] or "").strip(" \t"))
            if title:
                return title
    return fallback


def frontmatter(lines: Sequence[str], key: str) -> dict[str, Any]:
    end = frontmatter_end(lines)
    if not end:
        if lines and lines[0] == "---":
            raise PageTextError("页首需要成对的 YAML 分隔线。")
        return {}
    raw = "\n".join(lines[1:end - 1])
    try:
        if any(isinstance(token, (yaml.AliasToken, yaml.AnchorToken, yaml.TagToken)) for token in yaml.scan(raw)):
            raise ValueError
        value = yaml.load(raw, Loader=_FrontmatterLoader)
    except (ValueError, yaml.YAMLError, RecursionError):
        raise PageTextError("页首必须是安全的 YAML 字段，请检查重复键、引用和标记。") from None
    if not isinstance(value, dict) or value.get("name") != key:
        raise PageTextError("页首名称必须等于文件裸名。")
    aliases = value.get("aliases", [])
    if not isinstance(aliases, list) or any(not isinstance(name, str) or not name.strip() for name in aliases):
        raise PageTextError("别名须为非空名称组成的 YAML 列表。")
    description = value.get("description")
    if description is not None and not isinstance(description, str):
        raise PageTextError("页首用途说明须为文本。")
    metadata = value.get("metadata")
    if isinstance(metadata, dict) and "type" in metadata and not isinstance(metadata["type"], str):
        raise PageTextError("页首的实体类型须为文本。")
    for line in lines[1:end - 1]:
        _validate_markup(line, "页首")
    nodes = [value]
    while nodes:
        node = nodes.pop()
        if isinstance(node, dict):
            nodes.extend(node)
            nodes.extend(node.values())
        elif isinstance(node, list):
            nodes.extend(node)
        elif isinstance(node, str):
            for line in node.split("\n"):
                _validate_markup(line, "页首")
    return cast(dict[str, Any], value)


def page_info(previous: PageInfo, lines: Sequence[str]) -> PageInfo:
    metadata = frontmatter(lines, previous.id)
    end = frontmatter_end(lines)
    title = page_title(lines[end:], previous.id)
    detail = metadata.get("metadata")
    return replace(previous, title=title, description=metadata.get("description"),
                   aliases=tuple(dict.fromkeys(metadata.get("aliases", ()))),
                   entity_type=detail.get("type") if isinstance(detail, dict) else None)


def _span(page: PageSnapshot, edit: EditText) -> tuple[int, int]:
    if edit.start is None and edit.end is None:
        return len(page.lines) + 1, len(page.lines) + 1
    if edit.start is None or edit.end is None or not frontmatter_end(page.lines) < edit.start <= edit.end <= len(page.lines):
        raise PageTextError("追加时省略起止行。修订须同时指定已读正文的起行和末行，不能覆盖页首。")
    start, stop = edit.start, edit.end + 1
    if start > 1 and FACT.fullmatch(page.lines[start - 2]):
        start -= 1  # 旧格式的行内锚点随原事实一同替换。
    if FACT.fullmatch(page.lines[stop - 2]):
        raise PageTextError("请替换完整的事实行。")
    return start, stop


def _validate_markup(line: str, where: str) -> None:
    if _EMBED.search(line):
        raise PageTextError(f"{where}检测到外链、图片或嵌入标记。网址可直接写为文字，知识跳转请使用双方括号。")
    if not all(char.isprintable() or char == "\t" or category(char) == "Zs" for char in line):
        raise PageTextError(f"{where}含控制字符。请删除不可见的控制字符。")
    for match in URL_PATTERN.finditer(line):
        if not safe_to_echo(match[0]):
            raise PageTextError(f"{where}含带凭据的网址。请填写可公开查看的资料地址，去除认证信息。")


def validate_safe_line(line: str, where: str, available: Collection[str]) -> None:
    _validate_markup(line, where)
    for marker in WIKI_MARKER.finditer(markup_view(line)):
        link = LINK.fullmatch(marker[0])
        if link is None or (link_page_id(link[1]) not in available and not is_deferred_link_name(link[1])):
            raise PageTextError(f"{where}的链接不可用。请使用 [[知识裸名]] 书写目录中的准确页号，或用小写字母、数字和连字符写待补页裸名。")


def _list_groups(rows: Sequence[str], following: Sequence[str]) -> set[int]:
    """有据子项上方的列表父项可组织正文。普通并列条目仍逐项引证。"""
    groups: set[int] = set()
    parents: list[tuple[int, int]] = []
    for index, row in enumerate((*rows, *following), 1):
        line = row.strip(" \t")
        if not line:
            continue
        marker = _LIST_MARKER.match(line)
        if marker is None:
            parents.clear()
            if index > len(rows):
                break
            continue
        indent = len(row[:len(row) - len(row.lstrip(" \t"))].expandtabs(4))
        while parents and parents[-1][1] > indent:
            parents.pop()
        if index > len(rows) and not parents:
            break
        normalized = replace_markers(_SPACED_CITATION, line, lambda match: f"[{match[1]}]")
        if CITATION.search(markup_view(normalized)):
            groups.update(number for number, _ in parents)
            parents.clear()
        elif index <= len(rows):
            parents.append((index, len((" " * indent + marker[0]).expandtabs(4))))
    return groups


def validate_body(
    info: PageInfo, text: str, available: Collection[str], evidence: Collection[str],
    *, following: Sequence[str] = (),
) -> tuple[str, ...]:
    navigation = info.category in ("index", "guide")
    lines: list[str] = []
    draft_error = None
    rows = text.replace("\r\n", "\n").replace("\r", "\n").split("\n") if text else []
    if rows and rows[-1] == "" and text.endswith(("\n", "\r")):
        rows.pop()  # 换行符终结当前行，额外的空行仍原样保留。
    groups = _list_groups(rows, following) if not navigation else set()
    for row, original in enumerate(rows, 1):
        if not (line := original.strip(" \t")):
            lines.append(original)
            continue
        where = f"本次提交正文第 {row} 行"
        heading = _HEADING.fullmatch(original.rstrip(" \t"))
        if heading:
            body = _CLOSING_HASHES.sub("", (heading[1] or "").strip(" \t"))
        else:
            body = _LIST_MARKER.sub("", line, count=1)
        validate_safe_line(line, where, available)
        # 可纠正错误可能回带原稿，先查完剩余行是否含禁止的写法或链接。
        if draft_error is not None:
            continue
        body = replace_markers(_SPACED_CITATION, body, lambda match: f"[{match[1]}]")
        view = markup_view(body)
        citations = CITATION.findall(view)
        if any(CITATION.fullmatch(marker[0]) is None for marker in _CITATION_SHAPE.finditer(view)):
            draft_error = f"{where}的引证编号写法有误。请从实际查读回执原样复制证据编号。"
            continue
        # 来源注记的末尾方括号可能紧邻网址，先从原文剔除注记以核对事实是否为空。
        prose = LINK.sub("", CITATION.sub("", markup_view(_PROVENANCE.sub("", body))))
        if any(key not in evidence for key in citations):
            draft_error = f"{where}的引证不在本次已读集合。请先查读对应正文，按实际回执修正证据编号。"
            continue
        if heading and not body:
            draft_error = f"{where}的标题为空。请在井号后填写主题，或删除空标题。"
            continue
        if not heading and not navigation and row not in groups and not re.fullmatch(r"(?:[-*_][ \t]*){3,}", line):
            if not citations:
                draft_error = f"{where}缺少引证。请单独写出事实并在行末附实际已读的证据编号。"
                continue
            if not prose.strip():
                draft_error = f"{where}缺少事实正文。请写出引证所支持的内容。"
                continue
        lines.append(replace_markers(_SPACED_CITATION, original, lambda match: f"[{match[1]}]"))
    if draft_error is not None:
        raise DraftTextError(draft_error)
    return tuple(lines)


def validate_removal(page: PageSnapshot, start: int, stop: int, replacement: Sequence[str], *,
                     role: Role, raw_evidence: Collection[str], moved_facts: Collection[str] = ()) -> None:
    """独立删除需保留有据事实，重复行和已经核查的注记可移除。"""
    before = page.lines[start - 1:stop - 1]
    after = (*page.lines[:start - 1], *page.lines[stop - 1:])
    if not any(line.strip() for line in (*after[frontmatter_end(after):], *replacement)):
        raise PageTextError("删除后知识文件须保留有效正文。")
    remaining = {fact_key(line) for line in (*after, *replacement)} | set(moved_facts)
    missing = {citation for line in before if fact_key(line) not in remaining
               for citation in CITATION.findall(markup_view(line))}
    if not missing:
        return
    previous = {fact_key(line) for line in before}
    introduced = {citation for line in replacement if fact_key(line) not in previous and not _HEADING.fullmatch(line)
                  for citation in CITATION.findall(markup_view(line))}
    missing -= introduced
    if not missing:
        return
    if missing.issubset(raw_evidence):
        # 逐一约束被撤下的依据。查过一条替代引证不能代替查读另一条原始依据。
        if role in ("analyzer", "extractor") and introduced.intersection(raw_evidence):
            return
        if role == "analyzer" and not introduced:
            return
    raise PageTextError("请保留有独立引证的事实、历史及冲突。纠错时先核实每条将被撤下的原始依据，替换时也要查读新依据。")


def compose_text(
    page: PageSnapshot, args: EditText, role: Role, available: Collection[str],
    evidence: Collection[str], read_ranges: Sequence[Span] | None = None,
) -> PageChange:
    start, stop = _span(page, args)
    # 兼容旧页时替换范围可能包含上一个锚点，先核验完整范围再允许正文纠错。
    if read_ranges is not None and start < stop and not _covered(read_ranges, Span(start, stop - 1)):
        raise PageTextError("局部替换必须先实际读到要修改的全部旧行，确认行号后再编辑。")
    lines = validate_body(page.info, args.content, available, evidence, following=page.lines[stop - 1:])
    if stop - start == 2 and len(lines) == 1 and FACT.fullmatch(page.lines[start - 1]):
        # 旧存档的单条事实仍可能被已解决疑问引用。纠正文句时保留可用回链。
        lines = (page.lines[start - 1], *lines)
    if start == stop and lines:
        # 幂等只处理原样重发的一整块。不能跨章节删除同名标题或相同事实。
        if page.lines[-len(lines):] == lines:
            first = len(page.lines) - len(lines) + 1
            return PageChange(page.info.id, first, first + len(lines), lines, references(lines, body_only=True))
    return PageChange(page.info.id, start, stop, lines, references(lines, body_only=True))



def append_identity(
    page: PageSnapshot, change: PageChange,
) -> tuple[tuple[object, ...], tuple[str, ...], bool]:
    key, value, matches = append_matches(page, change)
    return key, value, matches > 0


def append_matches(
    page: PageSnapshot, change: PageChange,
) -> tuple[tuple[object, ...], tuple[str, ...], int]:
    """返回稳定的追加身份、规范化内容与同节中互不重叠的段落数。"""
    lines = tuple(normalize("NFC", line.rstrip()) for line in change.lines)
    citations = tuple(sorted({item.id for item in change.evidence}))
    headings: dict[int, str] = {}

    def heading(line: str) -> None:
        if match := _HEADING.fullmatch(line):
            depth = len(line.lstrip().split(maxsplit=1)[0])
            for level in tuple(headings):
                if level >= depth:
                    del headings[level]
            headings[depth] = normalize("NFC", _CLOSING_HASHES.sub("", match[1] or "").strip())

    sequence = tuple(normalize("NFC", line.rstrip()) for line in page.lines)
    body = frontmatter_end(sequence)
    first_heading = next((line for line in lines if line.strip()), "")
    heading_at_start = _HEADING.fullmatch(first_heading) is not None
    for line in sequence[body:change.start - 1]:
        heading(line)
    if heading_at_start:
        heading(first_heading)
    section = tuple(headings.items())
    explicit = tuple(match[1] for line in lines if (match := FACT.fullmatch(line)))
    anchor = explicit or lines
    # 匹配实际连续段落，不能用其他节的相同文字证明本次追加已经生效。
    headings.clear()
    matches = 0
    next_start = body
    for index in range(body, len(sequence)):
        if lines and index >= next_start and sequence[index:index + len(lines)] == lines:
            before = headings.copy()
            if heading_at_start:
                heading(first_heading)
            present = tuple(headings.items()) == section
            headings = before
            if present:
                matches += 1
                next_start = index + len(lines)
        heading(sequence[index])
    return ("追加", page.info.id, section, anchor, citations), lines, matches


def create_text(
    info: PageInfo, owner: str | None, args: WritePage, available: Collection[str],
    evidence: Collection[str],
) -> NewPage:
    body = validate_body(info, args.content, available, evidence)
    if not any(line.strip() for line in body):
        raise DraftTextError("新文件正文为空。请填写逐行有据的事实或导航。")
    prefix = header(info) if args._frontmatter is None else args._frontmatter
    lines = (*prefix, *body)
    return NewPage(info, PageChange(info.id, 1, 1, lines, references(lines)), owner)


def rename_text(page: PageSnapshot, new_id: str, title: str) -> PageSnapshot:
    check_name(new_id)
    if page.info.category != "entities" or page.source_doc_id is not None:
        raise PageTextError("重命名只用于共享主体，来源页保留资料归属。")
    names = dict.fromkeys((page.info.title, *page.info.aliases))
    info = replace(page.info, id=new_id, title=plain(title, 180), aliases=tuple(n for n in names if n != title))
    lines = (*header(info), *page.lines[len(header(page.info)):])
    return PageSnapshot(info, lines, references(lines))
