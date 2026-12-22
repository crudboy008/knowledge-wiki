"""专用网页审计在共享冲突时保留同目录的原子补记。"""
from __future__ import annotations

import ctypes
import os
import re
import sys
from collections.abc import Iterator
from ctypes import wintypes
from pathlib import Path
from tempfile import NamedTemporaryFile

from ..runtime.knowledge_files import open_verified, safe_directory

if sys.platform == "win32":
    import msvcrt

    _kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    _kernel.CreateFileW.argtypes = [wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, wintypes.LPVOID,
                                   wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE]
    _kernel.CreateFileW.restype = wintypes.HANDLE
    _kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    _kernel.CloseHandle.restype = wintypes.BOOL

_FILE_APPEND_DATA = 0x0004
_SHARE_READ_WRITE_DELETE = 0x0007
_OPEN_ALWAYS = 4
_FILE_ATTRIBUTE_NORMAL = 0x0080
_ERROR_SHARING_VIOLATION = 32
_PART_NAME = re.compile(r"审计-[a-z0-9_]{8}\.jsonl")


def _open_append(path: Path) -> int | None:
    """只在原生打开明确遇到共享冲突时返回空。此时尚未取得可写句柄。"""
    flags = os.O_WRONLY | os.O_APPEND | getattr(os, "O_BINARY", 0)
    if sys.platform != "win32":
        return os.open(path, flags | os.O_CREAT, 0o600)
    raw = _kernel.CreateFileW(str(path), _FILE_APPEND_DATA, _SHARE_READ_WRITE_DELETE, None,
                             _OPEN_ALWAYS, _FILE_ATTRIBUTE_NORMAL, None)
    if raw == ctypes.c_void_p(-1).value:
        code = ctypes.get_last_error()
        if code == _ERROR_SHARING_VIOLATION:
            return None
        raise ctypes.WinError(code)
    try:
        # Windows 句柄本身指定追加权限，避免由 CRT 作独立的寻址和写入。
        return msvcrt.open_osfhandle(raw, flags & ~os.O_APPEND)
    except OSError:
        _kernel.CloseHandle(raw)
        raise


def _parts(path: Path) -> Path:
    return path.with_name(path.name + ".补记")


def append_audit_line(path: Path, line: bytes) -> None:
    """一条完整记录只选择一个写入位置，写入及关闭失败均向上传递。"""
    fd = _open_append(path)
    if fd is not None:
        try:
            if os.write(fd, line) != len(line):
                raise OSError("审计主文件写入不完整。")
        finally:
            os.close(fd)
        return

    directory = _parts(path)
    directory.mkdir(exist_ok=True)
    safe_directory(directory)
    stream = NamedTemporaryFile(dir=directory, prefix="审计-", suffix=".tmp", delete=False)
    temporary = Path(stream.name)
    try:
        with stream:
            stream.write(line)
            stream.flush()
            os.fsync(stream.fileno())
        temporary.rename(temporary.with_suffix(".jsonl"))
    except BaseException:
        temporary.unlink(missing_ok=True)
        raise


def read_audit_lines(path: Path) -> Iterator[bytes]:
    """复读原文件及已提交补记。未提交临时文件不可作为核对证据。"""
    try:
        with open_verified(path) as stream:
            yield from stream
    except FileNotFoundError:
        pass
    directory = _parts(path)
    try:
        safe_directory(directory)
    except FileNotFoundError:
        return
    for entry in sorted(directory.iterdir()):
        if not _PART_NAME.fullmatch(entry.name):
            continue
        with open_verified(entry) as stream:
            line = stream.readline(1024 * 1024)
            if not line.endswith(b"\n") or stream.read(1):
                raise ValueError("审计补记没有一条完整记录。")
            yield line
