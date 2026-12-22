"""将指定的本地 Wiki 复制为平铺的中文阅读目录。"""

from __future__ import annotations

import argparse
import json
import re
import stat
import unicodedata
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path, PureWindowsPath
from tempfile import TemporaryDirectory
from urllib.parse import quote

CATEGORIES = {"entities": "实体", "metrics": "指标", "relations": "关系", "open_questions": "构建疑问"}
PAGE_NAME = re.compile(r"[\w-]+\.md", re.ASCII)
SYSTEM_PAGES = {"_index.md", "_schema.md", "skill.md"}
RISK = re.compile(r"escalations(?:-section-[a-z0-9]+(?:-[a-z0-9]+)*)?\.md")
DOCUMENT_ID = re.compile(r"d[0-9]+", re.IGNORECASE)
SOURCE = re.compile(r"(?:metrics-|relations-)?(d[0-9]+)(?:-part-[0-9]+)?", re.IGNORECASE)
PLACEHOLDER = re.compile(r"(指标|关系)(?:\s*[（(]\s*来源\s*[:：]?\s*(d[0-9]+)\s*[）)])?", re.IGNORECASE)
FILENAME_LIMIT = 220  # 为常见文件系统的路径组件限制预留空间，以 UTF-8 字节计。
CATALOG_NAME = "中文阅读目录.md"


@dataclass(frozen=True)
class Page:
    path: Path  # 用于阅读目录定位原页。
    data: bytes  # 原始字节，复制时保留页首、链接与换行。
    title: str
    entity_type: str


def _entry_mode(path: Path, source: Path) -> int:
    info = path.lstat()
    is_reparse = getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
    if not stat.S_ISLNK(info.st_mode) and not is_reparse:
        return info.st_mode
    if not path.resolve(strict=True).is_relative_to(source):
        raise ValueError(f"源目录内的链接越界：{path.relative_to(source)}")
    return 0  # 源内链接也不复制。


def _pages(source: Path) -> Iterator[Path]:
    for entry in source.iterdir():
        risk = RISK.fullmatch(entry.name)
        try:
            mode = _entry_mode(entry, source)
        except FileNotFoundError:
            if entry.name in CATEGORIES or risk:
                raise
            continue
        if stat.S_ISREG(mode) and risk:
            yield entry
        elif stat.S_ISDIR(mode) and entry.name in CATEGORIES:
            for page in entry.iterdir():
                if (PAGE_NAME.fullmatch(page.name) and page.name.casefold() not in SYSTEM_PAGES
                        and stat.S_ISREG(_entry_mode(page, source))):
                    yield page


def _entity_type(header: list[str]) -> str:
    for index, line in enumerate(header):
        if not line.startswith("metadata:"):
            continue
        value = line.partition(":")[2].strip()
        if not value and index + 1 < len(header):
            match = re.fullmatch(r"[ \t]+type:[ \t]*(.*)", header[index + 1])
            return match[1].strip().strip("'\"") if match else ""
        try:
            metadata = json.loads(value)
        except ValueError:
            return ""
        kind = metadata.get("type") if isinstance(metadata, dict) else None
        return kind.strip() if isinstance(kind, str) else ""
    return ""


def _read_page(source: Path, path: Path) -> Page:
    relative = path.relative_to(source)
    real = path.resolve(strict=True)
    if not real.is_relative_to(source) or not real.is_file():
        raise ValueError(f"知识页不是源目录内的普通文件：{relative}")
    data = real.read_bytes()
    lines = data.decode("utf-8-sig").splitlines()
    header_end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), 0)
    header_end = header_end if lines and lines[0].strip() == "---" else 0
    fence = ""
    title = ""
    for line in lines[header_end + 1:] if header_end else lines:
        if marker := re.match(r" {0,3}(~{3,}|\x60{3,})(.*)", line):
            if not fence:
                fence = marker[1]
            elif marker[1].startswith(fence) and not marker[2].strip():
                fence = ""
        elif not fence and (heading := re.fullmatch(r" {0,3}#[ \t]+(.+)", line)):
            title = re.sub(r"[ \t]+#+[ \t]*$", "", heading[1]).strip()
            if title:
                break
    return Page(relative, data, title, _entity_type(lines[1:header_end]))


