"""按一行一问从来源疑问草稿归集条目，独立保留草稿原文。"""

import re
from collections.abc import Collection
from dataclasses import dataclass

from . import schema
from .files import _MAX_FILE_BYTES
from .knowledge_editor import frontmatter_end
from .markdown_edit import PageTextError, validate_safe_line
from .protocol import RuntimeFailure

_HEADING = re.compile(r"#{1,6}(?:[ \t]|$)")
_SEPARATOR = re.compile(r"(?:(?:-[ \t]*){3,}|(?:\*[ \t]*){3,}|(?:_[ \t]*){3,}|=+)")
_TABLE_CELL = re.compile(r":?-{3,}:?")
_LIST = re.compile(r"(?:[-+*]|[0-9]{1,9}[.)])[ \t]+")
_COMMENT = re.compile(r"<!--.*?(?:-->|\Z)", re.DOTALL)
_FIELD = re.compile(r"[^#\s:][^:]*:(?:\s|$)")
_FENCE = re.compile(r"(`{3,}|~{3,})(.*)")


def _table_divider(line: str) -> bool:
    return "|" in line and all(_TABLE_CELL.fullmatch(cell.strip()) for cell in line.strip("|").split("|"))


def validate_draft(content: str, available: Collection[str]) -> None:
    """核对可保存的内容，题面里的编号没有证据权限。"""
    try:
        size = len(content.encode("utf-8"))
    except UnicodeEncodeError:
        raise PageTextError("疑问草稿含无法保存的字符。") from None
    if size > _MAX_FILE_BYTES:
        raise RuntimeFailure("BUDGET_EXHAUSTED")
    for index, line in enumerate(content.replace("\r\n", "\n").split("\n"), 1):
        # 注释不参与交接，其中的内容仍须通过与正文相同的安全检查。
        validate_safe_line(line.replace("<!--", ""), f"本次疑问草稿第 {index} 行", available)


def _metadata_end(rows: list[str]) -> int:
    """两条水平线本身不能证明中间的有效问题是页首。"""
    end = frontmatter_end(rows)
    if not end:
        return 0
    seen = False
    for row in rows[1:end - 1]:
        if not row.strip() or row.lstrip().startswith("#"):
            continue
        if _FIELD.match(row):
            seen = True
        elif not seen or not row[0].isspace():
            return 0
    return end if seen else 0


def _skip_comment(match: re.Match[str]) -> str:
    if not match[0].endswith("-->"):
        raise PageTextError("疑问草稿中的注释尚未闭合，请核对后再提交。")
    # 行内注释两端保留间隔，避免拼出原文没有的标记。
    return "\n" * match[0].count("\n") or " "


@dataclass(frozen=True)
class DraftEntry:
    line: int  # 原稿中的物理行号，从一开始。
    command: schema.RegisterIssue  # 从来源归属和问题正文生成的内部登记。


def draft_entries(content: str, fragment_id: str) -> tuple[DraftEntry, ...]:
    """只在批次交接时读最终有效文本。保留原行号用于反馈，绝不改写草稿。"""
    rows = _COMMENT.sub(_skip_comment, content.replace("\r\n", "\n")).split("\n")
    first = _metadata_end(rows)
    entries: dict[str, DraftEntry] = {}
    fence = ""
    for index, raw in enumerate(rows):
        line = raw.strip(" \t")
        if index < first:
            continue
        marker = _FENCE.fullmatch(line)
        if fence:
            if marker and marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
            continue
        if marker:
            fence = marker[1]
            continue
        following = rows[index + 1].strip() if index + 1 < len(rows) else ""
        if (not line or _HEADING.match(line) or _SEPARATOR.fullmatch(line)
                or _table_divider(line) or ("|" in line and _table_divider(following))
                or (not _LIST.match(line) and not line.endswith(("?", "？"))
                    and re.fullmatch(r"(?:=+|-+)", following))):
            continue
        question = _LIST.sub("", line, count=1)
        if not question:
            continue
        key = " ".join(question.split())
        if key and key not in entries:
            entries[key] = DraftEntry(index + 1, schema.RegisterIssue(fragment_id=fragment_id, question=question,
                                                                      needed="", citations=[]))
    return tuple(entries.values())
