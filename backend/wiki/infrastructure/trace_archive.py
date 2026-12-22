"""只读索引构建档案，保留页面变更定位与可展示的业务回执。"""

from __future__ import annotations

import json
import os
import re
from collections import defaultdict
from collections.abc import Collection, Iterator
from dataclasses import dataclass, field
from difflib import SequenceMatcher
from pathlib import Path
from typing import Any, BinaryIO

from ..domain.page_names import URL_PATTERN, markup_view
from ..domain.preparation import text_lines
from ..domain.trace_privacy import trace_text
from ..domain.wiki_layout import _catalog_text
from ..runtime.knowledge_editor import frontmatter_end
from ..runtime.markdown_edit import PageTextError, frontmatter, page_title
from .material_files import SourceManifest, _safe_path, read_verified

TRACE_FILE = "records/trace.jsonl"
ArchiveObject = dict[str, Any]  # 本机 JSON 解析边界，投影前按事件和字段检查。
_MAX_RECORD = 16 * 1024 * 1024  # 单条本机档案的解析字节限额。
# 仅隔离验收服务可在启动时显式选择大档模式；继续逐条限长、校验和索引。
_MAX_FILE = (2048 if os.environ.get("WIKI_LARGE_TRACE") == "1" else 512) * 1024 * 1024
_STAGES = {"extractor": 1, "resolver": 2, "analyzer": 3, "organizer": 4}
_KINDS = {"entities": "实体", "relations": "关系", "metrics": "指标", "open_questions": "构建疑问"}
_ROOT_PAGES = {"_index.md": "知识索引", "_schema.md": "知识规范", "SKILL.md": "阅读指南", "escalations.md": "风险清单"}
_PAGE_NAME = r"[a-z0-9][a-z0-9-]{0,159}"
_PAGE_PATH = re.compile(rf"wiki/(?:{'|'.join(_KINDS)})/{_PAGE_NAME}\.md", re.ASCII)
_MIGRATION = re.compile(rf"^MOVED TO \[\[({_PAGE_NAME})\]\]$", re.MULTILINE)
_CID = re.compile(r"(?<!\[)\[(d[0-9]+-c[0-9]+)\](?![\](])")
_HAN = re.compile(r"[\u3400-\u9fff]")
_ENTITY_REF = re.compile(rf"\[\[({_PAGE_NAME})\]\]")
_TOPIC = re.compile(r" {0,3}##[ \t]+(.+?)\s*#*\s*$")
_DOCUMENT_STEM = re.compile(r"(d[0-9]+)(?:-part-[1-9][0-9]*)?")
_ID_LABEL = re.compile(rf"(?:实体|文档|文件|关系|指标)\s*[·：:]\s*{_PAGE_NAME}")
_GENERIC_NAMES = frozenset({"实体", "关系", "指标", "主题", "概览", "现状概览", "事实", "条目", "关系条目",
                            "指标条目", "名称待确认", "适用范围", "来源", "参考资料"})
_BATCH = re.compile(r"b([0-9]{1,9})")
_OPERATIONS = frozenset({
    "初始化候选", "局部编辑", "更新目录与疑问视图", "合并身份", "移除已合并入口",
    "写入已核验的迁移标记", "通用文件局部编辑", "创建候选页", "拆分长页", "写入疑问文件",
    "重命名与重定向", "登记疑问", "更新疑问回链", "处置疑问", "核验解疑回链待复核状态",
    "解疑处置生效", "解疑成功交付正文",
})


@dataclass(frozen=True)
class PageRef:
    path: str  # 仅允许登记的知识文件相对路径。
    title: str  # 页面标题，展示前脱敏。
    kind: str  # 中文页面类别。


@dataclass(frozen=True)
class NameEvidence:
    title: str = ""  # 正文一级标题。
    entity_type: str = ""  # 可读且能安全展示的原页实体类型。
    doc_ids: frozenset[str] = frozenset()  # 正文中实际引用的同档资料编号。
    topic: str = ""  # 唯一明确的指标名称或有正文证据的主题。
    relation: tuple[str, str, str] | None = None  # 唯一已引用关系的双方编号和关系文字。


@dataclass(frozen=True)
class Change:
    seq: int  # 档案序号，从一开始。
    offset: int  # 本机档案字节位置，只用于按需重读。
    stage: int  # 处理阶段编号，提取到整理为一到四。
    batch: int  # 已登记批次编号，跨批阶段为零。
    op: str  # 允许展示的中文操作标签。


