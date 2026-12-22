"""构建中文知识目录、疑问视图及实际页面清单。"""

from __future__ import annotations

import json
import re
from collections import defaultdict
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from pathlib import Path

from ..domain.page_names import is_deferred_link_name, markup_view, replace_markers
from .files import Issue, PageInfo, PageSnapshot
from .knowledge_editor import (
    CATEGORIES, CITATION, FACT, IDENTIFIER, LINK, header, link_page_id, links_for, path_for, references,
    safe_label,
)
from .prompts.knowledge import SCHEMA
from .prompts import product
from ..domain.materials import digest
from ..domain.wiki_layout import QUESTION_READ_BODY, QUESTION_READ_PAGE, fact_key
from .knowledge_editor import frontmatter_end
from .protocol import RuntimeFailure

_GENERATED_START = "<!-- 系统维护区开始 -->"
_GENERATED_END = "<!-- 系统维护区结束 -->"
_MAX_PAGE_BYTES = 100 * 1_024  # 公开知识页按主题继续拆分的规模。
_PAGE_BODY_TARGET = 90 * 1_024  # 给概览、正文入口及双向导航保留空间。
_PAGE_PART = re.compile(r"(.+)-part-([1-9][0-9]*)\Z")
_CONTINUATION_META = re.compile(r"<!-- 连续阅读页号：(.+) -->\Z")
_BUSINESS = ("entities", "metrics", "relations")  # 可拆分且可作为处置目标的知识页类别。
_CATALOG = (*_BUSINESS, "open_questions")  # 机械目录列出这些分类下的全部页面。


def _page(info: PageInfo, lines: Sequence[str] = (), source: str | None = None) -> PageSnapshot:
    full = (*header(info), *lines)
    return PageSnapshot(info, full, () if info.category == "schema" else references(full), source)


def initial_pages(*, general_materials: bool = False) -> dict[str, PageSnapshot]:
    schema_text = product.SCHEMA if general_materials else SCHEMA
    schema = schema_text.splitlines()[1:]
    if (len(schema) >= 4 and schema[0] == schema[3] == "---" and schema[1] == "name: _schema"
            and schema[2].startswith("description: ")):
        # 文件已有程序维护的页首，保留官方说明文字，不重复写入第二段页首。
        schema = [schema[2].removeprefix("description: "), "", *schema[4:]]
    pages = (
        _page(PageInfo("_schema", "schema", "知识组织规范"), schema),
        _page(PageInfo("_index", "index", "知识索引")),
        _page(PageInfo("skill", "guide", "阅读指南")),
        _page(PageInfo("escalations", "risks", "风险清单")),
    )
    return {page.info.id: page for page in pages}


def snapshot_bytes(page: PageSnapshot) -> bytes:
    if page.inherited_bytes is not None and tuple(page.inherited_bytes.decode("utf-8").splitlines()) == page.lines:
        return page.inherited_bytes
    return ("\n".join(page.lines) + "\n").encode("utf-8")


def candidate_bytes(pages: Mapping[str, PageSnapshot]) -> dict[Path, bytes]:
    return {path_for(page.info, page.source_doc_id): snapshot_bytes(page) for page in pages.values()}


def _contents(page: PageSnapshot) -> tuple[tuple[str, ...], tuple[str, ...]]:
    body: list[str] = []
    generated: list[str] = []
    inside = False
    prefix = header(page.info)
    start = len(prefix) if page.lines[:len(prefix)] == prefix else frontmatter_end(page.lines)
    for line in page.lines[start:]:
        if line == _GENERATED_START and not inside:
            inside = True
        elif line == _GENERATED_END and inside:
            inside = False
        elif line in (_GENERATED_START, _GENERATED_END):
            raise RuntimeFailure("INVALID_RESULT")
        else:
            (generated if inside else body).append(line)
    if inside:
        raise RuntimeFailure("INVALID_RESULT")
    return tuple(body), tuple(generated)


def _body(page: PageSnapshot) -> tuple[str, ...]:
    return _contents(page)[0]


def _generated(lines: Sequence[str]) -> tuple[str, ...]:
    return (_GENERATED_START, *lines, _GENERATED_END) if lines else ()


