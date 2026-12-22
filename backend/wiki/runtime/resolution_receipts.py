"""解疑在线提交和历史回放共用的查读凭据校验。"""

from collections import defaultdict
from collections.abc import Callable, Collection, Sequence
from dataclasses import replace
from hashlib import sha256
from re import Pattern

from .files import Evidence, LookupReceipt, ResolutionFailure, Span
from .protocol import Scope


def _contexts(lines: Sequence[str]) -> tuple[tuple[str, ...], ...]:
    from .resolution_workspace import _LIST_ITEM, _contexts as markdown_context

    contexts = []
    prose = None
    for line, indexes in zip(lines, markdown_context(lines), strict=True):
        scope = tuple(lines[index] for index in indexes)
        contexts.append(scope if prose is None else (*scope, prose.hexdigest()))
        # 紧接正文的条件段可能限定下一行，独立段落和并列条目不继承。
        if line.strip() and not _LIST_ITEM.match(line) and not line.lstrip().startswith(("#", "|", "---")):
            if prose is None:
                prose = sha256()
            prose.update((line + "\n").encode())
        else:
            prose = None
    return tuple(contexts)


def _evidence_by_row(lines: Sequence[str], evidence: Sequence[Evidence]) -> tuple[frozenset[str], ...]:
    by_row: dict[int, set[str]] = defaultdict(set)
    for item in evidence:
        for row in range(item.span.start, item.span.end + 1):
            by_row[row].add(item.id)
    return tuple(frozenset(by_row[row]) for row in range(1, len(lines) + 1))


def anchor_read(receipt: LookupReceipt, lines: Sequence[str], evidence: Sequence[Evidence]) -> LookupReceipt:
    if receipt.span is None:
        return receipt
    start, end = receipt.span.start - 1, receipt.span.end
    return replace(receipt, contexts=_contexts(lines)[start:end], line_evidence=_evidence_by_row(lines, evidence)[start:end])


def relocate_read(
    receipt: LookupReceipt, lines: Sequence[str], evidence: Sequence[Evidence], revision: int | None,
    *, focus: Span | None = None,
) -> LookupReceipt:
    span = receipt.span
    if span is None:
        return receipt
    chosen = focus or span
    if not span.covers(chosen):
        raise ResolutionFailure("unread_fact")
    start, end = chosen.start - span.start, chosen.end - span.start + 1
    selected = receipt.lines[start:end]
    contexts = receipt.contexts[start:end]
    citations = receipt.line_evidence[start:end]
    if revision == receipt.revision and tuple(lines[chosen.start - 1:chosen.end]) == selected:
        return replace(receipt, span=chosen, lines=selected, contexts=contexts, line_evidence=citations)
    if not contexts or not citations:
        raise ResolutionFailure("unread_fact")
    current_contexts = _contexts(lines)
    current_evidence = _evidence_by_row(lines, evidence)
    candidates = [index for index in range(len(lines) - len(selected) + 1)
                  if lines[index] == selected[0] and tuple(lines[index:index + len(selected)]) == selected
                  and current_contexts[index:index + len(selected)] == contexts
                  and current_evidence[index:index + len(selected)] == citations]
    if not candidates and focus is None and len(selected) > 1:
        positions = []
        for index, line in enumerate(selected):
            if not line.strip():
                continue
            row = chosen.start + index
            moved = relocate_read(receipt, lines, evidence, revision, focus=Span(row, row))
            assert moved.span is not None
            positions.append(moved.span)
        if not positions or any(left.end >= right.start for left, right in zip(positions, positions[1:])):
            raise ResolutionFailure("unread_fact")
        return replace(receipt, moved_spans=tuple(positions))
    if len(candidates) != 1:
        raise ResolutionFailure("unread_fact")
    index, = candidates
    return replace(receipt, span=Span(index + 1, index + len(selected)), lines=selected,
                   contexts=contexts, line_evidence=citations, revision=revision)


def search_receipt(
    scope: Scope, query: str, target: str | None, offset: int, next_offset: int | None,
    hits: Sequence[tuple[str, int]], coverage: tuple[str, ...], *, literal: bool = False,
    versions: tuple[tuple[str, str], ...] = (),
    signatures: tuple[tuple[str, str], ...] = (),
) -> LookupReceipt:
    return LookupReceipt(scope, query=query, target=target, offset=offset, next_offset=next_offset,
                         results=tuple(hits), coverage=coverage, literal=literal, versions=versions,
                         search_signatures=signatures)


def content_version(lines: Sequence[str]) -> str:
    return sha256("\n".join(lines).encode()).hexdigest()


def search_signature(lines: Sequence[str], expression: Pattern[str]) -> str:
    """保留真实查询的命中顺序、正文和直接适用范围，忽略与匹配无关的段落及行移位。"""
    matched = [row for row, line in enumerate(lines) if expression.search(line) is not None]
    if not matched:
        return content_version(())
    contexts = _contexts(lines)
    return content_version(tuple(repr((lines[row], contexts[row])) for row in matched))