@dataclass(frozen=True)
class Merge:
    origin: str  # 合并前文件路径。
    target: str  # 合并后的去向文件路径。
    receipt: int | None  # 历史格式的成功合并回执序号，新版迁移格式为空。
    seq: int | None  # 相应目标变更的档案序号，无法关联时为空。
    marker: int | None = None  # 新版格式中旧页写入已核验迁移标记的变更序号。


@dataclass(frozen=True)
class Disposition:
    seq: int  # 处置回执的本机档案序号。
    batch: int  # 疑问提出时的批次编号。
    doc_id: str  # 提问来源的资料编号。
    question: str  # 已登记的问题。
    detail: str  # 已登记的查证结论。
    kind: str  # 中文处置结论类别。
    target: str  # 回执所指的页面编号，可能为空。
    codes: tuple[str, ...]  # 来源清单中能复核的提问及查证证据编号。


@dataclass(frozen=True)
class Fact:
    text: str  # 页面正文或新增差异的一行。
    codes: tuple[str, ...]  # 本版本登记且属于所选资料的证据编号。
    line: int  # 档案行号或发布页物理行号，随界面视图确定。


@dataclass
class TraceIndex:
    root: Path  # 已通过任务编号校验的本机版本目录。
    run_id: str  # 本次追溯的构建编号。
    sources: SourceManifest  # 经登记摘要验证的资料清单。
    batches: dict[int, list[ArchiveObject]]  # 按输入批次编号预分组的片段元数据。
    citation_ranges: dict[str, tuple[int, int]]  # 各已登记证据的中文标准文本起止行。
    pages: dict[str, PageRef] = field(default_factory=dict)  # 历史及发布页的展示信息。
    changes: dict[str, list[Change]] = field(default_factory=lambda: defaultdict(list))  # 按页面保留档案定位。
    extraction: dict[str, dict[str, list[Fact]]] = field(default_factory=lambda: defaultdict(dict))  # 资料、页面与提取引证。
    first_refs: dict[tuple[str, str], Change] = field(default_factory=dict)  # 文档和页面组合首次见引证的变更。
    published: dict[str, str] = field(default_factory=dict)  # 发布路径对应的登记摘要。
    published_available: bool = False  # 是否已读到登记并校验的发布清单。
    publication: dict[str, dict[str, dict[int, tuple[str, ...]]]] = field(default_factory=lambda: defaultdict(dict))  # 发布页已登记行级证据。
    merges: dict[str, Merge] = field(default_factory=dict)  # 已确认的合并或迁移去向。
    issues: list[Disposition] = field(default_factory=list)  # 已成功并去重的集中解疑回执。
    issue_history: dict[str, list[Disposition]] = field(default_factory=dict)  # 按疑问编号保存历次正式处置。
    issue_commits: dict[str, tuple[int, str]] = field(default_factory=dict)  # 最后一条正式提交的处置序号和工具号。
    resolution_sequences: dict[int, tuple[str, str]] = field(default_factory=dict)  # 已处理提交序号的疑问和工具号。
    check_failures: list[tuple[int, int, bool]] = field(default_factory=list)  # 核查失败序号、批次及本次是否安排重试。
    checked_batches: dict[int, int] = field(default_factory=dict)  # 批次编号对应最后一次成功核查的档案序号。
    names: dict[str, NameEvidence] = field(default_factory=dict)  # 扫描原档时收集的只读显示线索。
    source_pages: dict[str, str] = field(default_factory=dict)  # 发布清单实际绑定的页面归属。

    def resolve_page(self, page_id: str) -> str:
        return next((path for path in self.pages if Path(path).stem == page_id), "")


def trace_path(root: Path) -> Path:
    return _safe_path(root, TRACE_FILE)


def page_kind(path: str) -> str | None:
    if _PAGE_PATH.fullmatch(path):
        return _KINDS[path.split("/")[1]]
    return _ROOT_PAGES.get(path.removeprefix("wiki/")) if path.startswith("wiki/") else None


def changes_between(before: str | None, after: str | None) -> Iterator[tuple[int, int, str]]:
    """保持档案前后物理行位置，忽略界面不展示的空行差异。"""
    old = text_lines(before) if before else []
    new = text_lines(after) if after else []
    for action, a, b, c, d in SequenceMatcher(None, old, new).get_opcodes():
        if action in ("delete", "replace"):
            yield from ((-1, n + 1, old[n]) for n in range(a, b) if old[n].strip())
        if action in ("insert", "replace"):
            yield from ((1, n + 1, new[n]) for n in range(c, d) if new[n].strip())


