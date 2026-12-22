"""复核待发布包与当前任务同源，供发布事务和已发布目录查询共用。"""

import json
import re
from bisect import bisect_left, bisect_right
from collections.abc import Mapping
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from ..application.build_ports import ReleaseEvidence
from ..domain.materials import UncheckedRange, digest
from ..domain.page_names import WIKI_MARKER, is_deferred_link_name, markup_view, replace_markers
from ..domain.wiki_layout import QUESTION_READ_BODY, QUESTION_READ_ENTRY, QUESTION_READ_PAGE, catalog_entries
from ..domain.plan import validate_plan
from .material_files import SourceManifest, read_verified
from .append_base import DerivedBase

_SYSTEM = frozenset({"wiki/_schema.md", "wiki/_index.md", "wiki/SKILL.md", "wiki/escalations.md"})
_CONTENT = re.compile(r"wiki/(entities|metrics|relations|open_questions)/[a-zA-Z0-9_-]+\.md")
_RISK_SECTION = re.compile(r"wiki/(escalations-section-[a-z0-9]+(?:-[a-z0-9]+)*)\.md")
# 双方括号只指知识节点。即使节点名形似证据编号，也不能用于证明事实。
_CITATION = re.compile(r"(?<!\[)\[(d[0-9]+-c[0-9]+)\](?![\](])")
_LINK = re.compile(r"\[\[([^\[\]\n]+)\]\]")
_DISPLAY_HEADER = re.compile(r"\A\uFEFF?---[ \t]*(\r?\n)(?:[^\n]*\n)*?---[ \t]*(?:\r?\n|\Z)")
Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]


class _Entry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class PageEvidence(_Entry):
    cid: Identifier  # 本版本原文证据编号。
    start: int  # 页内事实起行，含首行，从一开始。
    end: int  # 页内事实末行，含尾行。


class PageEntry(_Entry):
    page_id: Identifier  # 稳定节点编号。
    title: str  # 展示标题，不能为空。
    category: str  # 中文分类。
    aliases: tuple[str, ...]  # 核验过的别名。
    path: str  # 相对版本目录的本地知识文件名。
    source_doc_id: Identifier | None  # 按来源记录的资料编号，共享实体为空。
    links: tuple[Identifier, ...]  # 页内可访问的其他节点。
    evidence: tuple[PageEvidence, ...]  # 实际写入页内的各处证据定位。
    description: str | None = None  # 新清单从模型页首保留用途，旧版允许缺失。
    split_pages: tuple[Identifier, ...] = ()  # 仅用于观察的拆分关系，不作为正文链接。


class PageManifest(_Entry):
    run_id: Identifier  # 清单绑定的唯一版本。
    pages: tuple[PageEntry, ...]  # 本版知识文件白名单。
    layout_version: Annotated[int, Field(ge=21, le=21)] | None = None  # 模型编写目录，旧档不含此项。
    stable_link_ids: bool = False  # 人工改名后正文可引用稳定编号。
    url_marker_version: Annotated[int, Field(ge=2, le=2)] | None = None  # 网址标记版本。旧档没有此字段。


class _AppendReport(_Entry):
    base_run_id: Identifier
    inherited_doc_ids: tuple[Identifier, ...]
    new_doc_ids: tuple[Identifier, ...]
    inherited_unchecked: tuple[UncheckedRange, ...]
    organizer_available_pages: tuple[Identifier, ...]
    organizer_read_pages: tuple[Identifier, ...]
    organizer_written_pages: tuple[Identifier, ...]


class _WithdrawalReport(_Entry):
    inherited_unchecked: tuple[UncheckedRange, ...]


