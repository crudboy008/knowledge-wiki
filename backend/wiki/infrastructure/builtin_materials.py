"""加载本机登记的现场小样，无网络读取。"""

import json
from dataclasses import replace
from pathlib import Path

from pydantic import BaseModel, ConfigDict

from ..domain.materials import BilingualMap, BuiltinSample, LineMapping, LineRange, SourceInput, digest
from ..domain.preparation import is_translation_wrapper, normalize, prepare_document, text_lines
from .material_files import FileEntry, read_verified

_SMALL_CASE = (
    ("05", "05-初始并购公告"),
    ("07", "07-修订协议公告"),
    ("08", "08-交割公告"),
)

_REVIEW_CASE = "扩展案例/十份短版审阅"
_REVIEW_REFERENCES = "扩展案例/重点摘译"
_REVIEW_DIGEST = "7cc57a80f33ae948691f0eb244ee0221b1b3e69c91aa747f1d8e50ff38c37e72"  # 已审阅的中英定位清单字节摘要。


class _RegisteredSample(BaseModel):
    model_config = ConfigDict(strict=True)
    id: str  # 样例准备编号，仅用于匹配离线白名单。
    source_url: str  # 已登记的公开披露地址。
    filed: str  # 披露日期，格式为年-月-日。
    synthetic: bool  # 是否为模拟材料。
    small: bool  # 是否属于本机现场小样。
    original: FileEntry | None  # 原始文件入口，三份小样均未取得原件字节。
    english: FileEntry  # 英文定位文本登记。
    chinese: FileEntry  # 校译中文文本登记。
    mapping: FileEntry  # 离线对齐文件登记。


class _Pair(BaseModel):
    model_config = ConfigDict(strict=True)
    zh_range: LineRange  # 独立中文闭区间，从一开始。
    en_range: LineRange  # 独立英文闭区间，从一开始。


class _Calibration(BaseModel):
    model_config = ConfigDict(strict=True)
    id: str  # 对应样例准备编号。
    source_url: str  # 对应公开披露地址。
    english: FileEntry  # 对齐使用的英文文件和摘要。
    chinese: FileEntry  # 对齐使用的中文文件和摘要。
    segments: tuple[_Pair, ...]  # 按离线记录登记的双语片段。