def line_codes(text: str, citations: Collection[str]) -> tuple[str, ...]:
    return tuple(dict.fromkeys(cid for cid in _CID.findall(markup_view(text)) if cid in citations))


def _batch_no(value: object) -> int:
    match = _BATCH.fullmatch(value) if isinstance(value, str) else None
    return int(match[1]) if match else 0


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _record(file: BinaryIO) -> ArchiveObject | None:
    line = file.readline(_MAX_RECORD + 1)
    if not line:
        return None
    if len(line) > _MAX_RECORD or not line.endswith(b"\n"):
        raise ValueError("档案记录超限或未完整保存。")
    entry = json.loads(line)
    if not isinstance(entry, dict):
        raise ValueError("档案记录格式无效。")
    return entry


def read_change(file: BinaryIO, run_id: str, path: str, item: Change) -> tuple[str | None, str | None]:
    file.seek(item.offset)
    record = _record(file) or {}
    data = record.get("data", {})
    if (record.get("run_id") != run_id or record.get("seq") != item.seq or record.get("kind") != "文件变更"
            or not isinstance(data, dict) or data.get("path") != path):
        raise ValueError("档案变更与索引不一致。")
    before = _text(data.get("before"))
    after = _text(data.get("after"))
    return trace_text(before) if before else None, trace_text(after) if after else None


def _read_manifest(root: Path, run_id: str, name: str, checksum: str) -> ArchiveObject:
    data = json.loads(read_verified(root, name, checksum))
    if not isinstance(data, dict) or data.get("run_id") != run_id:
        raise ValueError("档案清单归属无效。")
    return data


def _read_publication(index: TraceIndex, files: dict[str, str], citations: dict[str, str]) -> None:
    package = _read_manifest(index.root, index.run_id, "pages.json", files["pages.json"])
    for page in package["pages"]:
        path = page["path"]
        if path not in files or (category := page_kind(path)) is None:
            continue
        index.pages[path] = PageRef(path, _readable_name(page["title"]), category)
        index.published[path] = files[path]
        if isinstance(source := page.get("source_doc_id"), str):
            index.source_pages[path] = source
        by_doc: dict[str, dict[int, list[str]]] = defaultdict(lambda: defaultdict(list))
        for evidence in page["evidence"]:
            cid = evidence["cid"]
            if cid in citations:
                # 发布清单的证据范围由构建程序登记，编号在首行出现。
                by_doc[citations[cid]][evidence["start"]].append(cid)
        for doc, rows in by_doc.items():
            index.publication[doc][path] = {line: tuple(dict.fromkeys(codes)) for line, codes in rows.items()}
    index.published_available = True


def _readable_name(value: str, *, require_chinese: bool = True) -> str:
    value = _CID.sub("", value).strip()
    if (not value or len(value) > 500 or value in _GENERIC_NAMES or (require_chinese and _HAN.search(value) is None)
            or _ID_LABEL.fullmatch(value)
            or any(char in value for char in "\\/<>[]\n\r") or "【已排除" in value
            or URL_PATTERN.search(value) or trace_text(value) != value):
        return ""
    return value