def _page_chunks(body: Sequence[str], target: int) -> list[list[str]]:
    chunks: list[list[str]] = [[]]
    size = 0

    def weight(lines: Sequence[str]) -> int:
        return sum(len(line.encode("utf-8")) + 1 for line in lines)

    # 可完整安置的主题不拆，单个大主题分成无断裂的事实段。
    boundaries = [0, *(i for i, line in enumerate(body) if i and line.startswith("## ")), len(body)]
    for start, end in zip(boundaries, boundaries[1:]):
        section = body[start:end]
        section_size = weight(section)
        if section_size <= target:
            if size and size + section_size > target:
                chunks.append([])
                size = 0
            chunks[-1].extend(section)
            size += section_size
            continue
        topic = [section[0]] if section[0].startswith("## ") else []
        facts = [0, *(i + 1 for i, line in enumerate(section) if line.startswith("- ") and CITATION.search(markup_view(line)))]
        if facts[-1] < len(section):
            facts.append(len(section))
        for first, last in zip(facts, facts[1:]):
            block = section[first:last]
            block_size = weight(block)
            if size and size + block_size > target:
                # 续页中补原主题，旧锚点仍紧邻完整的事实行。
                context = topic.copy() if first else []
                chunks.append(context)
                size = weight(context)
            chunks[-1].extend(block)
            size += block_size
    return chunks


def split_long_pages(
    pages: Mapping[str, PageSnapshot], issues: Mapping[str, Issue],
    *, rendered: Mapping[str, PageSnapshot] | None = None, reserved_ids: Collection[str] = (),
) -> tuple[tuple[PageSnapshot, ...], tuple[Issue, ...]]:
    """按最终预览或当前大小拆分，保留旧入口、来源、续读链和疑问位置。"""
    changed: list[PageSnapshot] = []
    moved: dict[tuple[str, str], str] = {}
    last_part: dict[str, int] = {}
    for key in pages.keys() | reserved_ids:
        if part := _PAGE_PART.fullmatch(key):
            stem, ordinal = part.groups()
            last_part[stem] = max(last_part.get(stem, 1), int(ordinal))
    for page in pages.values():
        if page.info.category not in _BUSINESS:
            continue
        base = page.info.id
        preview = rendered.get(base, page) if rendered is not None else page
        size = len(snapshot_bytes(preview))
        if size <= _MAX_PAGE_BYTES:
            continue
        body, generated = _contents(page)
        body_size = len(snapshot_bytes(_page(page.info, body)))
        generated_size = max(0, size - body_size)
        # 使用已观察到的生成部分占用，给新增续读链接额外留出空间。
        body_budget = min(_PAGE_BODY_TARGET, _MAX_PAGE_BYTES - generated_size - 1_024)
        if body_budget <= 0:
            raise RuntimeFailure("INVALID_RESULT")
        chunks = _page_chunks(body, body_budget)
        if len(chunks) < 2:
            raise RuntimeFailure("INVALID_RESULT")
        old_targets = tuple(key for key in _continuation_links(generated) if key != base and key in pages)
        part = _PAGE_PART.fullmatch(base)
        numbered_part = part is not None and (old_targets or page.source_doc_id is not None)
        if numbered_part and part is not None:
            stem = part[1]
            title, _, _ = page.info.title.partition(f" · 第 {part[2]} 段")
        else:
            stem, title = base[:100], page.info.title
        first = last_part.get(stem, 1) + 1
        ordinals = tuple(range(first, first + len(chunks) - 1))
        last_part[stem] = ordinals[-1]
        new_keys = tuple(f"{stem}-part-{number}" for number in ordinals)
        for index, (key, lines) in enumerate(zip((base, *new_keys), chunks, strict=True)):
            if index == 0:
                info = page.info
                targets = (*old_targets, *new_keys)
            else:
                label = next((" · " + line[3:] for line in lines if line.startswith("## ")), "")
                info = PageInfo(key, page.info.category, f"{title} · 第 {ordinals[index - 1]} 段{label}",
                                source_segment=page.info.source_segment)
                targets = (base,)
            navigation = ("", "## 连续阅读", *(_link_line(targets[i:i + 3]) for i in range(0, len(targets), 3)))
            part_page = _page(info, (*lines, *_generated(navigation)), page.source_doc_id)
            if not IDENTIFIER.fullmatch(key) or len(snapshot_bytes(part_page)) > _MAX_PAGE_BYTES:
                raise RuntimeFailure("INVALID_RESULT")
            changed.append(part_page)
            for line in lines:
                moved.setdefault((base, line), key)
    moved_issues: list[Issue] = []
    for issue in issues.values():
        if issue.target is None:
            continue
        original, _, anchor = issue.target.partition("#")
        locations = (f'<a id="{anchor}"></a>',) if anchor else issue.resolution_facts
        target = next((moved[original, fact] for fact in locations if (original, fact) in moved), None)
        target = target or original
        if target != original:
            moved_issues.append(replace(issue, target=target + (f"#{anchor}" if anchor else "")))
    return tuple(changed), tuple(moved_issues)


