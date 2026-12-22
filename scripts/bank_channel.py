"""独立银行评测和专用网页进程共用的订阅保护与代理回执核验。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import re
import secrets
import subprocess
import time
from collections import Counter
from collections.abc import AsyncGenerator, AsyncIterator, Callable
from contextlib import aclosing, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, cast

from backend.wiki.infrastructure.audit_append import append_audit_line
from backend.wiki.model_route import BANK_EVAL, BANK_MODEL, MAGPIE_BASE_URL, MODEL, MODEL_CONFIG_PATH, ROOT, project_key
from backend.wiki.runtime.archive import ArchiveFailure, current_inquiry, current_request, record_transport
from backend.wiki.runtime.gateway import ApplicationModel, ConfirmedLocalToolLoop, TransportDiagnostics, _opencode_session
from backend.wiki.runtime.protocol import DeliveryStopped, ErrorCode, ModelReply, ModelRequest, RejectedModelReply, RuntimeFailure, TextDelta

from scripts.trial_guard import TrialGuard, TrialStop

RUN = ROOT / "artifacts/evaluations/银行制度14份81题/首轮"
CONFIG = Path.home() / ".config/magpie"
SHORT = BANK_MODEL.split("/", 1)[1]
LOG = CONFIG / "usage.jsonl"
PROVIDER = CONFIG / "providers.json"
_TERMINAL_FIELDS = (
    "provider", "host", "req", "model", "served", "status", "in", "out",
    "reasoning", "cache_read", "cache_write", "tries", "stop", "upstream_status",
)
PROXY_RETRY_COOLDOWN = 30  # 本地读取结束后，等待已发请求的最终回执，单位秒。
_TRANSIENT_HTTP_STATUS = (500, 502, 503, 504)
RECEIPT_TIMEOUT = 8  # 已拿到模型响应后，等待可关联回执的秒数。
RECEIPT_POLL_INTERVAL = 0.1  # 代理用量日志的轮询间隔，单位秒。


def now() -> str:
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def append(path: Path, data: dict[str, Any]) -> None:
    with path.open("a", encoding="utf-8") as f:
        f.write(json.dumps({"时间": now(), **data}, ensure_ascii=False) + "\n")


def audit_provider() -> bytes:
    """不打印、不存档代理密钥。仅接受本机原有的单供应商订阅配置。"""
    raw = PROVIDER.read_bytes()
    providers = json.loads(raw)["providers"]
    if len(providers) != 1:
        raise ValueError("本机供应商配置已变化，请重新核实回退设置")
    provider = providers[0]
    if (provider["id"] != "opencode-go" or provider["preset"] != "opencode-go"
            or provider["chat"] != "https://opencode.ai/inference/go/openai/v1"
            or not provider.get("key")
            or any(k for k,v in provider.items() if v and "fallback" in k.lower())):
        raise ValueError("代理渠道或回退配置不匹配")
    return hashlib.sha256(raw).digest()


def cli(*args: str) -> str:
    return subprocess.run(["magpie", *args], capture_output=True, timeout=30,
                          encoding="utf-8", errors="replace", check=True).stdout.strip()


class SubscriptionExhausted(ValueError):
    """仅限代理明确返回零余量。"""


def quota(path: Path) -> None:
    """仅供独立银行评测入口沿用，专用网页不查订阅余量。"""
    view, = json.loads(cli("quota", "opencode-go", "--json"))
    meters = {w["name"]: w["remaining"] for w in view["windows"]}
    if view["provider"] != "opencode-go" or set(meters) != {"5 hours", "7 days", "Month"}:
        raise ValueError("无法核实订阅窗口")
    read_at = view["readAt"]
    append(path / "订阅额度.jsonl", {"读取": read_at, "剩余百分比": meters})
    if min(meters.values()) <= 0:
        raise SubscriptionExhausted("订阅窗口已无可确认的剩余用量")


def verify(path: Path) -> None:
    if not BANK_EVAL or MODEL != BANK_MODEL or project_key() is not None:
        raise ValueError("未启用独立评测配置")
    _verify_route(path)
    quota(path)


def _verify_route(path: Path, *, private_web: bool = False) -> bytes:
    digest = audit_provider()
    route = {
        "请求路由": MODEL, "速度": "未核验" if private_web else "常规",
        "供应商": "OpenCode Go", "配置回退": False, "应用直连": False,
    }
    if not private_web:
        offered = cli("model", "efforts", MODEL).split("·")[0].strip()
        tier = cli("model", "tier", MODEL)
        if "high" not in offered.split() or tier != MODEL + ": usual":
            raise ValueError("代理模型档位不匹配")
        route["可用推理档"] = offered
    append(path / "渠道核验.jsonl", route)
    return digest


def official_receipt(row: dict[str, Any]) -> dict[str, Any]:
    """只截取本次调用的非敏感计量字段，绝不保存响应正文、请求体、凭据。"""
    return {k: row.get(k) for k in (
        "route_id", "t", "provider", "host", "req", "model", "served", "effort", "in", "out",
        "reasoning", "cache_read", "cache_write", "ms", "status", "swapped", "tries", "handed_on", "stop",
    )}


def _audit_time(value: object) -> str | None:
    if not isinstance(value, str) or not 16 <= len(value) <= 40:
        return None
    try:
        return datetime.fromisoformat(value).isoformat(timespec="milliseconds")
    except ValueError:
        return None


def _audit_int(value: object, minimum: int = 0, maximum: int = 2**63 - 1) -> int | None:
    return value if type(value) is int and minimum <= value <= maximum else None


def _private_audit_receipt(row: dict[str, Any]) -> dict[str, Any]:
    """仅给专用网页审计保留约定类型和取值，原回执仍在内存中校验。"""
    allowed = {
        "provider": ("opencode-go", "magpie"), "host": ("opencode.ai",),
        "req": (BANK_MODEL,), "model": (SHORT, BANK_MODEL), "served": (SHORT, BANK_MODEL),
        "effort": ("none", "minimal", "low", "medium", "high", "xhigh", "max"),
        "stop": ("stop", "tool_calls", "length", "content_filter", "end_turn"),
    }
    safe = {key: row[key] if row.get(key) in values else None for key, values in allowed.items()}
    for key in ("in", "out", "reasoning", "cache_read", "cache_write", "ms", "ttft_ms", "tries"):
        safe[key] = _audit_int(row.get(key))
    for key in ("swapped", "handed_on"):
        safe[key] = row[key] if type(row.get(key)) is bool else None
    route = row.get("route_id")
    safe["route_id"] = (
        route if isinstance(route, str) and re.fullmatch(r"[0-9]{1,20}|[0-9a-fA-F-]{32,36}", route)
        else _audit_int(route, 1)
    )
    safe["t"] = _audit_time(row.get("t"))
    safe["status"] = _audit_int(row.get("status"), 100, 599)
    return safe


def _route_key(route: object) -> str | None:
    return str(route) if type(route) in (int, str) and route else None


def session_tag(session: str) -> str:
    """只留不含业务数据的关联摘要，原生会话和响应编号不进普通日志。"""
    return hashlib.sha256(session.encode("utf-8")).hexdigest()[:32]


def _terminal_signature(row: dict[str, Any], session: object, response: object) -> tuple[object, ...]:
    """核对同笔终态的路由和计量内容，文件时间与传输耗时不参与归属。"""
    return (session, response if response != "" else None, *(row.get(key) for key in _TERMINAL_FIELDS),
            *(bool(row.get(key)) for key in ("rejected", "swapped", "handed_on")))


def _approved_route(row: dict[str, Any], *, private_web: bool = False) -> bool:
    return (row.get("provider") == "opencode-go" and row.get("host") == "opencode.ai"
            and row.get("req") == BANK_MODEL and row.get("model") == SHORT
            and (private_web or row.get("effort") == "high") and not row.get("swapped"))


def routed(row: dict[str, Any], *, private_web: bool = False) -> bool:
    return (_approved_route(row, private_web=private_web) and row.get("served") in (SHORT, BANK_MODEL)
            and not row.get("handed_on"))


def local_loop(row: dict[str, Any], *, private_web: bool = False) -> bool:
    """只识别代理明确声明未外发的工具循环阻断。此回复不得交给应用消费。"""
    error = str(row.get("err"))
    return (row.get("provider") == "magpie" and row.get("rejected") is True
            and row.get("req") == row.get("model") == BANK_MODEL and row.get("status") == 200
            and row.get("in") == row.get("out") == 0
            and not any(row.get(k) for k in ("host", "served", "swapped", "handed_on", "tries"))
            and (private_web or not row.get("effort"))
            and error.startswith("tool loop: the same tool call got the same result ")
            and error.endswith("; answered by magpie, sent nowhere"))


@dataclass
class _PendingRetry:
    row: dict[str, Any]  # 已脱敏的暂态代理回执，超时后写入失败档。
    session: str | None  # 共用通道的关联键，专用网页取物理请求号，其他入口取会话号。
    response: str | None  # 代理记录的响应编号，只在内存中使用。
    endpoint: str | None  # 已知的代理请求端点，只在内存中比较。
    provider_key_id: str | None  # 密钥标识，只在内存中比较，不是密钥正文。
    deadline: float | None  # 请求仍在传输或核验时为空，异常退出后按单调时间计秒。

    def matches(self, row: dict[str, Any], session: str | None, response: str | None) -> bool:
        return (
            (not self.session or not session or self.session == session)
            and (not self.response or not response or self.response == response)
            and (self.endpoint is None or self.endpoint == row.get("ep"))
            and (self.provider_key_id is None or self.provider_key_id == row.get("providerKeyId"))
        )


@dataclass
class _StrictFailure:
    row: dict[str, Any] = field(repr=False)  # 已归属复用问答轮的失败终态原回执，仅在内存中待统一核对。
    signature: tuple[object, ...] = field(repr=False)  # 路由与终态比对字段，同条精确重复只认一次。
    audited: bool = False  # 已写入一次未核实的失败审计。


class _AwaitProxyRecovery(Exception):
    """发送回调发现代理在冷却，当前请求尚未交给传输层。"""


class _PrivateSlots(asyncio.Semaphore):
    """未确认终态的传输继续占有原许可，由后续代理回执释放。"""

    def __init__(self, capacity: int, *, carried: int = 0) -> None:
        if not 0 <= carried < capacity:
            raise ValueError("无可用在途名额")
        # 旧段未结名额在本段全程不归还，不能被新请求的收尾释放。
        super().__init__(capacity - carried)
        self.capacity = capacity - carried
        self.held: set[str] = set()  # 已退出本地读取但尚未核实代理终态的物理请求。
        self._retain = ContextVar[bool | None]("private_web_retain_slot", default=None)

    async def __aenter__(self) -> None:
        await super().__aenter__()
        self._retain.set(False)

    async def __aexit__(self, *args: object) -> None:
        if not self._retain.get():
            self.release()
        self._retain.set(None)

    def admitted(self) -> bool:
        return self._retain.get() is False

    def retain(self, request_key: str) -> None:
        self.held.add(request_key)
        self._retain.set(True)

    def resolve(self, request_key: str) -> None:
        self.held.remove(request_key)
        self.release()

    def release_stopped(self) -> None:
        # 停机状态已生效，唤醒排队请求，让它们立即收到停止错误。
        for request_key in tuple(self.held):
            self.resolve(request_key)


class Channel(ApplicationModel):
    """请求前核对配置，所有在途任务共享停止信号。上游订阅负责实时拒绝超限。"""

    _private_web = False

    def __init__(self, path: Path) -> None:
        super().__init__(stream=True, protected_subscription=self._private_web)
        self.path = path
        self.digest = audit_provider()
        self.last = time.monotonic()
        self.trial: TrialGuard | None = None  # 仅五批试跑启用。
        self.gate_lock = asyncio.Lock()
        self.offset = LOG.stat().st_size
        self.receipts: list[dict[str, Any]] = []
        self.pending_retries: dict[int | str, _PendingRetry] = {}  # 按代理路由编号等待同笔请求完成。
        self.active_sessions: Counter[str] = Counter()  # 正在传输或核实的数量，专用网页按物理请求归属。
        self._private_slots: _PrivateSlots | None = None
        self._interrupted: dict[str, int | str] = {}  # 同一笔未核实上游终态的代理中断记录。
        self._stopped = False  # 专用网页的内存停止标记在审计落盘失败时仍生效。
        self._used_routes: dict[str, tuple[object, ...]] = {}  # 已消费路由的比对字段，仅存内存。
        self._completed_requests: set[str] = set()  # 终态封存本笔，不封存整段对话。
        self._wire_requests: dict[str, str] = {}  # 传输会话到唯一未决请求，含等待迟到终态的请求。
        self._request_wires: dict[str, str] = {}  # 逐笔保留会话归属，供已消费路由核对。
        self._known_wires: set[str] = set()  # 已结束对话的陌生路由不能被当成无关流量。
        self._build_requests: set[str] = set()  # 需要严格核验两端响应编号的建库请求。
        self._route_owner: dict[str, tuple[str, object, object]] = {}  # 请求、端点与账号标识仅在内存核对。
        self._wire_owner: dict[str, tuple[object, object]] = {}  # 同一对话的上游端点和账号不可替换。
        self._late_scan: asyncio.Task[None] | None = None  # 仅有待核回执时读本机日志，不发模型请求。
        self._diagnostics: dict[str, TransportDiagnostics] = {}  # 未交付响应只与同一笔流的编号核对。
        self._account: str | None = None  # 已核实单一配置下，首笔绑定代理实际使用的账号标识。
        self._log_identity = LOG.stat().st_ino  # 换文件后旧偏移不可用于归属新回执。
        self.stop_file = path / "停止.json"
        self.stop_code: ErrorCode = "CHANNEL_STOPPED"  # 共用首次停止原因，队列内请求不得重新归因。
        self.sessions: set[str] = set()  # 渠道关联键，专用网页为物理请求号，其余入口沿用原生会话编号。
        self._local_loops: dict[str, int | None] = {}  # 代理确认未外发的工具循环及其推理词元数。
        self._build_tool_requests: set[str] = set()  # 仅专用提取、核查与解疑可走本机循环拒绝分流。
        self._local_candidates: dict[str, dict[str, Any]] = {}  # 本机拒绝候选须与当前传输交叉核对。
        self._local_routes: dict[str, str] = {}  # 终态重复时也须核对原本机拒绝理由。
        self._inquiry_requests: set[str] = set()  # 专用网页问答请求，只用于判定其会话能否稳定关联。
        self._strict_inquiry: set[str] = set()  # 复用问答会话的后续轮，须以双方一致且未用过的响应号关联。
        self._reusable_wires: set[str] = set()  # 前轮均以有效一致响应号结清的问答会话，后续轮才可复用。
        self._wire_responses: dict[str, set[str]] = {}  # 问答会话已消费的响应号，旧号重放不得串账。
        self._strict_failures: dict[str, list[_StrictFailure]] = {}  # 复用会话待统一核对的失败终态，已去精确重复。

    def _route_allowed(self) -> bool:
        return BANK_EVAL and MODEL == BANK_MODEL

    def halt(self, reason: str, *, exhausted: bool = False) -> None:
        if not self._stopped and not self.stop_file.exists():
            self._stopped = self._private_web
            self.stop_code = "SUBSCRIPTION_EXHAUSTED" if exhausted else "CHANNEL_STOPPED"
            try:
                append(self.stop_file, {"原因": reason})
            finally:
                if self._private_slots is not None:
                    self._private_slots.release_stopped()

    def _append_audit(self, filename: str, data: dict[str, Any]) -> None:
        path = self.path / filename
        if not self._private_web or self.trial is not None:
            append(path, data)
            return
        line = (json.dumps({"时间": now(), **data}, ensure_ascii=False) + "\n").encode("utf-8")
        try:
            append_audit_line(path, line)
        except OSError as error:
            try:
                self.halt("本机渠道审计未能完整保存")
            except OSError as stop_error:
                raise ArchiveFailure() from stop_error
            raise ArchiveFailure() from error

    def check_running(self) -> None:
        if self._stopped or self.stop_file.exists():
            raise RuntimeFailure(self.stop_code)

    def trial_check(self) -> None:
        if self.trial:
            try:
                self.trial.check()
            except (TrialStop, OSError) as error:
                self.halt(str(error) if isinstance(error, TrialStop) else "监控文件不可读")
                self.check_running()

    def trial_receipt(self, session: str, turn: int, tokens: int, hits: object) -> None:
        if self.trial:
            try:
                self.trial.receipt(session, turn, tokens, hits)
            except TrialStop as error:
                self.halt(str(error))

    async def gate(self) -> None:
        try:
            if self.stop_file.exists() or audit_provider() != self.digest or not self._route_allowed():
                raise ValueError("渠道停止")
            async with self.gate_lock:
                if self.sessions or self._used_routes:
                    self.collect()
                self.check_running()
                if self.trial:
                    self.trial.check()
                # 专用网页只处理网关实际返回的拒绝。独立评测沿用原订阅策略。
                if not self._private_web and time.monotonic() - self.last > 60:
                    await asyncio.to_thread(quota, self.path)
                    self.last = time.monotonic()
        except ArchiveFailure:
            raise
        except TrialStop as error:
            self.halt(str(error))
        except SubscriptionExhausted:
            self.halt("订阅窗口已无剩余额度", exhausted=True)
        except Exception:
            self.halt("渠道已停止或无法确认渠道状态")
        self.check_running()
        await self._wait_for_recovery()

    async def _wait_for_recovery(self) -> None:
        while self.pending_retries:
            self.collect()
            self.check_running()
            if self.pending_retries:
                await asyncio.sleep(RECEIPT_POLL_INTERVAL)

    def _audit_receipt(self, row: dict[str, Any]) -> dict[str, Any]:
        return _private_audit_receipt(row) if self._private_web else official_receipt(row)

    def _gateway_rejected(self, reason: str) -> None:
        self.halt("网关明确拒绝：" + reason, exhausted=reason == "额度不足")

    def _finish_private_error(self, row: dict[str, Any], request_key: str) -> None:
        """代理给出了明确的单笔失败终态，按原请求归还名额，不生成成功回执。"""
        route_id = row["route_id"]
        if self._interrupted.get(request_key, route_id) != route_id:
            self.halt("代理失败终态与中断记录路由不符")
            return
        self.pending_retries.pop(route_id, None)
        self._used_routes[str(route_id)] = _terminal_signature(row, request_key, row.get("response_id"))
        self._completed_requests.add(request_key)

    def _strict_seen(self, request_key: str) -> str | None:
        """复用问答会话本笔传输实际读到的唯一响应号，未读到或前后不一时为空。"""
        diagnostic = self._diagnostics.get(request_key)
        return None if diagnostic is None or diagnostic.response_conflict else diagnostic.response_id

    def _strict_conflict(self, request_key: str, row: dict[str, Any]) -> bool:
        """代理回执带号时，不得是本会话已结清的旧号，也不得与本笔已读到的实际响应号不同。"""
        response = row.get("response_id")
        if response is None or response == "":
            return False
        seen = self._strict_seen(request_key)
        return (not isinstance(response, str) or not response.strip()
                or response in self._wire_responses.get(self._request_wires.get(request_key) or "", set())
                or (seen is not None and response != seen))

    def _stash_strict_failure(self, request_key: str, row: dict[str, Any]) -> None:
        """复用问答轮的失败终态在收集循环中只暂存，同条精确重复只认一次。"""
        signature = (_route_key(row.get("route_id")), *_terminal_signature(row, request_key, row.get("response_id")))
        stash = self._strict_failures.setdefault(request_key, [])
        if all(item.signature != signature for item in stash):
            stash.append(_StrictFailure(row, signature))

    def _audit_strict_failures(self, request_key: str) -> None:
        """未能确认的暂存失败只写一次未核实审计。"""
        for item in self._strict_failures.get(request_key, ()):
            if not item.audited:
                item.audited = True
                self._append_audit("代理失败.jsonl", {**self._audit_receipt(item.row), "编号": request_key,
                                                    "已核实终态": False})

    def _close_strict(self, request_key: str) -> bool:
        """复用问答轮在传输结束后，对同一扫描收齐的成功与失败候选统一核对。

        有且仅有一笔且响应号与本轮实际响应一致、未消费、路由未用时才结清；多笔或冲突停发，无号或未见实际号待核。
        """
        if request_key in self.active_sessions:
            return False
        successes = [(index, row) for index, row in enumerate(self.receipts) if row["_session"] == request_key]
        failures = self._strict_failures.get(request_key, [])
        total = len(successes) + len(failures)
        if not total:
            return False
        row = successes[0][1] if successes else failures[0].row
        response = row["_response"] if successes else row.get("response_id")
        route = row["route_id"]
        seen = self._strict_seen(request_key)
        spent = self._wire_responses.get(self._request_wires.get(request_key) or "", set())
        if total > 1 or (isinstance(response, str) and response != "" and (
                response in spent or (seen is not None and response != seen))):
            self._audit_strict_failures(request_key)
            self.halt("复用问答轮的终态候选多于一笔，或响应标识重放、不符")
            raise RuntimeFailure(self.stop_code)
        if seen is None or not isinstance(response, str) or response != seen:
            # 本轮实际响应号未知或候选无号，无法排除旧轮额外终态，保留待核且不释放许可。
            self._audit_strict_failures(request_key)
            return False
        if (type(route) not in (int, str) or not route or _route_key(route) in self._used_routes
                or self._interrupted.get(request_key, route) != route
                or (bool(successes) and (not routed(row, private_web=self._private_web) or bool(row.get("本机拦截"))))):
            self._audit_strict_failures(request_key)
            self.halt("复用问答轮的终态候选路由已用或与中断记录不符")
            raise RuntimeFailure(self.stop_code)
        if successes:
            self.receipts.pop(successes[0][0])
            self.pending_retries.pop(route, None)
            self._remember_private_terminal(request_key, row)
            self._interrupted.pop(request_key, None)
            self._append_audit("代理终态.jsonl", {"编号": request_key, **self._audit_receipt(row), "已核实终态": True,
                                                "状态": "终态已核实，模型响应未交付"})
            return True
        self._finish_private_error(row, request_key)
        if request_key not in self._completed_requests:
            return False
        failures[0].audited = True
        self._strict_failures.pop(request_key, None)
        self._interrupted.pop(request_key, None)
        self._append_audit("代理失败.jsonl", {**self._audit_receipt(row), "编号": request_key, "已核实终态": True})
        return True

    def _private_owner(self, row: dict[str, Any], wire: object, route: str | None) -> str | None:
        """日志入口只在此处把原生会话翻译成本机请求号。旧路由优先于当前轮。"""
        key: str | None
        consumed = self._used_routes.get(route) if route is not None else None
        owner = (row.get("ep"), row.get("providerKeyId"))
        if consumed is not None and route is not None:
            key = str(consumed[0])
            if (self._request_wires.get(key) != wire
                    or consumed != _terminal_signature(row, key, row.get("response_id"))
                    or self._route_owner.get(route) != (key, *owner)
                    or (route in self._local_routes and self._local_routes[route] != row.get("err"))):
                self._append_audit("代理冲突.jsonl", {"编号": key, "代理": self._audit_receipt(row)})
                self.halt("代理追加的回执与已消费路由冲突")
            return None
        key = self._wire_requests.get(wire) if isinstance(wire, str) else None
        if key is None:
            if (isinstance(wire, str) and wire in self._known_wires) or route in self._route_owner:
                self.halt("未知路由或已登记的请求归属不符")
            return None
        if route is None or key in self._completed_requests:
            self.halt("当笔代理回执缺少路由或存在额外终态")
            return None
        if self._route_owner.setdefault(route, (key, *owner)) != (key, *owner):
            self.halt("代理路由的端点或账号归属变化")
            return None
        if key in self._build_requests and row.get("provider") == "opencode-go":
            endpoint, account = owner
            if (endpoint != "/v1/chat/completions" or not isinstance(account, str) or not account.strip()
                    or self._account is not None and account != self._account):
                self.halt("专用建库的代理端点或账号归属不符")
                return None
            self._account = account
            conversation = self._request_wires[key]
            if self._wire_owner.setdefault(conversation, owner) != owner:
                self.halt("对话的代理端点或账号归属变化")
                return None
        return key

    def _end_private_request(self, key: str) -> None:
        self.sessions.discard(key)
        self._build_tool_requests.discard(key)
        self._build_requests.discard(key)
        self._inquiry_requests.discard(key)
        self._strict_inquiry.discard(key)
        self._strict_failures.pop(key, None)
        self._diagnostics.pop(key, None)
        self._interrupted.pop(key, None)
        wire = self._request_wires.get(key)
        if wire is not None and self._wire_requests.get(wire) == key:
            del self._wire_requests[wire]

    def collect(self) -> None:
        with LOG.open("rb") as f:
            if self._private_web:
                stat = LOG.stat()
                if stat.st_ino != self._log_identity or stat.st_size < self.offset:
                    self.halt("代理记录已轮换或缩短，无法按原位置核对")
                    return
            f.seek(self.offset)
            for line in f:
                if not line.endswith(b"\n"):
                    break
                self.offset += len(line)
                row = json.loads(line)
                route_id = row.get("route_id")
                pending = self.pending_retries.get(route_id) if type(route_id) in (int, str) else None
                # 共享收集器的关联键。专用入口只在此处按原生会话找到本笔请求。
                session = row.get("native_session") or row.get("session")
                if self._private_web:
                    route = _route_key(route_id)
                    session = self._private_owner(row, session, route)
                    if session is None:
                        if pending is not None:
                            self.halt("已登记的重试无法关联至原请求")
                        continue
                    if any(item.session == session and key != route_id for key, item in self.pending_retries.items()):
                        self.halt("代理重试更换了原请求的路由编号")
                        continue
                    if session in self._strict_inquiry and self._strict_conflict(session, row):
                        # 先判后写：成功、失败、中断、中转回执都不得用旧号或异号认作本笔。
                        self._append_audit("代理冲突.jsonl", {"编号": session, "代理": self._audit_receipt(row)})
                        self.halt("复用问答会话的代理回执重放旧响应或与本轮实际响应不符")
                        continue
                response = row.get("response_id")
                if pending and not pending.matches(row, session, response):
                    self.halt("代理重试的会话、响应、端点或密钥标识不符")
                    continue
                if self._private_web:
                    if row.get("status") == 499:
                        self._private_interruption(row, session)
                        continue
                    # 仅接受已归属到本次请求、明确未外发的本机循环终态。
                    # 沿用单笔失败的名额归还和重复回执检查，不接收代理生成的正文。
                    if (session in self._build_tool_requests and local_loop(row, private_web=self._private_web) and route is not None and pending is None
                            and _audit_int(row.get("in")) == _audit_int(row.get("out")) == 0
                            and all(row.get(key) is None or _audit_int(row[key]) == 0
                                    for key in ("reasoning", "cache_read", "cache_write"))
                            and session not in self._interrupted and row.get("upstream_status") is None
                            and not any(receipt["_session"] == session or _route_key(receipt["route_id"]) == route
                                        for receipt in self.receipts)):
                        self._finish_private_error(row, session)
                        self._local_loops[session] = _audit_int(row.get("reasoning"))
                        self._local_routes[route] = str(row["err"])
                        self._local_candidates[session] = self._audit_receipt(row)
                        continue
                    if (row.get("rejected") or not _approved_route(row, private_web=self._private_web)
                            or (row.get("status") == 200 and not routed(row, private_web=self._private_web))):
                        self._append_audit("代理失败.jsonl", {**self._audit_receipt(row), "编号": session})
                        self.halt("当笔代理回执存在明确拒绝、换路或模型不符")
                        continue
                if pending and row.get("req") != MODEL:
                    self.halt("代理重试后的请求模型不符")
                    continue
                if row.get("req") == MODEL:
                    status = row.get("status")
                    if status != 200:
                        if pending is None and session and self.sessions and session not in self.sessions:
                            continue
                        confirmed = (_approved_route(row, private_web=self._private_web) and row.get("served") in (None, SHORT, BANK_MODEL)
                                     and not row.get("rejected") and type(route_id) in (int, str) and bool(route_id))
                        if status in _TRANSIENT_HTTP_STATUS and confirmed:
                            if row.get("handed_on"):
                                if pending is None:
                                    deadline = (None if session and self.active_sessions[session]
                                                else time.monotonic() + PROXY_RETRY_COOLDOWN)
                                    self.pending_retries[route_id] = _PendingRetry(
                                        self._audit_receipt(row), session, response,
                                        row.get("ep"), row.get("providerKeyId"), deadline,
                                    )
                                self._append_audit("代理暂态.jsonl", self._audit_receipt(row))
                            else:
                                if self._private_web and session in self._strict_inquiry:
                                    # 复用问答轮的最终失败只暂存，传输结束后与同批成功候选统一核对。
                                    self.pending_retries.pop(route_id, None)
                                    self._stash_strict_failure(session, row)
                                    continue
                                # Magpie 已报告同渠道最终失败，调用者处理当笔错误。
                                if self._private_web:
                                    self._finish_private_error(row, session)
                                else:
                                    self.pending_retries.pop(route_id, None)
                                failure = self._audit_receipt(row)
                                if self._private_web:
                                    failure.update({"编号": session, "已核实终态": session in self._completed_requests})
                                self._append_audit("代理失败.jsonl", failure)
                            continue
                        verified = (self._private_web and confirmed and type(status) is int and 400 <= status < 600
                                    and status not in (401, 402, 403, 429) and not row.get("handed_on"))
                        if verified and session in self._strict_inquiry:
                            # 复用问答轮不在收集循环中凭单行确认，也不先写审计。
                            self._stash_strict_failure(session, row)
                            continue
                        failure = self._audit_receipt(row)
                        if self._private_web:
                            failure["编号"] = session
                        if verified:
                            failure["已核实终态"] = True
                        self._append_audit("代理失败.jsonl", failure)
                        if (status in (401, 402, 403, 429, *_TRANSIENT_HTTP_STATUS)
                                or row.get("swapped") or row.get("handed_on") or row.get("rejected")):
                            if row.get("handed_on") and type(status) is int:
                                self.halt(f"代理返回 HTTP {status} 并标注请求转交")
                            else:
                                self.halt("代理拒绝、配额或渠道异常")
                        elif verified:
                            self._finish_private_error(row, session)
                        continue
                    if pending and not routed(row, private_web=self._private_web):
                        self.halt("代理重试后的回执路由或归属不符" if self._private_web
                                  else "代理重试后的回执路由、档位或归属不符")
                    safe = official_receipt(row)
                    if self._private_web:
                        safe["ttft_ms"] = row.get("ttft_ms")
                        safe["upstream_status"] = row.get("upstream_status")
                    if local_loop(row, private_web=self._private_web):
                        safe["本机拦截"] = True
                    # 会话和响应标识只在内存中关联，写盘仍用显式白名单。
                    safe["_response"] = response
                    safe["_session"] = session if self._private_web else row.get("native_session")
                    if self._private_web and any(
                        _route_key(other["route_id"]) == route and
                        _terminal_signature(other, other["_session"], other["_response"]) ==
                        _terminal_signature(safe, session, response) for other in self.receipts
                    ):
                        continue
                    self.receipts.append(safe)
        if self._private_slots is not None and not self._stopped:
            self._finish_private_scan(self._private_slots)
        if not self.stop_file.exists():
            for pending in self.pending_retries.values():
                if pending.deadline is not None and time.monotonic() >= pending.deadline:
                    self._append_audit("代理失败.jsonl", pending.row)
                    self.halt("代理冷却结束，未核对到同一路由的最终回执")
                    break

    def _finish_private_scan(self, slots: _PrivateSlots) -> None:
        """同一轮读取中的终态全部核对后，才确认和释放迟到的在途许可。"""
        sessions: set[str] = set()
        routes: set[str] = set()
        for row in self.receipts:
            request_key = row["_session"]
            route_id = row["route_id"]
            route = _route_key(route_id)
            if (
                not isinstance(request_key, str) or request_key not in self.sessions or request_key in sessions
                or route is None or route in routes or route in self._used_routes or request_key in self._completed_requests
                or self._interrupted.get(request_key, route_id) != route_id or not routed(row, private_web=self._private_web)
            ):
                self.halt("同轮代理终态回执重复、归属或路由冲突")
                return
            sessions.add(request_key)
            routes.add(route)
        for request_key in tuple(slots.held):
            if self._close_private_without_reply(request_key):
                slots.resolve(request_key)
                self._end_private_request(request_key)

    def _remember_private_terminal(self, request_key: str, row: dict[str, Any]) -> None:
        route = _route_key(row["route_id"])
        assert route is not None
        self._used_routes[route] = _terminal_signature(row, request_key, row["_response"])
        self._completed_requests.add(request_key)

    async def receipt(self, reply: ModelReply | RejectedModelReply, request: ModelRequest | None = None) -> dict[str, Any]:
        deadline = time.monotonic() + RECEIPT_TIMEOUT
        session = _opencode_session(request) if request is not None else None
        while True:
            self.collect()
            self.check_running()
            for i, row in enumerate(self.receipts):
                route_id = row["route_id"]
                pending = self.pending_retries.get(route_id) if type(route_id) in (int, str) else None
                if pending and (session is None or (pending.session and pending.session != session)
                                or (pending.response and reply.response_id and pending.response != reply.response_id)):
                    continue
                if request is not None:
                    if row.get("_session") and row["_session"] != session:
                        continue
                    if reply.response_id and row.get("_response"):
                        if reply.response_id != row["_response"]:
                            continue
                    elif row.get("_session") != session:
                        continue
                if reply.usage.output_tokens == row["out"] and reply.usage.input_tokens in (
                        row["in"], (row["in"] or 0) + (row["cache_read"] or 0) + (row["cache_write"] or 0)):
                    if row.get("本机拦截"):
                        self.receipts.pop(i)
                        self._append_audit("代理本地拒绝.jsonl", {**official_receipt(row), "原因": "重复工具调用被代理本机拒绝，未外发"})
                        raise RuntimeFailure("UPSTREAM_ERROR")
                    if not routed(row, private_web=self._private_web):
                        self.halt("代理真实路由不符" if self._private_web else "代理真实路由或档位不符")
                        raise RuntimeFailure("FORBIDDEN")
                    self.receipts.pop(i)
                    if pending:
                        del self.pending_retries[route_id]
                    return official_receipt(row)
            if time.monotonic() >= deadline:
                self.halt("代理回执未能关联")
                raise RuntimeFailure(self.stop_code)
            await asyncio.sleep(RECEIPT_POLL_INTERVAL)

    def _private_interruption(self, row: dict[str, Any], request_key: str) -> None:
        route = row.get("route_id")
        slots = self._private_slots
        if (
            not isinstance(request_key, str) or request_key not in self.sessions
            or row.get("status") != 499 or row.get("err_type") != "agent_canceled"
            or not _approved_route(row, private_web=self._private_web) or row.get("served") not in (None, SHORT, BANK_MODEL)
            or row.get("handed_on") or row.get("rejected") or type(route) not in (int, str) or not route
            or _route_key(route) in self._used_routes or self._interrupted.get(request_key, route) != route
        ):
            self.halt("代理中断回执的归属、路由或拒绝标记无效")
            return
        self._interrupted[request_key] = route
        self._append_audit("代理中断.jsonl", {
            **self._audit_receipt(row), "异常类别": "agent_canceled",
            "上游状态": _audit_int(row.get("upstream_status"), 100, 599),
            "首帧毫秒": _audit_int(row.get("ttft_ms")),
            "状态": "等待确认上游终态" if slots is not None and request_key in slots.held else "客户端读取中断",
        })

    def _close_private_without_reply(self, request_key: str) -> bool:
        if request_key in self._local_candidates and self._private_slots is not None and request_key in self._private_slots.held:
            self.halt("迟到的本机拒绝缺少当前传输的佐证")
            raise RuntimeFailure(self.stop_code)
        if request_key in self._strict_inquiry and request_key not in self._completed_requests:
            return self._close_strict(request_key)
        if request_key in self._completed_requests:
            # 代理已确认本次失败，无有效答复，不再占用在途许可。
            self._interrupted.pop(request_key, None)
            return True
        matches = [(index, row) for index, row in enumerate(self.receipts) if row["_session"] == request_key]
        if not matches:
            return False
        index, row = matches[0]
        route = row["route_id"]
        diagnostic = self._diagnostics.get(request_key)
        if diagnostic is not None and (
            not isinstance(row["_response"], str) or not row["_response"].strip()
            or diagnostic.response_id is not None and diagnostic.response_id != row["_response"]
        ):
            self.halt("迟到代理回执与已收到的响应标识不符")
            raise RuntimeFailure(self.stop_code)
        if (
            len(matches) != 1 or type(route) not in (int, str) or not route or _route_key(route) in self._used_routes
            or self._interrupted.get(request_key, route) != route or not routed(row, private_web=self._private_web) or row.get("本机拦截")
        ):
            self.halt("无可用模型响应的当笔代理终态回执不符")
            raise RuntimeFailure(self.stop_code)
        self.receipts.pop(index)
        self.pending_retries.pop(route, None)
        self._remember_private_terminal(request_key, row)
        self._interrupted.pop(request_key, None)
        self._append_audit("代理终态.jsonl", {"编号": request_key, **self._audit_receipt(row), "已核实终态": True,
                                            "状态": "终态已核实，模型响应未交付"})
        return True

    async def _collect_late(self, slots: _PrivateSlots) -> None:
        """没有下一轮也要接收迟到终态。进程退出或渠道停止后保留待核，不猜测成功。"""
        while slots.held and not self._stopped:
            await asyncio.sleep(RECEIPT_POLL_INTERVAL)
            if slots.held and not self._stopped:
                try:
                    self.collect()
                except (OSError, ValueError, KeyError, TypeError, RuntimeFailure):
                    self.halt("无法核对迟到的代理终态")
                    return

    def _finish_private(self, request_key: str, *, sent: bool, terminal: bool) -> None:
        if not sent or terminal or self._stopped:
            self._end_private_request(request_key)
            return
        slots = self._private_slots
        try:
            self.collect()
            self.check_running()
            if self._close_private_without_reply(request_key):
                self._end_private_request(request_key)
                return
        except ArchiveFailure:
            raise
        except Exception:
            self.halt("无法核实当笔代理终态回执")
            self.check_running()
            raise
        assert slots is not None and slots.admitted()
        slots.retain(request_key)
        if self._late_scan is None or self._late_scan.done():
            self._late_scan = asyncio.create_task(self._collect_late(slots))
        try:
            self._append_audit("等待代理终态.jsonl", {"编号": request_key, "占用许可数": len(slots.held)})
        finally:
            if len(slots.held) == slots.capacity:
                self.halt("全部请求许可尚未核实上游终态")
                self.check_running()

    async def _private_receipt(
        self, reply: ModelReply | RejectedModelReply, request_key: str,
    ) -> dict[str, Any]:
        """在收流上下文和唯一未决路由间比对响应号，词元数只作复核。"""
        deadline = time.monotonic() + RECEIPT_TIMEOUT
        while True:
            self.collect()
            self.check_running()
            matches = [(index, row) for index, row in enumerate(self.receipts) if row["_session"] == request_key]
            if matches:
                index, row = matches[0]
                route = row["route_id"]
                response = row["_response"]
                if response == "":
                    response = None
                wire = self._request_wires.get(request_key)
                spent = self._wire_responses.get(wire or "", set())
                if (
                    len(matches) != 1 or type(route) not in (int, str) or not route or _route_key(route) in self._used_routes
                    or self._interrupted.get(request_key, route) != route
                    or (response is not None and (not isinstance(response, str) or not response))
                    or (request_key in self._build_requests and (not response or not reply.response_id))
                    # 复用会话的后续轮只凭双方一致且本会话未用过的响应号认账，用量相同不足以排除旧轮迟到终态。
                    or (request_key in self._strict_inquiry and (not response or not reply.response_id or response in spent
                                                                 or bool(self._strict_failures.get(request_key))))
                    or (reply.response_id is not None and response is not None and reply.response_id != response)
                ):
                    self.halt("当笔代理回执标识缺损、冲突或重复")
                    raise RuntimeFailure(self.stop_code)
                if (
                    type(row["in"]) is not int or type(row["out"]) is not int
                    or reply.usage.output_tokens != row["out"]
                    or reply.usage.input_tokens not in (
                        row["in"], row["in"] + (row["cache_read"] or 0) + (row["cache_write"] or 0),
                    )
                    or not routed(row, private_web=self._private_web) or row.get("本机拦截")
                ):
                    self.halt("当笔代理路由或用量与模型回执不符")
                    raise RuntimeFailure(self.stop_code)
                if request_key in self._inquiry_requests and wire is not None:
                    if isinstance(response, str) and response and reply.response_id == response:
                        self._wire_responses.setdefault(wire, set()).add(response)
                        self._reusable_wires.add(wire)
                    else:
                        # 本轮缺少稳定关联，同一问答的后续轮改回逐笔新会话隔离。
                        self._reusable_wires.discard(wire)
                self.receipts.pop(index)
                self.pending_retries.pop(route, None)
                self._remember_private_terminal(request_key, row)
                self._interrupted.pop(request_key, None)
                return row
            if time.monotonic() >= deadline or request_key in self._interrupted or request_key in self._completed_requests:
                raise RuntimeFailure("UPSTREAM_ERROR")
            await asyncio.sleep(RECEIPT_POLL_INTERVAL)

    async def receive_with_send(
        self, request: ModelRequest, on_send: Callable[[], None] | None,
    ) -> AsyncIterator[ModelReply | TextDelta | None]:
        physical = current_request.get() if self._private_web else None
        # 问答与原文对照不设构建物理请求，只借独立上下文取得本次工具对话的逻辑号，缺失或异常时仍逐笔随机。
        inquiry = (current_inquiry.get() if self._private_web and physical is None
                   and request.role in ("analyst", "baseline") else None)
        if inquiry is not None and not (isinstance(inquiry.conversation, str)
                                        and re.fullmatch(r"[0-9a-f]{32}", inquiry.conversation)):
            inquiry = None
        key = physical.request_key if physical else secrets.token_hex(12)
        case = self.path / "当前题.txt"
        info: dict[str, str | int | None] = {
            "编号": key, "角色": request.role, "请求模型": request.model,
            "请求档位": None if self._private_web else request.reasoning_effort,
        }
        if not self._private_web:
            info["题号"] = case.read_text("utf-8-sig").strip() if case.exists() else None
        if request.role == "baseline" and not self._private_web:
            self.halt("原文对照未授权")
            raise RuntimeFailure("FORBIDDEN")

        inquiry_wire = inquiry.conversation if inquiry is not None else None
        strict_inquiry = False
        if inquiry_wire is not None and inquiry_wire in self._known_wires:
            # 已用过的问答会话仅在前轮均以有效响应号结清时复用，否则本笔另开传输会话，按原逐笔方式隔离。
            strict_inquiry = inquiry_wire in self._reusable_wires
            if not strict_inquiry:
                inquiry_wire = None
        session = ((physical.conversation if physical and physical.conversation
                    else inquiry_wire or secrets.token_hex(16))
                   if self._private_web else None)
        if session is not None and physical is not None:
            info.update({"会话摘要": session_tag(session), "轮次": physical.round,
                         "物理尝试": physical.physical_attempt, "前笔编号": physical.previous_request})
        elif session is not None and inquiry is not None:
            info.update({"会话摘要": session_tag(session), "轮次": inquiry.round})
        diagnostic = TransportDiagnostics(on_rejection=self._gateway_rejected) if self._private_web else None
        sent = False
        terminal = False
        active: str | None = None
        received_local_reply = False  # 本机拒绝仅能与当前网络请求实收的完整回复一起确认。

        def end_transport() -> None:
            nonlocal active
            if active is None:
                return
            identity, active = active, None
            self.active_sessions[identity] -= 1
            if self.active_sessions[identity]:
                return
            del self.active_sessions[identity]
            for pending in self.pending_retries.values():
                if pending.session == identity and pending.deadline is None:
                    pending.deadline = time.monotonic() + PROXY_RETRY_COOLDOWN

        async def confirm(part: ModelReply | RejectedModelReply) -> dict[str, Any]:
            nonlocal terminal, received_local_reply
            received_local_reply = (isinstance(part, ModelReply) and not part.calls
                              and part.usage.input_tokens == part.usage.output_tokens == 0
                              and "magpie" in (part.response_id or "").lower())
            if session is None:
                return await self.receipt(part, request)
            row = await self._private_receipt(part, key)
            terminal = True
            info["已核实终态"] = True
            if physical is not None and part.response_id:
                info["响应摘要"] = session_tag(part.response_id)
            record_transport("渠道确认回执", state="上游终态已核实",
                             receipt=self._audit_receipt(row), channel_request=key,
                             session_tag=session_tag(session), response_tag=info.get("响应摘要"))
            return self._audit_receipt(row)

        def sending() -> None:
            nonlocal sent, active
            if self.sessions or self._used_routes:
                self.collect()
            self.check_running()
            if audit_provider() != self.digest:
                self.halt("发送前代理配置已变更")
                raise RuntimeFailure(self.stop_code)
            if self.pending_retries:
                raise _AwaitProxyRecovery
            if session is not None and (self._private_slots is None or not self._private_slots.admitted()):
                self.halt("请求没有取得专用请求许可")
                self.check_running()
            if session is not None:
                if session in self._wire_requests or key in self._request_wires:
                    self.halt("同一对话尚有未决请求或请求编号已用")
                    self.check_running()
                info["日志起点"] = self.offset
            if self.trial:
                if physical is None or request.role in ("baseline", "analyst") or not physical.conversation:
                    self.halt("试跑仅接受有会话编号的建库请求")
                    self.check_running()
                if self.trial.resume and (request.role in ("builder", "extractor")
                                          or (not self._known_wires and request.role != "resolver")):
                    self.halt("五批续接须首发解疑，禁止规划或重复提取")
                    self.check_running()
                self.trial_check()
            if on_send:
                on_send()
            self._append_audit("模型请求.jsonl", info)
            active = key if session is not None else _opencode_session(request)
            self.sessions.add(active)
            if session is not None:
                self._wire_requests[session] = key
                self._request_wires[key] = session
                self._known_wires.add(session)
                if request.role not in ("analyst", "baseline"):
                    self._build_requests.add(key)
                    assert diagnostic is not None
                    self._diagnostics[key] = diagnostic
                else:
                    self._inquiry_requests.add(key)
                    if strict_inquiry:
                        self._strict_inquiry.add(key)
                        assert diagnostic is not None
                        self._diagnostics[key] = diagnostic
            if session is not None and request.role in ("extractor", "analyzer", "resolver"):
                self._build_tool_requests.add(key)
            self.active_sessions[active] += 1
            sent = True

        while True:
            await self.gate()
            delivery_error = False
            try:
                parts = (super()._receive_transport(request, sending, private_session=session, diagnostics=diagnostic)
                         if session is not None else super().receive_with_send(request, sending))
                response_stream = (aclosing(cast(AsyncGenerator[ModelReply | TextDelta | None, None], parts))
                                   if session is not None else nullcontext(parts))
                async with response_stream as replies:
                    async for part in replies:
                        if isinstance(part, ModelReply):
                            row = await confirm(part)
                            self._append_audit("模型回执.jsonl", {**info, "代理": row, "回显档位": part.reported_effort,
                                   "输入": part.usage.input_tokens, "输出": part.usage.output_tokens,
                                   "推理": part.usage.reasoning_tokens})
                            if self.trial and physical and session:
                                self.trial_receipt(session, physical.round, part.usage.input_tokens or 0, row.get("cache_read"))
                        # 网页仍实时发送检索事件，答案正文须在确认实际路由后由工具循环发布。
                        yield None if self._private_web and isinstance(part, TextDelta) else part
                return
            except _AwaitProxyRecovery:
                continue
            except ArchiveFailure:
                raise
            except RejectedModelReply as exc:
                # 输出被截断仍是一笔真实消耗。保留原系统对本次尝试的判定。
                try:
                    row = await confirm(exc)
                except (Exception, asyncio.CancelledError) as failure:
                    if diagnostic is not None:
                        diagnostic.capture(failure, "核对代理回执")
                    raise
                self._append_audit("模型回执.jsonl", {**info, "代理": row, "拒收": exc.reason,
                       "输入": exc.usage.input_tokens, "输出": exc.usage.output_tokens,
                       "推理": exc.usage.reasoning_tokens})
                raise
            except asyncio.CancelledError as exc:
                if diagnostic is not None and sent and not terminal:
                    diagnostic.capture(exc, "核对代理回执")
                raise
            except Exception as exc:
                if session is not None:
                    delivery_error = (type(exc) is RuntimeFailure and exc.code in ("UPSTREAM_ERROR", "UPSTREAM_TIMEOUT")
                                      and request.role in ("builder", "extractor", "resolver", "analyzer", "organizer"))
                    if diagnostic is not None and sent and not terminal:
                        diagnostic.capture(exc, "核对代理回执", category="代理回执")
                    if isinstance(exc, RuntimeFailure) and exc.code == "FORBIDDEN":
                        self.halt("渠道授权异常")
                    self.check_running()
                    raise
                end_transport()
                self.collect()
                self._append_audit("渠道异常.jsonl", {**info, "类别": type(exc).__name__,
                       "待核对": [official_receipt(item) for item in self.receipts[-3:]]})
                if isinstance(exc, RuntimeFailure) and exc.code == "FORBIDDEN":
                    self.halt("渠道授权异常")
                    raise
                self.check_running()
                if type(exc) is not RuntimeFailure or exc.code == "BUDGET_EXHAUSTED":
                    self.halt("无法核实渠道或余额")
                else:
                    # 暂停派发，等待已经发出的请求；冷却结束后仍无成功响应则停机。
                    await self._wait_for_recovery()
                    try:
                        await asyncio.to_thread(quota, self.path)
                    except SubscriptionExhausted:
                        self.halt("订阅窗口已无剩余额度", exhausted=True)
                    except Exception:
                        self.halt("传输异常后无法确认订阅")
                self.check_running()
                raise
            finally:
                end_transport()
                if session is not None:
                    try:
                        self._finish_private(key, sent=sent, terminal=terminal)
                    except Exception as exc:
                        if diagnostic is not None:
                            diagnostic.capture(exc, "核对代理终态", category="代理回执")
                        raise
                    finally:
                        if diagnostic is not None and diagnostic.failure is not None and sent:
                            self._append_audit("渠道异常.jsonl", {**info, **diagnostic.failure})
                    local = self._local_candidates.pop(key, None)
                    reasoning = self._local_loops.pop(key, None)
                    if local is not None and not self._stopped:
                        if (not received_local_reply or diagnostic is None or diagnostic.http_status != 200
                                or not diagnostic.done or diagnostic.rejection is not None or not delivery_error):
                            self.halt("当前传输不能证实代理本机拒绝")
                            self.check_running()
                        self._append_audit("代理本地拒绝.jsonl", {
                            **local, "编号": key, "已核实终态": True, "原因": "重复工具调用被代理本机拒绝，未外发",
                        })
                    if delivery_error and not self._stopped:
                        if local:
                            record_transport("渠道确认回执", state="代理本机拒绝，未外发",
                                             input_tokens=0, output_tokens=0, reasoning_tokens=reasoning,
                                             channel_request=key)
                            raise ConfirmedLocalToolLoop(reasoning) from None
                        if (not sent or key not in self._completed_requests or diagnostic is None
                                or diagnostic.http_status not in (200, *_TRANSIENT_HTTP_STATUS)):
                            raise DeliveryStopped() from None


class PrivateWebChannel(Channel):
    """专用网页仅核对渠道及模型，订阅余量由使用者自行查看。"""

    _private_web = True

    def _route_allowed(self) -> bool:
        return (
            not BANK_EVAL and MODEL == BANK_MODEL and MAGPIE_BASE_URL == "http://127.0.0.1:9427/v1/"
            and MODEL_CONFIG_PATH == ROOT / "config" / "应用模型配置.yaml"
        )

    def __init__(self, path: Path, *, trial: Path | None = None,
                 trial_resume: str | None = None) -> None:
        if any((path / name).exists() for name in ("试跑起点.json", "试跑登记.json")):
            raise TrialStop("试跑目录已使用，不可重复启动")
        if not self._route_allowed() or (path / "停止.json").exists():
            raise ValueError("专用网页要求未停止的常规版订阅渠道和独立应用配置。")
        verified = _verify_route(path, private_web=True)
        super().__init__(path)
        if self.digest != verified:
            raise ValueError("渠道核验期间代理配置已变更。")
        self.request_slots = _PrivateSlots(5, carried=int(trial_resume is not None))
        self._private_slots = self.request_slots
        if trial is not None:
            self.trial = TrialGuard(trial, path, resume=trial_resume)


async def probe(path: Path) -> None:
    """经过真实适配器的隔离流式工具回填，仅用随机验证码，既不受理构建也不访问题库。"""
    verify(path)
    channel = Channel(path)
    messages: tuple[Any, ...] = ({"role": "user", "content":
        "只调用一次 read_sample 查询编号 A。得到工具结果后只输出验证码，不加其他内容。"},)
    tools: tuple[Any, ...] = ({"type": "function", "function": {
        "name": "read_sample", "description": "按编号读取合成测试验证码",
        "parameters": {"type": "object", "properties": {"id": {"type": "string"}},
                       "required": ["id"], "additionalProperties": False},
    }},)
    first, = [p async for p in channel.receive(ModelRequest("extractor", messages, tools)) if isinstance(p, ModelReply)]
    call, = first.calls
    if call.name != "read_sample" or json.loads(call.arguments) != {"id": "A"}:
        raise ValueError("未正确请求工具")
    secret = secrets.token_hex(6)
    messages += (first.tool_message(), {"role":"tool", "tool_call_id":call.id, "content":secret})
    final, = [p async for p in channel.receive(ModelRequest("extractor", messages, tools)) if isinstance(p, ModelReply)]
    if final.calls or (final.content or "").strip() != secret:
        raise ValueError("工具回填核验失败")
    append(path / "渠道核验.jsonl", {"合成工具回填": "随机验证码匹配", "流式": True})
    print("合成工具回填已核对", flush=True)


if __name__ == "__main__":
    import logging
    import sys
    logging.basicConfig(level=logging.INFO)
    if sys.argv[1:] != ["--probe"] or not BANK_EVAL:
        raise SystemExit("仅接受独立进程 --probe 主动验证渠道")
    dest = RUN.parent / ("合成预检-" + datetime.now().strftime("%H%M%S"))
    if dest.resolve() != dest:
        raise ValueError("检测到路径重定向")
    dest.mkdir(parents=True, exist_ok=False)
    asyncio.run(probe(dest))
