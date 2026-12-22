"""从已验证的发布物固定原件、分片和候选知识的继承边界。"""

import json
import re
from dataclasses import dataclass, replace
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from .page_manifest import PageEntry

from pydantic import TypeAdapter

from ..domain.materials import Batch, BuildError, Citation, PreparedDocument, SourceInput, UncheckedRange
from ..domain.wiki_layout import QUESTION_READ_BODY, QUESTION_READ_ENTRY, QUESTION_READ_PAGE
from ..runtime.files import Evidence, Issue, PageInfo, PageSnapshot, Span
from ..runtime.knowledge_editor import CATEGORIES, CITATION, path_for
from ..runtime.knowledge_pages import snapshot_bytes, unlocatable_resolutions
from ..runtime.resolution_round import freeze
from ..runtime.markdown_edit import page_info, source_of
from ..runtime.protocol import RuntimeFailure
from .material_files import SourceManifest, read_verified

_BATCHES = TypeAdapter(tuple[Batch, ...])
_DISCOVERY = re.compile(r"- 发现于(提取|核查)，资料 (\S+)，批次 (\S+)，片段 (\S+)。")
_TARGET = re.compile(r"\[\[([^\[\]]+)\]\]")


@dataclass(frozen=True)
class DerivedBase:
    run_id: str  # 本轮开始前固定的整库版本。
    manifest: SourceManifest  # 基版原件字节和行段的登记。
    documents: tuple[PreparedDocument, ...]  # 继承的完整原件和已经标准化的原文。
    batches: tuple[Batch, ...]  # 基版中各代可按需查读的原文分片。
    pages: tuple[PageSnapshot, ...]  # 基版中已核实的知识正文及定位。
    issues: tuple[Issue, ...]  # 基版疑问与已记录的处置。
    unchecked: tuple[UncheckedRange, ...]  # 基版累积的未核查范围。
    next_doc_number: int = 0  # 同库历史最高编号之后的序数，由受理事务补充。
    page_splits: tuple[tuple[str, tuple[str, ...]], ...] = ()  # 基版已登记的知识页拆分关系。
    page_links: tuple[tuple[str, tuple[str, ...]], ...] = ()  # 已登记链接，用于判断重名文件裸名。
    deleted_page_ids: frozenset[str] = frozenset()  # 基版中人工删除过的页面编号。


    def start_issues(self, run_id: str) -> tuple[dict[str, Issue], frozenset[str]]:
        rebound = {issue.id: replace(issue, version_id=run_id) for issue in self.issues}
        missing = unlocatable_resolutions({page.info.id: page for page in self.pages}, rebound)
        verified = {key: issue for key, issue in rebound.items()
                    if key not in missing and issue.target and issue.resolution_citations}
        scope = freeze(rebound, inherited=frozenset(rebound), verified=verified)
        return ({key: scope.pending.get(key, issue) for key, issue in rebound.items()},
                frozenset(scope.skipped))


def restore_original_names(base: DerivedBase, table_path: Path | None) -> DerivedBase:
    """把可信的旧登记名映射固化在新任务内，旧版输入及知识页继续按原摘要查证。"""
    if table_path is None:
        return base
    from ..original_names import _load_table

    table = _load_table(table_path)
    if table is None or table[0] != base.run_id:
        return base
    names = {}
    for source in base.manifest.documents:
        entry = table[1].get(source.doc_id)
        if entry is None:
            continue
        if (entry.name, entry.sha256) != (source.name, source.snapshot.sha256):
            raise ValueError("原文件名登记与基版原件编号或内容摘要不一致。")
        names[source.doc_id] = entry.original_name
    return replace(
        base,
        manifest=base.manifest.model_copy(update={"documents": tuple(
            doc.model_copy(update={"name": names[doc.doc_id]}) if doc.doc_id in names else doc
            for doc in base.manifest.documents
        )}),
        documents=tuple(
            replace(doc, source=replace(doc.source, display_name=names[doc.doc_id])) if doc.doc_id in names else doc
            for doc in base.documents
        ),
        unchecked=tuple(replace(item, name=names[item.doc_id]) if item.doc_id in names else item
                        for item in base.unchecked),
    )


def read_batches(data: bytes, run_id: str) -> tuple[tuple[Batch, ...], tuple[Batch, ...]]:
    value = json.loads(data)
    if not isinstance(value, dict) or value.get("run_id") != run_id:
        raise ValueError("资料分片清单与基础版不符。")
    current = _BATCHES.validate_json(json.dumps(value["batches"]), strict=True)
    inherited = _BATCHES.validate_json(json.dumps(value.get("inherited_batches", [])), strict=True)
    return current, inherited