class _Report(_Entry):
    expected: int  # 全部正文片段数。
    covered: int  # 已完整提取与核查的不同片段数。
    failures: list[str]  # 尚未解决的执行错误。
    issues: list[str]  # 业务疑问及处置摘要。
    checks: list[str]  # 实际执行的检查。
    append: _AppendReport | None = None
    withdrawal: _WithdrawalReport | None = None
    unchecked: list[UncheckedRange] = Field(default_factory=list)  # 旧报告无此字段，表示无部分核查发布。


def _marker_positions_differ(body: str, page: PageEntry, *, display_only: bool = False) -> bool:
    current, legacy = markup_view(body), markup_view(body, legacy=True)
    if current == legacy:
        return False
    registered = {item.cid for item in page.evidence}

    def positions(view: str) -> tuple[tuple[int, int], ...]:
        # 比对字符区间，避免同一行同一证据编号的多处出现被合并。
        links = tuple(match.span() for match in _LINK.finditer(view)
                      if not display_only or _LINK.fullmatch(markup_view(match[0], legacy=True)) is not None)
        citations = tuple(match.span() for match in _CITATION.finditer(view)
                          if not display_only or match[1] in registered)
        return (*links, *citations)

    return positions(current) != positions(legacy)


class PageNames:
    """同一已核验版的页面编号与裸名索引，供本次读取或发布复用。"""

    def __init__(self, manifest: PageManifest) -> None:
        self.by_id = {item.page_id: item for item in manifest.pages}  # 正文也兼容直接引用历史页面编号。
        self.by_stem: dict[str, list[PageEntry]] = {}  # 同一裸名可能对应不同分类或资料。
        for item in manifest.pages:
            self.by_stem.setdefault(Path(item.path).stem, []).append(item)


def delivery_text(
    body: str, page: PageEntry, manifest: PageManifest, *, strict: bool = False, names: PageNames | None = None,
) -> str:
    """仅解析本页登记的同版链接，裸名有歧义时按本行分类及来源缩小范围。"""
    if page.path == "wiki/_schema.md":
        # 规范的代码示例不是运行中的知识链接。固定规范由系统创建，候选工具无写权限。
        return body
    if names is None:
        names = PageNames(manifest)
    return _delivery_text(body, page, manifest, strict, names)


def _delivery_text(body: str, page: PageEntry, manifest: PageManifest, strict: bool, names: PageNames) -> str:
    allowed = set(page.links)
    resolved: set[str] = set()

    def resolve(match: re.Match[str]) -> str:
        name = match.group(1)
        if not name:
            raise ValueError("知识页裸名链接缺失、越界或不能唯一解析。")
        if manifest.stable_link_ids and name in allowed and name in names.by_id:
            resolved.add(name)
            return "[[" + quote(name, safe="") + "]]"
        candidates = [item for item in names.by_stem.get(name, ()) if item.page_id in allowed]
        if not candidates and name in allowed and name in names.by_id:
            candidates = [names.by_id[name]]  # 兼容旧版按页编号存储的正文。
        if len(candidates) > 1:
            prefix = body[body.rfind("\n", 0, match.start()) + 1:match.start()]
            by_category = [item for item in candidates if item.category in prefix]
            if by_category:
                candidates = by_category
            if len(candidates) > 1 and page.source_doc_id:
                candidates = [item for item in candidates if item.source_doc_id == page.source_doc_id]
        if not candidates and name not in names.by_id and name not in names.by_stem and is_deferred_link_name(name):
            return f"{name}（待补知识页）"
        if len(candidates) != 1:
            if strict:
                raise ValueError("知识页裸名链接缺失、越界或不能唯一解析。")
            if _LINK.fullmatch(markup_view(match[0], legacy=True)) is None:
                return match[0]  # 按旧语法属于字面文本时，保留原样。
            return name  # 不向旧版客户端交付可误跳转的链接。
        destination = candidates[0].page_id
        resolved.add(destination)
        return "[[" + quote(destination, safe="") + "]]"

    legacy = (
        not strict and manifest.url_marker_version is None and _marker_positions_differ(body, page, display_only=True)
    )
    header_match = _DISPLAY_HEADER.match(body) if manifest.layout_version == 21 else None
    offset = header_match.end() if header_match else 0
    delivered = body[:offset] + replace_markers(WIKI_MARKER if strict else _LINK, body[offset:], resolve, legacy=legacy)
    if strict and (resolved != set(page.links) or len(page.links) != len(resolved)):
        raise ValueError("实际知识链接与同版页面清单不符。")
    if legacy:
        if header := _DISPLAY_HEADER.match(delivered):
            start = header.end(1)
            return delivered[:start] + f"url_markers: legacy{header[1]}" + delivered[start:]
        return "---\nurl_markers: legacy\n---\n" + delivered
    return delivered


