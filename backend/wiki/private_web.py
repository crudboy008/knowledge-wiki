"""专用网页的数据根和进程锁。"""

from __future__ import annotations

import os
import stat
import sys
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path

from fastapi.staticfiles import StaticFiles

_ROOT_MARKER = ".private-web"
_LOCK_FILE = ".private-web.lock"
_DIRS = frozenset({"audit", "data", "samples"})
_GIB = 1024**3
DEFAULT_BATCH_CHARS = 6000
DEFAULT_TRACE_MAX_GIB = 16
DEFAULT_CONCURRENCY = 5


def is_private_web_path(path: Path) -> bool:
    """识别已有桌面归属标记的根目录及其子路径。"""
    resolved = path.resolve()
    return any(os.path.lexists(parent / _ROOT_MARKER) for parent in (resolved, *resolved.parents))


class PrivateWebAssets(StaticFiles):
    """复用开发版页面资源，普通构建附带的历史评测目录不对专用网页开放。"""

    def lookup_path(self, path: str) -> tuple[str, os.stat_result | None]:
        parts = Path(os.path.normpath(path)).parts
        if parts and parts[0].casefold() == "evaluation":
            return "", None
        return super().lookup_path(path)


@dataclass(frozen=True)
class PrivateWebRoot:
    root: Path  # 首次必须为空的本机外置目录，使用绝对路径。
    batch_chars: int = DEFAULT_BATCH_CHARS  # 每批正文软目标，按资料的实际边界切分。
    trace_max_gib: int = DEFAULT_TRACE_MAX_GIB  # 已归档记录按行扫描时的文件大小上限，单位 GiB。

    trial: Path | None = None  # 识别旧五批试跑启动参数，供入口拒绝。

    trial_resume: str | None = None  # 旧启动命令的历史任务标识。
    concurrency: int = DEFAULT_CONCURRENCY  # 该网页实例的批调度与模型发送上限。

    def __post_init__(self) -> None:
        if self.trial_resume is not None and self.trial is None:
            raise ValueError("五批试跑续接须指定本机监控目录。")
        if type(self.batch_chars) is not int or self.batch_chars < 1:
            raise ValueError("正文软批目标必须为正整数。")
        if type(self.trace_max_gib) is not int or not 1 <= self.trace_max_gib <= 64:
            raise ValueError("档案上限须在 1 至 64 GiB 之间。")
        if type(self.concurrency) is not int or self.concurrency < 1:
            raise ValueError("并发上限必须为正整数。")

    @property
    def data(self) -> Path:
        return self.root / "data"

    @property
    def samples(self) -> Path:
        return self.root / "samples"

    @property
    def audit(self) -> Path:
        return self.root / "audit"

    @property
    def trace_bytes(self) -> int:
        return self.trace_max_gib * _GIB

    @contextmanager
    def hold(self, project: Path) -> Iterator[None]:
        from .runtime.knowledge_files import open_verified, safe_directory

        root = self.root
        if (
            not root.is_absolute() or root.drive.startswith("\\\\") or root.resolve() != root
            or root.is_relative_to(project) or project.is_relative_to(root)
            or any((ancestor / ".git").exists() for ancestor in (root, *root.parents))
        ):
            raise ValueError("请选择项目目录之外无路径重定向的本机绝对路径。")
        if any(os.path.lexists(ancestor / _ROOT_MARKER) for ancestor in root.parents):
            raise ValueError("已有专用网页根目录，不可在其内部再建专用根目录。")
        if not root.exists():
            safe_directory(root.parent)
            root.mkdir(exist_ok=True)
        safe_directory(root)
        marker = root / _ROOT_MARKER
        marker_body = b"wiki-private-web-v1\n" + os.fsencode(root) + b"\n"
        # 先检查归属，再尝试锁定，以免在不属于本入口的旧目录中留下锁文件。
        if not (marker.exists() or {entry.name for entry in root.iterdir()} <= {_LOCK_FILE}):
            raise ValueError("专用网页首次只能使用空目录。")
        with _exclusive_lock(root / _LOCK_FILE):
            entries = {entry.name for entry in root.iterdir()}
            if _ROOT_MARKER not in entries:
                if entries != {_LOCK_FILE}:
                    raise ValueError("专用网页首次只能使用空目录。")
                with marker.open("xb") as target:
                    target.write(marker_body)
            with open_verified(marker) as source:
                if source.read(len(marker_body) + 1) != marker_body:
                    raise ValueError("目录归属标记不符。")
            if not entries <= {_ROOT_MARKER, _LOCK_FILE, *_DIRS}:
                raise ValueError("专用根目录中存在非本入口管理的文件。")
            for name in _DIRS:
                directory = root / name
                directory.mkdir(exist_ok=True)
                safe_directory(directory)
            if any(self.samples.iterdir()):
                raise ValueError("专用网页的样例目录必须始终为空。")
            _check_tree(self.data)  # 旧代理审计目录仅保留归属，不纳入启动查验。
            yield


def _check_tree(root: Path) -> None:
    from .runtime.knowledge_files import _safe_node

    for entry in root.iterdir():
        if stat.S_ISDIR(entry.lstat().st_mode):
            _safe_node(entry, directory=True)
            _check_tree(entry)
        else:
            _safe_node(entry, directory=False)


@contextmanager
def _exclusive_lock(path: Path) -> Iterator[None]:
    from .runtime.knowledge_files import _safe_node

    flags = os.O_RDWR | getattr(os, "O_BINARY", 0)
    try:
        handle = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        expected = _safe_node(path, directory=False)
        handle = os.open(path, flags)
        if not os.path.samestat(expected, os.fstat(handle)):
            os.close(handle)
            raise ValueError("锁文件在打开时被替换。")
    try:
        try:
            if sys.platform == "win32":
                import msvcrt

                msvcrt.locking(handle, msvcrt.LK_NBLCK, 1)
            else:
                import fcntl

                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise ValueError("此专用网页数据根已有运行进程。") from None
        yield
    finally:
        os.close(handle)  # 文件关闭时释放系统锁，锁文件保留供下一次复用。