def _name_evidence(text: str, stem: str, ref: PageRef, citations: dict[str, str]) -> NameEvidence:
    lines = text_lines(text)
    end = frontmatter_end(lines)
    kind = ref.kind
    entity_type = ""
    if kind == "实体" and end and sum(len(line) for line in lines[:end]) <= 8_192:
        try:
            metadata = frontmatter(lines[:end], stem).get("metadata")
            if isinstance(metadata, dict):
                value = _text(metadata.get("type"))
                entity_type = _readable_name({"company": "企业", "bank": "银行", "document": "文档",
                                             "organization": "机构", "person": "个人"}.get(value, value))
        except PageTextError:
            pass  # 旧页首不一定是现行格式。仍可读取正文原题。
    if ref.title:
        return NameEvidence(entity_type=entity_type)
    body = list(_catalog_text(lines[end:]))
    title = _readable_name(page_title(body, ""))
    if title or (kind == "实体" and entity_type not in {"文档", "文件"}):
        return NameEvidence(title, entity_type)
    docs: set[str] = set()
    topics: set[str] = set()
    labels: set[str] = set()
    relations: set[tuple[str, str, str]] = set()
    heading = ""
    for line in body:
        if heading_match := _TOPIC.fullmatch(line):
            heading = _readable_name(heading_match[1])
        if not (codes := line_codes(line, citations)):
            continue
        docs.update(citations[cid] for cid in codes)
        if heading:
            topics.add(heading)
        if kind not in {"指标", "关系"} or "|" not in line:
            continue
        columns = [part.strip() for part in line.strip().removeprefix("- ").strip("|").split("|", 3)]
        if kind == "指标" and len(columns) >= 3 and (name := _readable_name(columns[0])):
            labels.add(name)
        if kind == "关系" and len(columns) >= 3 and (relation := _readable_name(columns[1])):
            left, right = _ENTITY_REF.fullmatch(columns[0]), _ENTITY_REF.fullmatch(columns[2])
            if left and right:
                relations.add((left[1], relation, right[1]))
    topic = next(iter(labels)) if len(labels) == 1 else next(iter(topics)) if len(topics) == 1 else ""
    return NameEvidence(title, entity_type, frozenset(docs), topic,
                        next(iter(relations)) if len(relations) == 1 else None)


def _set_display_names(index: TraceIndex) -> None:
    documents = {}
    for doc in index.sources.documents:
        if URL_PATTERN.search(doc.name):
            continue
        name = _readable_name(re.split(r"[/\\]", doc.name)[-1], require_chinese=False)
        if name and Path(name).stem != doc.doc_id:
            documents[doc.doc_id] = name
    entities: dict[str, str] = {}
    relationships: dict[str, tuple[str, str, str]] = {}
    for path, ref in index.pages.items():
        if path.removeprefix("wiki/") in _ROOT_PAGES:
            index.pages[path] = PageRef(path, ref.title if _readable_name(ref.title) else ref.kind, ref.kind)
            continue
        clues = index.names.get(path, NameEvidence())
        stem = Path(path).stem
        title = ref.title or clues.title
        source = index.source_pages.get(path, "")
        if ref.kind == "实体":
            if not source and clues.entity_type in {"文档", "文件"} and (match := _DOCUMENT_STEM.fullmatch(stem)):
                if clues.doc_ids == {match[1]}:
                    source = match[1]
            if not title and (clues.entity_type in {"文档", "文件"} or source and _DOCUMENT_STEM.fullmatch(stem)):
                title = documents.get(source, "")
            if title:
                entities[stem] = title
                if clues.entity_type and clues.entity_type not in title:
                    title = f"{clues.entity_type} · {title}"
        elif ref.kind in {"指标", "关系"} and not title:
            if clues.relation:
                relationships[path] = clues.relation
            if source and clues.doc_ids and source not in clues.doc_ids:
                source = ""
            if not source and len(clues.doc_ids) == 1:
                source = next(iter(clues.doc_ids))
            title = clues.topic or documents.get(source, "")
            if title and ref.kind not in title:
                title = f"{ref.kind} · {title}"
        index.pages[path] = PageRef(path, title or f"{ref.kind} · 名称待确认", ref.kind)
    for path, (left, relation, right) in relationships.items():
        if left in entities and right in entities:
            title = f"{entities[left]} · {relation} · {entities[right]}"
            index.pages[path] = PageRef(path, title, index.pages[path].kind)


def _index_change(index: TraceIndex, change: Change, data: ArchiveObject, citations: dict[str, str]) -> None:
    path = data["path"]
    after = trace_text(_text(data.get("after")))
    before = trace_text(_text(data.get("before")))
    index.changes[path].append(change)
    if path not in index.pages:
        index.pages[path] = PageRef(path, "", page_kind(path) or "知识页")
    if path == "wiki/_schema.md":
        # 此文件直接来自角色使用的知识规范指令，只展示页面名称和档案序号。
        return
    ref = index.pages[path]
    text = after or before
    if text and (not ref.title or ref.kind == "实体") and not _MIGRATION.fullmatch(text.strip()):
        index.names[path] = _name_evidence(text, Path(path).stem, ref, citations)
    for cid in line_codes(after, citations):
        index.first_refs.setdefault((citations[cid], path), change)
    if change.stage != 1 or change.op == "初始化候选":
        return
    batch_docs = {part["doc_id"] for part in index.batches.get(change.batch, ())}
    for sign, _, text in changes_between(before, after):
        if sign != 1:
            continue
        grouped: dict[str, list[str]] = defaultdict(list)
        for cid in line_codes(text, citations):
            if (doc_id := citations[cid]) in batch_docs:
                grouped[doc_id].append(cid)
        for doc_id, codes in grouped.items():
            index.extraction[doc_id].setdefault(path, []).append(Fact(text, tuple(codes), change.seq))


