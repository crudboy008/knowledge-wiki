"""仅银行评测进程使用。只读 Magpie 路由和额度，按本地代理回执核验用量。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import subprocess
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.wiki.model_route import BANK_EVAL, BANK_MODEL, MODEL, ROOT, project_key
from backend.wiki.runtime.gateway import ApplicationModel, _opencode_session
from backend.wiki.runtime.protocol import ErrorCode, ModelReply, ModelRequest, RejectedModelReply, RuntimeFailure, TextDelta

RUN = ROOT / "artifacts/evaluations/银行制度14份81题/首轮"
CONFIG = Path.home() / ".config/magpie"
SHORT = BANK_MODEL.split("/", 1)[1]
LOG = CONFIG / "usage.jsonl"
PROVIDER = CONFIG / "providers.json"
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
    view, = json.loads(cli("quota", "opencode-go", "--json"))
    meters = {w["name"]: w["remaining"] for w in view["windows"]}
    if view["provider"] != "opencode-go" or set(meters) != {"5 hours", "7 days", "Month"}:
        raise ValueError("无法核实订阅窗口")
    append(path / "订阅额度.jsonl", {"读取": view["readAt"], "剩余百分比": meters})
    if min(meters.values()) <= 0:
        raise SubscriptionExhausted("订阅窗口已无可确认的剩余用量")


def verify(path: Path) -> None:
    if not BANK_EVAL or MODEL != BANK_MODEL or project_key() is not None:
        raise ValueError("未启用独立评测配置")
    audit_provider()
    offered = cli("model", "efforts", MODEL).split("·")[0].strip()
    tier = cli("model", "tier", MODEL)
    if "high" not in offered.split() or tier != MODEL + ": usual":
        raise ValueError("代理模型档位不匹配")
    append(path / "渠道核验.jsonl", {"请求路由": MODEL, "速度": "常规", "可用推理档": offered,
                                "供应商": "OpenCode Go", "配置回退": False, "应用直连": False})
    quota(path)


def official_receipt(row: dict[str, Any]) -> dict[str, Any]:
    """只截取本次调用的非敏感计量字段，绝不保存响应正文、请求体、凭据。"""
    return {k: row.get(k) for k in (
        "route_id", "t", "provider", "host", "req", "model", "served", "effort", "in", "out",
        "reasoning", "cache_read", "cache_write", "ms", "status", "swapped", "tries", "handed_on", "stop",
    )}


def _approved_route(row: dict[str, Any]) -> bool:
    return (row.get("provider") == "opencode-go" and row.get("host") == "opencode.ai"
            and row.get("req") == BANK_MODEL and row.get("model") == SHORT
            and row.get("effort") == "high" and not row.get("swapped"))


def routed(row: dict[str, Any]) -> bool:
    return (_approved_route(row) and row.get("served") in (SHORT, BANK_MODEL)
            and not row.get("handed_on"))


def local_loop(row: dict[str, Any]) -> bool:
    """只识别代理明确声明未外发的工具循环阻断。此回复不得交给应用消费。"""
    error = str(row.get("err"))
    return (row.get("provider") == "magpie" and row.get("rejected") is True
            and row.get("req") == row.get("model") == BANK_MODEL and row.get("status") == 200
            and row.get("in") == row.get("out") == 0
            and not any(row.get(k) for k in ("host", "served", "effort", "swapped", "handed_on", "tries"))
            and error.startswith("tool loop: the same tool call got the same result ")
            and error.endswith("; answered by magpie, sent nowhere"))


@dataclass
class _PendingRetry:
    row: dict[str, Any]  # 已脱敏的暂态代理回执，超时后写入失败档。
    session: str | None  # 代理记录的会话编号，只在内存中使用。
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


class _AwaitProxyRecovery(Exception):
    """发送回调发现代理在冷却，当前请求尚未交给传输层。"""


class Channel(ApplicationModel):
    """请求前核对配置，所有在途任务共享停止信号。上游订阅负责实时拒绝超限。"""

    def __init__(self, path: Path) -> None:
        super().__init__(stream=True)
        self.path = path
        self.digest = audit_provider()
        self.last = time.monotonic()
        self.quota_lock = asyncio.Lock()
        self.offset = LOG.stat().st_size
        self.receipts: list[dict[str, Any]] = []
        self.pending_retries: dict[int | str, _PendingRetry] = {}  # 按代理路由编号等待同笔请求完成。
        self.stop_file = path / "停止.json"
        self.stop_code: ErrorCode = "CHANNEL_STOPPED"  # 共用首次停止原因，队列内请求不得重新归因。
        self.sessions: set[str] = set()  # 本进程通过代理提交的会话，用于隔离同机无关的失败日志。
        self.active_sessions: Counter[str] = Counter()  # 相同会话可能同时有多笔应用请求。

    def halt(self, reason: str, *, exhausted: bool = False) -> None:
        if not self.stop_file.exists():
            self.stop_code = "SUBSCRIPTION_EXHAUSTED" if exhausted else "CHANNEL_STOPPED"
            append(self.stop_file, {"原因": reason})

    def check_running(self) -> None:
        if self.stop_file.exists():
            raise RuntimeFailure(self.stop_code)

    async def gate(self) -> None:
        try:
            if self.stop_file.exists() or audit_provider() != self.digest or not BANK_EVAL or MODEL != BANK_MODEL:
                raise ValueError("渠道停止")
            async with self.quota_lock:
                if self.sessions:
                    self.collect()
                self.check_running()
                if time.monotonic() - self.last > 60:
                    await asyncio.to_thread(quota, self.path)
                    self.last = time.monotonic()
        except SubscriptionExhausted:
            self.halt("订阅窗口已无剩余额度", exhausted=True)
        except Exception:
            self.halt("渠道已停止或无法确认订阅余量与渠道")
        self.check_running()
        await self._wait_for_recovery()

    async def _wait_for_recovery(self) -> None:
        while self.pending_retries:
            self.collect()
            self.check_running()
            if self.pending_retries:
                await asyncio.sleep(RECEIPT_POLL_INTERVAL)

    def collect(self) -> None:
        with LOG.open("rb") as f:
            f.seek(self.offset)
            for line in f:
                if not line.endswith(b"\n"):
                    break
                self.offset += len(line)
                row = json.loads(line)
                route_id = row.get("route_id")
                pending = self.pending_retries.get(route_id) if type(route_id) in (int, str) else None
                if pending and row.get("req") != MODEL:
                    self.halt("代理重试后的请求模型不符")
                    continue
                if row.get("req") == MODEL:
                    session = row.get("native_session") or row.get("session")
                    response = row.get("response_id")
                    if row.get("status") != 200:
                        if pending is None and session and self.sessions and session not in self.sessions:
                            continue
                        if pending and not pending.matches(row, session, response):
                            self.halt("代理重试的会话、响应、端点或密钥标识不符")
                            continue
                        if (row.get("status") in _TRANSIENT_HTTP_STATUS and _approved_route(row)
                                and row.get("served") in (None, SHORT, BANK_MODEL)
                                and not row.get("rejected") and type(route_id) in (int, str) and route_id):
                            if row.get("handed_on"):
                                if pending is None:
                                    deadline = (None if session and self.active_sessions[session]
                                                else time.monotonic() + PROXY_RETRY_COOLDOWN)
                                    self.pending_retries[route_id] = _PendingRetry(
                                        official_receipt(row), session, response,
                                        row.get("ep"), row.get("providerKeyId"), deadline,
                                    )
                                append(self.path / "代理暂态.jsonl", official_receipt(row))
                            else:
                                # Magpie 已报告同渠道最终失败，调用者处理当笔错误。
                                self.pending_retries.pop(route_id, None)
                                append(self.path / "代理失败.jsonl", official_receipt(row))
                            continue
                        append(self.path / "代理失败.jsonl", official_receipt(row))
                        if (row.get("status") in (401, 402, 403, 429, *_TRANSIENT_HTTP_STATUS)
                                or row.get("swapped") or row.get("handed_on") or row.get("rejected")):
                            status = row.get("status")
                            if row.get("handed_on") and type(status) is int:
                                self.halt(f"代理返回 HTTP {status} 并标注请求转交")
                            else:
                                self.halt("代理拒绝、配额或渠道异常")
                        continue
                    if pending and (not routed(row) or not pending.matches(row, session, response)):
                        self.halt("代理重试后的回执路由、档位或归属不符")
                    safe = official_receipt(row)
                    if local_loop(row):
                        safe["本机拦截"] = True
                    # 会话和响应标识只在内存中关联，写盘仍用显式白名单。
                    safe["_response"] = response
                    safe["_session"] = row.get("native_session")
                    self.receipts.append(safe)
        if not self.stop_file.exists():
            for pending in self.pending_retries.values():
                if pending.deadline is not None and time.monotonic() >= pending.deadline:
                    append(self.path / "代理失败.jsonl", pending.row)
                    self.halt("代理冷却结束，未核对到同一路由的最终回执")
                    break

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
                        append(self.path / "代理本地拒绝.jsonl", {**official_receipt(row), "原因": "重复工具调用被代理本机拒绝，未外发"})
                        raise RuntimeFailure("UPSTREAM_ERROR")
                    if not routed(row):
                        self.halt("代理真实路由或档位不符")
                        raise RuntimeFailure("FORBIDDEN")
                    self.receipts.pop(i)
                    if pending:
                        del self.pending_retries[route_id]
                    return official_receipt(row)
            if time.monotonic() >= deadline:
                self.halt("代理回执未能关联")
                raise RuntimeFailure(self.stop_code)
            await asyncio.sleep(RECEIPT_POLL_INTERVAL)

    async def receive_with_send(self, request: ModelRequest, on_send: Callable[[], None] | None
                                ) -> AsyncIterator[ModelReply | TextDelta | None]:
        key = secrets.token_hex(12)
        case = self.path / "当前题.txt"
        info = {"编号": key, "题号": case.read_text("utf-8-sig").strip() if case.exists() else None,
                "角色": request.role, "请求模型": request.model, "请求档位": request.reasoning_effort}
        if request.role == "baseline":
            self.halt("原文对照未授权")
            raise RuntimeFailure("FORBIDDEN")

        session = _opencode_session(request)
        sent = False

        def end_transport() -> None:
            nonlocal sent
            if not sent:
                return
            sent = False
            self.active_sessions[session] -= 1
            if self.active_sessions[session]:
                return
            del self.active_sessions[session]
            for pending in self.pending_retries.values():
                if pending.session == session and pending.deadline is None:
                    pending.deadline = time.monotonic() + PROXY_RETRY_COOLDOWN

        def sending() -> None:
            nonlocal sent
            if self.sessions:
                self.collect()
            self.check_running()
            if audit_provider() != self.digest:
                self.halt("发送前代理配置已变更")
                raise RuntimeFailure(self.stop_code)
            if self.pending_retries:
                raise _AwaitProxyRecovery
            if on_send:
                on_send()
            append(self.path / "模型请求.jsonl", info)
            self.sessions.add(session)
            self.active_sessions[session] += 1
            sent = True

        while True:
            await self.gate()
            try:
                async for part in super().receive_with_send(request, sending):
                    if isinstance(part, ModelReply):
                        row = await self.receipt(part, request)
                        append(self.path / "模型回执.jsonl", {**info, "代理": row, "回显档位": part.reported_effort,
                               "输入": part.usage.input_tokens, "输出": part.usage.output_tokens,
                               "推理": part.usage.reasoning_tokens})
                    yield part
                return
            except _AwaitProxyRecovery:
                continue
            except RejectedModelReply as exc:
                # 输出被截断仍是一笔真实消耗。保留原系统对本次尝试的判定。
                row = await self.receipt(exc, request)
                append(self.path / "模型回执.jsonl", {**info, "代理": row, "拒收": exc.reason,
                       "输入": exc.usage.input_tokens, "输出": exc.usage.output_tokens,
                       "推理": exc.usage.reasoning_tokens})
                raise
            except Exception as exc:
                end_transport()
                self.collect()
                append(self.path / "渠道异常.jsonl", {**info, "类别": type(exc).__name__,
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