def _citation_marks(page: PageEntry, lines: list[str], *, legacy: bool = False) -> set[tuple[int, str]]:
    if page.path == "wiki/_schema.md":
        return set()
    return {
        (index, cid) for index, line in enumerate(lines, 1)
        for cid in _CITATION.findall(markup_view(line, legacy=legacy))
    }


def _verify_citation_marks(page: PageEntry, marks: set[tuple[int, str]]) -> None:
    by_citation: dict[str, list[int]] = {}
    for row, cid in sorted(marks):
        by_citation.setdefault(cid, []).append(row)
    unmatched = marks.copy()
    for evidence in page.evidence:
        rows = by_citation.get(evidence.cid, [])
        first = bisect_left(rows, evidence.start)
        end = bisect_right(rows, evidence.end, lo=first)
        if first == end:
            raise ValueError("指定行段中缺少对应证据编号。")
        unmatched.difference_update((row, evidence.cid) for row in rows[first:end])
    if unmatched:
        raise ValueError("知识正文中存在未登记的引用。")


def _verify_question_details(
    entries: dict[str, tuple[str, str]], details: dict[str, tuple[PageEntry, tuple[str, ...]]],
) -> None:
    available = details.copy()
    for first, (parent, expected) in entries.items():
        match = QUESTION_READ_PAGE.fullmatch(first)
        if not match or match[3] != "1":
            raise ValueError("疑问续读入口须指向本题首段。")
        doc_id, issue, _ = match.groups()
        prefix = f"questions-read-{doc_id}-{issue}-"
        parts: list[str] = []
        number = 1
        while (item := available.pop(f"{prefix}{number}", None)) is not None:
            page, body = item
            following = f"{prefix}{number + 1}"
            nav = [f"- 疑问编号：{issue}", f"- 返回疑问分册：[[{parent}]]"]
            if number > 1:
                nav.append(f"- 上一段：[[{prefix}{number - 1}]]")
            if following in available:
                nav.append(f"- 下一段：[[{following}]]")
            before, separator, fragment = "\n".join(body).partition("\n" + QUESTION_READ_BODY + "\n")
            header = _DISPLAY_HEADER.match(before)
            if (page.source_doc_id != doc_id or not separator or not fragment or
                    not header or before[header.end():] != f"# {page.title}\n\n" + "\n".join(nav)
                    or parent not in page.links):
                raise ValueError("疑问续页的资料、疑问编号或接续链与主分册不符。")
            parts.append(fragment)
            number += 1
        if not parts or digest("".join(parts).encode("utf-8")) != expected:
            raise ValueError("疑问续读内容缺段或与同题正文摘要不符。")
    if available:
        raise ValueError("存在没有主分册入口或未连续编号的疑问续页。")