def _fact_line(page: PageSnapshot, anchor: str) -> int | None:
    marker = f'<a id="{anchor}"></a>'
    if not FACT.fullmatch(marker) or page.lines.count(marker) != 1:
        return None
    position = page.lines.index(marker) + 2
    return position if any(item.span.start == position for item in page.evidence) else None


def _citation_list(citations: Sequence[str]) -> str:
    return " ".join(f"[{cid}]" for cid in dict.fromkeys(citations))


def challenged_issues(issues: Mapping[str, Issue]) -> dict[str, tuple[str, ...]]:
    related: defaultdict[str, list[str]] = defaultdict(list)
    for issue in issues.values():
        if issue.related_issue is not None:
            related[issue.related_issue].append(issue.id)
    return {key: tuple(ids) for key, ids in related.items()}


def redirect_issue_resolutions(
    issues: Mapping[str, Issue], redirects: Mapping[str, str], removed: Sequence[str],
) -> dict[str, Issue]:
    retired = set(removed)
    replacements: dict[str, str] = {}
    for original in removed:
        target, visited = original, set()
        while target in retired:
            if target in visited or target not in redirects:
                raise RuntimeFailure("INVALID_RESULT")
            visited.add(target)
            target = redirects[target]
        replacements[original] = target
    if not replacements:
        return dict(issues)
    challenged = challenged_issues(issues)

    def redirect_link(match: re.Match[str]) -> str:
        return f"[[{replacements.get(match[1], match[1])}]]"

    result = {}
    for key, issue in issues.items():
        if issue.target is None:
            result[key] = issue
            continue
        page, separator, anchor = issue.target.partition("#")
        facts = issue.resolution_facts if key in challenged else tuple(
            replace_markers(LINK, fact, redirect_link) for fact in issue.resolution_facts
        )
        result[key] = replace(issue, target=replacements.get(page, page) + separator + anchor, resolution_facts=facts)
    return result


def _resolution_citations(issue: Issue) -> tuple[str, ...]:
    if issue.linked_citations:
        return issue.linked_citations
    recorded = {cid for line in issue.resolution_facts for cid in CITATION.findall(markup_view(line))}
    # 处置也可引用未抄入知识页的原文。回链使用当初选中的知识引用。
    return tuple(cid for cid in issue.resolution_citations if cid in recorded) or issue.resolution_citations


@dataclass(frozen=True)
class _ResolutionLocation:
    pages: tuple[str, ...]  # 在候选正文仍可定位的页面。
    citations: tuple[str, ...]  # 这些页面实际保留的选定证据。
    anchor_page: str | None = None  # 仍指向选定证据的旧锚点所在页。


def _resolution_locations(
    pages: Mapping[str, PageSnapshot], issues: Mapping[str, Issue],
    baseline: Mapping[str, PageSnapshot] | None = None,
) -> tuple[dict[str, _ResolutionLocation], tuple[str, ...]]:
    challenged = challenged_issues(issues)
    resolved = tuple(issue for issue in issues.values() if issue.outcome == "resolved" and issue.id not in challenged)
    if not resolved:
        return {}, ()
    bodies: dict[str, set[str]] = {}
    citations: dict[str, set[str]] = {}
    continuations: defaultdict[str, set[str]] = defaultdict(set)
    for key, page in pages.items():
        if page.info.category not in _BUSINESS:
            continue
        body, generated = _contents(page)
        bodies[key] = {fact_key(line) for line in body}
        citations[key] = {cid for line in body for cid in CITATION.findall(markup_view(line))}
        for adjacent in _continuation_links(generated):
            if adjacent in pages and pages[adjacent].info.category == page.info.category:
                continuations[key].add(adjacent)
                continuations[adjacent].add(key)
    if baseline:
        for origin, targets in observed_splits(baseline, pages).items():
            if origin in bodies:
                continuations[origin].update(targets & bodies.keys())
    for root, parts in _source_parts(pages).items():
        continuations[root].update(parts)
        for key in parts:
            continuations[key].add(root)

    def locations(issue: Issue) -> _ResolutionLocation | None:
        page_id, _, anchor = (issue.target or "").partition("#")
        if page_id not in bodies:
            return None
        family = [page_id]
        included = {page_id}
        for key in family:
            for related in sorted(continuations[key] - included):
                included.add(related)
                family.append(related)

        anchor_page, anchor_citations = next(
            ((key, tuple(CITATION.findall(markup_view(pages[key].lines[row - 1])))) for key in family
             if anchor and (row := _fact_line(pages[key], anchor)) is not None), (None, ()),
        )
        if not anchor and any(not any(fact_key(line) in bodies[key] for key in family) for line in issue.resolution_facts):
            return None
        known = _resolution_citations(issue)
        if not known and anchor_page:
            # 兼容只有锚点的早期处置。
            return _ResolutionLocation((anchor_page,), anchor_citations, anchor_page)
        found: dict[str, None] = {}
        active_citations: list[str] = []
        for cid in known:
            if anchor:
                # 旧格式有明确锚点，不能将已消失的锚点重绑到另一行。
                targets = [anchor_page] if anchor_page is not None and cid in anchor_citations else []
            elif issue.resolution_facts:
                saved = {fact_key(line) for line in issue.resolution_facts if cid in CITATION.findall(markup_view(line))}
                targets = [key for key in family if saved.intersection(bodies[key])]
            else:
                # 无历史行快照的旧版本只可按原处置登记的页号与引用回查。
                targets = [page_id] if cid in citations[page_id] else []
            if not targets:
                continue
            found.update(dict.fromkeys(targets))
            active_citations.append(cid)
        if not found:
            return None
        usable_anchor = anchor_page if set(active_citations) & set(anchor_citations) else None
        return _ResolutionLocation(tuple(found), tuple(active_citations), usable_anchor)

    located = {}
    missing = []
    for issue in resolved:
        if found := locations(issue):
            located[issue.id] = found
        else:
            missing.append(issue.id)
    return located, tuple(missing)


