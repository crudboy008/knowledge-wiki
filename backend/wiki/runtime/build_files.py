"""把官方通用文件操作绑定到当前角色的授权候选和原文。"""

from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_right
from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from fnmatch import fnmatchcase
from pathlib import PurePosixPath
from typing import cast
from typing import TYPE_CHECKING

from ..domain.wiki_layout import catalog_entries, fact_key
from . import schema
from .files import (
    _CATALOG_ITEMS_BYTES, _MAX_LINES, _PAGE_SIZE, _PendingWrite, _covered, _normal, _serialized_item_bytes,
    Document, FinishFailure, Fragment, Issue, LookupDenied, LookupReceipt, MigrationProof, PageChange, PageInfo, PageSnapshot,
    PendingReadback, ReadWindowFull,
    Span, StaleRevision, ToolOutcome,
)
from ..application.build_records import record
from ..domain.page_names import is_deferred_link_name, markup_view, replace_markers
from .knowledge_editor import CITATION, LINK, KnowledgeEditor, frontmatter_end, header, links_for, path_for, redirect_name, references
from .markdown_edit import (
    PageTextError, frontmatter, knowledge_section_base, page_info, page_title, source_of, validate_body, validate_removal,
    validate_safe_line,
)
from .protocol import Json, JsonObject, LineRangeFailure, RuntimeFailure, Scope

if TYPE_CHECKING:
    from .files import FileTools

MOVED = re.compile(r"MOVED TO \[\[([a-z0-9-]+)\]\]\Z")
_QUESTIONS = "wiki/open_questions/"
_REREAD_EDIT = "请使用 read（读取）重新查看待改行，并原样复制现行文字。"
_EDIT_FEEDBACK_BYTES = 4096  # 限制错误回执中附带的现行正文及定位信息。


class _EditMatchError(PageTextError):
    """固定报错可进入进度，匹配反馈仅交付给当前构建角色。"""

    def __init__(self, detail: str, match_feedback: JsonObject | None = None, *, revision: int | None = None) -> None:
        super().__init__(detail)
        self.match_feedback: JsonObject = match_feedback or {"instruction": _REREAD_EDIT}
        self.match_revision: int | None = revision if match_feedback else None  # 仅进程内核验重放。


def _trace(files: FileTools, operation: str, args: schema.Strict, data: JsonObject) -> None:
    # 保留模型原始工具回执，同时供本机接续校验重建已核验的操作和授权位置。
    record("通用文件核验", tool=operation, call_id=files._call_id, arguments=args.model_dump_json(),
           result={"ok": True, "data": data.copy()}, replay=False)


@dataclass(frozen=True)
class _InputFile:
    document: Document  # 本版授权的标准文本。
    fragment: Fragment  # 此虚拟文件只映射该片段的授权行段。


def _path(value: str | None, *, directory: bool = False) -> str:
    if directory and value in (None, "", "."):
        return ""
    assert value is not None
    value = value.removeprefix("./")
    if directory:
        value = value.removesuffix("/")
    if (not value or len(value) > 512 or any(char in value for char in "\\:\0")
            or any(part in ("", ".", "..") for part in value.split("/"))
            or not all(char.isprintable() for char in value)):
        raise LookupDenied("file")
    return value


def _inputs(files: FileTools) -> dict[str, _InputFile]:
    return {
        f"batches/{part.batch_id}/{fragment_file_key(doc, part)}.txt": _InputFile(doc, part)
        for doc in files._documents.values() for part in files._fragments(doc)
    }


def fragment_file_key(doc: Document, part: Fragment) -> str:
    basename = part.source_key(doc.id)
    if any(sibling.id != part.id and sibling.batch_id == part.batch_id and sibling.segment == part.segment
           for sibling in doc.fragments):
        return f"{basename}-fragment-{part.id}"
    return basename


def _question_path(doc_id: str) -> str:
    return f"{_QUESTIONS}questions-{doc_id}.md"


def _question_path_for_input(source: _InputFile) -> str:
    return _question_path(fragment_file_key(source.document, source.fragment))


def _questions(files: FileTools) -> dict[str, list[Issue]]:
    groups: dict[str, list[Issue]] = {}
    source_keys = {item.fragment.id: item for item in _inputs(files).values()}
    for issue in files._all_issues().values():
        source = source_keys.get(issue.fragment_id)
        key = (_question_path_for_input(source) if source
               else _question_path(files._issue_sources.get(issue.fragment_id, issue.doc_id)))
        if files.context.role == "organizer":
            key = _question_path(issue.question_part or issue.doc_id)
        groups.setdefault(key, []).append(issue)
    return groups


def _pages(files: FileTools) -> dict[str, str]:
    return {f"wiki/{page.path.as_posix()}": key for key, page in files._pages.items()
            if page.info.category != "open_questions"}


def current_edit_feedback_revision(files: FileTools, path: str) -> int | None:
    """核实已回填位置的候选修订是否仍可用于编辑纠错。"""
    files._refresh()
    if path.startswith(_QUESTIONS):
        entries = _questions(files).get(path)
        if files._finished or not entries or path in files._question_pending:
            return None
        return _question_revision(entries)
    key = _pages(files).get(path)
    if key is None or files._finished or key in files._pending:
        return None
    try:
        files._check_write(key)
    except LookupDenied:
        return None
    return files._pages[key].revision if files._editable_read(key) else None


def _glob_name(name: str, pattern: str) -> bool:
    path_parts, pattern_parts = name.split("/"), pattern.split("/")

    def match(left: int, right: int) -> bool:
        if right == len(pattern_parts):
            return left == len(path_parts)
        if pattern_parts[right] == "**":
            return match(left, right + 1) or (left < len(path_parts) and match(left + 1, right))
        return (left < len(path_parts) and fnmatchcase(path_parts[left], pattern_parts[right])
                and match(left + 1, right + 1))

    return match(0, 0)


def _window(start: int, end: int, total: int) -> Span:
    end = min(total, start + _MAX_LINES - 1, end if end > 0 else total)
    if not 1 <= start <= end:
        raise LineRangeFailure(total)
    return Span(start, end)