def validate_pages(
    root: Path, sources: SourceManifest, content: bytes, digests: dict[str, str], *, publishing: bool = False,
    verified_pages: Mapping[str, str] | None = None,
) -> PageManifest:
    manifest = PageManifest.model_validate_json(content)
    legacy = manifest.url_marker_version is None
    if legacy and "url_marker_version" in manifest.model_fields_set:
        raise ValueError("网址标记版本必须为当前版本，旧档案不登记此字段。")
    ids = {page.page_id for page in manifest.pages}
    paths = {page.path for page in manifest.pages}
    if (manifest.run_id != sources.run_id or len(ids) != len(manifest.pages)
            or len({path.casefold() for path in paths}) != len(manifest.pages)
            or not _SYSTEM <= paths or paths != set(digests)):
        raise ValueError("知识页清单存在错版、重复、缺失或未审核的文件。")
    docs = {doc.doc_id for doc in sources.documents}
    citations = {item.cid for doc in sources.documents for item in doc.citations}
    directory = next(page for page in manifest.pages if page.path == "wiki/_index.md")
    content_pages = [page for page in manifest.pages if page.path not in _SYSTEM]
    derived = {page.page_id for page in content_pages if page.path.startswith("wiki/open_questions/")
               and QUESTION_READ_PAGE.fullmatch(page.page_id)}
    if not ({page.page_id for page in content_pages} - derived).issubset(directory.links):
        raise ValueError("索引中缺少实际知识节点。")
    question_entries: dict[str, tuple[str, str]] = {}
    question_details: dict[str, tuple[PageEntry, tuple[str, ...]]] = {}
    names = PageNames(manifest) if publishing else None
    for page in manifest.pages:
        risk_section = _RISK_SECTION.fullmatch(page.path)
        if page.path not in _SYSTEM and not _CONTENT.fullmatch(page.path) and not (
            risk_section and risk_section[1] == page.page_id and page.category == "风险清单" and page.source_doc_id is None
        ):
            raise ValueError("知识页位置未获授权。")
        if not page.title.strip() or not page.category.strip() or (
            page.source_doc_id is not None and page.source_doc_id not in docs
        ):
            raise ValueError("页面标题、分类或资料归属无效。")
        if page.path.startswith(("wiki/metrics/", "wiki/relations/", "wiki/open_questions/")) and not page.source_doc_id:
            raise ValueError("来源页没有登记资料。")
        body = (read_verified(root, page.path, digests[page.path]).decode("utf-8")
                if verified_pages is None else verified_pages[page.path])
        lines = body.splitlines()
        if page.page_id in derived:
            if page.path != f"wiki/open_questions/{page.page_id}.md" or page.category != "构建疑问":
                raise ValueError("疑问续页必须是受控的只读疑问视图。")
            question_details[page.page_id] = (page, tuple(body.removesuffix("\n").split("\n")))
        elif page.path.startswith("wiki/open_questions/"):
            for row, line in enumerate(lines):
                if entry := QUESTION_READ_ENTRY.fullmatch(line):
                    found = QUESTION_READ_PAGE.fullmatch(entry[1])
                    if (found is None or found[1] != page.source_doc_id or entry[1] not in page.links
                            or entry[1] in question_entries or not row
                            or lines[row - 1] != f"- 疑问编号：{found[2]}"):
                        raise ValueError("疑问续读入口与来源分册或编号不符。")
                    question_entries[entry[1]] = (page.page_id, entry[2])
        if manifest.layout_version == 21:
            if header := _DISPLAY_HEADER.match(body):
                n = len(header[0].splitlines())
                lines[:n] = [""] * n  # 保持证据行号，页首示例不作事实或目录。
            if page is directory and not ids - derived - {directory.page_id, "skill"} <= catalog_entries(lines):
                raise ValueError("逐文件目录缺少应列页面，导读中的引用不计入目录。")
        if not set(page.split_pages) <= ids - {page.page_id} or len(set(page.split_pages)) != len(page.split_pages):
            raise ValueError("拆分记录必须对应同版其他页面，且不能重复。")
        if not body.strip() or not set(page.links) <= ids or len(set(page.links)) != len(page.links):
            raise ValueError("知识页为空或存在无效链接。")
        if publishing:
            delivery_text(body, page, manifest, strict=True, names=names)
        for evidence in page.evidence:
            if evidence.cid not in citations or not 1 <= evidence.start <= evidence.end <= len(lines):
                raise ValueError("页面引用不属于本次资料或超出页面行段。")
        _verify_citation_marks(page, _citation_marks(page, lines, legacy=legacy and not publishing))
        if publishing and legacy and page.path != "wiki/_schema.md" and _marker_positions_differ(body, page):
            raise ValueError("网址标记的识别结果与旧语法不同，须由当前构建程序生成页面清单后发布。")
    _verify_question_details(question_entries, question_details)
    return manifest


