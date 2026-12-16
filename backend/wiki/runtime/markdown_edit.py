"""候选知识的整块写入和局部编辑。保留逐行引证，不向模型暴露系统元数据的生成方式。"""

from __future__ import annotations

import re
from collections.abc import Collection, Sequence
from dataclasses import replace

from ..domain.page_names import is_deferred_link_name as is_deferred_link_name
from .files import NewPage, PageChange, PageInfo, PageSnapshot, Span, _covered
from .knowledge_editor import CITATION, FACT, HEADER_LINES, LINK, header, link_page_id, plain, references
from .protocol import Role, RuntimeFailure
from .schema import EditText, WritePage

# 只接收裸页名。文件位置由应用按分类导出，不让模型指定系统路径。
_SOURCE = re.compile(r"(metrics|relations|contract|amendment)-(d[0-9]+)(?:-part-([1-9][0-9]*))?\Z")
_HEADING = re.compile(r" {0,3}#{1,6}(?:[ \t]+(.*)|\Z)")
_CLOSING_HASHES = re.compile(r"(?:\A|[ \t]+)#+\Z")
_LIST_MARKER = re.compile(r"\A(?:[-+*]|[0-9]{1,9}[.)])[ \t]+")
_START = "<!-- 系统维护区开始 -->"
_END = "<!-- 系统维护区结束 -->"


class PageTextError(RuntimeFailure):
    """需模型调整的写法。只传固定说明，不回显模型或资料内容。"""

    def __init__(self, detail: str) -> None:
        self.detail = detail  # 固定安全提示
        super().__init__("INVALID_ARGUMENT")


class DraftTextError(PageTextError):
    """正文结构或引证写法可以就地修正，原稿能否回带另由工具核对授权。"""


def check_name(key: str, *, entity: bool = True) -> None:
    if (not is_deferred_link_name(key) or key.startswith("questions-")
            or (entity and key.startswith(("metrics-", "relations-", "contract-", "amendment-")))):
        raise PageTextError("请使用小写字母、数字和连字符组成的简短裸名。不要附路径、扩展名或占用系统和资料页名。")


def source_of(key: str) -> tuple[str, str | None, int | None]:
    match = _SOURCE.fullmatch(key)
    if not match:
        check_name(key)
        return "entities", None, None
    check_name(key, entity=False)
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
    if edit.start is None or edit.end is None or not HEADER_LINES < edit.start <= edit.end <= len(page.lines):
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
        links = LINK.findall(body)
        if any(link_page_id(key) not in available and not is_deferred_link_name(key) for key in links):
            raise PageTextError(f"{where}的链接不可用。请使用目录中的准确页号，或用小写字母、数字和连字符写待补页裸名。")
        # 保留对知识节点和本版证据的引用，杜绝外链、嵌入内容和额外的显示标记。
        prose = LINK.sub("", CITATION.sub("", body))
        if (any(c in prose for c in "[]<>\\\x60") or "://" in body or not body.isprintable()
                or "](" in body or "![" in body):
            raise PageTextError(f"{where}含不支持的写法。方括号仅用于本版知识链接或逐条证据，勿嵌入外链、网页或代码。")
        # 可纠正错误可能回带原稿，先查完剩余行是否含禁止的写法或链接。
        if draft_error is not None:
            continue
        citations = CITATION.findall(body)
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
            if citations or not any(
                (target := link_page_id(key)) != info.id and target in available for key in links
            ):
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
    lines = (*header(info), *page.lines[HEADER_LINES:])
    return PageSnapshot(info, lines, references(lines))
