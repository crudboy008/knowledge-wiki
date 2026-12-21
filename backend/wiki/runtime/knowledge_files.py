"""在单次构建专用目录内落盘、复读和恢复候选知识文件。"""

from __future__ import annotations

import os
import re
import stat
from collections.abc import Iterator
from contextlib import contextmanager
from typing import BinaryIO
from pathlib import Path
from tempfile import TemporaryDirectory

from ..application.build_records import record
from ..domain.materials import digest
from .files import QuestionDraft, StaleRevision
from .schema import DRAFT_QUESTION_FORMAT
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
    # 续接逐行扫描多段大型档案，放大顺序读取缓冲，避免逐个小块访问磁盘。
    with path.open("rb", buffering=1024 * 1024 if path.suffix == ".jsonl" else -1) as source:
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

    directories: tuple[str, ...] = WIKI_DIRS  # 允许的一级目录，候选页面和独立草稿区分别核对。

    def __init__(self, root: Path) -> None:
        self.root = root  # 仅知识根目录，原文和构建产物另由应用管理。

    def initialize(self) -> None:
        safe_directory(self.root.parent)
        self.root.mkdir(exist_ok=True)
        safe_directory(self.root)
        if any(self.root.iterdir()):
            self.check({})
        else:
            for directory in self.directories:
                self.root.joinpath(directory).mkdir()

    def check(
        self, expected: dict[Path, bytes], *, temporary: Path | None = None, content_paths: set[Path] | None = None,
    ) -> None:
        safe_directory(self.root)
        actual: set[Path] = set()
        directories: set[str] = set()
        for entry in self.root.iterdir():
            if entry == temporary:
                continue
            if entry.name in self.directories:
                _safe_node(entry, directory=True)
                directories.add(entry.name)
                actual.update(item.relative_to(self.root) for item in entry.iterdir())
            else:
                actual.add(entry.relative_to(self.root))
        if directories != set(self.directories) or actual != expected.keys():
            raise RuntimeFailure("INVALID_RESULT")
        paths = expected.keys() if content_paths is None else expected.keys() & content_paths
        if any(read_bytes(self.root / path) != expected[path] for path in paths):
            raise RuntimeFailure("INVALID_RESULT")

    def commit(self, before: dict[Path, bytes], after: dict[Path, bytes]) -> None:
        self._commit_files(before, after)

    def _commit_files(
        self, before: dict[Path, bytes], after: dict[Path, bytes], *, content_paths: set[Path] | None = None,
    ) -> None:
        self.check(before, content_paths=content_paths)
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
                self.check(after, temporary=base, content_paths=content_paths)
            except (OSError, RuntimeFailure):
                for path in reversed(applied):
                    if path in backups:
                        backups[path].replace(self.root / path)
                    else:
                        self.root.joinpath(path).unlink()
                self.check(before, temporary=base, content_paths=content_paths)
                raise


class QuestionDraftFiles(CandidateFiles):
    """独立于待发布知识页。只允许服务端从本次资料清单推导的草稿名。"""

    directories = ("open_questions",)

    def __init__(self, root: Path, sources: tuple[str, ...]) -> None:
        super().__init__(root)
        if any(not re.fullmatch(r"[a-zA-Z0-9_-]+", source) for source in sources):
            raise RuntimeFailure("FORBIDDEN")
        names = [f"questions-{source}{suffix}.md" for source in sources for suffix in ("", "-review")]
        if len({name.casefold() for name in names}) != len(names):
            raise RuntimeFailure("INVALID_RESULT")
        self._paths = {f"wiki/open_questions/{name}": Path("open_questions", name) for name in names}
        self._versions: dict[str, QuestionDraft] = {}  # 仅保留本轮当前稿，已删除路径也保留修订号。
        self._contents: dict[Path, bytes] = {}  # 与磁盘逐字节核对的当前文件，删除项不在内。

    def get(self, path: str) -> QuestionDraft:
        if path not in self._paths:
            raise RuntimeFailure("FORBIDDEN")
        item = self._versions.get(path, QuestionDraft())
        key = self._paths[path]
        if item.content is not None and read_bytes(self.root / key) != self._contents[key]:
            raise RuntimeFailure("INVALID_RESULT")
        return item

    def save(self, path: str, expected: int, content: str | None, call_id: str | None) -> QuestionDraft:
        previous = self.get(path)
        if previous.revision != expected:
            raise StaleRevision()
        if previous.content == content:
            return previous
        key = self._paths[path]
        following = self._contents.copy()
        if content is None:
            del following[key]
        else:
            following[key] = content.encode("utf-8")
            if len(following[key]) > _MAX_BYTES:
                raise RuntimeFailure("BUDGET_EXHAUSTED")
        if not self._versions:
            self.initialize()
        updated = QuestionDraft(expected + 1, content)
        # 草稿按来源独占。核对完整目录和本次操作的原稿，其他稿在读取或交接时各自核对。
        self._commit_files(self._contents, following, content_paths={key})
        try:
            # 草稿事件不进入旧版知识页恢复序列。登记事件按最终稿另行保留。
            record("疑问草稿变更", path=path, revision=updated.revision, call_id=call_id, draft_format=DRAFT_QUESTION_FORMAT,
                   operation="删除" if content is None else "创建" if previous.content is None else "修订",
                   before=previous.content, after=content,
                   before_sha256=digest(self._contents[key]) if key in self._contents else None,
                   after_sha256=digest(following[key]) if key in following else None)
        except Exception:
            self._commit_files(following, self._contents, content_paths={key})
            raise
        self._contents = following
        self._versions[path] = updated
        return updated