def unlocatable_resolutions(pages: Mapping[str, PageSnapshot], issues: Mapping[str, Issue],
                            baseline: Mapping[str, PageSnapshot] | None = None) -> tuple[str, ...]:
    """返回未能按已选引用或历史锚点定位、且仍标记已解决的疑问编号。"""
    return _resolution_locations(pages, issues, baseline)[1]


def issue_status(issue: Issue, selected: frozenset[str], challenged: tuple[str, ...] = (), *,
                 pending_selection: bool = False) -> tuple[str, str]:
    if challenged:
        return "未处理", "原结论已被质疑，关联疑问 " + "、".join(challenged)
    if issue.review_required:
        return "待复核", "知识页回链失效，保留原处置、原文依据和实际查读记录。"
    if issue.outcome == "resolved":
        return "已解决", issue.reason or "已补写可回查事实"
    if issue.outcome == "unresolvable":
        return "当前材料不足", issue.reason or "缺少可定位证据"
    if issue.stage == "analyzer":
        return "未处理", "核查新增，留待后续构建"
    if issue.id not in selected:
        return "未处理", "保留待解决，当前无查证结论" if pending_selection else "未进入集中解疑的处理范围"
    return "未处理", issue.reason or "本次集中解疑未完成处置"


def issue_summaries(issues: Mapping[str, Issue], selected: frozenset[str], *,
                    pending_selection: bool = False) -> tuple[str, ...]:
    challenged = challenged_issues(issues)
    return tuple(f"{status} · {issue.id} · {safe_label(issue.question)} · {safe_label(reason)}"
                 + (f" · [[{issue.target.partition('#')[0]}]]" if issue.target is not None and status == "已解决" else "")
                 for issue in issues.values()
                 for status, reason in (issue_status(issue, selected, challenged.get(issue.id, ()),
                                                     pending_selection=pending_selection),))


def question_read_info(key: str, source_name: str) -> PageInfo:
    match = QUESTION_READ_PAGE.fullmatch(key)
    if match is None:
        raise RuntimeFailure("INVALID_RESULT")
    _, issue_id, number = match.groups()
    title = f"构建疑问 · {safe_label(source_name)} · 疑问 {issue_id} 续页 {number}"
    return PageInfo(key, "open_questions", title)