def _read(files: FileTools, args: schema.BuildRead) -> ToolOutcome:
    path = _path(args.file_path)
    start, end = args.view_range or (1, 0)
    key = _pages(files).get(path)
    source = _inputs(files).get(path)
    questions = _questions(files).get(path) if path.startswith(_QUESTIONS) else None
    if questions is not None:
        span = _window(start, end, len(questions))
        chosen = questions[span.start - 1:span.end]
        data = _read_questions(files, chosen, path, span, len(questions))
        return data
    if source is not None:
        doc, part = source.document, source.fragment
        total = part.span.end - part.span.start + 1
        span = _window(start, end, total)
        offset = part.span.start - 1
        command = schema.ReadLines(scope="raw", target=doc.id, start=span.start + offset, end=span.end + offset)
        try:
            outcome = files.execute(command, lambda: None)
        except ReadWindowFull as failure:
            if failure.retry is None:
                raise
            suggested = failure.retry.get("suggested_end")
            raise ReadWindowFull(failure.detail, {
                "readable_start": 1, "readable_end": total, "start": span.start,
                "suggested_end": suggested - offset if isinstance(suggested, int) else None,
            }) from None
        assert isinstance(files._editor, KnowledgeEditor)
        outcome.data.update(source_key=part.source_key(doc.id), fragment_id=part.id,
                            original_start=span.start + offset, original_end=span.end + offset,
                            document_name=files._editor.source_names[doc.id], source_header=part.source_header)
        if part.context and span.start == 1:
            text = files._read(files._raw_root, doc.path, doc.source_digest)
            context: list[Json] = [
                {"original_line": row, "text": text[row - 1]}
                for region in part.context for row in range(region.start, region.end + 1)
            ]
            size = _serialized_item_bytes({"附带表头": context})
            if size <= 4096 and (files._read_room is None or size + _serialized_item_bytes(outcome.data) <= files._read_room):
                outcome.data["source_context"] = context
    elif key is not None:
        total = len(files._page(key).lines)
        span = _window(start, end, total)
        command = schema.ReadLines(scope="wiki", target=key, start=span.start, end=span.end)
        outcome = files.execute(command, lambda: None)
    else:
        raise LookupDenied("file")
    if files.context.role == "resolver" and "lookup_id" in outcome.data:
        _trace(files, "read_lines", command, outcome.data)
    outcome.data.update(file_path=path, start=span.start, end=span.end, line_count=total,
                        next_start=span.end + 1 if span.end < total else None)
    return outcome


def _question_line(issue: Issue) -> str:
    status = {"resolved": "已解决", "unresolvable": "当前资料不足", "still_open": "待解决"}[issue.outcome]
    fields = [f"- {issue.question}〔疑问 {issue.id}〕", f"状态：{status}"]
    if issue.needed:
        fields.append(f"待核：{issue.needed}")
    if issue.resolution_needed:
        fields.append(f"待补：{issue.resolution_needed}")
    if issue.reason:
        fields.append(f"说明：{issue.reason}")
    if issue.target:
        fields.append(f"回链：[[{issue.target.partition('#')[0]}]]")
    if issue.review_required:
        fields.append("回链待复核")
    if issue.citations:
        fields.append("发现依据：" + " ".join(f"[{key}]" for key in issue.citations))
    if issue.resolution_citations:
        fields.append("处置依据：" + " ".join(f"[{key}]" for key in issue.resolution_citations))
    if issue.linked_citations:
        fields.append("回链依据：" + " ".join(f"[{key}]" for key in issue.linked_citations))
    if issue.related_issue:
        fields.append(f"关联疑问：{issue.related_issue}")
    return " | ".join(" ".join(field.splitlines()) for field in fields)


def _question_revision(entries: list[Issue]) -> int:
    # 虚拟文件由多条疑问组成，任一行的内容或次序变化都会使旧定位失效。
    content = json.dumps([issue.payload() for issue in entries], ensure_ascii=False, separators=(",", ":"))
    return int.from_bytes(hashlib.sha256(content.encode()).digest(), "big")


def _read_questions(files: FileTools, chosen: list[Issue], path: str, span: Span, total: int) -> ToolOutcome:
    rows: list[Json] = [_question_line(issue) for issue in chosen]
    data: JsonObject = {
        "file_path": path, "start": span.start, "end": span.end, "line_count": total,
        "next_start": span.end + 1 if span.end < total else None,
        "lines": rows,
    }
    if files._read_room is not None and _serialized_item_bytes(data) > files._read_room:
        raise ReadWindowFull()
    progress = False
    for issue in chosen:
        progress |= issue.id not in files._acknowledged_issues
        files._acknowledged_issues.add(issue.id)
        files._viewed_issues[issue.id] = issue
        assert files._shared is not None
        files._shared.observe_issue(issue, files._call_id)
    if path in files._question_pending:
        pending = files._question_pending[path]
        pending.difference_update(issue.id for issue in chosen)
        if not pending:
            del files._question_pending[path]
    return ToolOutcome(data, progress)


def _authorized_paths(files: FileTools) -> Iterator[tuple[str, str, list[Issue] | _InputFile]]:
    for path, item in _inputs(files).items():
        yield path, "raw", item
    for path in _pages(files):
        yield path, "wiki", []
    for path, items in _questions(files).items():
        yield path, "questions", items


def _glob(files: FileTools, args: schema.BuildGlob) -> ToolOutcome:
    root, pattern = _path(args.path, directory=True), _path(args.pattern)
    if pattern.count("**") > 2:
        raise PageTextError("请使用更具体的文件名模式。")
    prefix = root + "/" if root else ""
    revisions = _pages(files)
    candidates = sorted(
        (path for path, _, _ in _authorized_paths(files)
         if path.startswith(prefix) and _glob_name(path[len(prefix):], pattern)),
        key=lambda key: (-(files._pages[revisions[key]].revision if key in revisions else 0), key),
    )
    files._searched_wiki |= not root or root == "wiki" or root.startswith("wiki/")
    key = f"build-glob:{root}:{pattern}"
    start = files._cursor_start(key, args.cursor)
    end = min(len(candidates), start + _PAGE_SIZE)
    cursor = files._next_cursor(key, end) if end < len(candidates) else None
    selected = candidates[start:end]
    files._build_catalog_paths.update(path for path in selected if path in revisions)
    files._catalog_seen = revisions.keys() <= files._build_catalog_paths
    return ToolOutcome({"file_paths": [*selected], "cursor": cursor, "total": len(candidates)},
                       files._directory_progress(key, args.cursor, end > start))


def _compile(pattern: str, *, literal: bool = False) -> re.Pattern[str]:
    # 使用线性规模的有限模式，避免复杂回溯在共享构建事件循环内长时间阻塞。
    if not pattern.strip() or len(pattern) > 240:
        raise PageTextError("搜索词不能为空且最多 240 个字符。请缩短搜索词后重试。")
    if literal:
        return re.compile(re.escape(pattern), re.IGNORECASE)
    core = re.sub(r"\\.|\[(?:\\.|[^\]\\])*\]", "", pattern)
    if (any(field in core for field in "(){}")
            or len(re.findall(r"[*+?]", core)) > 1
            or re.search(r"(?<!\\)\\[1-9]", pattern)):
        raise PageTextError("检索式过于复杂。请使用简单字符类、边界或单一重复量词。普通文字可设置 literal（字面匹配）为真。")
    try:
        return re.compile(pattern, re.IGNORECASE)
    except re.error:
        raise PageTextError("搜索表达式无效。匹配方括号等普通符号时请转义或设置 literal（字面匹配）为真。") from None


