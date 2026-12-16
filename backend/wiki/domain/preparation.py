"""确定性标准化、证据登记和片段装批。"""

import csv
import re
from collections.abc import Mapping
from datetime import date
from io import StringIO
from itertools import accumulate
from pathlib import PurePath
from urllib.parse import urlparse

from .materials import (
    Batch, Citation, Fragment, LineRange, PreparedDocument, PreparedRun, SourceInput, digest,
)

DEFAULT_BATCH_CHARS = 120_000  # 每批解码后正文的软目标，含原有换行。
DEFAULT_FRAGMENT_CHARS = DEFAULT_BATCH_CHARS  # 兼容显式注入规模的离线调用者。
_LINE_PAGE_CHARS = 8_192  # 仅为工具单行交付换行，不能作为业务切点或模型容量判断。
_MAX_STANDARD_TEXT_BYTES = 16 * 1024 * 1024  # 工具按摘要核对完整标准文本时读取的字节上限。
INPUT_SUFFIXES = frozenset({".txt", ".md", ".csv"})
_TABLE_SEPARATOR = re.compile(r"\s*\|(?:\s*:?-{3,}:?\s*\|)+\s*\Z")
_HEADING = re.compile(r"^\s*#{1,6}\s+")
_LIST_ITEM = re.compile(r"^\s*(?:[-*+]\s+|\d+[.)]\s+|\d+、\s*)")
_SENTENCE_END = re.compile(r"(?:[。！？!?]+|\.(?!\d))[”’」』\"']*(?=\s|$|[^\x00-\x7f])")
_MARKDOWN_PIPE = re.compile(r"(?<!\\)\|")
_MARKDOWN_ALIGNMENT = re.compile(r":?-+:?\Z")
_SOURCE_PREFIX = "[SOURCE:"
_END_PUNCTUATION = re.compile(r"[。！？!?\.][”’」』\"']*\Z")


def text_lines(text: str) -> list[str]:
    """返回物理行，保留内部空行，行末换行之后不增加一行。"""
    return text.removesuffix("\n").split("\n")


def normalize(content: bytes) -> str:
    try:
        text = (content.decode("utf-8-sig").replace("\r\n", "\n").replace("\r", "\n")
                .replace("\u0085", "\n").replace("\u2028", "\n").replace("\u2029", "\n"))
    except UnicodeDecodeError:
        raise ValueError("无法读取 UTF-8 文本。") from None
    if not text.strip() or any(ord(character) < 32 and character not in "\n\t" for character in text):
        raise ValueError("材料为空或包含非文本控制字符。")
    return text


def _natural_ranges(lines: list[str], table_rows: set[int]) -> list[LineRange]:
    ranges: list[LineRange] = []
    first: int | None = None
    for number, line in enumerate(lines, 1):
        standalone = (number in table_rows or _HEADING.match(line) is not None or line.lstrip().startswith("> ")
                      or number == 1 and _original_source_header(line) is not None)
        new_item = _LIST_ITEM.match(line) is not None
        if not line.strip() or standalone or new_item:
            if first is not None:
                ranges.append((first, number - 1))
                first = None
            if standalone:
                ranges.append((number, number))
            elif new_item:
                first = number
        elif first is None:
            first = number
    if first is not None:
        ranges.append((first, len(lines)))
    return ranges


def _markdown_headers(lines: list[str]) -> dict[int, LineRange]:
    """用表格分隔行识别同表，登记每个数据行需要的表头。"""
    headers: dict[int, LineRange] = {}
    current: LineRange | None = None
    previous_cells = 0
    for number, line in enumerate(lines, 1):
        if _MARKDOWN_PIPE.search(line) is None:
            current, previous_cells = None, 0
            continue
        cells = _MARKDOWN_PIPE.split(line.strip().removeprefix("|").removesuffix("|"))
        if len(cells) == previous_cells and all(_MARKDOWN_ALIGNMENT.fullmatch(cell.strip()) for cell in cells):
            current = (number - 1, number)
        elif current is not None:
            headers[number] = current
        previous_cells = len(cells)
    return headers


