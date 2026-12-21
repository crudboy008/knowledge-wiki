"""集中解疑的角色副本。仅将所选证据行及可独立验证的变更合入正式候选。"""

from collections.abc import Sequence
from dataclasses import replace
from difflib import SequenceMatcher
import re

from .files import PageSnapshot
from .knowledge_editor import frontmatter_end, references
from .markdown_edit import PageTextError, validate_body
from .protocol import RuntimeFailure

_HEADING = re.compile(r"^(#{1,6})\s+(.+)")
_LIST_ITEM = re.compile(r"^([ \t]*)(?:[-+*]|[0-9]+[.)])\s+")


class ResolutionIsolationFailure(RuntimeFailure):
    """正文无法按独立有效处置恢复，必须停止后续派发。"""

    def __init__(self) -> None:
        super().__init__("FORBIDDEN")
        self.args = ("解疑正式处置与未提交正文无法核实分离。",)


def _contexts(lines: Sequence[str]) -> list[tuple[int, ...]]:
    headings: list[tuple[int, int]] = []
    parents: list[tuple[int, int]] = []
    contexts: list[tuple[int, ...]] = []
    for row, line in enumerate(lines):
        marker = _LIST_ITEM.match(line)
        if match := _HEADING.match(line):
            level = len(match[1])
            while headings and headings[-1][0] >= level:
                headings.pop()
            headings.append((level, row))
        if marker:
            indentation = len(marker[1].expandtabs(4))
            while parents and parents[-1][0] >= indentation:
                parents.pop()
        elif line.strip():
            parents.clear()
        contexts.append(tuple(index for _, index in (*headings, *parents)))
        if marker:
            parents.append((indentation, row))
    return contexts


def project_resolution(
    before: PageSnapshot | None, working: PageSnapshot, rows: tuple[int, ...], page_ids: set[str],
) -> PageSnapshot:
    """保留既有候选及答题依赖的可独立定位行；顺序变化或不可独立保留的替换须阻断。"""
    old = before.lines if before else ()
    new = working.lines
    selected = {row - 1 for row in rows}
    required = set(selected)
    if any(new.count(new[row]) != 1 for row in selected):
        raise ResolutionIsolationFailure()
    if before is None:
        # 新页保持规范页首、标题及所选事实的章节。其余正文仍留在本角色副本。
        required.update(range(frontmatter_end(new)))
    contexts = _contexts(new)
    required.update(index for row in selected for index in contexts[row])
    kept: list[str] = []
    positions: dict[int, int] = {}
    for tag, left, right, start, end in SequenceMatcher(None, old, new, autojunk=False).get_opcodes():
        involved = required.intersection(range(start, end))
        if tag == "equal" or (involved and len(involved) == end - start):
            offset = len(kept)
            kept.extend(new[start:end])
            positions.update((row, offset + row - start) for row in involved)
        elif not involved:
            kept.extend(old[left:right])
        else:
            # 只取部分插入或有逐行对应的替换。无法按行对应的整块替换无法独立提交。
            if tag != "insert" and right - left != end - start:
                raise ResolutionIsolationFailure()
            for row in range(start, end):
                if row in involved:
                    positions[row] = len(kept)
                    kept.append(new[row])
                elif tag == "replace":
                    kept.append(old[left + row - start])
    projected = tuple(kept)
    after_context = _contexts(projected)
    if any(tuple(projected[i] for i in after_context[positions[row]]) != tuple(new[i] for i in contexts[row])
           for row in selected):
        raise ResolutionIsolationFailure()
    if before is not None and projected == before.lines:
        return before
    shell = before if before is not None else working
    try:
        body = projected[frontmatter_end(projected):]
        citations = references(projected)
        # 页首后的全部正文沿用页面写入规则，一级标题可省略。
        validate_body(shell.info, "\n".join(body), page_ids, {item.id for item in citations})
    except PageTextError:
        raise ResolutionIsolationFailure() from None
    return replace(shell, lines=projected, evidence=citations)
