"""候选知识的整块写入和局部编辑。保留逐行引证，不向模型暴露系统元数据的生成方式。"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import replace
from unicodedata import category

from ..domain.page_names import is_deferred_link_name as is_deferred_link_name
from ..domain.page_names import URL_PATTERN, WIKI_MARKER, markup_view, page_name_error, replace_markers
from ..domain.record_privacy import safe_to_echo
from .files import NewPage, PageChange, PageInfo, PageSnapshot, Span, _covered
from .knowledge_editor import CITATION, FACT, LINK, header, link_page_id, plain, references
from .protocol import Role, RuntimeFailure
from .schema import EditText, WritePage

# 只接收裸页名。文件位置由应用按分类导出，不让模型指定系统路径。
_SOURCE = re.compile(r"(metrics|relations|contract|amendment)-(d[0-9]+)(?:-part-([1-9][0-9]*))?\Z")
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
_START = "<!-- 系统维护区开始 -->"
_END = "<!-- 系统维护区结束 -->"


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


def source_of(key: str) -> tuple[str, str | None, int | None]:
    match = _SOURCE.fullmatch(key)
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
    title = plain(args.title, 180)
    aliases = tuple(dict.fromkeys(plain(name, 180) for name in args.aliases if name.strip() and name.strip() != title))
    return PageInfo(args.page_id, category, title, aliases, segment), True


def _span(page: PageSnapshot, edit: EditText) -> tuple[int, int]:
    if edit.start is None and edit.end is None:
        return len(page.lines) + 1, len(page.lines) + 1
    if edit.start is None or edit.end is None or not len(header(page.info)) < edit.start <= edit.end <= len(page.lines):
        raise PageTextError("追加时省略起止行。修订须同时指定已读正文的起行和末行，不能覆盖页首。")
    start, stop = edit.start, edit.end + 1
    maintained = False
    for row, line in enumerate(page.lines, 1):
        if line == _START:
            maintained = True
        if maintained and start <= row < stop:
            raise PageTextError("自动目录和回链由程序维护。请修订对应正文，或在维护区以外补充导读。")
        if line == _END:
            maintained = False
    if FACT.fullmatch(page.lines[start - 2]):
        start -= 1  # 旧格式的行内锚点随原事实一同替换。
    if FACT.fullmatch(page.lines[stop - 2]):
        raise PageTextError("请替换完整的事实行。")
    return start, stop


def _body(
    info: PageInfo, text: str, available: Collection[str], evidence: Collection[str],
) -> tuple[str, ...]:
    navigation = info.category in ("index", "guide")
    lines: list[str] = []
    first_row = None
    seen_heading = False
    has_entry = False
    draft_error = None
    for row, original in enumerate(text.replace("\r\n", "\n").replace("\r", "\n").split("\n"), 1):
        if not (line := original.strip(" \t")):
            continue
        if first_row is None:
            first_row = row
        where = f"本次提交正文第 {row} 行"
        heading = _HEADING.fullmatch(original.rstrip(" \t"))
        if heading:
            body = _CLOSING_HASHES.sub("", (heading[1] or "").strip(" \t"))
        else:
            body = _LIST_MARKER.sub("", line, count=1)
        # 保留可见文字。制表符换为空格，单方括号证据编号按约定去除内部两侧空格。
        body = body.replace("\t", " ")
        if _EMBED.search(body):
            raise PageTextError(f"{where}检测到外链、图片或嵌入标记。网址可直接写为文字，知识跳转请使用双方括号。")
        if not all(char.isprintable() or category(char) == "Zs" for char in body):
            raise PageTextError(f"{where}含控制字符。请保持每条事实一行，并删除不可见的控制字符。")
        for match in URL_PATTERN.finditer(body):
            address = match[0]
            if not safe_to_echo(address):
                raise PageTextError(f"{where}含带凭据的网址。请填写可公开查看的资料地址，去除认证信息。")
        links = []
        for marker in WIKI_MARKER.finditer(markup_view(body)):
            link = LINK.fullmatch(marker[0])
            if link is None or (link_page_id(link[1]) not in available and not is_deferred_link_name(link[1])):
                raise PageTextError(f"{where}的链接不可用。请使用 [[知识裸名]] 书写目录中的准确页号，或用小写字母、数字和连字符写待补页裸名。")
            links.append(link[1])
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
        if heading:
            if not body:
                draft_error = f"{where}的标题为空。请在井号后填写主题，或删除空标题。"
            elif links or citations:
                draft_error = f"{where}的标题只写简短主题。请将引用和链接移到下方事实行。"
            elif seen_heading or body != info.title:
                lines.append("## " + body)
            seen_heading = True
            continue
        if navigation:
            if citations or ((info.category == "index" or links) and not any(
                (target := link_page_id(key)) != info.id and target in available for key in links
            )):
                draft_error = f"{where}需链接至少一个已有的其他页面。业务事实及证据请写在对应知识页。"
                continue
        else:
            if not citations:
                draft_error = f"{where}缺少引证。请单独写出事实并在行末附实际已读的证据编号。"
                continue
            if not prose.strip():
                draft_error = f"{where}缺少事实正文。请写出引证所支持的内容。"
                continue
        lines.append("- " + body)
        has_entry = True
    if draft_error is not None:
        raise DraftTextError(draft_error)
    if not has_entry:
        if first_row is None:
            raise DraftTextError("本次提交正文为空。请填写逐行有据的事实或可跳转的导航。")
        raise DraftTextError(f"本次提交正文自第 {first_row} 行起只有标题。请补充逐行有据的事实或可跳转的导航。")
    return tuple(lines)


def compose_text(
    page: PageSnapshot, args: EditText, role: Role, available: Collection[str],
    evidence: Collection[str], read_ranges: Sequence[Span] | None = None,
) -> PageChange:
    start, stop = _span(page, args)
    # 兼容旧页时替换范围可能包含上一个锚点，先核验完整范围再允许正文纠错。
    if read_ranges is not None and start < stop and not _covered(read_ranges, Span(start, stop - 1)):
        raise PageTextError("局部替换必须先实际读到要修改的全部旧行，确认行号后再编辑。")
    lines = _body(page.info, args.content, available, evidence)
    if stop - start == 2 and len(lines) == 1 and FACT.fullmatch(page.lines[start - 1]):
        # 旧存档的单条事实仍可能被已解决疑问引用。纠正文句时保留可用回链。
        lines = (page.lines[start - 1], *lines)
    if start == stop:
        # 幂等只处理原样重发的一整块。不能跨章节删除同名标题或相同事实。
        if page.lines[-len(lines):] == lines:
            first = len(page.lines) - len(lines) + 1
            return PageChange(page.info.id, first, first + len(lines), lines, references(lines))
    return PageChange(page.info.id, start, stop, lines, references(lines))


def create_text(
    info: PageInfo, owner: str | None, args: WritePage, available: Collection[str],
    evidence: Collection[str],
) -> NewPage:
    body = _body(info, args.content, available, evidence)
    lines = (*header(info), *body)
    return NewPage(info, PageChange(info.id, 1, 1, lines, references(lines)), owner)


def rename_text(page: PageSnapshot, new_id: str, title: str) -> PageSnapshot:
    check_name(new_id)
    if page.info.category != "entities" or page.source_doc_id is not None:
        raise PageTextError("重命名只用于共享主体，来源页保留资料归属。")
    names = dict.fromkeys((page.info.title, *page.info.aliases))
    info = replace(page.info, id=new_id, title=plain(title, 180), aliases=tuple(n for n in names if n != title))
    lines = (*header(info), *page.lines[len(header(page.info)):])
    return PageSnapshot(info, lines, references(lines))
