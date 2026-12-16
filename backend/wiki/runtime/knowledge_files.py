"""在单次构建专用目录内落盘、复读和恢复候选知识文件。"""

from __future__ import annotations

import os
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from typing import BinaryIO
from pathlib import Path
from tempfile import TemporaryDirectory

from .protocol import RuntimeFailure

WIKI_DIRS = ("entities", "metrics", "relations", "open_questions")
_MAX_BYTES = 16 * 1024 * 1024  # 单个受控文本文件的字节上限，与工具读取上限相同。


def _safe_node(path: Path, *, directory: bool) -> os.stat_result:
    info = path.lstat()
    kind = stat.S_ISDIR if directory else stat.S_ISREG
    if (not kind(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or (not directory and info.st_nlink != 1)):
        raise RuntimeFailure("FORBIDDEN")
    return info


def safe_directory(path: Path) -> None:
    for ancestor in reversed((path, *path.parents)):
        _safe_node(ancestor, directory=True)


@contextmanager
def open_verified(path: Path) -> Iterator[BinaryIO]:
    safe_directory(path.parent)
    expected = _safe_node(path, directory=False)
    with path.open("rb") as source:
        opened = os.fstat(source.fileno())
        if not os.path.samestat(expected, opened) or opened.st_nlink != 1:
            raise RuntimeFailure("FORBIDDEN")
        yield source


def read_bytes(path: Path) -> bytes:
    with open_verified(path) as source:
        data = source.read(_MAX_BYTES + 1)
    if len(data) > _MAX_BYTES:
        raise RuntimeFailure("BUDGET_EXHAUSTED")
    return data


class CandidateFiles:
    """目录只供当前候选任务使用。角色失败不会越过内存暂存层。"""

    def __init__(self, root: Path) -> None:
        self.root = root  # 仅知识根目录，原文和构建产物另由应用管理。

    def initialize(self) -> None:
        safe_directory(self.root.parent)
        self.root.mkdir(exist_ok=True)
        safe_directory(self.root)
        if any(self.root.iterdir()):
            self.check({})
        else:
            for directory in WIKI_DIRS:
                self.root.joinpath(directory).mkdir()

    def check(self, expected: dict[Path, bytes], *, temporary: Path | None = None) -> None:
        safe_directory(self.root)
        actual: set[Path] = set()
        directories: set[str] = set()
        for entry in self.root.iterdir():
            if entry == temporary:
                continue
            if entry.name in WIKI_DIRS:
                _safe_node(entry, directory=True)
                directories.add(entry.name)
                actual.update(item.relative_to(self.root) for item in entry.iterdir())
            else:
                actual.add(entry.relative_to(self.root))
        if directories != set(WIKI_DIRS) or actual != expected.keys():
            raise RuntimeFailure("INVALID_RESULT")
        if any(read_bytes(self.root / path) != content for path, content in expected.items()):
            raise RuntimeFailure("INVALID_RESULT")

    def commit(self, before: dict[Path, bytes], after: dict[Path, bytes]) -> None:
        self.check(before)
        changed = [path for path, content in after.items() if before.get(path) != content]
        removed = before.keys() - after.keys()
        if not changed and not removed:
            return
        with TemporaryDirectory(prefix=".pending-", dir=self.root) as staging:
            base = Path(staging)
            additions = {path: base / f"new-{index}" for index, path in enumerate(changed)}
            backups = {path: base / f"old-{index}" for index, path in enumerate(before.keys() & (set(changed) | removed))}
            for path, staged in additions.items():
                staged.write_bytes(after[path])
            for path, backup in backups.items():
                backup.write_bytes(before[path])
            applied: list[Path] = []
            try:
                for path in changed:
                    additions[path].replace(self.root / path)
                    applied.append(path)
                for path in sorted(removed):
                    self.root.joinpath(path).unlink()
                    applied.append(path)
                self.check(after, temporary=base)
            except (OSError, RuntimeFailure):
                for path in reversed(applied):
                    if path in backups:
                        backups[path].replace(self.root / path)
                    else:
                        self.root.joinpath(path).unlink()
                self.check(before, temporary=base)
                raise