def _csv_ranges(text: str) -> list[LineRange]:
    ranges: list[LineRange] = []
    reader = csv.reader(StringIO(text, newline=""), strict=True)
    previous = 0
    try:
        for row in reader:
            if row:
                ranges.append((previous + 1, reader.line_num))
            previous = reader.line_num
    except csv.Error:
        raise ValueError("CSV 引号记录无法完整解析或定位。") from None
    if not ranges:
        raise ValueError("表格没有可定位的记录。")
    return ranges


def _wrap_lines(
    lines: list[str], *, sentence_lines: set[int],
) -> tuple[list[str], tuple[tuple[int, int, int], ...], list[LineRange], set[int]]:
    """插入的分页换行有原列坐标，允许另外登记句末切点。"""
    output: list[str] = []
    origins: list[tuple[int, int, int]] = []
    physical: list[LineRange] = []
    sentence_ends: set[int] = set()
    for number, line in enumerate(lines, 1):
        first = len(output) + 1
        cuts: list[int] = []
        if number in sentence_lines:
            content_end = len(line.rstrip())
            cuts = [match.end() for match in _SENTENCE_END.finditer(line) if match.end() < content_end]
        start = 0
        for end in (*cuts, len(line)):
            while end - start > _LINE_PAGE_CHARS:
                stop = start + _LINE_PAGE_CHARS
                output.append(line[start:stop])
                origins.append((number, start, stop))
                start = stop
            output.append(line[start:end])
            origins.append((number, start, end))
            start = end
            if end != len(line) or _END_PUNCTUATION.search(line.rstrip()[-8:]):
                sentence_ends.add(len(output))
        physical.append((first, len(output)))
    return output, tuple(origins) if output != lines else (), physical, sentence_ends


def _sentence_ranges(span: LineRange, endings: set[int]) -> list[LineRange]:
    first, end = span
    ranges: list[LineRange] = []
    for number in range(first, end):
        if number in endings:
            ranges.append((first, number))
            first = number + 1
    ranges.append((first, end))
    return ranges


def _in_bounds(span: LineRange, lines: list[str]) -> bool:
    start, end = span
    return type(start) is int and type(end) is int and 1 <= start <= end <= len(lines)


def is_translation_wrapper(number: int, line: str) -> bool:
    """识别内置校译稿添加的版面行，正文标题只要有原文对应仍可定位。"""
    return (number == 1 and line.startswith("# ")
            or line.startswith("> 非官方中文译文 · ")
            or _TABLE_SEPARATOR.fullmatch(line) is not None)


def _paired_ranges(source: SourceInput, text: str, lines: list[str]) -> dict[LineRange, LineRange]:
    calibration = source.bilingual
    if source.en_bytes is None:
        if calibration is not None or source.original_bytes == b"":
            raise ValueError("双语定位需要英文文本，已归档原件不能为空。")
        return {}
    english = text_lines(normalize(source.en_bytes))
    if calibration is None or not calibration.mappings:
        raise ValueError("英文定位文本缺少已校译的行段及摘要。")
    original_sha = None if source.original_bytes is None else digest(source.original_bytes)
    if (calibration.zh_sha256 != digest(text.encode("utf-8"))
            or calibration.en_sha256 != digest(source.en_bytes)
            or calibration.original_sha256 != original_sha
            or source.original_bytes == b""):
        raise ValueError("中文、英文或原文件与校译摘要不一致。")
    result: dict[LineRange, LineRange] = {}
    last_end = 0
    for record in sorted(calibration.mappings, key=lambda record: record.zh):
        if (not _in_bounds(record.zh, lines) or not _in_bounds(record.en, english)
                or record.zh[0] <= last_end
                or not any(line.strip() for line in lines[record.zh[0] - 1:record.zh[1]])
                or not any(line.strip() for line in english[record.en[0] - 1:record.en[1]])):
            raise ValueError("双语校译行段越界、为空或中文行段重叠。")
        result[record.zh] = record.en
        last_end = record.zh[1]
    return result