def _index_receipt(index: TraceIndex, seq: int, data: ArchiveObject, seen: dict[str, int],
                   citations: dict[str, str], *, committed: bool = False) -> None:
    result = data.get("result")
    if not isinstance(result, dict) or data.get("replay") is True or (not committed and result.get("ok") is not True):
        return
    detail = result if committed else result.get("data")
    if not isinstance(detail, dict):
        return
    if data.get("agent") != "resolver":
        return
    kind = {"resolved": "已解决", "unresolvable": "材料不足", "still_open": "仍待查证"}.get(_text(detail.get("outcome")))
    issue = detail.get("issue_id")
    doc_id = detail.get("doc_id")
    batch = _batch_no(detail.get("batch_id"))
    if (kind and isinstance(issue, str) and isinstance(doc_id, str) and batch in index.batches
            and any(part["doc_id"] == doc_id for part in index.batches[batch])):
        codes = tuple(dict.fromkeys(cid for field in ("citations", "resolution_citations")
                                   if isinstance(values := detail.get(field), list) for cid in values
                                   if isinstance(cid, str) and cid in citations))
        item = Disposition(seq, batch, doc_id, _text(detail.get("question")), _text(detail.get("reason")), kind,
                           _text(detail.get("target")), codes)
        history = index.issue_history.setdefault(issue, [])
        if committed:
            sequence, call_id = data.get("sequence"), data.get("call_id")
            if data.get("issue_id") != issue or type(sequence) is not int or not isinstance(call_id, str) or not call_id:
                raise ValueError("逐问提交的疑问编号或实际调用不可核实。")
            first = index.resolution_sequences.get(sequence)
            if first == (issue, call_id):
                return
            if first is not None:
                raise ValueError("逐问提交序号被不同处置复用。")
            previous = index.issue_commits.get(issue)
            if previous is not None and (data.get("previous_submission") != previous[0] or sequence <= previous[0]):
                raise ValueError("逐问提交顺序不连续。")
            if history:
                before = data.get("before")
                last = history[-1]
                if (not isinstance(before, dict) or before.get("issue_id") != issue
                        or last.doc_id != doc_id or last.batch != batch or last.question != item.question):
                    raise ValueError("疑问处置历史归属冲突。")
            index.issue_commits[issue] = (sequence, call_id)
            index.resolution_sequences[sequence] = (issue, call_id)
        elif history:
            # 旧档的内部核验和模型回执会重复同一次处置；旧展示沿用已核实的首条。
            return
        history.append(item)
        if issue in seen:
            index.issues[seen[issue]] = item
        else:
            seen[issue] = len(index.issues)
            index.issues.append(item)


def _merge_args(data: ArchiveObject) -> tuple[str, str] | None:
    result = data.get("result")
    if not isinstance(result, dict) or result.get("ok") is not True or data.get("replay") is True:
        return None
    args = data.get("arguments")
    try:
        args = json.loads(args) if isinstance(args, str) and len(args) <= _MAX_RECORD else args
    except (ValueError, RecursionError):
        return None
    if not isinstance(args, dict):
        return None
    origin, target = _text(args.get("duplicate")), _text(args.get("survivor"))
    if re.fullmatch(_PAGE_NAME, origin) and re.fullmatch(_PAGE_NAME, target) and origin != target:
        return f"wiki/entities/{origin}.md", f"wiki/entities/{target}.md"
    return None