def _match_excerpt(line: str, start: int, end: int) -> tuple[str, int, bool]:
    limit = 480
    match_width = min(end - start, limit)
    left = max(0, min(start - (limit - match_width) // 2, len(line) - limit))
    right = left + limit
    return line[left:right], left + 1, left > 0 or right < len(line)


def _grep(files: FileTools, args: schema.BuildGrep, checkpoint: Callable[[], None]) -> ToolOutcome:
    root = _path(args.path, directory=True) or ("wiki" if files.context.role == "resolver" else "")
    expression = _compile(args.pattern, literal=args.literal)
    key = f"build-grep:{root}:{args.literal}:{args.pattern}"
    start = files._cursor_start(key, args.cursor)
    if root.startswith("batches/") and not any(path == root or path.startswith(root + "/") for path in _inputs(files)):
        raise LookupDenied("file")
    paths = _pages(files)
    hits: list[Json] = []
    offset = 0
    used = 0
    cursor = None
    for path, kind, content in _authorized_paths(files):
        if root and path != root and not path.startswith(root + "/"):
            continue
        checkpoint()
        if isinstance(content, _InputFile):
            doc, part = content.document, content.fragment
            lines = files._read(files._raw_root, doc.path, doc.source_digest)[part.span.start - 1:part.span.end]
        else:
            lines = files._page(paths[path]).lines if kind == "wiki" else tuple(map(_question_line, content))
        for row, line in enumerate(lines, 1):
            match = expression.search(line)
            if match is None:
                continue
            if offset < start:
                offset += 1
                continue
            excerpt, column, truncated = _match_excerpt(line, *match.span())
            item: JsonObject = {"file_path": path, "line": row, "text": excerpt, "column": column,
                                "match_column": match.start() + 1, "truncated": truncated}
            size = _serialized_item_bytes(item)
            if len(hits) == _PAGE_SIZE or used + size > _CATALOG_ITEMS_BYTES:
                cursor = files._next_cursor(key, offset)
                break
            hits.append(item)
            offset += 1
            used += size
        if cursor is not None:
            break
    files._searched_wiki |= not root or root == "wiki" or root.startswith("wiki/")
    data: JsonObject = {"hits": hits, "cursor": cursor, "search_path": root or "."}
    if files.context.role == "resolver" and files._call_id is not None:
        scope: Scope = "raw" if root == "batches" or root.startswith("batches/") else "wiki"
        files._lookups[files._call_id] = LookupReceipt(scope, target=root or None, query=args.pattern)
        data["lookup_id"] = files._call_id
        _trace(files, "search", schema.Search(scope=scope, query=args.pattern), data)
    return ToolOutcome(data, files._directory_progress(key, args.cursor, bool(hits)))


def execute_file(files: FileTools, args: schema.Strict, checkpoint: Callable[[], None]) -> ToolOutcome:
    if files._finished:
        raise RuntimeFailure("FORBIDDEN")
    files._refresh()
    if isinstance(args, schema.BuildRead):
        return _read(files, args)
    if isinstance(args, schema.BuildGlob):
        return _glob(files, args)
    if isinstance(args, schema.BuildGrep):
        return _grep(files, args, checkpoint)
    if isinstance(args, schema.BuildWrite):
        return _write(files, args, checkpoint)
    if isinstance(args, schema.BuildEdit):
        return _edit(files, args, checkpoint)
    if isinstance(args, schema.ResolveIssue):
        target = args.target
        if target is not None and "/" in target:
            target = _pages(files).get(_path(target))
            if target is None:
                raise LookupDenied("file")
        command = args.model_copy(update={"target": target})
        outcome = files.execute(command, checkpoint)
        _trace(files, "resolve_issue", command, outcome.data)
        return outcome
    raise RuntimeFailure("FORBIDDEN")


def _new_page(path: str, content: str) -> schema.WritePage:
    parts = PurePosixPath(path).parts
    if len(parts) not in (2, 3) or parts[0] != "wiki" or not parts[-1].endswith(".md"):
        raise LookupDenied("create_scope")
    key = parts[-1][:-3]
    category, source, segment = source_of(key)
    if len(parts) == 2 and category != "risks":
        raise LookupDenied("create_scope")
    expected = path_for(PageInfo(key, category, key, source_segment=segment), source)
    if f"wiki/{expected.as_posix()}" != path:
        raise LookupDenied("create_scope")
    lines = content.replace("\r\n", "\n").replace("\r", "\n").split("\n")
    end = frontmatter_end(lines)
    body = lines[end:]
    command = schema.WritePage(page_id=key, title=page_title(body, key), content="\n".join(body))
    command._frontmatter = tuple(lines[:end])
    return command


def _question_write(files: FileTools, path: str, content: str, checkpoint: Callable[[], None]) -> ToolOutcome:
    source = next((item for item in _inputs(files).values() if _question_path_for_input(item) == path), None)
    if source is None or files.context.role not in ("extractor", "analyzer"):
        raise LookupDenied("source_scope")
    lines = [line.strip() for line in content.replace("\r\n", "\n").replace("\r", "\n").split("\n") if line.strip()]
    if not lines:
        raise PageTextError("疑问文件每行一问。请提供至少一个待查的问题。")
    allowed = {item.id for item in source.document.evidence if source.fragment.span.covers(item.span)}
    entries: dict[tuple[str, str | None], schema.RegisterIssue] = {}
    for number, line in enumerate(lines, 1):
        validate_safe_line(line, f"本次提交疑问第 {number} 行", (*files._pages, *files._all_issues()))
        columns = [part.strip() for part in line.removeprefix("- ").split("|")]
        if len(columns) > 4:
            raise PageTextError(f"本次提交疑问第 {number} 行有多余分隔列。可直接写问句并附证据编号。")
        marks = columns[2] if len(columns) > 2 else ""
        if CITATION.sub("", marks).strip():
            raise PageTextError(f"本次提交疑问第 {number} 行的证据列只能填方括号证据编号。")
        citations = list(dict.fromkeys([*CITATION.findall(markup_view(columns[0])), *CITATION.findall(marks)]))
        if set(citations) - allowed:
            raise LookupDenied("edit_evidence")
        question = replace_markers(CITATION, columns[0], lambda _: "").strip()
        if not question:
            raise PageTextError(f"本次提交疑问第 {number} 行缺少问题正文。")
        question = " ".join(question.split())
        related = (columns[3] or None) if len(columns) == 4 else None
        needed = columns[1] if len(columns) >= 2 else ""
        if prior := entries.get((question, related)):
            citations = list(dict.fromkeys((*prior.citations, *citations)))
            needed = "；".join(dict.fromkeys(filter(None, (*prior.needed.split("；"), *needed.split("；")))))
        entries[question, related] = schema.RegisterIssue(fragment_id=source.fragment.id, question=question,
                                                           needed=needed, citations=citations, related_issue=related)
    commands = tuple(entries.values())
    outcomes = files._register_batch(commands, checkpoint)
    pending = set()
    ids = []
    for command, outcome in zip(commands, outcomes, strict=True):
        _trace(files, "register_issue", command, outcome.data)
        issue_id = outcome.data["issue_id"]
        assert isinstance(issue_id, str)
        ids.append(issue_id)
        if outcome.progress:
            pending.add(issue_id)
    if pending:
        files._question_pending.setdefault(path, set()).update(pending)
        files._question_written.add(path)
    rows = {issue.id: row for row, issue in enumerate(_questions(files)[path], 1)}
    selected = [rows[key] for key in ids if key in (pending or ids)]
    data: JsonObject = {"file_path": path, "start": min(selected), "end": max(selected), "issue_ids": [*ids]}
    if len(outcomes) == 1:
        data.update(outcomes[0].data)
    return ToolOutcome(data, bool(pending))


def _move(files: FileTools, old: str, new: str, path: str, checkpoint: Callable[[], None]) -> ToolOutcome:
    assert files._shared is not None
    if files.context.role != "organizer" or old == new or new not in files._pages:
        raise LookupDenied("organizer_edit")
    origin, destination = files._page(old), files._page(new)
    if (origin.info.category != "entities" or destination.info.category != "entities"
            or origin.source_doc_id is not None or destination.source_doc_id is not None):
        raise LookupDenied("organizer_edit")
    if any(MOVED.fullmatch(page.lines[0]) for page in (origin, destination) if len(page.lines) == 1):
        raise PageTextError("迁移目标必须是实际知识页。不能覆盖已有标记或形成迁移循环。")
    for key, page in ((old, origin), (new, destination)):
        if pending := files._pending.get(key):
            raise PendingReadback(pending.span.start, pending.span.end)
        if not _covered(files._editable_read(key), Span(1, len(page.lines))):
            raise PageTextError("写迁移标记前须完整读当前旧页和目标页，并回读目标页的全部修改。")
    missing = {item.id for item in origin.evidence} - {item.id for item in destination.evidence}
    names = {origin.info.title, old, *origin.info.aliases}
    if missing or not names <= {destination.info.title, *destination.info.aliases}:
        raise PageTextError("目标页须保留旧页的事实、历史记录、逐行引证及旧名称和别名。")
    _review_facts(files, origin, destination, {old: new})
    marker = f"MOVED TO [[{new}]]"
    stub = replace(origin, lines=(marker,), evidence=())
    checkpoint()
    files._shared.commit((stub,), (), (), "写入已核验的迁移标记", files._call_id)
    files._migration_proofs[old] = MigrationProof(origin, destination)
    files._stage(stub, Span(1, 1), PageChange(old, 1, len(origin.lines) + 1, (marker,)))
    return ToolOutcome({"file_path": path, "start": 1, "end": 1}, True)


def _write(files: FileTools, args: schema.BuildWrite, checkpoint: Callable[[], None]) -> ToolOutcome:
    path = _path(args.file_path)
    if path.startswith(_QUESTIONS):
        if path in _questions(files):
            raise PageTextError("疑问文件已存在。先读取实际疑问行，再用 edit（编辑）追加。")
        return _question_write(files, path, args.content, checkpoint)
    key = _pages(files).get(path)
    if key is not None:
        if match := MOVED.fullmatch(args.content.strip()):
            return _move(files, key, match[1], path, checkpoint)
        raise PageTextError("已存在的候选页只允许在已读正文上局部替换。")
    command = _new_page(path, args.content)
    if knowledge_section_base(command.page_id) is not None and files.context.role != "organizer":
        raise LookupDenied("organizer_edit")
    outcome = files._write_text(command, checkpoint)
    outcome.data["file_path"] = path
    return outcome


def _edit_question(
    files: FileTools, path: str, args: schema.BuildEdit, checkpoint: Callable[[], None],
) -> ToolOutcome:
    entries = _questions(files).get(path, [])
    issues = [item for item in entries if _question_line(item) == args.old_string]
    if len(issues) != 1:
        # 仅用完整对象定位，不据此修改。疑问内容本身的空格也必须一致。
        try:
            supplied_line = json.loads(args.old_string.removeprefix("- "))
        except (ValueError, RecursionError):
            supplied_line = None
        if isinstance(supplied_line, dict) and path not in files._question_pending:
            for number, item in enumerate(entries, 1):
                if (files._viewed_issues.get(item.id) != item
                        or (files._sent_issues is not None and item.id not in files._sent_issues)
                        or item.payload() != supplied_line):
                    continue
                feedback: JsonObject = {
                    "file_path": path, "matches": [{"start": number, "end": number, "lines": [_question_line(item)]}],
                    "instruction": "请原样复制该已读疑问行后再提交。",
                }
                if _serialized_item_bytes(feedback) <= _EDIT_FEEDBACK_BYTES:
                    raise _EditMatchError("原字符串与已读疑问行的格式不一致。", feedback,
                                          revision=_question_revision(entries))
        raise _EditMatchError("仅能编辑先前已读的完整疑问行，并保留原有疑问。" + _REREAD_EDIT)
    issue = issues[0]
    if (files._viewed_issues.get(issue.id) != issue
            or (files._sent_issues is not None and issue.id not in files._sent_issues)):
        raise StaleRevision()
    if args.new_string.startswith(args.old_string + "\n"):
        addition = args.new_string[len(args.old_string) + 1:]
        if files.context.role == "organizer" and addition.startswith("分至："):
            part = addition.removeprefix("分至：").strip()
            if not re.fullmatch(re.escape(issue.doc_id) + r"(?:-[A-Za-z0-9_-]{1,72})?", part):
                raise PageTextError(f"只能移到同资料分册，例如 分至：{issue.doc_id}-topic")
            new_path = _question_path(part)
            if path == new_path or path in files._question_pending or "questions-" + part in files._pages and (
                    files._pages["questions-" + part].info.category != "open_questions"):
                raise PageTextError("请先回读待确认内容，并选择同资料下的其他疑问分册。")
            checkpoint()
            updated = replace(issue, question_part=part if part != issue.doc_id else None)
            assert files._shared is not None
            files._shared.commit((), (), (updated,), "按主题调整疑问分册", files._call_id)
            files._changed_issues[issue.id] = updated
            files._question_pending.setdefault(new_path, set()).add(issue.id)
            files._question_written.add(new_path)
            record("疑问分册", source=path, target=new_path, issue=issue.id)
            return ToolOutcome({"file_path": new_path, "issue_id": issue.id}, True)
        if files.context.role in ("extractor", "analyzer") and not addition.startswith(("回链：[[", "回链:[[")):
            if path in files._question_pending:
                raise PageTextError("追加前请先回读本文件尚待核对的疑问。")
            return _question_write(files, path, addition, checkpoint)
        if files.context.role not in ("analyzer", "organizer"):
            raise LookupDenied("edit_target")
        try:
            match = re.fullmatch(r"回链[：:]\s*\[\[([a-zA-Z0-9_-]+)\]\]\s*\|\s*行[：:]\s*([0-9,， ]+)\|\s*证据[：:]\s*(.+)", addition.strip())
            if match is None or CITATION.sub("", match[3]).strip():
                raise ValueError
            relink = schema.RelinkIssue(issue_id=issue.id, target=match[1],
                                        rows=[int(row.strip()) for row in re.split("[,，]", match[2])],
                                        citations=CITATION.findall(match[3]))
        except ValueError:
            raise PageTextError("更新定位时请保留原疑问行，另起一行填写回链、已读行号和证据。") from None
        return _relink_question(files, path, issue, relink, checkpoint)
    try:
        supplied = json.loads(args.new_string.removeprefix("- "))
        if not isinstance(supplied, dict):
            raise ValueError
        base = issue.payload()
        adjacent = {"target", "rows", "linked_citations"}
        if ({key: value for key, value in supplied.items() if key not in adjacent}
                != {key: value for key, value in base.items() if key not in adjacent}):
            raise ValueError
        target = supplied["target"]
        if isinstance(target, str) and "/" in target:
            target = _pages(files).get(_path(target))
        relink = schema.RelinkIssue(issue_id=issue.id, target=target, rows=supplied["rows"],
                                    citations=supplied["linked_citations"])
    except (ValueError, KeyError, TypeError):
        raise PageTextError("请保留原疑问和处置，只修改回链、所选行号和对应证据。") from None
    return _relink_question(files, path, issue, relink, checkpoint)


def _relink_question(
    files: FileTools, path: str, issue: Issue, relink: schema.RelinkIssue, checkpoint: Callable[[], None],
) -> ToolOutcome:
    outcome = files._relink(relink, checkpoint)
    _trace(files, "relink_issue", relink, outcome.data)
    if outcome.progress:
        files._question_pending.setdefault(path, set()).add(issue.id)
        files._question_written.add(path)
    outcome.data["file_path"] = path
    return outcome


def _edit(files: FileTools, args: schema.BuildEdit, checkpoint: Callable[[], None]) -> ToolOutcome:
    path = _path(args.file_path)
    if path.startswith(_QUESTIONS):
        return _edit_question(files, path, args, checkpoint)
    key = _pages(files).get(path)
    if key is None:
        raise LookupDenied("edit_target")
    files._check_write(key)
    if pending := files._pending.get(key):
        raise PendingReadback(pending.span.start, pending.span.end)
    page = files._page(key)
    read = files._editable_read(key)
    old = tuple(args.old_string.splitlines())
    if not read:
        raise _EditMatchError(str(StaleRevision()))
    if not old or len(page.lines) == 1:
        raise _EditMatchError("请先读取待改文件的现行正文，再原样提交需替换的文字。")
    starts = [index + 1 for index in range(len(page.lines) - len(old) + 1)
              if page.lines[index:index + len(old)] == old]
    original = "\n".join(page.lines)
    old_text = args.old_string.replace("\r\n", "\n").replace("\r", "\n")
    new_text = args.new_string.replace("\r\n", "\n").replace("\r", "\n")
    revision = files._pages[key].revision
    matches = _exact_matches(path, original, "\n".join(old) if starts else old_text, args.replace_all, read, revision)
    if not starts or len(matches) != len(starts):
        if starts and old_text != "\n".join(old):
            matches = _exact_matches(path, original, old_text, args.replace_all, read, revision)
        replacements = _inline_replacements(page, original, matches, new_text)
        outcome = _apply_replacements(files, page, replacements, checkpoint)
        outcome.data["file_path"] = path
        return outcome
    if any(left + len(old) > right for left, right in zip(starts, starts[1:])):
        raise PageTextError("重复匹配相互重叠。请选择唯一的原文范围。")
    ranges = [Span(start, start + len(old) - 1) for start in starts]
    if any(not _covered(read, span) for span in ranges):
        raise StaleRevision()
    if len(ranges) == 1:
        span = ranges[0]
        if span.end == len(page.lines) and new_text.startswith("\n".join(old) + "\n"):
            appended = new_text[len("\n".join(old)) + 1:]
            command = schema.EditText(page_id=key, content=appended)
            if not appended:
                return ToolOutcome({"file_path": path, "changed": False})
            outcome = files.execute(command, checkpoint)
        else:
            outcome = _apply_replacements(files, page, [(span, new_text)], checkpoint)
    else:
        outcome = _apply_replacements(files, page, [(span, new_text) for span in ranges], checkpoint)
    outcome.data["file_path"] = path
    return outcome


def _literal_matches(text: str, old: str) -> Iterator[tuple[int, int]]:
    offset = 0
    while (start := text.find(old, offset)) >= 0:
        yield start, start + len(old)
        offset = start + 1


def _line_offsets(lines: tuple[str, ...]) -> list[int]:
    offsets = [0]
    for line in lines[:-1]:
        offsets.append(offsets[-1] + len(line) + 1)
    return offsets


def _matched_span(text: str, offsets: list[int], left: int, right: int) -> Span:
    start, end = bisect_right(offsets, left), bisect_right(offsets, right - 1)
    if text[right - 1] == "\n":
        end += 1  # 行分隔符也是两行之间的定位上下文。
    return Span(start, end)


def _match_feedback(
    path: str, original: str, read: tuple[Span, ...], old: str, *, exact: bool,
) -> JsonObject | None:
    lines = tuple(original.split("\n"))
    text, query = original, old
    if not exact:
        # 只用空白和大小写差异定位。保留换行并校验全页唯一；此处的结果不能写入。
        text = "\n".join(map(_normal, lines))
        query = "\n".join(_normal(line) for line in old.split("\n"))
        if not query.strip():
            return None
    matches = _literal_matches(text, query)
    if not exact:
        only = next(matches, None)
        if only is None or next(matches, None) is not None:
            return None
        matches = iter((only,))
    offsets = _line_offsets(tuple(text.split("\n")) if not exact else lines)
    locations: list[Json] = []
    feedback: JsonObject = {
        "file_path": path,
        "matches": locations,
        "instruction": ("请补充现行原文的上下文来区分目标。以下只列出可回显的位置，范围不足时请重新读取。"
                        if exact else "请核对以下已读现行位置，并原样复制要替换的文字后再提交。"),
    }
    for left, right in matches:
        span = _matched_span(text, offsets, left, right)
        if not _covered(read, span):
            continue
        start, end = span.start, span.end
        if exact and start > 1 and _covered(read, Span(start - 1, start - 1)):
            start -= 1
        if exact and end < len(lines) and _covered(read, Span(end + 1, end + 1)):
            end += 1
        location: JsonObject = {"start": start, "end": end, "lines": list(lines[start - 1:end])}
        if exact:
            location.update(match_start=span.start, match_end=span.end, start_column=left - offsets[span.start - 1] + 1)
        locations.append(location)
        if _serialized_item_bytes(feedback) > _EDIT_FEEDBACK_BYTES:
            locations.pop()
            break
    return feedback if locations else None


def _exact_matches(
    path: str, text: str, old: str, replace_all: bool, read: tuple[Span, ...], revision: int,
) -> list[tuple[int, int]]:
    if not old:
        raise PageTextError("原字符串不能为空。")
    matches: list[tuple[int, int]] = []
    for start, end in _literal_matches(text, old):
        if matches and not replace_all:
            feedback = _match_feedback(path, text, read, old, exact=True)
            raise _EditMatchError("原字符串在现行文件中有多处精确匹配。请添加原文上下文，或明确请求全部替换。",
                                  feedback, revision=revision)
        if matches and start < matches[-1][1]:
            feedback = _match_feedback(path, text, read, old, exact=True)
            raise _EditMatchError("重复匹配相互重叠。请选择唯一的原文范围。", feedback, revision=revision)
        matches.append((start, end))
    if not matches:
        feedback = _match_feedback(path, text, read, old, exact=False)
        detail = "现行文件未找到原字符串。"
        raise _EditMatchError(detail if feedback else detail + _REREAD_EDIT, feedback, revision=revision)
    return matches


def _inline_replacements(
    page: PageSnapshot, original: str, matches: list[tuple[int, int]], new: str,
) -> list[tuple[Span, str]]:
    offsets = _line_offsets(page.lines)
    groups: list[tuple[Span, list[tuple[int, int]]]] = []
    for left, right in matches:
        span = _matched_span(original, offsets, left, right)
        start, end = span.start, span.end
        if groups and start <= groups[-1][0].end:
            previous, places = groups[-1]
            places.append((left, right))
            groups[-1] = (Span(previous.start, end), places)
        else:
            groups.append((Span(start, end), [(left, right)]))
    replacements = []
    for span, places in groups:
        offset = offsets[span.start - 1]
        end = offsets[span.end] - 1 if span.end < len(offsets) else len(original)
        body = original[offset:end]
        for left, right in reversed(places):
            body = body[:left - offset] + new + body[right - offset:]
        replacements.append((span, body))
    return replacements


def _apply_replacements(
    files: FileTools, page: PageSnapshot, replacements: list[tuple[Span, str]], checkpoint: Callable[[], None],
) -> ToolOutcome:
    assert isinstance(files._editor, KnowledgeEditor)
    key = page.info.id
    read = files._editable_read(key)
    if any(not _covered(read, span) for span, _ in replacements):
        raise StaleRevision()
    files._editor.set_pages(files._page_infos())
    role, draft_evidence = files.context.role, files._draft_evidence()
    raw_evidence = {item.id for doc in files._documents.values() for item in doc.evidence
                    if _covered(files._exposed_ranges.get(("raw", doc.id), ()), item.span)} & draft_evidence
    moved_facts: set[str] = set()
    if role == "organizer":
        for other in files._pages.keys() - {key} - files._pending.keys():
            reviewed = files._editable_read(other)
            if reviewed:
                target = files._page(other)
                moved_facts.update(fact_key(target.lines[item.span.start - 1]) for item in target.evidence
                                   if _covered(reviewed, item.span))
    updated = page
    for span, content in reversed(replacements):
        checkpoint()
        end = frontmatter_end(updated.lines)
        changed_header = span.start <= end
        if changed_header:
            lines = tuple(content.splitlines())
            candidate = (*updated.lines[:span.start - 1], *lines, *updated.lines[span.end:])
            revised_end = frontmatter_end(candidate)
            if not revised_end:
                raise PageTextError("修订页首时必须保留名称和 YAML 分隔线。")
            previous, revised = frontmatter(updated.lines, key), frontmatter(candidate, key)
            if role != "organizer" and (
                role not in ("extractor", "analyzer") or updated.info.category != "entities"
                or span.end > end or revised_end != end + len(lines) - (span.end - span.start + 1)
                or {field: value for field, value in previous.items() if field != "aliases"}
                != {field: value for field, value in revised.items() if field != "aliases"}
                or not set(previous.get("aliases", ())) <= set(revised.get("aliases", ()))
                or (previous.get("aliases") != revised.get("aliases") and not draft_evidence)
            ):
                raise PageTextError("本角色只能在已读实体页增补别名，其余页首由整理修订。")
            header_lines = min(len(lines), revised_end - span.start + 1)
            body_lines = validate_body(updated.info, "\n".join(lines[header_lines:]),
                                       files._pages.keys(), draft_evidence, following=updated.lines[span.end:])
            if span.end > end:
                validate_removal(updated, end + 1, span.end + 1, body_lines, role=role, raw_evidence=raw_evidence,
                                 moved_facts=moved_facts)
            change = PageChange(key, span.start, span.end + 1, (*lines[:header_lines], *body_lines), tuple(
                replace(item, span=Span(item.span.start + header_lines, item.span.end + header_lines))
                for item in references(body_lines, body_only=True)
            ))
        else:
            command = schema.EditText(page_id=key, content=content, start=span.start, end=span.end)
            change = files._editor.edit_text(updated, command, role, draft_evidence, read)
            validate_removal(updated, change.start, change.stop, change.lines, role=role, raw_evidence=raw_evidence,
                             moved_facts=moved_facts)
        citations = {item.id for item in change.evidence}
        files._known_evidence(tuple(citations))
        updated, _ = files._compose(updated, change, citations)
        if changed_header:
            updated = replace(updated, info=page_info(updated.info, updated.lines))
        else:
            old_body = page.lines[frontmatter_end(page.lines):]
            new_body = updated.lines[frontmatter_end(updated.lines):]
            if page_title(old_body, key) != page_title(new_body, key):
                updated = replace(updated, info=replace(updated.info, title=page_title(new_body, key)))
    differences = [item for item in SequenceMatcher(None, page.lines, updated.lines, autojunk=False).get_opcodes()
                   if item[0] != "equal"]
    if not differences:
        return ToolOutcome({"changed": False})
    start, end = differences[0][3] + 1, differences[-1][4]
    row = min(start, len(updated.lines))
    affected = Span(start, end) if end >= start else Span(row, row)
    return _commit_edit(files, updated, affected, start, end, differences[-1][2] + 1, checkpoint)


def _commit_edit(
    files: FileTools, updated: PageSnapshot, affected: Span, start: int, end: int, stop: int,
    checkpoint: Callable[[], None],
) -> ToolOutcome:
    assert files._shared is not None
    if updated == files._page(updated.info.id):
        return ToolOutcome({"start": affected.start, "end": affected.end, "changed": False})
    checkpoint()
    lines = updated.lines[start - 1:end]
    evidence = tuple(replace(item, span=Span(item.span.start - start + 1, item.span.end - start + 1))
                     for item in updated.evidence if start <= item.span.start and item.span.end <= end)
    rev = PageChange(updated.info.id, start, stop, lines, evidence)
    files._shared.commit((updated,), (), (), "通用文件局部编辑", files._call_id)
    files._stage(updated, affected, rev)
    files._refresh()
    data: JsonObject = {"start": affected.start, "end": affected.end,
                        "revision": files._pages[updated.info.id].revision}
    files._edit_guidance(updated.info.id, data)
    return ToolOutcome(data, True)


def _written_paths(files: FileTools) -> set[str]:
    return {path for path, key in _pages(files).items() if key in files._staged} | files._question_written


def _report_paths(files: FileTools, paths: list[str] | None) -> None:
    if paths is None:
        return
    actual = _written_paths(files)
    if len(paths) != len(set(paths)) or {path.removeprefix("./") for path in paths} != actual:
        record("写入清单核对提醒", message="可选自报路径重复或与记录不符，采用实际写入与回读记录。")


def _organizer_check(files: FileTools, result: schema.BuildOrganization, problems: JsonObject) -> dict[str, str]:
    from .knowledge_editor import link_page_id
    from .knowledge_pages import _contents, pending_links, redirect_issue_resolutions, render_pages, unlocatable_resolutions

    snapshots = {key: files._page(key) for key in files._pages}
    moved = {key: found[1] for key, page in snapshots.items() if len(page.lines) == 1
             and (found := MOVED.fullmatch(page.lines[0]))}
    final_targets: dict[str, str] = {}
    for start in moved:
        key, seen = start, set()
        while key in moved:
            if key in seen or moved[key] not in snapshots:
                problems["迁移链"] = "存在循环或目的页不存在的迁移，请检查标记与目标。"
                return moved
            seen.add(key)
            key = moved[key]
        final_targets[start] = key
    _assess_migrations(files, snapshots, moved, final_targets, problems)
    active = {key: page for key, page in snapshots.items() if key not in moved}
    by_key = {key: path for path, key in _pages(files).items()}
    links = {by_key[key]: sorted(targets) for key, page in active.items()
             if key in by_key and page.info.category != "schema"
             and (targets := set(links_for(_contents(page)[0])) & moved.keys())}
    if links:
        problems["迁移旧链"] = {key: [*values] for key, values in links.items()}
    issues = files._all_issues()
    assert isinstance(files._editor, KnowledgeEditor)
    issues = redirect_issue_resolutions(issues, moved, tuple(moved))
    source_names = files._editor.source_names
    lost = unlocatable_resolutions(active, issues, files.organizer_baseline)
    _assess_links(files, issues, lost, problems)
    # 复用终稿的定位和复核状态计算字节数。证据失效的提交仍由上面的校验退回。
    review = {key: replace(item, review_required=key in lost) for key, item in issues.items()}
    locatable = all(issues[key].resolution_trace and issues[key].resolution_calls and
                    issues[key].resolution_citations for key in lost)
    preview = render_pages(active, review, frozenset(k for k, v in issues.items() if v.stage == "extractor"),
                           source_names, organized=locatable, baseline=files.organizer_baseline)
    business = [page for page in preview.values() if page.info.category in ("entities", "metrics", "relations")]
    evidence = files._editor.evidence_ids
    if not any(item.id in evidence for page in business for item in page.evidence):
        problems["可查证业务事实"] = "当前候选尚无任何可定位原文的业务事实。请查核已读资料和候选页，补齐有真实依据的事实。"
    provisional = pending_links(preview)
    if provisional:
        record("整理质量提醒", missing_links=provisional, message="普通待补链接保留原样，在报告中提示。")
    if len(preview["skill"].lines) - len(header(preview["skill"].info)) >= 40:
        record("整理质量提醒", file_path="wiki/SKILL.md", message="阅读指南达到四十行，建议在已读范围内精简。")
    invalid = sorted({
        link for page in preview.values() if page.info.category != "schema"
        for link in links_for(page.lines) if link_page_id(link) not in preview and not is_deferred_link_name(link)
    })
    if invalid:
        problems["非法知识链接"] = [*invalid]
    notes: list[str] = []
    entries = catalog_entries(preview["_index"].lines, notes=notes)
    if notes:
        record("整理质量提醒", messages=notes)
    required = preview.keys() - {"_index", "skill"}
    missing = sorted(required - entries)
    if missing:
        problems["遗漏的索引入口"] = {"页面": [*missing[:_PAGE_SIZE]], "剩余数量": len(missing),
                                 "处理": "在导读后的业务章节中逐文件列出链接和用途，导读链接不能代替目录。"}
    count = len(entries & preview.keys())
    if result.index_entries != count:
        record("整理质量提醒", submitted=result.index_entries, actual=count,
               message="目录按实际条目计数，导读链接不重复计入。")
    from .knowledge_pages import snapshot_bytes, _MAX_PAGE_BYTES
    oversized = {key: len(snapshot_bytes(page)) for key, page in preview.items()
                 if len(snapshot_bytes(page)) > _MAX_PAGE_BYTES}
    if oversized:
        problems["文件超限"] = {"当前字节数": {**oversized}, "单文件上限字节": _MAX_PAGE_BYTES,
                            "处理": "请按主题拆分超限文件，保留事实、来源和历史，更新相关入口与链接，回读后再提交。"}
    if result.changes:
        text = result.changes if isinstance(result.changes, str) else "\n".join(result.changes)
        mentioned = set(re.findall(r"wiki/[A-Za-z0-9/_-]+\.md", text))
        if unconfirmed := mentioned - _written_paths(files):
            record("整理质量提醒", reported_paths=sorted(unconfirmed), message="改动说明中提到的路径未在本次写入记录中出现。")
    # 留下原始查读区间及当前版本未读区间，单凭未通读不拦截提交。
    coverage = {}
    for key, page in active.items():
        reads = files._read_ranges.get(("wiki", key), ())
        unread: list[list[int]] = []
        next_line = 1
        for span in sorted(reads, key=lambda value: value.start):
            if span.start > next_line:
                unread.append([next_line, span.start - 1])
            next_line = max(next_line, span.end + 1)
        if next_line <= len(page.lines):
            unread.append([next_line, len(page.lines)])
        coverage[key] = {"总行数": len(page.lines), "已读": [[span.start, span.end] for span in reads],
                         "未读": unread}
    record("整理阅读覆盖", pages=coverage, catalog=_pages(files).keys() <= files._build_catalog_paths,
           catalog_files=sorted(files._build_catalog_paths), issues=len(files._acknowledged_issues))
    return moved


def _review_facts(
    files: FileTools, original: PageSnapshot, current: PageSnapshot, targets: dict[str, str],
) -> None:
    """仅对已完整交付的内容提示差异，证据缺失另行拒绝。相同差异由整理模型复核后重提。"""
    def normalized(line: str) -> str:
        return fact_key(replace_markers(LINK, line, lambda m: "[[" + targets.get(m[1], m[1]) + "]]"))

    present = {normalized(current.lines[item.span.start - 1]) for item in current.evidence}
    changed = sorted({item.span.start for item in original.evidence
                      if normalized(original.lines[item.span.start - 1]) not in present})
    if not changed:
        return
    digest = hashlib.sha256(repr((original.info.id, original.lines, current.info.id, current.lines)).encode()).hexdigest()
    if digest in files._migration_seen:
        return
    files._migration_feedback.add(digest)
    rows = [original.lines[row - 1] for row in changed]
    record("迁移事实变化待模型核对", source=original.info.id, target=current.info.id, rows=changed)
    raise FinishFailure("核对变化的事实、来源及历史。请修复遗漏并回读，核实无误可重新提交。",
                        {"来源": original.info.id, "目标": current.info.id, "原行号": [*changed[:_PAGE_SIZE]],
                         "原事实与引证": "\n".join(rows)[:1800]})


def _assess_migrations(
    files: FileTools, snapshots: dict[str, PageSnapshot], moved: dict[str, str], final_targets: dict[str, str],
    problems: JsonObject,
) -> None:
    missing: list[Json] = []
    paths = {key: path for path, key in _pages(files).items()}
    for key, target in final_targets.items():
        proof = files._migration_proofs.get(key)
        if proof is None or proof.destination.info.id != moved[key]:
            missing.append({"旧文件": paths[key], "原因": "无法回查创建迁移标记前的授权文件。"})
            continue
        page = snapshots[target]
        needed = {item.id for source in (proof.origin, proof.destination) for item in source.evidence}
        dropped = needed - {item.id for item in page.evidence}
        if not dropped:
            # 迁移前已向模型核对过旧页，复验时只交回目标页随后发生的变化。
            _review_facts(files, proof.destination, page, final_targets)
        aliases = {key, proof.origin.info.title, *proof.origin.info.aliases,
                   proof.destination.info.title, *proof.destination.info.aliases}
        missing_names = aliases - {page.info.title, *page.info.aliases}
        if dropped or missing_names:
            missing.append({"旧文件": paths[key], "最终目标": paths[target],
                            "缺失事实和来源": len(dropped), "缺失旧名称和别名": len(missing_names)})
    if missing:
        problems["迁移后缺失原有事实或别名"] = missing


def _assess_links(files: FileTools, issues: dict[str, Issue], lost: tuple[str, ...], problems: JsonObject) -> None:
    if not lost:
        return
    assert isinstance(files._editor, KnowledgeEditor)
    evidence = files._editor.evidence_ids
    unresolved = []
    recoverable = []
    for key in lost:
        issue = issues[key]
        if not issue.resolution_citations or not set(issue.resolution_citations).issubset(evidence) or (
            not issue.resolution_trace or not issue.resolution_calls
        ):
            unresolved.append(key)
        elif not issue.review_required and key not in files._warned_links:
            recoverable.append(key)
    if unresolved or recoverable:
        problems["需核对的解疑回链"] = {
            "可回查原文，请优先修复知识页": [*recoverable],
            "原文或原处置查读不可追溯，阻止发布": [*unresolved],
            "处理": "在疑问文件和候选页核对原处置。结论仍成立时编辑该疑问行，更新回链与依据行。",
        }
    files._warned_links.update(recoverable)


def finish_build(files: FileTools, supplied: dict[str, object], checkpoint: Callable[[], None]) -> JsonObject:
    from .knowledge_pages import redirect_issue_resolutions, unlocatable_resolutions

    if files._finished:
        raise RuntimeFailure("INVALID_RESULT")
    files._refresh()
    role = files.context.role
    validated = schema.BUILD_RESULTS[role].model_validate(supplied)
    problems = files.missing_reads()
    if isinstance(pending := problems.get("待补读区间"), list):
        sources = _inputs(files)
        by_key = {key: path for path, key in _pages(files).items()}
        actions: list[Json] = []
        for item in pending:
            if not isinstance(item, dict) or not isinstance(item.get("target"), str):
                continue
            key, start, end = str(item["target"]), item.get("start"), item.get("end")
            if not isinstance(start, int) or not isinstance(end, int):
                continue
            if item.get("scope") == "wiki" and key in by_key:
                actions.append({"file_path": by_key[key], "view_range": [start, end]})
            elif item.get("scope") == "raw":
                for path, input_file in sources.items():
                    part = input_file.fragment.span
                    if input_file.document.id == key and part.covers(Span(start, end)):
                        actions.append({"file_path": path,
                                        "view_range": [start - part.start + 1, end - part.start + 1]})
                        break
        if actions:
            problems["待补读文件"] = actions
            del problems["待补读区间"]
    if files._question_pending:
        problems["待回读疑问文件"] = {path: [*sorted(ids)] for path, ids in files._question_pending.items()}
    moved: dict[str, str] = {}
    normalized: schema.Strict = validated
    if isinstance(validated, (schema.BuildExtraction, schema.BuildAnalysis)):
        inputs = _inputs(files)
        names = {PurePosixPath(path).name for path in inputs}
        if isinstance(validated, schema.BuildExtraction) and (
            set(validated.documents_filed) != names or len(validated.documents_filed) != len(names)
        ):
            problems["归档文件清单"] = {"实际本批文件名": [*sorted(names)]}
        covered = {row for read in files._reads if read.target == "_schema"
                   for row in range(read.span.start, read.span.end + 1)}
        missing_schema = [row for row, line in enumerate(files._page("_schema").lines, 1)
                          if line.strip() and row not in covered]
        if missing_schema:
            problems["知识规范"] = {"未读行": [*missing_schema], "处理": "请补读规范中遗漏的内容。"}
        _report_paths(files, validated.memories_written)
        if not problems:
            result = files.batch_receipt()
            normalized = schema.RESULTS[role].model_validate(result)
            assert isinstance(normalized, (schema.ExtractorResult, schema.AnalyzerResult))
            files._check_batch_result(normalized)
            normalized = normalized.model_copy(update={"no_facts": list(files.observed_fact_gaps())})
    elif isinstance(validated, schema.BuildResolution):
        outcomes = files._all_issues()
        groups = {outcome: sorted(key for key in files._selected_issues if outcomes[key].outcome == outcome)
                  for outcome in ("resolved", "unresolvable", "still_open")}
        counts = {outcome: len(ids) for outcome, ids in groups.items()}
        if validated.model_dump() != counts:
            problems["冻结疑问实际数量"] = {key: count for key, count in counts.items()}
        if groups["still_open"]:
            problems["尚未处置"] = {"剩余项": len(groups["still_open"]), "疑问编号": [*groups["still_open"][:_PAGE_SIZE]],
                                  "处理": "请继续逐项查证。确实无法解决的说明查过的依据和缺少的资料。"}
        normalized = schema.ResolverResult.model_validate(groups)
    elif isinstance(validated, schema.BuildOrganization):
        try:
            moved = _organizer_check(files, validated, problems)
        except FinishFailure as failure:
            problems["整理改动清单"] = failure.missing or failure.detail
        normalized = schema.OrganizerResult(pages=sorted(set(files._pages) - moved.keys()),
                                            issues=sorted(files._unresolved()))
    if role == "analyzer":
        modified_links = tuple(str(item["issue_id"]) for item in files._lost_resolutions() if isinstance(item, dict))
        _assess_links(files, files._all_issues(), modified_links, problems)
    if problems:
        raise FinishFailure("请集中核对以下实际缺口，再提交结果。", problems)
    if role in ("analyzer", "organizer"):
        live = files._all_issues()
        current = redirect_issue_resolutions(live, moved, tuple(moved))
        active = {key: files._page(key) for key in files._pages if key not in moved}
        lost = set(unlocatable_resolutions(active, current, files.organizer_baseline))
        affected = lost & files._warned_links
        if role == "organizer":
            affected |= {key for key, item in live.items() if item.review_required}
        marked = tuple(replace(live[key], review_required=key in lost) for key in affected
                       if live[key].review_required != (key in lost))
        if marked:
            assert files._shared is not None
            checkpoint()
            files._shared.commit((), (), marked, "核验解疑回链待复核状态", files._call_id)
            files._changed_issues.update((item.id, item) for item in marked)
            record("解疑回链复核", review={item.id: item.review_required for item in marked})
    if moved:
        assert isinstance(files._editor, KnowledgeEditor)
        files._editor.merged_into.update(moved)
        files._removed.update(moved)
    files._finished = True
    return cast(JsonObject, normalized.model_dump())