def _label(page: Page, documents: dict[str, str]) -> tuple[str, str]:
    directory = page.path.parent.name
    category = CATEGORIES.get(directory, "风险清单")
    if directory == "entities" and page.entity_type:
        category = page.entity_type
    title, stem = page.title, page.path.stem
    if directory in {"metrics", "relations"}:
        placeholder = PLACEHOLDER.fullmatch(title)
        placeholder_id = placeholder[2] if placeholder else None
        bare_id = DOCUMENT_ID.fullmatch(title)
        if not title or title.casefold() == stem.casefold() or bare_id or (placeholder and placeholder[1] == category):
            hint_id = title if bare_id else placeholder_id
            hint_id = hint_id.casefold() if hint_id else None
            source = SOURCE.fullmatch(stem)
            source_id = source[1].casefold() if source else hint_id
            title = documents.get(source_id, "") if source_id and hint_id in {None, source_id} else ""
            return category, title or f"来源名称待核（{source_id or stem}）"
    if not title or title == stem or (directory == "entities" and DOCUMENT_ID.fullmatch(title)):
        title = f"名称待核（{stem}）"
    return category, title


def _safe_filename(label: str, suffix: str) -> str:
    label = unicodedata.normalize("NFC", label)
    label = re.sub(r'[<>:"/\\|?*\x00-\x1f]', " ", label)
    label = " ".join(label.split()).strip(". ")
    extension = suffix + ".md"
    budget = FILENAME_LIMIT - len(extension.encode("utf-8"))
    prefix = label.encode("utf-8")[:budget].decode("utf-8", errors="ignore").rstrip(". ")
    if PureWindowsPath(prefix + extension).is_reserved():
        prefix = "_" + prefix.encode("utf-8")[:budget - 1].decode("utf-8", errors="ignore").rstrip(". ")
    return prefix + extension


def _output(pages: list[Page]) -> dict[str, bytes]:
    source_pages: dict[str, list[Page]] = {}
    for page in pages:
        if page.path.parent == Path("entities") and DOCUMENT_ID.fullmatch(page.path.stem):
            source_pages.setdefault(page.path.stem.casefold(), []).append(page)
    # 同一个原件编号匹配了多个实体页时，保留待核。排序或大小写不能决定归属。
    documents = {
        number: page.title
        for number, matches in source_pages.items() if len(matches) == 1
        for page in matches
        if page.entity_type in {"文档", "合同", "合同文档", "制度文件", ""}
        and page.title and not DOCUMENT_ID.fullmatch(page.title)
    }
    contents: dict[str, bytes] = {}
    catalog = [
        "# 中文阅读目录", "",
        "以下链接打开阅读副本，行末标注原 Wiki 内的相对路径。", "",
        "正文保留原始的 [[知识链接]] 和证据编号。可按原文件名查阅下列映射，同名需结合原分类或上下文识别。", "",
    ]
    used = {CATALOG_NAME.casefold()}
    for page in pages:
        category, title = _label(page, documents)
        label = f"{category} · {title}"
        name = _safe_filename(label, "")
        number = 2
        while name.casefold() in used:
            name = _safe_filename(label, f"（{number}）")
            number += 1
        used.add(name.casefold())
        contents[name] = page.data
        link = re.sub(r"([\[\]\x60*_~])", r"\\\1", name)
        catalog.append(f"- [{link}]({quote(name)}) · 原路径：`{page.path.as_posix()}`")
    contents[CATALOG_NAME] = ("\n".join(catalog) + "\n").encode("utf-8")
    return contents


def _require_new_destination(destination: Path) -> None:
    try:
        destination.lstat()
    except FileNotFoundError:
        return
    raise FileExistsError("副本目录已存在。")


def export_reading_copy(source: Path, destination: Path) -> int:
    source = source.resolve(strict=True)
    if not source.is_dir():
        raise ValueError("源 Wiki 必须是目录。")
    destination = destination.parent.resolve(strict=True) / destination.name
    _require_new_destination(destination)
    if source.is_relative_to(destination) or destination.is_relative_to(source):
        raise ValueError("源 Wiki 与副本目录不能重叠。")
    pages = [_read_page(source, path) for path in sorted(_pages(source))]
    if not pages:
        raise ValueError("指定目录没有可复制的知识页。")
    contents = _output(pages)
    # 先在同一父目录写完，成功后一次移入。中断时清理临时目录，重试可用原目标。
    with TemporaryDirectory(prefix=".阅读副本-", dir=destination.parent) as temporary:
        staged = Path(temporary) / "副本"
        staged.mkdir()
        for filename, data in contents.items():
            with (staged / filename).open("xb") as output:
                output.write(data)
        _require_new_destination(destination)
        staged.rename(destination)
    return len(pages)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path, metavar="原Wiki目录")
    parser.add_argument("destination", type=Path, metavar="新副本目录")
    args = parser.parse_args()
    try:
        count = export_reading_copy(args.source, args.destination)
    except (OSError, ValueError, RuntimeError) as exc:
        parser.exit(1, f"生成阅读副本失败：{exc}\n")
    print(f"已生成 {count} 份知识页及中文阅读目录。")


if __name__ == "__main__":
    main()