class _ReviewDocument(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    id: str  # 已审阅的资料序号，按 01 到 10 登记。
    chinese: FileEntry  # 审阅目录下的中文构建输入及字节摘要。
    english: FileEntry  # 重点摘译目录下的英文定位文本及字节摘要。
    source_url: str  # 已登记的公开出处，仅用于显示。
    filed: str | None  # 公开披露日期，格式为年-月-日，模拟资料为空。
    synthetic: bool  # 是否为模拟资料，最后两份为真。
    original: FileEntry | None  # 重点摘译目录下的归档原件及字节摘要，未归档时为空。
    maps: tuple[_Pair, ...]  # 该资料中已审阅的中文和英文行段。


class _ReviewManifest(BaseModel):
    model_config = ConfigDict(strict=True)
    documents: tuple[_ReviewDocument, ...]  # 按审阅清单原顺序保留的全部十份材料。


def load_builtin_samples(sample_root: Path) -> dict[str, BuiltinSample]:
    """加载三公告及可选的本机十份短版。短版校验失败时隐藏该选项。"""
    result = _load_small_case(sample_root)
    try:
        result["review10"] = _load_review_case(sample_root)
    except (OSError, ValueError, RuntimeError):
        # 本机选装资料可能缺失、被改写或含路径链接（包括循环链接）。
        pass
    return result


def _load_review_case(sample_root: Path) -> BuiltinSample:
    manifest = _ReviewManifest.model_validate_json(
        read_verified(sample_root, f"{_REVIEW_CASE}/中英定位.json", _REVIEW_DIGEST),
    )
    if tuple(row.id for row in manifest.documents) != tuple(f"{i:02d}" for i in range(1, 11)):
        raise ValueError("十份短版的资料编号或顺序不符合已审清单。")

    documents = []
    for number, row in enumerate(manifest.documents, 1):
        if (row.synthetic != (number >= 9) or not row.chinese.path.startswith(f"中文/{row.id}-")
                or not row.english.path.startswith(f"english/{row.id}-")
                or (row.original is not None and not row.original.path.startswith(f"original/{row.id}-"))):
            raise ValueError("十份短版的模拟资料标记或文件归属不符合已审清单。")
        zh = read_verified(sample_root, f"{_REVIEW_CASE}/{row.chinese.path}", row.chinese.sha256)
        en = read_verified(sample_root, f"{_REVIEW_REFERENCES}/{row.english.path}", row.english.sha256)
        original = None
        if row.original is not None:
            original = read_verified(sample_root, f"{_REVIEW_REFERENCES}/{row.original.path}", row.original.sha256)
        bilingual = BilingualMap(
            digest(normalize(zh).encode("utf-8")), row.english.sha256,
            tuple(LineMapping(item.zh_range, item.en_range) for item in row.maps),
            None if row.original is None else row.original.sha256,
        )
        source = SourceInput(
            Path(row.chinese.path).name, zh, row.filed, row.source_url, row.synthetic, en, original, bilingual,
        )
        document = prepare_document(f"d{number:04d}", source)
        if len(document.citations) != len(row.maps) or any(item.en is None for item in document.citations):
            raise ValueError("十份短版存在未完整对齐的正文证据。")
        documents.append(source)
    return BuiltinSample("十份中文短版 · 并购与财务（含两份模拟资料）", tuple(documents))


def _load_small_case(sample_root: Path) -> dict[str, BuiltinSample]:
    """缺少离线样例清单时返回空白名单，已有登记损坏时明确拒绝。"""
    manifest_path = sample_root / "manifest.json"
    if not manifest_path.exists():
        return {}
    raw_records = json.loads(manifest_path.read_bytes())["documents"]
    samples = []
    for index, stem in _SMALL_CASE:
        matches = [row for row in raw_records if row["id"] == index]
        if len(matches) != 1:
            raise ValueError("现场样例缺少唯一的登记编号。")
        entry = _RegisteredSample.model_validate(matches[0])
        expected_paths = (f"chinese/{stem}.md", f"english/{stem}.txt", f"mappings/{stem}.json")
        if ((entry.chinese.path, entry.english.path, entry.mapping.path) != expected_paths
                or entry.original is not None or not entry.small or entry.synthetic):
            raise ValueError("现场样例登记与本机勘验白名单冲突。")
        zh = read_verified(sample_root, entry.chinese.path, entry.chinese.sha256)
        en = read_verified(sample_root, entry.english.path, entry.english.sha256)
        mapping = _Calibration.model_validate_json(
            read_verified(sample_root, entry.mapping.path, entry.mapping.sha256),
        )
        if (mapping.id != entry.id or mapping.source_url != entry.source_url
                or mapping.chinese != entry.chinese or mapping.english != entry.english):
            raise ValueError("对齐文件所指资料或摘要与本机登记不匹配。")
        source = SourceInput(
            f"{stem}.md", zh, entry.filed, entry.source_url, entry.synthetic, en,
            bilingual=BilingualMap(digest(normalize(zh).encode("utf-8")), entry.english.sha256, tuple(
                LineMapping(item.zh_range, item.en_range) for item in mapping.segments
            )),
        )
        document = prepare_document(f"d{index}", source)
        if any(item.en is None for item in document.citations):
            raise ValueError("现场样例存在未校译定位的正文证据。")
        lines = text_lines(document.text)
        if any(is_translation_wrapper(number, lines[number - 1]) for item in document.citations
               for number in range(item.zh[0], item.zh[1] + 1)):
            raise ValueError("现场样例把译稿提示或排版行登记成了事实证据。")
        samples.append(source)
    result = {"demo": BuiltinSample("并购交易 · 三份公告全文", tuple(samples))}
    # 现场可另选原文摘段，全文入口保留。只取校译过的完整证据行，绝不把答案写入选材。
    excerpts = tuple(_excerpt(doc, positions) for doc, positions in zip(
        samples, ((51, 63), (51, 53), (51, 53, 55, 87)), strict=True,
    ))
    result["excerpts"] = BuiltinSample("三公告摘段 · 价格变更与交割（非全文）", excerpts)
    return result


def _excerpt(source: SourceInput, positions: tuple[int, ...]) -> SourceInput:
    """摘录保留本地英文原稿及行号。中文行重新编号，来源文件名注明原译文位置。"""
    if source.bilingual is None:
        raise ValueError("摘段缺少原始段落对齐。")
    pairs = {row.zh: row.en for row in source.bilingual.mappings}
    lines = text_lines(normalize(source.zh_bytes))
    if any((i, i) not in pairs for i in positions):
        raise ValueError("未找到完整对齐段落，不生成未核对的摘段。")
    text = "\n\n".join(lines[i - 1] for i in positions) + "\n"
    data = text.encode("utf-8")
    aligned = tuple(LineMapping((2 * n + 1, 2 * n + 1), pairs[(i, i)]) for n, i in enumerate(positions))
    name = f"{Path(source.display_name).stem}摘段（中文原第{'、'.join(map(str, positions))}行）.md"
    return replace(source, display_name=name, zh_bytes=data,
                   bilingual=replace(source.bilingual, zh_sha256=digest(data), mappings=aligned))


_ARCHIVE_DIGEST = "5d1757262f7145c09de08fdb9f486c1691d743fcaeb79919086181347fdc63d1"  # 本次审核的历史说明文件摘要。


def load_archives(sample_root: Path) -> tuple[dict[str, str], ...]:
    """只可展示已单独审阅的本地历史说明，不接入检索、构建、流或临时聊天。"""
    try:
        body = read_verified(sample_root, "历史演示-三公告摘段.md", _ARCHIVE_DIGEST).decode("utf-8")
    except (OSError, ValueError):
        return ()
    return ({
        "title": "三公告摘段 · 价格沿革和交割复核",  # 本地单列的历史材料标题。
        "recorded_at": "2026-12-14T22:41:02+08:00",  # 原始构建的本机发布时间，含时区。
        "markdown": body,  # 仅包含经核实的公开材料和本次演示数据。
    },)