def _unpaired_ranges(
    ranges: list[LineRange], lines: list[str], paired: Mapping[LineRange, LineRange],
) -> list[LineRange]:
    if not paired:
        return ranges
    coverage = {number for start, end in paired for number in range(start, end + 1)}
    unpaired: list[LineRange] = []
    for start, end in ranges:
        first: int | None = None
        for number in range(start, end + 1):
            line = lines[number - 1]
            if number in coverage or not line.strip() or is_translation_wrapper(number, line):
                if first is not None:
                    unpaired.append((first, number - 1))
                    first = None
            elif first is None:
                first = number
        if first is not None:
            unpaired.append((first, end))
    return unpaired


def check_standard_text_size(content: bytes) -> None:
    if len(content) > _MAX_STANDARD_TEXT_BYTES:
        raise ValueError("标准中文文本超过工具完整读取上限（16 MiB）。")


def normalize_source(source: SourceInput) -> tuple[str, str]:
    """核对已登记资料的格式和输入，返回统一换行的文本与扩展名。"""
    name = source.display_name
    if not name.strip() or any(character in name for character in "/\\:\r\n\0"):
        raise ValueError("文件名为空或包含路径和控制字符。")
    suffix = PurePath(name).suffix.lower()
    if suffix not in INPUT_SUFFIXES:
        raise ValueError("资料仅支持 TXT、Markdown（标记文档）和 CSV（逗号分隔表格）。")
    if source.source_date is not None:
        try:
            canonical_date = date.fromisoformat(source.source_date).isoformat()
        except ValueError:
            raise ValueError("资料披露日期格式无效。") from None
        if canonical_date != source.source_date:
            raise ValueError("资料披露日期格式无效。")
    if source.source_url is not None:
        url = urlparse(source.source_url)
        if url.scheme != "https" or not url.hostname or url.username or url.password:
            raise ValueError("登记的公开网页地址无效。")
    text = normalize(source.zh_bytes)
    check_standard_text_size(text.encode("utf-8"))
    return text, suffix


def prepare_document(doc_id: str, source: SourceInput, *, batch_chars: int | None = None) -> PreparedDocument:
    target = DEFAULT_BATCH_CHARS if batch_chars is None else batch_chars
    if target < 1:
        raise ValueError("批次软目标必须为正数字符数。")
    text, suffix = normalize_source(source)
    lines = text_lines(text)
    headers = _markdown_headers(lines) if suffix == ".md" else {}
    table_rows = headers.keys() | {row for first, last in headers.values() for row in (first, last)}
    ranges = _csv_ranges(text) if suffix == ".csv" else _natural_ranges(lines, table_rows)
    paired = _paired_ranges(source, text, lines)
    if suffix == ".csv" and not set(paired).issubset(ranges):
        raise ValueError("双语表格映射须保留每条完整中文记录。")

    unpaired = _unpaired_ranges(ranges, lines, paired) if suffix != ".csv" else []
    sentence_lines: set[int] = set()
    sentence_spans: set[LineRange] = set()
    if unpaired:
        lengths = list(accumulate(map(len, lines), initial=0))
        for start, end in unpaired:
            paragraph_chars = lengths[end] - lengths[start - 1] + end - start
            if (paragraph_chars <= target or start in table_rows or _HEADING.match(lines[start - 1])
                    or start == 1 and _original_source_header(lines[0]) is not None):
                continue
            sentence_lines.update(range(start, end + 1))
            sentence_spans.add((start, end))
    standard, origins, physical, endings = _wrap_lines(lines, sentence_lines=sentence_lines)

    def standard_range(span: LineRange) -> LineRange:
        return physical[span[0] - 1][0], physical[span[1] - 1][1]

    standard_pairs = {standard_range(zh): en for zh, en in paired.items()}
    if suffix == ".csv":
        spans = [standard_range(span) for span in ranges]
    else:
        # 整段保留经校对的中英文区间，其他正文可按自然边界定位。
        spans = list(standard_pairs)
        for span in unpaired:
            mapped = standard_range(span)
            spans.extend(_sentence_ranges(mapped, endings) if span in sentence_spans else [mapped])
    citations = tuple(
        Citation(f"{doc_id}-c{number:04d}", doc_id, span, standard_pairs.get(span))
        for number, span in enumerate(sorted(spans), 1)
    )
    if origins:
        text = "\n".join(standard) + ("\n" if text.endswith("\n") else "")
        check_standard_text_size(text.encode("utf-8"))
    return PreparedDocument(doc_id, source, text, citations, header=standard_range(ranges[0]) if suffix == ".csv" else None,
                            line_origins=origins, batch_chars=batch_chars)


