"""模型目录与事实位置的只读比对。保持原文、标点、金额、符号及证据顺序。"""

import re
from collections.abc import Iterable, Iterator

from .page_names import WIKI_MARKER, markup_view

_FENCE = re.compile(r"^ {0,3}(`{3,}|~{3,})(.*)$")
_LIST_MARKER = re.compile(r"^( {0,3}(?:[-+*]|[0-9]{1,9}[.)]))( +|$)")
_QUOTE_MARKER = re.compile(r"^ {0,3}> ?")
_THEMATIC_BREAK = re.compile(r"^ {0,3}(?:(?:- *){3,}|(?:\* *){3,}|(?:_ *){3,})$")
_HEADING = re.compile(r"^ {0,3}#{1,6}(?: |$)")
_BLOCK_STARTS = (_LIST_MARKER, _QUOTE_MARKER, _FENCE, _THEMATIC_BREAK, _HEADING)

# 疑问的派生只读续页。与模型命名的 questions-d<资料编号>[-<主题>] 分册区分。
QUESTION_READ_PAGE = re.compile(r"questions-read-(d[0-9]+)-([a-f0-9]{32})-([1-9][0-9]*)\Z")
QUESTION_READ_ENTRY = re.compile(r"- 查看完整疑问：\[\[(questions-read-[a-z0-9-]+)\]\] <!-- 正文摘要：([a-f0-9]{64}) -->\Z")
QUESTION_READ_BODY = "<!-- 疑问正文续读 -->"


def _strip_quotes(content: str, limit: int | None = None) -> tuple[str, int]:
    depth = 0
    while (limit is None or depth < limit) and (marker := _QUOTE_MARKER.match(content)):
        content = content[marker.end():]
        depth += 1
    return content, depth


def _catalog_text(lines: Iterable[str]) -> Iterator[str]:
    """按列表正文的相对缩进识别代码块，向目录识别返回原行。"""
    list_indents: list[int] = []
    open_fence = ""
    fence_quotes = 0
    in_paragraph = False
    paragraph_quotes = 0
    for line in lines:
        if not line.strip():
            in_paragraph = False
            continue
        text = line.rstrip("\r\n").expandtabs(4)
        unindented = text.lstrip(" ")
        indent = len(text) - len(unindented)
        if (list_indents and indent < list_indents[-1] and in_paragraph and not paragraph_quotes
                and not any(pattern.match(unindented) for pattern in _BLOCK_STARTS)):
            # 段落可在不缩进的情况下续写，后续缩进行仍归当前列表项。
            yield line
            continue
        while list_indents and indent < list_indents[-1]:
            # 退出所属列表项即结束其中未闭合的围栏，当前行仍须识别。
            list_indents.pop()
            open_fence = ""
            in_paragraph = False
        content_indent = list_indents[-1] if list_indents else 0
        content = text[content_indent:]
        if open_fence:
            quoted, depth = _strip_quotes(content, limit=fence_quotes)
            if depth == fence_quotes:
                fence = _FENCE.match(quoted)
                if fence and fence[1].startswith(open_fence) and not fence[2].strip(" "):
                    open_fence = ""
                continue
            # 引用结束后，按外层内容重新识别当前行。
            open_fence = ""
        while not _THEMATIC_BREAK.fullmatch(content) and (marker := _LIST_MARKER.match(content)):
            padding = len(marker[2])
            # 超过四格时只去掉一格，剩余缩进属于列表项中的代码。
            content_indent += len(marker[1]) + (padding if 1 <= padding <= 4 else 1)
            list_indents.append(content_indent)
            content = text[content_indent:]
            in_paragraph = False
        content, quote_depth = _strip_quotes(content)
        if quote_depth != paragraph_quotes:
            in_paragraph = False
        paragraph_quotes = quote_depth
        fence = _FENCE.match(content)
        if fence and (fence[1][0] == "~" or "`" not in fence[2]):
            open_fence = fence[1]
            fence_quotes = quote_depth
            in_paragraph = False
            continue
        if content.startswith("    ") and not in_paragraph:
            continue
        in_paragraph = bool(content.strip()) and not (_HEADING.match(content) or _THEMATIC_BREAK.fullmatch(content))
        yield line


def catalog_entries(lines: Iterable[str], *, notes: list[str] | None = None) -> set[str]:
    """排除导读与代码示例，逐文件条目按目标去重。"""
    entries: set[str] = set()
    rows = list(lines)
    if rows and rows[0].lstrip("\ufeff").strip() == "---" and "---" in rows[1:]:
        rows = rows[rows.index("---", 1) + 1:]
    in_map = False
    for line in _catalog_text(rows):
        heading = re.match(r"^ {0,3}#{1,2}\s+(.+?)\s*#*\s*$", line)
        if heading:
            in_map = heading[1].strip().casefold().startswith(("从哪里开始", "where to start", "导读", "建议阅读顺序", "阅读顺序"))
            continue
        if in_map:
            continue
        # 每条只以首个目标为入口。兼容表格、编号、标签与不带项目符号的条目。
        view = markup_view(line)
        match = WIKI_MARKER.search(view)
        if not match:
            continue
        prefix = view[:match.start()].strip()
        if prefix and not re.fullmatch(r"(?:[-+*|•]|\d+[.)、])?[\s*_|]*", prefix):
            # 带文字标签的正式条目分别列出目标和用途，不能把建议阅读的半句话当入口。
            suffix = view[match.end():].strip()
            if not prefix.endswith(("：", ":", "—", "|")) or not suffix.startswith(("—", "–", "-", "：", ":", "|")):
                continue
        name = match[1]
        if name != "_index":
            key = "skill" if name == "SKILL" else name
            if notes is not None:
                if key in entries:
                    notes.append(f"目录重复列出 {key}，只计一个入口")
                if not view[match.end():].strip(" |：:，。、-—*"):
                    notes.append(f"请核对 {key} 的目录用途说明")
            entries.add(key)
    return entries


def fact_key(line: str) -> str:
    """仅消除列表符号、强调、行首缩进及连续空白的区别，不抹掉数字正负号。"""
    text = re.sub(r"^\s*(?:[-+*]|[0-9]{1,9}[.)])\s+", "", line)
    text = re.sub(r"(\*\*|__)([^\n]+?)\1", r"\2", text)
    return " ".join(text.split())
