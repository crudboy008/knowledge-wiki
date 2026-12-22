"""在内存候选上应用一项人工页面操作，保持同版的页面身份及引证。"""

import re
from collections.abc import Mapping
from pathlib import PurePosixPath

from ..domain.materials import BuildError
from ..domain.page_names import WIKI_MARKER, is_deferred_link_name, markup_view, replace_markers
from ..domain.wiki_layout import catalog_entries
from ..infrastructure.page_manifest import PageEntry, PageEvidence, PageManifest, _CITATION, _DISPLAY_HEADER
from ..runtime.markdown_edit import PageTextError, frontmatter, page_title

_Page = tuple[PageEntry, str]
_INDEX = "wiki/_index.md"
_SCHEMA = "wiki/_schema.md"
_FIXED = frozenset({_INDEX, _SCHEMA, "wiki/SKILL.md", "wiki/escalations.md"})
_NAME = re.compile(r"[A-Za-z0-9_-]{1,128}")
_DEVICE = re.compile(r"(?:con|prn|aux|nul|com[0-9]|lpt[0-9])", re.IGNORECASE)


def _path_for(entry: PageEntry, name: str) -> str:
    stem = name.strip()
    if stem.lower().endswith(".md"):
        stem = stem[:-3]
    if _NAME.fullmatch(stem) is None or _DEVICE.fullmatch(stem):
        raise BuildError(422, "INVALID_INPUT", "文件名只能使用字母、数字、下划线或连字符。", ("name",))
    path = PurePosixPath(entry.path)
    renamed = path.with_name(f"{stem}.md").as_posix()
    if path.parent == PurePosixPath("wiki") and renamed != entry.path:
        raise BuildError(422, "INVALID_INPUT", "此固定知识页面不能改名。", ("name",))
    return renamed


def _resolve(
    name: str, prefix: str, entry: PageEntry, allowed: Mapping[str, PageEntry], *, stable_link_ids: bool,
) -> str | None:
    if stable_link_ids and name in allowed:
        return name
    candidates = [page for page in allowed.values() if PurePosixPath(page.path).stem == name]
    if not candidates and name in allowed:
        return name
    if len(candidates) > 1:
        categorized = [page for page in candidates if page.category in prefix]
        if categorized:
            candidates = categorized
        if len(candidates) > 1 and entry.source_doc_id:
            candidates = [page for page in candidates if page.source_doc_id == entry.source_doc_id]
    if len(candidates) > 1:
        raise BuildError(422, "INVALID_INPUT", "页面链接不能唯一定位，请使用稳定页面编号。", ("content",))
    return candidates[0].page_id if candidates else None


def _rewrite_links(
    entry: PageEntry, body: str, old_entries: Mapping[str, PageEntry], new_entries: Mapping[str, PageEntry],
    *, stable_link_ids: bool, edited: bool = False, restored: bool = False,
) -> tuple[tuple[str, ...], str]:
    if entry.path == _SCHEMA:
        return entry.links, body
    header = _DISPLAY_HEADER.match(body)
    offset = header.end() if header else 0
    old_targets = old_entries if edited else {key: old_entries[key] for key in entry.links if key in old_entries}
    new_targets = new_entries if edited else {key: new_entries[key] for key in old_targets if key in new_entries}
    visible_names = set(new_entries) | {PurePosixPath(page.path).stem for page in new_entries.values()}
    links: dict[str, None] = {}
    lines: list[str] = []
    for line in body[offset:].splitlines(keepends=True):
        removed: list[str] = []

        def rewrite(match: re.Match[str]) -> str:
            name = match[1]
            if not name:
                raise BuildError(422, "INVALID_INPUT", "正文含有无效的知识页链接。", ("content",))
            key = _resolve(name, line[:match.start()], entry, old_targets, stable_link_ids=stable_link_ids)
            if key is None:
                if restored and name in entry.links:
                    raise BuildError(409, "PAGE_LINK_UNAVAILABLE", "所选旧稿的关联页面不可用。")
                if not is_deferred_link_name(name):
                    raise BuildError(422, "INVALID_INPUT", "正文含有无效的知识页链接。", ("content",))
                # 原来未登记的待补链接不会因同名页面占用而自动跳转。
                return f"{name}（待补知识页）" if name in visible_names else match[0]
            if key not in new_entries:
                if restored:
                    raise BuildError(409, "PAGE_LINK_UNAVAILABLE", "所选旧稿的关联页面不可用。")
                removed.append(name)
                return f"{name}（已删除知识页）"
            links[key] = None
            if name == key:
                return match[0]
            if entry.path != _INDEX and name not in new_targets:
                same_stem = [page.page_id for page in new_targets.values() if PurePosixPath(page.path).stem == name]
                if same_stem == [key]:
                    return match[0]
            return f"[[{key}]]"

        updated = replace_markers(WIKI_MARKER, line, rewrite)
        if (entry.path == _INDEX and len(removed) == 1 and len(WIKI_MARKER.findall(markup_view(line))) == 1
                and catalog_entries([line])):
            continue
        lines.append(updated)

    if restored and links.keys() != set(entry.links):
        raise BuildError(409, "PAGE_LINK_UNAVAILABLE", "所选旧稿的关联页面不可用。")
    return tuple(links), body[:offset] + "".join(lines)