def _original_source_header(first: str) -> str | None:
    candidate = first.strip()
    if candidate.startswith(_SOURCE_PREFIX) and candidate.endswith("]") and candidate[len(_SOURCE_PREFIX):-1].strip():
        return candidate
    try:
        parsed = urlparse(candidate)
        if parsed.scheme == "https" and parsed.hostname and not parsed.username and not parsed.password and not any(
            character.isspace() for character in candidate
        ):
            return candidate
    except ValueError:
        pass
    return None


def _line_offsets(document: PreparedDocument) -> tuple[str, list[str], list[int]]:
    text = normalize(document.source.zh_bytes)
    original = text_lines(text)
    lengths = list(accumulate((len(line) + 1 for line in original), initial=0))
    ends = [lengths[row - 1] + stop + (stop == len(original[row - 1]))
            for row, _, stop in document.line_origins] if document.line_origins else lengths[1:]
    ends[-1] = len(text)
    return text, original, ends


def _table_headers(document: PreparedDocument) -> dict[int, LineRange]:
    """将每个表格数据行映射至本表的列名与分隔行。辅助表头不另建证据或改变原件行号。"""
    if PurePath(document.source.display_name).suffix.lower() != ".md":
        return {}
    original = text_lines(normalize(document.source.zh_bytes))
    bounds: dict[int, LineRange] = {}
    if document.line_origins:
        for row, (number, _, _) in enumerate(document.line_origins, 1):
            bounds[number] = (bounds.get(number, (row, row))[0], row)
    else:
        bounds = {i: (i, i) for i in range(1, len(original) + 1)}
    return {bounds[row][0]: (bounds[first][0], bounds[last][1])
            for row, (first, last) in _markdown_headers(original).items()}


def _batch_segments(document: PreparedDocument, target: int) -> tuple[tuple[int, int, int, int], ...]:
    """构建可拼回母文档的分段。每项包含标准起止行、原字符起止位置。"""
    text, original, ends = _line_offsets(document)
    standard = text_lines(document.text)
    if len(text) <= target:
        return ((1, len(standard), 0, len(text)),)

    cuts = [item.zh[0] for item in document.citations[1:]]
    if PurePath(document.source.display_name).suffix.lower() == ".md":
        protected = {row for start, end in set(_table_headers(document).values()) for row in range(start + 1, end + 1)}
        cuts = [row for row in cuts if row not in protected]
        headings = [line for line in cuts if _HEADING.match(standard[line - 1])]
        if headings:
            sections = [1, *headings, len(standard) + 1]
            long_sections = [(start, end) for start, end in zip(sections, sections[1:])
                             if ends[end - 2] - (ends[start - 2] if start > 1 else 0) > target]
            cuts = sorted(set(headings).union(line for line in cuts if any(start < line < end for start, end in long_sections)))

    segments: list[tuple[int, int, int, int]] = []
    start, offset = 1, 0
    first_body = ends[document.header[1] - 1] if document.header else 0
    if _original_source_header(original[0]) is not None:
        first_body = max(first_body, len(original[0]) + 1)
    for boundary in cuts:
        end = boundary - 1
        stop = ends[end - 1]
        if stop - max(offset, first_body) >= target:
            segments.append((start, end, offset, stop))
            start, offset = boundary, stop
    segments.append((start, len(standard), offset, len(text)))
    return tuple(segments)