def _page_snapshot(entry: "PageEntry", root: Path, expected: str) -> PageSnapshot:
    content = read_verified(root, entry.path, expected)
    lines = tuple(content.decode().splitlines())
    categories = {value: key for key, value in CATEGORIES.items()}
    category = categories[entry.category]
    source_segment = None
    if category in ("entities", "relations", "metrics") and entry.source_doc_id is not None:
        _, parsed_source, source_segment = source_of(entry.page_id)
        if parsed_source != entry.source_doc_id:
            raise ValueError("基础版页面的原文归属与登记不一致。")
    info = PageInfo(entry.page_id, category, entry.title, entry.aliases, source_segment, description=entry.description)
    first = lines[0].removeprefix("\ufeff")
    if first == "---":
        info = replace(info, entity_type=page_info(info, (first, *lines[1:])).entity_type)
    if (category in ("entities", "metrics", "relations", "open_questions")
            and entry.path != f"wiki/{path_for(info, entry.source_doc_id).as_posix()}"):
        info = replace(info, file_name=PurePosixPath(entry.path).stem)
    evidence = tuple(Evidence(item.cid, Span(item.start, item.end)) for item in entry.evidence)
    page = PageSnapshot(info, lines, evidence, entry.source_doc_id)
    if snapshot_bytes(page) != content:
        page = replace(page, inherited_bytes=content)
    if f"wiki/{path_for(info, entry.source_doc_id).as_posix()}" != entry.path:
        raise ValueError("基础版页面路径或文件字节无法独立恢复。")
    return page


def check_question_edit(entry: "PageEntry", text: str, sources: SourceManifest, batch_data: bytes,
                        occupied: set[str]) -> None:
    """仅试读人工提交的疑问页，沿用下一次追加和撤回读取疑问的规则。"""
    current, inherited = read_batches(batch_data, sources.run_id)
    fragments = {part.fragment_id: (part.doc_id, batch.batch_id)
                 for batch in (*inherited, *current) for part in batch.fragments}
    citations = {cite.cid for doc in sources.documents for cite in doc.citations}
    info = PageInfo(entry.page_id, "open_questions", entry.title)
    page = PageSnapshot(info, tuple(text.splitlines()), (), entry.source_doc_id)
    try:
        issues = _read_issues((page,), fragments, citations, sources.run_id)
        for issue in issues:
            if issue.id in occupied:
                raise ValueError(f"疑问编号已占用（{issue.id}）。")
    except ValueError as error:
        raise BuildError(422, "INVALID_INPUT", f"构建疑问未保存。{error}请补回原记录后再保存。", ("content",)) from error


def _read_issues(
    pages: tuple[PageSnapshot, ...], fragments: dict[str, tuple[str, str]], citations: set[str], run_id: str,
) -> tuple[Issue, ...]:
    # 完整构建的发布产物只保存疑问视图。按生成时的行结构还原登记，保留既有出处和处置。
    result: dict[str, Issue] = {}
    entries = {page.info.id: page for page in pages}
    for page in pages:
        if page.info.category != "open_questions" or QUESTION_READ_PAGE.fullmatch(page.info.id):
            continue
        starts = [index for index, line in enumerate(page.lines) if line.startswith("## ")]
        if not starts:
            raise ValueError("基础版的疑问页没有可继承的登记。")
        for start, end in zip(starts, [*starts[1:], len(page.lines)], strict=True):
            lines = page.lines[start:end]
            if len(lines) >= 3 and (entry := QUESTION_READ_ENTRY.fullmatch(lines[2])):
                first = entry[1]
                prefix = first.rsplit("-", 1)[0]
                parts = []
                while (detail := entries.get(f"{prefix}-{len(parts) + 1}")) is not None:
                    parts.append("\n".join(detail.lines[detail.lines.index(QUESTION_READ_BODY) + 1:]))
                lines = tuple("".join(parts).splitlines())
                lines = lines[1:] if lines and not lines[0] else lines
            discovery = _DISCOVERY.fullmatch(lines[2]) if len(lines) >= 3 else None
            if discovery is None or not lines[1].startswith("- 疑问编号："):
                raise ValueError("基础版疑问登记的格式不完整。")
            label = f"「{lines[0][3:]}」"
            role, doc, batch, fragment = discovery.groups()
            issue_id = lines[1].split("：", 1)[1]
            if (not issue_id or issue_id in result or page.source_doc_id != doc
                    or fragments.get(fragment) != (doc, batch)):
                raise ValueError("基础版疑问不能定位到登记的原文分片。")
            fields = {key: value.strip() for line in lines[3:] if line.startswith("- ")
                      for key, separator, value in (line[2:].partition("："),) if separator}
            status = next((key for key in ("已解决", "当前材料不足", "未处理", "待复核") if key in fields), None)
            missing = next((key for key in ("待核事项或待补材料", "发现证据") if key not in fields), None)
            if status is None or missing is not None:
                raise ValueError("基础版疑问缺少已登记的状态或依据。")
            history = fields.get("原处置回链（历史）", "")
            current = fields.get("处置依据定位", fields.get("原处置回链", history))
            resolution = fields.get("原处置证据（历史）", fields.get("查证依据", current))
            raw_target = fields.get("原知识页回链（失效）")
            links = _TARGET.findall(current)
            target = raw_target or (links[0] if links else None)
            if "[定位事实]" in current and (anchor := re.search(r"\[定位事实\]\([^)]*#([^)]*)\)", current)):
                target = (target or "") + "#" + anchor[1]
            proof = tuple(dict.fromkeys(CITATION.findall(resolution)))
            linked = tuple(dict.fromkeys(CITATION.findall(current)))
            discovered = tuple(dict.fromkeys(CITATION.findall(fields["发现证据"])))
            if not set((*proof, *linked, *discovered)) <= citations:
                raise ValueError(f"{label}引用了未登记的原文。")
            closed = status in ("已解决", "待复核") or bool(history)
            if closed and not target:
                raise ValueError(f"{label}缺少处置依据中的知识页链接。")
            part = page.info.id.removeprefix("questions-")
            result[issue_id] = Issue(
                issue_id, run_id, fragment, doc, batch, "extractor" if role == "提取" else "analyzer",
                lines[0][3:], discovered, fields["待核事项或待补材料"],
                outcome="resolved" if closed else "unresolvable" if status == "当前材料不足" else "still_open",
                target=target, reason=fields.get("原处置（历史）", fields[status]),
                related_issue=fields.get("核查反证关联疑问"), resolution_citations=proof,
                resolution_needed=fields.get("处置后仍待补齐"), resolution_trace=fields.get("处置时实际回查", "").removesuffix("。") or None,
                linked_citations=linked, question_part=part if part != doc else None,
                review_required=status == "待复核",
            )
    return tuple(result.values())