def _question_read_parts(payload: bytes) -> list[str]:
    parts: list[str] = []
    start = 0
    while start < len(payload):
        end = min(start + _PAGE_BODY_TARGET, len(payload))
        if end < len(payload):
            newline = payload.rfind(b"\n", start + _PAGE_BODY_TARGET // 2, end)
            if newline != -1:
                end = newline + 1
            else:
                # 只有同一题的长行才按字符分段。生成的证据和链接之间有空格。
                space = payload.rfind(b" ", max(start, end - 256), end)
                if space != -1:
                    end = space + 1
                else:
                    while payload[end] & 0xC0 == 0x80:
                        end -= 1
        parts.append(payload[start:end].decode("utf-8"))
        start = end
    return parts


def _question_read_pages(
    issue: Issue, lines: Sequence[str], parent: str, source_name: str,
) -> tuple[tuple[str, ...], tuple[PageSnapshot, ...]]:
    payload = "\n".join(lines).encode("utf-8")
    parts = _question_read_parts(payload)
    keys = [f"questions-read-{issue.doc_id}-{issue.id}-{index}" for index in range(1, len(parts) + 1)]
    pages: list[PageSnapshot] = []
    for index, (key, body) in enumerate(zip(keys, parts, strict=True)):
        links = [f"- 返回疑问分册：[[{parent}]]"]
        if index:
            links.append(f"- 上一段：[[{keys[index - 1]}]]")
        if index + 1 < len(keys):
            links.append(f"- 下一段：[[{keys[index + 1]}]]")
        pages.append(_page(question_read_info(key, source_name),
                           ("", f"- 疑问编号：{issue.id}", *links, QUESTION_READ_BODY, *body.split("\n")), issue.doc_id))
    entry = ("", f"## 疑问 {issue.id}", f"- 疑问编号：{issue.id}",
             f"- 查看完整疑问：[[{keys[0]}]] <!-- 正文摘要：{digest(payload)} -->")
    return entry, tuple(pages)


def _issue_pages(
    pages: Mapping[str, PageSnapshot], issues: Mapping[str, Issue], selected: frozenset[str],
    source_names: Mapping[str, str], located: Mapping[str, _ResolutionLocation],
    *, public: bool = False, question_details: bool = True,
) -> tuple[PageSnapshot, ...]:
    grouped: defaultdict[str, list[Issue]] = defaultdict(list)
    challenged = challenged_issues(issues)
    for issue in issues.values():
        grouped[issue.question_part or issue.doc_id].append(issue)
    issue_pages: list[PageSnapshot] = []
    for part, group in grouped.items():
        doc_id = group[0].doc_id
        suffix = f" · {part[len(doc_id)+1:]}" if part != doc_id else ""
        info = PageInfo(f"questions-{part}", "open_questions", f"构建疑问 · {safe_label(source_names[doc_id])}{suffix}")
        lines: list[str] = []
        starts: list[int] = []
        for issue in group:
            starts.append(len(lines))
            status, reason = issue_status(issue, selected, challenged.get(issue.id, ()))
            discovery = "提取" if issue.stage == "extractor" else "核查"
            lines.extend((
                "", f"## {safe_label(issue.question)}", f"- 疑问编号：{issue.id}",
                f"- 发现于{discovery}，资料 {doc_id}，批次 {issue.batch_id}，片段 {issue.fragment_id}。",
                f"- 待核事项或待补材料：{safe_label(issue.needed)}",
                f"- 发现证据：{_citation_list(issue.citations) or '登记时未取得可引用证据'}",
                f"- {status}：{safe_label(reason)}",
            ))
            if public and issue.outcome == "unresolvable" and issue.resolution_citations:
                lines.append(f"- 查证依据：{_citation_list(issue.resolution_citations)}")
            if issue.resolution_trace:
                lines.append(f"- 处置时实际回查：{safe_label(issue.resolution_trace)}。")
            if issue.resolution_calls and not public:
                lines.append("- 处置采用的上游调用编号：" + "、".join(map(safe_label, issue.resolution_calls)))
            if issue.related_issue is not None:
                lines.append(f"- 核查反证关联疑问：{issue.related_issue}")
            if issue.resolution_needed is not None:
                lines.append(f"- 处置后仍待补齐：{safe_label(issue.resolution_needed)}")
            if issue.target is not None and (issue.outcome == "resolved" or issue.id in challenged):
                page_id, _, anchor = issue.target.partition("#")
                historical = _citation_list(issue.resolution_citations)
                if issue.review_required and issue.id not in challenged:
                    lines.append(f"- 原处置（历史）：{safe_label(issue.reason or '')}")
                    lines.append(f"- 原知识页回链（失效）：{safe_label(issue.target)}")
                    lines.append(f"- 原处置证据（历史）：{historical}")
                    continue
                if page_id not in pages:
                    raise RuntimeFailure("INVALID_RESULT")
                if issue.id in challenged:
                    lines.append(f"- 原处置回链（历史）：[[{page_id}]] {historical}".rstrip())
                elif location := located.get(issue.id):
                    links = []
                    for target in location.pages:
                        link = f"[[{target}]]"
                        if target == location.anchor_page:
                            page = pages[target]
                            path = path_for(page.info, page.source_doc_id).as_posix()
                            link += f" [定位事实](../{path}#{anchor})"
                        links.append(link)
                    lines.append(f"- 处置依据定位：{' '.join(links)} {_citation_list(location.citations)}")
                    if set(issue.resolution_citations) - set(location.citations):
                        lines.append(f"- 原处置证据（历史）：{historical}")
                else:
                    lines.append(f"- 原处置回链：[[{page_id}]] {historical}".rstrip())
        entry = _page(info, lines, doc_id)
        if not public or not question_details or len(snapshot_bytes(entry)) <= _MAX_PAGE_BYTES:
            issue_pages.append(entry)
            continue
        catalog: list[str] = []
        details: list[PageSnapshot] = []
        ends = (*starts[1:], len(lines))
        for issue, start, end in zip(group, starts, ends, strict=True):
            section = lines[start:end]
            if len(snapshot_bytes(_page(info, section, doc_id))) <= _MAX_PAGE_BYTES:
                catalog.extend(section)
                continue
            teaser, pages_for_issue = _question_read_pages(issue, section, info.id, source_names[doc_id])
            catalog.extend(teaser)
            details.extend(pages_for_issue)
        issue_pages.extend((_page(info, catalog, doc_id), *details))
    return tuple(issue_pages)


def _link_line(ids: Sequence[str]) -> str:
    return "- " + "、".join(f"[[{key}]]" for key in ids)


def _navigation(title: str, ids: Sequence[str], pages: Mapping[str, PageSnapshot]) -> tuple[str, ...]:
    if not ids:
        return ()
    entries = [f"{safe_label(pages[key].info.title)} [[{key}]]" for key in ids]
    return ("", f"## {title}", *("- " + "、".join(entries[i:i + 3]) for i in range(0, len(entries), 3)))


def _continuation_links(generated: Sequence[str]) -> tuple[str, ...]:
    hidden = links_for(tuple(marker[1] for line in generated if (marker := _CONTINUATION_META.fullmatch(line))))
    visible: tuple[str, ...] = ()
    if "## 连续阅读" in generated:
        start = generated.index("## 连续阅读") + 1
        end = next((i for i in range(start, len(generated)) if generated[i].startswith("## ")), len(generated))
        visible = links_for(generated[start:end])
    return tuple(dict.fromkeys((*visible, *hidden)))


def _source_parts(pages: Mapping[str, PageSnapshot]) -> dict[str, tuple[str, ...]]:
    groups: defaultdict[tuple[str, str, str], list[tuple[int, str]]] = defaultdict(list)
    for key, page in pages.items():
        if page.info.category not in _BUSINESS or page.source_doc_id is None:
            continue
        part = _PAGE_PART.fullmatch(key)
        stem, ordinal = (part[1], int(part[2])) if part else (key, 0)
        groups[stem, page.info.category, page.source_doc_id].append((ordinal, key))
    # 单一资料若没有裸根，由已登记的首段提供入口。不同来源、分类或前缀绝不拼接。
    result = {}
    for group in groups.values():
        if len(group) > 1:
            first, *rest = sorted(group)
            result[first[1]] = tuple(key for _, key in rest)
    return result


def _index_view(
    page: PageSnapshot, categories: Mapping[str, list[PageInfo]], aliases: Mapping[str, list[PageInfo]],
) -> PageSnapshot:
    front = ("", "## 按问题进入", "- 查阅方式见 [[SKILL]]；风险及其依据见 [[escalations]]。")
    catalog: list[str] = []
    for category in _CATALOG:
        if readable := categories.get(category):
            catalog.extend(("", f"## {CATEGORIES[category]}"))
            catalog.extend(f"- {safe_label(info.title)} [[{info.id}]]" for info in readable)
    ambiguous = {name: entries for name, found in aliases.items() if len(entries := tuple(dict.fromkeys(found))) > 1}
    if ambiguous:
        catalog.extend(("", "## 同名和别名消歧"))
        catalog.extend(f"- {safe_label(name)}：" + "、".join(f"{safe_label(item.title)} [[{item.id}]]" for item in entries)
                       for name, entries in ambiguous.items())
    body = _body(page)
    if next((line for line in body if line.strip()), "") == "## 从哪里开始":
        # 读者按官方指令先读开头。手写地图必须位于自动目录和辅助导航之前。
        return _page(page.info, (*body, *_generated(front), *_generated(catalog)))
    return _page(page.info, (*_generated(front), *body, *_generated(catalog)))


def legacy_render_pages(
    pages: Mapping[str, PageSnapshot], issues: Mapping[str, Issue], selected: frozenset[str],
    source_names: Mapping[str, str], *, organized: bool = False,
) -> dict[str, PageSnapshot]:
    output: dict[str, PageSnapshot] = {}
    continuations: dict[str, tuple[str, ...]] = {}
    for key, page in pages.items():
        if page.info.category == "open_questions":
            continue
        original, generated = _contents(page)
        output[key] = _page(page.info, original, page.source_doc_id)
        if page.info.category in _BUSINESS and (targets := _continuation_links(generated)):
            continuations[key] = targets
    located, missing = _resolution_locations(pages, issues) if organized else ({}, ())
    if any(not issues[key].review_required or not issues[key].resolution_trace or not issues[key].resolution_calls
           or not issues[key].resolution_citations for key in missing):
        raise RuntimeFailure("INVALID_RESULT")
    output.update((page.info.id, page) for page in _issue_pages(output, issues, selected, source_names, located))
    categories: defaultdict[str, list[PageInfo]] = defaultdict(list)
    aliases: defaultdict[str, list[PageInfo]] = defaultdict(list)
    inbound: defaultdict[str, list[str]] = defaultdict(list)
    for page in output.values():
        if page.info.category in _CATALOG:
            categories[page.info.category].append(page.info)
        if page.info.category in ("metrics", "relations"):
            for target in links_for(page.lines):
                if target != page.info.id:
                    inbound[target].append(page.info.id)
        if page.info.category == "entities":
            for alias in dict.fromkeys((page.info.title, *page.info.aliases)):
                aliases[alias.casefold()].append(page.info)

    output["_index"] = _index_view(output["_index"], categories, aliases)
    guide = ("", "## 查阅本版本", "- 从 [[_index]] 进入知识节点，通过双重方括号跳到关联页。",
             "- 事实行的证据编号可回查本版资料。历史值按期间核对，估计与披露口径分别阅读。",
             "- 冲突、替代和缺证请查看标注。重要事实应复核原文，资料可能仍有未发现的矛盾。")
    guide_body = _body(output["skill"])
    output["skill"] = _page(output["skill"].info, (*_generated(guide), *guide_body))

    for root, parts in _source_parts(output).items():
        continuations[root] = tuple(dict.fromkeys((*continuations.get(root, ()), *parts)))
        for key in parts:
            continuations[key] = tuple(dict.fromkeys((*continuations.get(key, ()), root)))
    for category in _BUSINESS:
        for info in categories[category]:
            page = output[info.id]
            body = _body(page)
            linked = {*links_for(body), info.id}
            retained = [key for key in continuations.get(info.id, ()) if key in output and key != info.id]
            split = [key for key in retained if key not in linked]
            muted = " ".join(f"[[{key}]]" for key in retained if key in linked)
            linked.update(split)
            related = [key for key in inbound[info.id] if key not in linked] if organized else []
            navigation = (*_navigation("连续阅读", split, output),
                          *_navigation("按来源回查指标与关系", related, output))
            if muted:
                # 正文已有同一链接时省去重复入口，保留程序确认过的续页关系。
                navigation = (f"<!-- 连续阅读页号：{muted} -->", *navigation)
            output[info.id] = _page(info, (*body, *_generated(navigation)), page.source_doc_id)
    return output


def render_pages(
    pages: Mapping[str, PageSnapshot], issues: Mapping[str, Issue], selected: frozenset[str],
    source_names: Mapping[str, str], *, organized: bool = False,
    baseline: Mapping[str, PageSnapshot] | None = None, question_details: bool = True,
    inherited: frozenset[str] = frozenset(),
) -> dict[str, PageSnapshot]:
    """保留模型文件，只从结构化处置生成疑问视图。内部调用编号留在构建档案。"""
    output = {key: page for key, page in pages.items() if page.info.category != "open_questions"}
    located, missing = _resolution_locations(pages, issues, baseline) if organized else ({}, ())
    if any(not issues[key].review_required or not issues[key].resolution_citations
           or key not in inherited and not (issues[key].resolution_trace and issues[key].resolution_calls)
           for key in missing):
        raise RuntimeFailure("INVALID_RESULT")
    for item in _issue_pages(output, issues, selected, source_names, located, public=True,
                             question_details=question_details):
        if item.info.id in output:
            raise RuntimeFailure("INVALID_RESULT")
        prior = pages.get(item.info.id)
        if prior is not None and prior.info.file_name is not None:
            item = replace(item, info=replace(item.info, file_name=prior.info.file_name))
        output[item.info.id] = item
    return output


def observed_splits(
    before: Mapping[str, PageSnapshot], after: Mapping[str, PageSnapshot],
) -> dict[str, set[str]]:
    """只登记整理时从仍存在的旧页移到新页的完整有据事实，不用文件名猜拆分。"""
    destinations: defaultdict[str, set[str]] = defaultdict(set)
    for key in after.keys() - before.keys():
        page = after[key]
        if page.info.category in (*_BUSINESS, "risks"):
            for proof in page.evidence:
                destinations[fact_key(page.lines[proof.span.start - 1])].add(key)
    result: defaultdict[str, set[str]] = defaultdict(set)
    for key in before.keys() & after.keys():
        origin, current = before[key], after[key]
        if origin.info.category not in (*_BUSINESS, "risks"):
            continue
        remaining = {fact_key(line) for line in current.lines}
        for proof in origin.evidence:
            fact = fact_key(origin.lines[proof.span.start - 1])
            if fact not in remaining and len(destinations.get(fact, ())) == 1:
                for other in destinations[fact]:
                    result[key].add(other)
                    result[other].add(key)
    for key in after.keys() - before.keys():
        page = after[key]
        if page.info.category == "open_questions" and page.source_doc_id:
            root = f"questions-{page.source_doc_id}"
            if root in before and root in after:
                result[root].add(key)
                result[key].add(root)
    return dict(result)


def pending_links(pages: Mapping[str, PageSnapshot], *, stable_link_ids: bool = False) -> tuple[tuple[str, str], ...]:
    """返回实际缺少目标页的（来源页编号，目标裸名），保持正文不变。"""
    names = {path_for(page.info, page.source_doc_id).stem for page in pages.values()} if stable_link_ids else set()
    return tuple((key, name) for key, page in pages.items() if page.info.category != "schema" for name in links_for(page.lines)
                 if link_page_id(name) not in pages and name not in names and is_deferred_link_name(name))


def manifest(
    pages: Mapping[str, PageSnapshot], run_id: str, evidence_docs: Mapping[str, str],
    splits: Mapping[str, set[str]] | None = None, *, model_catalog: bool = False, stable_link_ids: bool = False,
    inherited_links: Mapping[str, tuple[str, ...]] | None = None,
) -> bytes:
    files: defaultdict[str, set[str]] = defaultdict(set)
    if stable_link_ids:
        for page in pages.values():
            files[path_for(page.info, page.source_doc_id).stem].add(page.info.id)

    def target_id(name: str, previous: tuple[str, ...]) -> str:
        key = link_page_id(name)
        if key in pages or name not in files:
            return key
        matches = files[name]
        inherited = matches.intersection(previous)
        if len(inherited or matches) != 1:
            raise RuntimeFailure("INVALID_RESULT")
        return next(iter(inherited or matches))

    entries: list[dict[str, object]] = []
    paths: set[Path] = set()
    for key, page in pages.items():
        if key != page.info.id or not IDENTIFIER.fullmatch(key):
            raise RuntimeFailure("INVALID_RESULT")
        if (model_catalog or page.info.category in _BUSINESS) and len(snapshot_bytes(page)) > _MAX_PAGE_BYTES:
            raise RuntimeFailure("INVALID_RESULT")
        path = path_for(page.info, page.source_doc_id)
        schema_page = page.info.category == "schema"
        if path in paths or page.evidence != (() if schema_page else references(page.lines)):
            raise RuntimeFailure("INVALID_RESULT")
        paths.add(path)
        previous = (inherited_links or {}).get(key, ())
        targets = {} if schema_page else dict.fromkeys(target_id(name, previous) for name in links_for(page.lines))
        if any(target not in pages and not is_deferred_link_name(target) for target in targets):
            raise RuntimeFailure("INVALID_RESULT")
        links = [target for target in targets if target in pages]
        if any(evidence.id not in evidence_docs for evidence in page.evidence):
            raise RuntimeFailure("INVALID_RESULT")
        entries.append({
            "page_id": key, "title": page.info.title, "category": CATEGORIES[page.info.category],
            "description": page.info.description, "split_pages": sorted((splits or {}).get(key, ())),
            "aliases": list(page.info.aliases), "path": (Path("wiki") / path).as_posix(),
            "source_doc_id": page.source_doc_id, "links": links,
            "evidence": [{"cid": entry.id, "start": entry.span.start, "end": entry.span.end} for entry in page.evidence],
        })
    data = {"run_id": run_id, "url_marker_version": 2, "pages": entries}
    if model_catalog:
        data["layout_version"] = 21
    if stable_link_ids:
        data["stable_link_ids"] = True
    return (json.dumps(data, ensure_ascii=False, indent=2) + "\n").encode("utf-8")