def prepare_batches(
    run_id: str,
    documents: tuple[PreparedDocument, ...],
    *,
    fragment_chars: int = DEFAULT_FRAGMENT_CHARS,
    batch_chars: int | None = None,
    fragment_layout: Mapping[str, tuple[LineRange, ...]] | None = None,
) -> PreparedRun:
    """先按资料装批，再在各实际分段标记处理范围，工具分次读取不改批。"""
    target = fragment_chars if batch_chars is None else batch_chars
    if target < 1 or fragment_chars < 1:
        raise ValueError("批次软目标必须为正数字符数。")
    layouts = fragment_layout or {}
    if layouts.keys() - {document.doc_id for document in documents}:
        raise ValueError("已确认片段范围的资料不属于本次清单。")

    batches: list[Batch] = []
    pending: list[Fragment] = []
    pending_chars = 0
    fragment_count = 0

    def batch(fragments: list[Fragment]) -> None:
        batches.append(Batch(f"b{len(batches) + 1:04d}", tuple(fragments)))

    for document in documents:
        if not document.citations:
            raise ValueError(f"{document.source.display_name} 中没有可处理的正文证据。")
        segments = _batch_segments(document, target)
        table_headers = _table_headers(document)
        source_header = _original_source_header(text_lines(normalize(document.source.zh_bytes))[0])
        source_header = source_header or document.source.display_name
        oversized = segments[-1][3] > target
        citation_index = 0
        layout = layouts.get(document.doc_id)
        line_ends = _line_offsets(document)[2] if layout is not None else []
        emitted_ranges: list[LineRange] = []
        for index, (start, end, offset, stop) in enumerate(segments, 1):
            bounds = tuple(piece for piece in layout if start <= piece[0] <= piece[1] <= end) if layout is not None else ((start, end),)
            if (not bounds or bounds[0][0] != start or bounds[-1][1] != end
                    or any(first_end + 1 != next_start for (_, first_end), (next_start, _) in zip(bounds, bounds[1:]))):
                raise ValueError("已确认片段必须在自然装批边界内连续完整地覆盖正文。")
            group: list[Fragment] = []
            for first, last in bounds:
                emitted_ranges.append((first, last))
                citations: list[str] = []
                while citation_index < len(document.citations) and document.citations[citation_index].zh[1] <= last:
                    item = document.citations[citation_index]
                    if item.zh[0] < first:
                        raise ValueError("装批边界切断了已登记的证据。")
                    citations.append(item.cid)
                    citation_index += 1
                if not citations:
                    raise ValueError("装批段没有可定位的正文证据。")
                fragment_count += 1
                previous_header = document.header or table_headers.get(first)
                auxiliary = (previous_header,) if previous_header and first > previous_header[1] else ()
                sub_offset = offset if first == start else line_ends[first - 2]
                sub_stop = stop if last == end else line_ends[last - 1]
                group.append(Fragment(f"f{fragment_count:04d}", document.doc_id, first, last, tuple(citations),
                                      auxiliary, sub_offset, sub_stop, source_header, index, len(segments)))
            if oversized:
                batch(group)
                continue
            if pending and pending_chars + stop - offset > target:
                batch(pending)
                pending.clear()
                pending_chars = 0
            pending.extend(group)
            pending_chars += stop - offset
        if citation_index != len(document.citations):
            raise ValueError("装批遗漏了已登记的正文证据。")
        if layout is not None and tuple(emitted_ranges) != layout:
            raise ValueError("已确认片段范围越界、重复或顺序错乱。")
    if pending:
        batch(pending)
    if not batches:
        raise ValueError("资料中没有可处理的正文片段。")
    return PreparedRun(run_id, documents, tuple(batches))
