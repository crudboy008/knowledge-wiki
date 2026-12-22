"""通用模型 HTTP 收发的独立执行者。每个进程只承接一次请求。"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import socket
import ssl
import subprocess
import sys
import threading
from pathlib import Path
from typing import AsyncIterator, Callable

import httpx

_CHUNK_BYTES = 65_536
_CLOSE_SECONDS = 10
_KILL_CONFIRM_SECONDS = 2
_EXIT_WATCH_SECONDS = _CLOSE_SECONDS + _KILL_CONFIRM_SECONDS
_LOG = logging.getLogger(__name__)


def _windows_job(pid: int) -> int:
    """父进程持有不可继承的 Job 句柄。父进程退出时系统关闭子进程。"""
    import ctypes
    from ctypes import wintypes

    class BasicLimits(ctypes.Structure):
        _fields_ = [
            ("ProcessTime", ctypes.c_int64), ("JobTime", ctypes.c_int64), ("Flags", wintypes.DWORD),
            ("MinWorkingSet", ctypes.c_size_t), ("MaxWorkingSet", ctypes.c_size_t),
            ("ActiveProcesses", wintypes.DWORD), ("Affinity", ctypes.c_size_t),
            ("Priority", wintypes.DWORD), ("Scheduling", wintypes.DWORD),
        ]

    class ExtendedLimits(ctypes.Structure):
        _fields_ = [
            ("Basic", BasicLimits), ("Io", ctypes.c_uint64 * 6),
            ("MemoryLimits", ctypes.c_size_t * 4),
        ]

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CreateJobObjectW.argtypes = [ctypes.c_void_p, wintypes.LPCWSTR]
    kernel.CreateJobObjectW.restype = wintypes.HANDLE
    kernel.SetInformationJobObject.argtypes = [wintypes.HANDLE, ctypes.c_int, ctypes.c_void_p, wintypes.DWORD]
    kernel.AssignProcessToJobObject.argtypes = [wintypes.HANDLE, wintypes.HANDLE]
    kernel.OpenProcess.argtypes = [wintypes.DWORD, wintypes.BOOL, wintypes.DWORD]
    kernel.OpenProcess.restype = wintypes.HANDLE
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    job = kernel.CreateJobObjectW(None, None)
    if not job:
        raise ctypes.WinError(ctypes.get_last_error())
    try:
        limits = ExtendedLimits()
        limits.Basic.Flags = 0x2000  # JOB_OBJECT_LIMIT_KILL_ON_JOB_CLOSE
        if not kernel.SetInformationJobObject(job, 9, ctypes.byref(limits), ctypes.sizeof(limits)):
            raise ctypes.WinError(ctypes.get_last_error())
        process = kernel.OpenProcess(0x0101, False, pid)  # PROCESS_SET_QUOTA | PROCESS_TERMINATE
        if not process:
            raise ctypes.WinError(ctypes.get_last_error())
        try:
            if not kernel.AssignProcessToJobObject(job, process):
                raise ctypes.WinError(ctypes.get_last_error())
        finally:
            kernel.CloseHandle(process)
        return int(job)
    except BaseException:
        kernel.CloseHandle(job)
        raise


def _close_job(handle: int) -> None:
    import ctypes
    from ctypes import wintypes

    kernel = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel.CloseHandle.argtypes = [wintypes.HANDLE]
    kernel.CloseHandle(handle)


class WorkerLaunchError(Exception):
    """本地隔离执行者无法启动。"""


class WorkerExitUnconfirmed(Exception):
    """本地隔离执行者未能在收尾时限内确认退出。"""


class WorkerPermanentError(Exception):
    """隔离执行者确认当前连接配置有误。"""


class _PipeBody(httpx.AsyncByteStream):
    def __init__(self, reader: asyncio.StreamReader, request: httpx.Request) -> None:
        self._reader = reader
        self._request = request

    async def __aiter__(self) -> AsyncIterator[bytes]:
        while True:
            kind, data = await _read_frame(self._reader, self._request)
            if kind in (b"E", b"C") and not data:
                if kind == b"C":
                    _LOG.warning("隔离执行者已读完响应，关闭 HTTP 连接时异常")
                return
            if kind != b"B" or not data:
                raise httpx.ReadError("隔离传输报文无效", request=self._request)
            yield data


async def _read_frame(reader: asyncio.StreamReader, request: httpx.Request) -> tuple[bytes, bytes]:
    try:
        header = await reader.readexactly(5)
        length = int.from_bytes(header[1:], "big")
        if length > _CHUNK_BYTES:
            raise ValueError("隔离传输帧过长")
        data = await reader.readexactly(length)
    except (asyncio.IncompleteReadError, ValueError, OSError):
        raise httpx.ReadError("隔离传输连接结束", request=request) from None
    kind = header[:1]
    if kind == b"T":
        raise httpx.ReadError("隔离传输中断", request=request)
    if kind == b"P":
        raise WorkerPermanentError()
    return kind, data


class WorkerTransport(httpx.AsyncBaseTransport):
    """父进程只处理 IPC。退出可核对前保留调用者借出的许可。"""

    def __init__(self) -> None:
        self._starting: asyncio.Task[None] | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._job: int | None = None
        self._closing: asyncio.Task[None] | None = None
        self._sent = False
        self._exit_watch: asyncio.Task[None] | None = None

    @property
    def exit_confirmed(self) -> bool:
        return ((self._starting is None or self._starting.done())
                and (self._process is None or self._process.returncode is not None))

    async def _launch(self) -> None:
        try:
            # 不继承其他模型密钥、代理配置或安装路径。Windows 启动 Python 需要系统根目录。
            environment = {name: os.environ[name] for name in ("SystemRoot", "WINDIR") if name in os.environ}
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            self._process = await asyncio.create_subprocess_exec(
                sys.executable, "-IBu", str(Path(__file__).resolve()), str(os.getpid()),
                stdin=asyncio.subprocess.PIPE, stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.DEVNULL,
                env=environment, creationflags=flags,
            )
            if os.name == "nt":
                self._job = _windows_job(self._process.pid)
        except (OSError, RuntimeError, NotImplementedError):
            raise WorkerLaunchError() from None

    async def start(self) -> None:
        if self._starting is None:
            self._starting = asyncio.create_task(self._launch())
        await asyncio.shield(self._starting)

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        process = self._process
        if process is None or process.stdin is None or process.stdout is None or self._sent:
            raise WorkerLaunchError()
        self._sent = True
        command = {
            "url": str(request.url),
            "authorization": request.headers.get("authorization"),
            "session": request.headers.get("x-opencode-session"),
            "body": request.content.decode("utf-8"),
        }
        try:
            process.stdin.write(json.dumps(command, ensure_ascii=True).encode("ascii") + b"\n")
            await process.stdin.drain()
        except OSError:
            raise httpx.WriteError("无法向隔离传输提交请求", request=request) from None
        kind, data = await _read_frame(process.stdout, request)
        try:
            status, retry_after = json.loads(data)
            if kind != b"R" or type(status) is not int or not 100 <= status <= 599:
                raise ValueError
            headers = {} if retry_after is None else {"Retry-After": retry_after}
            return httpx.Response(status, headers=headers, stream=_PipeBody(process.stdout, request))
        except (TypeError, ValueError):
            raise httpx.ReadError("隔离传输响应头无效", request=request) from None

    async def aclose(self) -> None:
        if self._closing is None:
            self._closing = asyncio.create_task(self._close())
            self._closing.add_done_callback(_observe_reap)
        await asyncio.shield(self._closing)

    def release_after_exit(self, release: Callable[[], None], quarantine: Callable[[], None]) -> None:
        # 等待者可先结束。收尾观察只裁决这个执行者借出的槽一次。
        if self._exit_watch is None:
            self._exit_watch = asyncio.create_task(self._release_after_exit(release, quarantine))

    async def _release_after_exit(self, release: Callable[[], None], quarantine: Callable[[], None]) -> None:
        try:
            async with asyncio.timeout(_EXIT_WATCH_SECONDS):
                while not self.exit_confirmed:
                    await asyncio.sleep(0.1)
        except TimeoutError:
            if not self.exit_confirmed:
                quarantine()
                return
        release()

    async def _close(self) -> None:
        if self._starting is not None:
            try:
                async with asyncio.timeout(_CLOSE_SECONDS):
                    await asyncio.shield(self._starting)
            except WorkerLaunchError:
                pass  # Job 绑定可能失败，仍需回收已经启动的进程。
            except TimeoutError:
                self._starting.add_done_callback(self._reap_late_start)
                raise WorkerExitUnconfirmed() from None
        await self._reap()

    def _reap_late_start(self, started: asyncio.Task[None]) -> None:
        try:
            started.result()
        except (WorkerLaunchError, asyncio.CancelledError):
            pass
        reaping = asyncio.create_task(self._reap())
        reaping.add_done_callback(_observe_reap)

    async def _reap(self) -> None:
        process = self._process
        if process is None:
            return
        assert process.stdin is not None and process.stdout is not None
        process.stdin.close()
        draining = asyncio.create_task(_drain(process.stdout))
        try:
            try:
                async with asyncio.timeout(_CLOSE_SECONDS):
                    await process.wait()
            except TimeoutError:
                try:
                    process.kill()
                except ProcessLookupError:
                    pass
                except OSError:
                    if self._job is not None:
                        _close_job(self._job)
                        self._job = None
                try:
                    async with asyncio.timeout(_KILL_CONFIRM_SECONDS):
                        await process.wait()
                except TimeoutError:
                    raise WorkerExitUnconfirmed() from None
        finally:
            draining.cancel()
            await asyncio.gather(draining, return_exceptions=True)
            if self._job is not None:
                _close_job(self._job)
                self._job = None


def _observe_reap(reaping: asyncio.Task[None]) -> None:
    try:
        reaping.result()
    except (WorkerExitUnconfirmed, asyncio.CancelledError):
        pass


async def _drain(reader: asyncio.StreamReader) -> None:
    while await reader.read(_CHUNK_BYTES):
        pass


def _frame(kind: bytes, data: bytes = b"") -> None:
    sys.stdout.buffer.write(kind + len(data).to_bytes(4, "big") + data)
    sys.stdout.buffer.flush()


def _exit_on_parent_disconnect(stdin_fd: int) -> None:
    # 即便套接字卡住，父进程关闭管道时也会关闭本地网络连接。
    # 单条命令已读完，直接等管道关闭，避免退出时与解释器争用标准输入缓冲锁。
    os.read(stdin_fd, 1)
    os._exit(0)


def _arm_parent_death(parent_pid: int) -> None:
    if not sys.platform.startswith("linux"):
        return
    import ctypes
    import signal

    linux = ctypes.CDLL(None, use_errno=True)
    if linux.prctl(1, signal.SIGKILL, 0, 0, 0) != 0 or os.getppid() != parent_pid:  # PR_SET_PDEATHSIG
        os._exit(1)


def _permanent(error: BaseException) -> bool:
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, (ssl.SSLCertVerificationError, httpx.UnsupportedProtocol, httpx.InvalidURL)):
            return True
        if isinstance(cause, socket.gaierror) and cause.errno == socket.EAI_NONAME:
            return True
        cause = cause.__cause__
    return False


def _run(parent_pid: int) -> None:
    _arm_parent_death(parent_pid)
    data = sys.stdin.buffer.readline()
    if not data:
        return
    threading.Thread(target=_exit_on_parent_disconnect, args=(sys.stdin.fileno(),), daemon=True).start()
    body_complete = False
    try:
        command = json.loads(data)
        headers = {"Content-Type": "application/json", "Accept-Encoding": "identity"}
        if command["authorization"] is not None:
            headers["Authorization"] = command["authorization"]
        if command["session"] is not None:
            headers["x-opencode-session"] = command["session"]
        transport = httpx.HTTPTransport(trust_env=False, retries=0)
        with httpx.Client(transport=transport, trust_env=False, follow_redirects=False, timeout=None) as client:
            with client.stream("POST", command["url"], headers=headers, content=command["body"].encode("utf-8")) as response:
                _frame(b"R", json.dumps([response.status_code, response.headers.get("Retry-After")]).encode("ascii"))
                try:
                    for chunk in response.iter_bytes():
                        for offset in range(0, len(chunk), _CHUNK_BYTES):
                            _frame(b"B", chunk[offset:offset + _CHUNK_BYTES])
                except (httpx.HTTPError, OSError):
                    # HTTPX 在原始响应流耗尽后自动关闭，先设置 is_closed 再关连接。
                    body_complete = response.is_closed
                    raise
                body_complete = True
        _frame(b"E")
    except (httpx.HTTPError, httpx.InvalidURL, OSError) as error:
        if body_complete:
            _frame(b"C")
        else:
            _frame(b"P" if _permanent(error) else b"T")


if __name__ == "__main__":
    _run(int(sys.argv[1]))