def recheck_search(
    receipt: LookupReceipt, authorized: Collection[str], read: Callable[[str], Sequence[str]], *, verify_contents: bool,
) -> None:
    """核对始发范围的权限。正文变化时重算该文件的原检索结果，保留原始回执。"""
    from .build_files import _compile

    root = receipt.target or ""
    scoped = {path for path in authorized if path == root or path.startswith(root + "/")}
    covered = set(receipt.coverage or ())
    if covered - scoped or (verify_contents and receipt.next_offset is None and covered != scoped):
        raise ResolutionFailure("receipts")
    if not verify_contents or not receipt.versions:
        return
    signatures = dict(receipt.search_signatures)
    expression = None
    for path, version in receipt.versions:
        if path not in covered:
            raise ResolutionFailure("receipts")
        lines = read(path)
        if content_version(lines) == version:
            continue
        if receipt.query is None or path not in signatures:
            raise ResolutionFailure("receipts")
        if expression is None:
            expression = _compile(receipt.query, literal=receipt.literal)
        if search_signature(lines, expression) != signatures[path]:
            raise ResolutionFailure("receipts")


def verify_missing(receipts: Sequence[LookupReceipt]) -> None:
    if not receipts or receipts[0].scope != "wiki":
        raise ResolutionFailure("wiki_first")
    searched: dict[tuple[Scope, str | None, str | None, bool], list[LookupReceipt]] = defaultdict(list)
    reads = [receipt for receipt in receipts if receipt.span is not None]
    for receipt in receipts:
        if receipt.query is not None and receipt.coverage is not None:
            searched[receipt.scope, receipt.query, receipt.target, receipt.literal].append(receipt)
    for pages in searched.values():
        indexed = {page.offset: page for page in pages}
        if any(indexed[page.offset] != page for page in pages):
            raise ResolutionFailure("empty_lookup")
        expected: int | None = 0
        for page in sorted(indexed.values(), key=lambda receipt: receipt.offset):
            if (page.offset != expected or not page.coverage
                    or (page.next_offset is not None and page.next_offset != page.offset + len(page.results))):
                raise ResolutionFailure("empty_lookup")
            expected = page.next_offset
        if expected is not None:
            raise ResolutionFailure("empty_lookup")
    if reads or {key[0] for key in searched} == {"wiki", "raw"}:
        return
    raise ResolutionFailure("empty_lookup")


def answer_rows(
    receipts: Sequence[LookupReceipt], lines: Sequence[str], evidence: Sequence[Evidence],
    revision: int | None, citations: set[str], requested: Sequence[int] | None, *, current_rows: bool = False,
) -> tuple[int, ...]:
    """将实际已读的原引用行映射到现行唯一位置，兼容提交原位置或新位置。"""
    available: dict[int, set[int]] = defaultdict(set)
    current_citations: dict[int, set[str]] = defaultdict(set)
    for receipt in receipts:
        if receipt.span is None:
            continue
        for offset, line in enumerate(receipt.lines):
            old_row = receipt.span.start + offset
            known = receipt.line_evidence[offset] if receipt.line_evidence else receipt.citations
            if not citations.intersection(known):
                continue
            try:
                moved = relocate_read(receipt, lines, evidence, revision, focus=Span(old_row, old_row))
            except ResolutionFailure:
                continue
            assert moved.span is not None
            row = moved.span.start
            located = {item.id for item in evidence if item.span.start == row and item.id in known & citations}
            if located and lines[row - 1] == line:
                available[old_row].add(row)
                current_citations[row].update(located)
    if not current_citations:
        raise ResolutionFailure("unread_fact")
    if requested is None:
        rows = tuple(current_citations) if len(current_citations) == 1 else ()
    else:
        mapped = []
        for row in requested:
            candidates = {row} if row in current_citations else set()
            if not current_rows:
                candidates.update(available[row])
            if len(candidates) != 1:
                raise ResolutionFailure("choose_rows")
            mapped.append(next(iter(candidates)))
        rows = tuple(mapped)
    if not rows or len(rows) != len(set(rows)):
        raise ResolutionFailure("choose_rows")
    if citations - {key for row in rows for key in current_citations[row]}:
        raise ResolutionFailure("citations")
    return rows


def describe_reads(receipts: Sequence[LookupReceipt], target: str | None, rows: Sequence[int]) -> str:
    locations = []
    for receipt in receipts:
        scope = "知识" if receipt.scope == "wiki" else "原文"
        if receipt.span is None:
            locations.append(f"{scope}查找“{receipt.query}”")
            continue
        spans = receipt.moved_spans or (receipt.span,)
        locations.extend(f"{scope} {receipt.target} 第 {span.start} 至 {span.end} 行" for span in spans)
    positions = "、".join(locations)
    if rows:
        positions += f"。所选依据行：{target} 第{'、'.join(map(str, rows))}行"
    return positions