def _retire_issue_link(text: str, page_id: str) -> str:
    """沿用整理者的失效回链格式，不让后续追加把旧处置当成仍然可定位。"""
    sections = re.split(r"(?m)(?=^## )", text)
    for index, section in enumerate(sections):
        if not section.startswith("## ") or "\n- 疑问编号：" not in section:
            continue
        target = re.search(r"(?m)^- (?:处置依据定位|原处置回链)：([^\r\n]*)", section)
        reason = re.search(r"(?m)^- 已解决：([^\r\n]*)", section)
        if not target or not reason or f"[[{page_id}]]" not in target[1]:
            continue
        prior = "- 原处置（历史）：" + reason[1]
        anchor = re.search(r"\[定位事实\]\([^)]*#([^)]*)\)", target[1])
        address = page_id + ("#" + anchor[1] if anchor else "")
        proof = " ".join(f"[{cid}]" for cid in dict.fromkeys(_CITATION.findall(target[1])))
        replacement = f"{prior}\n- 原知识页回链（失效）：{address}"
        if "- 原处置证据（历史）：" not in section:
            replacement += f"\n- 原处置证据（历史）：{proof}"
        section = section.replace(target[0], replacement, 1)
        sections[index] = section.replace(reason[0], "- 待复核：知识页回链失效，保留原处置、原文依据和实际查读记录。", 1)
    return "".join(sections)


def _evidence(body: str) -> tuple[PageEvidence, ...]:
    header = _DISPLAY_HEADER.match(body)
    first = len(header[0].splitlines()) if header else 0
    return tuple(PageEvidence(cid=cid, start=index, end=index)
                 for index, line in enumerate(body.splitlines()[first:], first + 1)
                 for cid in dict.fromkeys(_CITATION.findall(markup_view(line))))