def load_index(root: Path, run_id: str, files: dict[str, str], *, max_file_bytes: int | None = None) -> TraceIndex:
    sources = SourceManifest.model_validate_json(read_verified(root, "sources.json", files["sources.json"]))
    batches = _read_manifest(root, run_id, "batches.json", files["batches.json"])
    if sources.run_id != run_id or not sources.confirmed or not sources.documents:
        raise ValueError("资料登记不可用。")
    citations = {item.cid: doc.doc_id for doc in sources.documents for item in doc.citations}
    batch_map = {_batch_no(item["batch_id"]): item["fragments"] for item in batches["batches"]}
    ranges = {item.cid: item.zh for doc in sources.documents for item in doc.citations}
    index = TraceIndex(root, run_id, sources, batch_map, ranges)
    if "pages.json" in files:
        _read_publication(index, files, citations)
    path = trace_path(root)
    if not 0 < path.stat().st_size <= (_MAX_FILE if max_file_bytes is None else max_file_bytes):
        raise ValueError("档案为空或超出可读大小。")
    seen: dict[str, int] = {}
    targets: dict[tuple[str, str], int] = {}  # 历史合并回执按同一调用匹配目标变更。
    pending: dict[tuple[str, str], list[tuple[int, int, ArchiveObject]]] = defaultdict(list)
    with path.open("rb") as stream:
        seq = 0
        position = 0
        while (record := _record(stream)) is not None:
            offset = stream.tell()  # 下一条记录的字节位置。
            seq += 1
            if record.get("seq") != seq or record.get("run_id") != run_id:
                raise ValueError("档案编号不连续或归属无效。")
            data, kind = record.get("data"), record.get("kind")
            if not isinstance(data, dict) or not isinstance(kind, str):
                raise ValueError("档案结构无效。")
            _index_entry(index, kind, data, seq, position, citations, targets, seen, pending)
            position = offset
    if not index.changes and not index.issues:
        raise ValueError("档案没有可展示的业务记录。")
    _set_display_names(index)
    return index


def _index_entry(index: TraceIndex, kind: str, data: ArchiveObject, seq: int, offset: int, citations: dict[str, str],
                 targets: dict[tuple[str, str], int], seen: dict[str, int],
                 pending: dict[tuple[str, str], list[tuple[int, int, ArchiveObject]]]) -> None:
    stage = _STAGES.get(_text(data.get("agent")), 0)
    batch = _batch_no(data.get("batch"))
    if kind == "尝试失败" and stage == 3 and batch in index.batches:
        index.check_failures.append((seq, batch, data.get("retry") is True))
    if kind == "尝试完成" and stage == 3 and batch in index.batches:
        index.checked_batches[batch] = seq
    if kind in {"工具回执", "通用文件核验"} and data.get("tool") == "resolve_issue":
        _index_receipt(index, seq, data, seen, citations)
    if kind == "解疑逐问提交":
        _index_receipt(index, seq, data, seen, citations, committed=True)
    if stage == 2 and kind in {"解疑逐问提交", "解疑完成实核"}:
        if kind == "解疑逐问提交":
            op, call = "解疑处置生效", _text(data.get("call_id"))
            sequence = data.get("sequence")
            if type(sequence) is not int or index.resolution_sequences.get(sequence) != (data.get("issue_id"), call):
                raise ValueError("文件变更无有效的逐问提交登记。")
        else:
            op, call = "解疑成功交付正文", ""
        for change_seq, change_offset, change_data in pending.pop((op, call), ()):
            _index_change(index, Change(change_seq, change_offset, stage, batch, op), change_data, citations)
    if kind == "工具回执" and stage == 4 and data.get("tool") == "merge_entity":
        if merged := _merge_args(data):
            origin, target = merged
            index.merges[origin] = Merge(origin, target, seq, targets.get((_text(data.get("call_id")), target)))
    path = _text(data.get("path"))
    if kind != "文件变更" or not stage or page_kind(path) is None:
        return
    operation = _text(data.get("operation"))
    if stage == 2 and operation in {"解疑处置生效", "解疑成功交付正文"}:
        # 文件变更先于生效清单落档。记录断尾时，普通追溯只展示已确认的候选变化。
        call = _text(data.get("call_id")) if operation == "解疑处置生效" else ""
        pending[operation, call].append((seq, offset, data))
        return
    change = Change(seq, offset, stage, batch, operation if operation in _OPERATIONS else "文件变更")
    _index_change(index, change, data, citations)
    if stage == 4 and operation == "合并身份":
        targets[_text(data.get("call_id")), path] = seq
    if stage == 4 and operation == "写入已核验的迁移标记":
        if marker := _MIGRATION.search(_text(data.get("after"))):
            target = f"wiki/entities/{marker[1]}.md"
            if target != path and target in index.pages:
                index.merges[path] = Merge(path, target, None, None, marker=seq)
