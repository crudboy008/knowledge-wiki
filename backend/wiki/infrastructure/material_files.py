"""当前版本的受控路径、输入快照和资料清单。"""

import json
import re
from dataclasses import asdict, replace
from pathlib import Path, PurePosixPath
from typing import Any

from pydantic import BaseModel, ConfigDict, Field

from ..domain.materials import BilingualMap, LineMapping, LineRange, PreparedRun, SourceInput, UncheckedRange, digest
from ..domain.preparation import check_standard_text_size, is_translation_wrapper, normalize, normalize_source, text_lines

_IDENTIFIER = re.compile(r"[a-z][a-z0-9-]*\Z")


class FileEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    path: str  # 本版本目录内的受控相对路径。
    sha256: str  # 实际文件字节摘要。


class CitationEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    cid: str  # 版本内证据编号。
    zh: LineRange  # 标准中文起止物理行，含两端。
    en: LineRange | None  # 英文原文起止物理行，无对应时为空。


class DocumentEntry(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    doc_id: str  # 版本内资料编号。
    name: str  # 资料展示名称。
    date: str | None  # 已登记披露日期，未知为空。
    synthetic: bool  # 是否属于模拟资料。
    source_url: str | None  # 已登记公开原件地址，未登记为空。
    snapshot: FileEntry  # 未改写的中文输入快照。
    zh: FileEntry  # 标准中文文本。
    en: FileEntry | None  # 可选独立英文定位文本。
    original: FileEntry | None  # 可选独立原始文件。
    citations: tuple[CitationEntry, ...]  # 文档的已登记证据。
    line_origins: tuple[tuple[int, int, int], ...] = ()  # 标准行到原行及字符半开区间，未分页时留空。
    batch_chars: int | None = Field(default=None, gt=0)  # 准备标准文本时的正文字符软目标，历史版本缺省。


class SourceManifest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    run_id: str  # 构建编号，限定所有资料范围。
    confirmed: bool  # 本次资料快照是否经过外发确认。
    documents: tuple[DocumentEntry, ...]  # 按导入顺序保存的资料。


def json_bytes(value: object) -> bytes:
    return (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8")


def _safe_path(root: Path, relative: str) -> Path:
    parts = PurePosixPath(relative)
    if (not parts.parts or parts.is_absolute() or ".." in parts.parts or parts.as_posix() != relative
            or any("\\" in part or ":" in part for part in parts.parts)):
        raise ValueError("资料路径超出版本目录。")
    candidate = root.joinpath(*parts.parts)
    if candidate.resolve() != root.resolve().joinpath(*parts.parts):
        raise ValueError("资料路径存在不可用的链接。")
    return candidate


def run_directory(data_dir: Path, run_id: str) -> Path:
    if not _IDENTIFIER.fullmatch(run_id):
        raise ValueError("构建编号不符合本地路径规则。")
    return _safe_path(data_dir, f"runs/{run_id}")


def _paths(doc_id: str) -> tuple[str, str, str, str]:
    if not _IDENTIFIER.fullmatch(doc_id):
        raise ValueError("资料编号不符合本地路径规则。")
    return f"source/{doc_id}/zh.input", f"text/{doc_id}.txt", f"source/{doc_id}/en.txt", f"source/{doc_id}/original.bin"


def _write(root: Path, relative: str, content: bytes) -> None:
    path = _safe_path(root, relative)
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("xb") as file:
        file.write(content)


def read_verified(root: Path, relative: str, expected: str) -> bytes:
    content = _safe_path(root, relative).read_bytes()
    if digest(content) != expected:
        raise ValueError("文件摘要与版本登记不一致。")
    return content


def _entry(path: str, content: bytes | None) -> FileEntry | None:
    return None if content is None else FileEntry(path=path, sha256=digest(content))


def write_snapshots(root: Path, run: PreparedRun) -> None:
    for document in run.documents:
        source = document.source
        snapshot, _, en, original = _paths(document.doc_id)
        _write(root, snapshot, source.zh_bytes)
        if source.en_bytes is not None:
            _write(root, en, source.en_bytes)
        if source.original_bytes is not None:
            _write(root, original, source.original_bytes)


def preparation_bytes(run: PreparedRun) -> tuple[bytes, bytes]:
    """写入与只读恢复预览使用同一份规范清单。"""
    entries = []
    for document in run.documents:
        source = document.source
        snapshot, zh, en, original = _paths(document.doc_id)
        standard = document.text.encode("utf-8")
        entries.append(DocumentEntry(
            doc_id=document.doc_id, name=source.display_name, date=source.source_date,
            synthetic=source.simulated, source_url=source.source_url,
            snapshot=FileEntry(path=snapshot, sha256=digest(source.zh_bytes)),
            zh=FileEntry(path=zh, sha256=digest(standard)), en=_entry(en, source.en_bytes),
            original=_entry(original, source.original_bytes),
            line_origins=document.line_origins,
            batch_chars=document.batch_chars,
            citations=tuple(CitationEntry(cid=item.cid, zh=item.zh, en=item.en) for item in document.citations),
        ))
    manifest = SourceManifest(run_id=run.run_id, confirmed=True, documents=tuple(entries))
    sources = json_bytes(manifest.model_dump(mode="json"))
    batch_data = {"run_id": run.run_id, "batches": [asdict(batch) for batch in run.batches]}
    if run.inherited_batches:
        batch_data["inherited_batches"] = [asdict(batch) for batch in run.inherited_batches]
    batches = json_bytes(batch_data)
    return sources, batches


def write_preparation(root: Path, run: PreparedRun) -> tuple[str, str]:
    sources, batches = preparation_bytes(run)
    for document in run.documents:
        _write(root, _paths(document.doc_id)[1], document.text.encode("utf-8"))
    _write(root, "sources.json", sources)
    _write(root, "batches.json", batches)
    return digest(sources), digest(batches)


def _verify_line_origins(canonical: str, standard: str, doc: DocumentEntry) -> list[str]:
    """按登记的物理行和字符偏移核对标准文本。"""
    original = text_lines(canonical)
    if not doc.line_origins:
        if canonical != standard:
            raise ValueError("标准文本已分行，缺少可回溯的原文行映射。")
        return original
    lines = text_lines(standard)
    if len(lines) != len(doc.line_origins) or canonical.endswith("\n") != standard.endswith("\n"):
        raise ValueError("标准文本与原文行映射不一致。")
    row, offset = 1, 0
    for line, (source_row, start, end) in zip(lines, doc.line_origins, strict=True):
        if source_row != row or row > len(original) or start != offset:
            raise ValueError("原文行映射跳行、重叠或缺少字符。")
        original_line = original[row - 1]
        if not (start < end <= len(original_line) or start == end == 0 and not original_line):
            raise ValueError("原文行映射的字符区间无效。")
        if line != original_line[start:end]:
            raise ValueError("标准文本与原文行映射的内容不一致。")
        if end == len(original_line):
            row, offset = row + 1, 0
        else:
            offset = end
    if row != len(original) + 1:
        raise ValueError("原文行映射未完整覆盖原件。")
    return original


def _verify_citations(
    doc: DocumentEntry, original: list[str], lines: list[str], english: list[str],
) -> tuple[LineMapping, ...]:
    """校验证据位置，并恢复已校译的母文档行段。"""
    def check_gap(first: int, end: int) -> None:
        for line_number in range(first, end):
            if not lines[line_number - 1].strip():
                continue
            row = doc.line_origins[line_number - 1][0] if doc.line_origins else line_number
            if not english or not is_translation_wrapper(row, original[row - 1]):
                raise ValueError("来源清单有正文行缺少证据定位。")

    if not doc.citations:
        raise ValueError("来源清单缺少可回查证据。")
    pairs: list[LineMapping] = []
    previous = 0
    for index, item in enumerate(doc.citations, 1):
        first, last = item.zh
        if (item.cid != f"{doc.doc_id}-c{index:04d}" or not previous < first <= last <= len(lines)
                or not any(line.strip() for line in lines[first - 1:last])):
            raise ValueError("来源清单的引用编号或标准文本行段无效。")
        check_gap(previous + 1, first)
        previous = last
        if item.en is None:
            continue
        en_first, en_last = item.en
        if not (1 <= en_first <= en_last <= len(english) and any(line.strip() for line in english[en_first - 1:en_last])):
            raise ValueError("英文原文行段越界或为空。")
        if doc.line_origins:
            zh_first, start, _ = doc.line_origins[first - 1]
            zh_last, _, end = doc.line_origins[last - 1]
            if start != 0 or end != len(original[zh_last - 1]):
                raise ValueError("双语证据未覆盖完整校译行段。")
        else:
            zh_first, zh_last = first, last
        pairs.append(LineMapping((zh_first, zh_last), item.en))
    check_gap(previous + 1, len(lines) + 1)
    if english and not pairs:
        raise ValueError("英文定位文本缺少已校译的行段。")
    return tuple(pairs)


def read_source(root: Path, document: DocumentEntry) -> SourceInput:
    snapshot, zh_path, en_path, original_path = _paths(document.doc_id)
    if (document.snapshot.path != snapshot or document.zh.path != zh_path
            or (document.en is not None and document.en.path != en_path)
            or (document.original is not None and document.original.path != original_path)):
        raise ValueError("来源清单包含与资料编号不匹配的路径。")
    chinese = read_verified(root, snapshot, document.snapshot.sha256)
    standard = read_verified(root, zh_path, document.zh.sha256)
    check_standard_text_size(standard)
    english = None if document.en is None else read_verified(root, en_path, document.en.sha256)
    original = None if document.original is None else read_verified(root, original_path, document.original.sha256)
    if original == b"":
        raise ValueError("已归档原件不能为空。")
    source = SourceInput(document.name, chinese, document.date, document.source_url, document.synthetic, english, original)
    canonical, _ = normalize_source(source)
    standard_text = standard.decode("utf-8")
    original_lines = _verify_line_origins(canonical, standard_text, document)
    english_lines = [] if english is None else text_lines(normalize(english))
    # 来源清单、批次清单、登记库行段和发布文件仍由存储层分别核对摘要和归属。
    pairs = _verify_citations(document, original_lines, text_lines(standard_text), english_lines)
    if document.en is None:
        return source
    bilingual = BilingualMap(digest(canonical.encode("utf-8")), document.en.sha256, pairs,
                             None if document.original is None else document.original.sha256)
    return replace(source, bilingual=bilingual)


def published_digest(root: Path, relative: str) -> str:
    if relative not in {"plan.json", "report.json", "pages.json"} and (
        not relative.startswith("wiki/") or not relative.endswith(".md")
    ):
        raise ValueError("发布清单包含不可登记的文件类型。")
    return digest(_safe_path(root, relative).read_bytes())


def report_unchecked(report: dict[str, Any]) -> tuple[UncheckedRange, ...]:
    maintenance = report.get("withdrawal", report.get("append", {}))
    return tuple(UncheckedRange(**item)
                 for item in (*maintenance.get("inherited_unchecked", report.get("inherited_unchecked", [])), *report.get("unchecked", [])))