def apply_edit(
    pages: dict[str, _Page], page_id: str, action: str, *, content: str | None = None, name: str | None = None,
    restore: _Page | None = None, restore_manifest: PageManifest | None = None, stable_link_ids: bool = False,
) -> dict[str, _Page]:
    """返回独立候选页面集。外层核对来源、预期修订及版本后才写入。"""
    if action not in ("edit", "rename", "delete", "restore"):
        raise BuildError(422, "INVALID_INPUT", "页面维护动作无效。", ("action",))
    current = pages.get(page_id)
    if action == "restore":
        if restore is None or restore[0].page_id != page_id or not restore[1].strip():
            raise BuildError(404, "NOT_FOUND", "所选页面修订的完整正文不可用。")
        entry, body = restore
        if current is not None:
            entry = entry.model_copy(update={"path": current[0].path})
    elif current is not None:
        entry, body = current
    else:
        raise BuildError(404, "NOT_FOUND", "此版本没有该页面。")

    if entry.path == _SCHEMA or (entry.path in _FIXED and action in ("delete", "rename")):
        raise BuildError(422, "INVALID_INPUT", "此固定知识页面不能执行所选操作。", ("action",))
    if action == "rename" or (action == "restore" and name is not None):
        if not name:
            raise BuildError(422, "INVALID_INPUT", "请输入新的知识页文件名。", ("name",))
        entry = entry.model_copy(update={"path": _path_for(entry, name)})
    if action in ("rename", "restore") and any(
        key != page_id and other.path.casefold() == entry.path.casefold() for key, (other, _) in pages.items()
    ):
        raise BuildError(409, "PAGE_PATH_CONFLICT", "目标文件名已被另一张知识页使用。", ("name",))
    if action == "edit":
        if content is None or not content.strip():
            raise BuildError(422, "INVALID_INPUT", "知识页正文不能为空。", ("content",))
        try:
            content.encode("utf-8")
        except UnicodeEncodeError:
            raise BuildError(422, "INVALID_INPUT", "知识页正文含有无效字符。", ("content",)) from None
        header = _DISPLAY_HEADER.match(content)
        visible = content[header.end():] if header else content
        if not visible.strip():
            raise BuildError(422, "INVALID_INPUT", "知识页正文不能为空。", ("content",))
        try:
            metadata = frontmatter(content.lstrip("\ufeff").splitlines(), page_id)
        except PageTextError as error:
            raise BuildError(422, "INVALID_INPUT", error.detail, ("content",)) from None
        updates: dict[str, object] = {"title": page_title(visible.splitlines(), entry.title)}
        if header:
            updates["description"] = metadata.get("description")
            updates["aliases"] = tuple(dict.fromkeys(metadata.get("aliases", ())))
        entry = entry.model_copy(update=updates)
        body = content

    candidates = dict(pages)
    if action == "delete":
        del candidates[page_id]
    else:
        candidates[page_id] = (entry, body)
    old_entries = {key: page for key, (page, _) in pages.items()}
    new_entries = {key: page for key, (page, _) in candidates.items()}
    for key, (candidate, text) in candidates.items():
        changed_body = key == page_id and action == "edit"
        restored = key == page_id and action == "restore"
        basis = new_entries if changed_body else old_entries
        source_stable_ids = stable_link_ids
        if restored:
            assert restore is not None
            if restore_manifest is not None:
                basis = {entry.page_id: entry for entry in restore_manifest.pages}
                source_stable_ids = restore_manifest.stable_link_ids
            else:
                basis = {**old_entries, page_id: restore[0]}
        original = text
        if action == "delete" and candidate.category == "构建疑问" and page_id in candidate.links:
            text = _retire_issue_link(text, page_id)
        links, updated = _rewrite_links(candidate, text, basis, new_entries, stable_link_ids=source_stable_ids,
                                        edited=changed_body, restored=restored)
        if action == "restore" and current is None and candidate.path == _INDEX and page_id not in links:
            purpose = re.sub(r"[\r\n\[\]]+", " ", entry.description or entry.title).strip()
            separator = "" if updated.endswith(("\r", "\n")) else "\n"
            line = f"- [[{page_id}]] — {purpose}\n"
            if page_id not in catalog_entries((updated + separator + line).splitlines()):
                separator += "\n## 恢复的知识页\n"
            updated = updated + separator + line
            links = (*links, page_id)
        splits = tuple(split for split in candidate.split_pages if split in new_entries)
        evidence = _evidence(updated) if changed_body or original != text or len(updated.splitlines()) != len(text.splitlines()) else candidate.evidence
        if (links, splits, evidence) != (candidate.links, candidate.split_pages, candidate.evidence):
            candidate = candidate.model_copy(update={"links": links, "split_pages": splits, "evidence": evidence})
        candidates[key] = candidate, updated
    return candidates