def load_append_base(
    root: Path, manifest: SourceManifest, sources: tuple[SourceInput, ...], registered_digests: dict[str, str],
) -> DerivedBase:
    try:
        return _load_base(root, manifest, sources, registered_digests)
    except (KeyError, TypeError, RuntimeFailure) as error:
        raise ValueError("基础版的来源、分片或页面不能可靠继承。") from error


def _load_base(root: Path, manifest: SourceManifest, sources: tuple[SourceInput, ...],
               digests: dict[str, str]) -> DerivedBase:
    from .page_manifest import validate_pages

    if any(re.fullmatch(r"d[0-9]+", entry.doc_id) is None for entry in manifest.documents):
        raise ValueError("基础版原件编号不能可靠继承。")
    documents = read_documents(root, manifest, sources)
    batches, inherited = read_batches(read_verified(root, "batches.json", digests["batches.json"]), manifest.run_id)
    mounted = (*inherited, *batches)
    fragments = {part.fragment_id: (part.doc_id, batch.batch_id) for batch in mounted for part in batch.fragments}
    if (not mounted or len({batch.batch_id for batch in mounted}) != len(mounted)
            or len(fragments) != sum(len(batch.fragments) for batch in mounted)
            or {doc for doc, _ in fragments.values()} != {doc.doc_id for doc in documents}):
        raise ValueError("基础版原件与可查证分片的归属不完整。")
    page_digests = {path: sha for path, sha in digests.items() if path.startswith("wiki/")}
    page_manifest = validate_pages(
        root, manifest, read_verified(root, "pages.json", digests["pages.json"]), page_digests,
    )
    pages = tuple(_page_snapshot(entry, root, page_digests[entry.path]) for entry in page_manifest.pages)
    report = json.loads(read_verified(root, "report.json", digests["report.json"]))
    unchecked = tuple(UncheckedRange(**part) for part in (*report.get("append", report.get("withdrawal", {})).get("inherited_unchecked", []), *report.get("unchecked", [])))
    issues = _read_issues(pages, fragments, {cite.cid for doc in documents for cite in doc.citations}, manifest.run_id)
    splits = tuple((entry.page_id, entry.split_pages) for entry in page_manifest.pages if entry.split_pages)
    links = tuple((entry.page_id, entry.links) for entry in page_manifest.pages if entry.links)
    return DerivedBase(manifest.run_id, manifest, documents, mounted, pages, issues, unchecked,
                       page_splits=splits, page_links=links)


def read_documents(root: Path, manifest: SourceManifest, sources: tuple[SourceInput, ...]
                   ) -> tuple[PreparedDocument, ...]:
    return tuple(PreparedDocument(
        entry.doc_id, source, read_verified(root, entry.zh.path, entry.zh.sha256).decode(),
        tuple(Citation(item.cid, entry.doc_id, item.zh, item.en) for item in entry.citations),
        line_origins=entry.line_origins, batch_chars=entry.batch_chars,
    ) for entry, source in zip(manifest.documents, sources, strict=True))