def verify_withdrawal_release(
    root: Path, sources: SourceManifest, batches: bytes, proof: ReleaseEvidence,
    inherited_unchecked: tuple[UncheckedRange, ...],
) -> tuple[UncheckedRange, ...]:
    return verify_release(root, sources, batches, proof, withdrawal_unchecked=inherited_unchecked)


def verify_release(
    root: Path, sources: SourceManifest, batches: bytes, proof: ReleaseEvidence,
    *, base: DerivedBase | None = None, withdrawal_unchecked: tuple[UncheckedRange, ...] | None = None,
) -> tuple[UncheckedRange, ...]:
    """用登记过的批次清单复算范围，校验内容与审核时的摘要是否一致。"""
    value = json.loads(batches)
    if value["run_id"] != sources.run_id or proof.run_id != sources.run_id:
        raise ValueError("构建审核与资料编号不符。")
    batch_ids = tuple(item["batch_id"] for item in value["batches"])
    fragments = [part["fragment_id"] for item in value["batches"] for part in item["fragments"]]
    expected = set(fragments)
    reviewed = set(proof.analyzed)
    checked = {part["fragment_id"] for batch in value["batches"] if batch["batch_id"] in reviewed
               for part in batch["fragments"]}
    if (not expected or len(expected) != len(fragments) or expected != proof.extracted
            or not checked or checked != proof.checked or len(reviewed) != len(proof.analyzed)
            or not reviewed <= set(batch_ids)):
        raise ValueError("实际提取或核查范围与批次记录不一致。")
    names = {doc.doc_id: doc.name for doc in sources.documents}
    unchecked = tuple(
        UncheckedRange(part["doc_id"], names[part["doc_id"]], batch["batch_id"],
                       part["fragment_id"], part["start"], part["end"])
        for batch in value["batches"] if batch["batch_id"] not in reviewed for part in batch["fragments"]
    )
    paths = proof.digests.copy()
    plan = read_verified(root, "plan.json", paths.pop("plan.json"))
    validate_plan(plan.decode("utf-8"), batch_ids)
    report = _Report.model_validate_json(read_verified(root, "report.json", paths.pop("report.json")))
    if (report.failures or not report.checks or report.expected != len(expected)
            or report.covered != len(checked) or tuple(report.unchecked) != unchecked):
        raise ValueError("构建报告未通过发布核验。")
    if base is not None:
        inherited = tuple(doc.doc_id for doc in base.documents)
        append = report.append
        if (append is None or append.base_run_id != base.run_id or append.inherited_doc_ids != inherited
                or append.new_doc_ids != tuple(doc.doc_id for doc in sources.documents if doc.doc_id not in inherited)
                or append.inherited_unchecked != base.unchecked):
            raise ValueError("构建报告的继承范围不一致。")
    elif report.append is not None:
        raise ValueError("构建报告未通过发布核验。")
    if withdrawal_unchecked is not None:
        if report.withdrawal is None or report.withdrawal.inherited_unchecked != withdrawal_unchecked:
            raise ValueError("撤回报告的继承范围不一致。")
    elif report.withdrawal is not None:
        raise ValueError("构建报告误登记为撤回。")
    pages = read_verified(root, "pages.json", paths.pop("pages.json"))
    validate_pages(root, sources, pages, paths, publishing=True)
    return unchecked
