"""仅银行评测进程使用。只读 Magpie 路由和额度，按本地代理回执核验用量。"""
from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import subprocess
import time
from collections.abc import AsyncIterator, Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from backend.wiki.model_route import BANK_EVAL, BANK_MODEL, MODEL, ROOT, project_key
from backend.wiki.runtime.gateway import ApplicationModel
from backend.wiki.runtime.protocol import ModelReply, ModelRequest, RejectedModelReply, RuntimeFailure, TextDelta

RUN = ROOT / "artifacts/evaluations/银行制度14份81题/首轮"
CONFIG = Path.home() / ".config/magpie"
SHORT = BANK_MODEL.split("/", 1)[1]
LOG = CONFIG / "usage.jsonl"
PROVIDER = CONFIG / "providers.json"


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


def quota(path: Path) -> None:
    view, = json.loads(cli("quota", "opencode-go", "--json"))
    meters = {w["name"]: w["remaining"] for w in view["windows"]}
    if view["provider"] != "opencode-go" or set(meters) != {"5 hours", "7 days", "Month"}:
        raise ValueError("无法核实订阅窗口")
    append(path / "订阅额度.jsonl", {"读取": view["readAt"], "剩余百分比": meters})
    if min(meters.values()) <= 0:
        raise ValueError("订阅窗口已无可确认的剩余用量")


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


def routed(row: dict[str, Any]) -> bool:
    return (row.get("provider") == "opencode-go" and row.get("host") == "opencode.ai"
            and row.get("req") == BANK_MODEL and row.get("model") == SHORT
            and row.get("served") in (SHORT, BANK_MODEL) and row.get("effort") == "high"
            and not row.get("swapped") and not row.get("handed_on"))


def local_loop(row: dict[str, Any]) -> bool:
    """只识别代理明确声明未外发的工具循环阻断。此回复不得交给应用消费。"""
    error = str(row.get("err"))
    return (row.get("provider") == "magpie" and row.get("rejected") is True
            and row.get("req") == row.get("model") == BANK_MODEL and row.get("status") == 200
            and row.get("in") == row.get("out") == 0
            and not any(row.get(k) for k in ("host", "served", "effort", "swapped", "handed_on", "tries"))
            and error.startswith("tool loop: the same tool call got the same result ")
            and error.endswith("; answered by magpie, sent nowhere"))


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
        self.stop_file = path / "停止.json"

    def halt(self, reason: str) -> None:
        if not self.stop_file.exists():
            append(self.stop_file, {"原因": reason})

    async def gate(self) -> None:
        try:
            if self.stop_file.exists() or audit_provider() != self.digest or not BANK_EVAL or MODEL != BANK_MODEL:
                raise ValueError("渠道停止")
            async with self.quota_lock:
                if time.monotonic() - self.last > 60:
                    await asyncio.to_thread(quota, self.path)
                    self.last = time.monotonic()
        except Exception:
            self.halt("已停止或无法确认订阅余量与渠道")
            raise RuntimeFailure("BUDGET_EXHAUSTED") from None

    def collect(self) -> None:
        with LOG.open("rb") as f:
            f.seek(self.offset)
            for line in f:
                if not line.endswith(b"\n"):
                    break
                self.offset += len(line)
                row = json.loads(line)
                if row.get("req") == MODEL:
                    if row.get("status") != 200:
                        append(self.path / "代理失败.jsonl", official_receipt(row))
                        if row.get("status") in (401, 402, 403, 429) or row.get("swapped") or row.get("handed_on"):
                            self.halt("代理拒绝、配额或渠道异常")
                        continue
                    safe = official_receipt(row)
                    if local_loop(row):
                        safe["本机拦截"] = True
                    self.receipts.append(safe)

    async def receipt(self, reply: ModelReply | RejectedModelReply) -> dict[str, Any]:
        for _ in range(80):
            self.collect()
            for i, row in enumerate(self.receipts):
                if reply.usage.output_tokens == row["out"] and reply.usage.input_tokens in (
                        row["in"], (row["in"] or 0) + (row["cache_read"] or 0) + (row["cache_write"] or 0)):
                    if row.get("本机拦截"):
                        self.receipts.pop(i)
                        append(self.path / "代理本地拒绝.jsonl", {**row, "原因": "重复工具调用被代理本机拒绝，未外发"})
                        raise RuntimeFailure("UPSTREAM_ERROR")
                    if not routed(row):
                        self.halt("代理真实路由或档位不符")
                        raise RuntimeFailure("FORBIDDEN")
                    return self.receipts.pop(i)
            await asyncio.sleep(0.1)
        self.halt("代理回执未能关联")
        raise RuntimeFailure("UPSTREAM_ERROR")

    async def receive_with_send(self, request: ModelRequest, on_send: Callable[[], None] | None
                                ) -> AsyncIterator[ModelReply | TextDelta | None]:
        await self.gate()
        key = secrets.token_hex(12)
        case = self.path / "当前题.txt"
        info = {"编号": key, "题号": case.read_text("utf-8-sig").strip() if case.exists() else None,
                "角色": request.role, "请求模型": request.model, "请求档位": request.reasoning_effort}
        if request.role == "baseline":
            self.halt("原文对照未授权")
            raise RuntimeFailure("FORBIDDEN")

        def sending() -> None:
            if self.stop_file.exists() or audit_provider() != self.digest:
                raise RuntimeFailure("FORBIDDEN")
            if on_send:
                on_send()
            append(self.path / "模型请求.jsonl", info)

        try:
            async for part in super().receive_with_send(request, sending):
                if isinstance(part, ModelReply):
                    row = await self.receipt(part)
                    append(self.path / "模型回执.jsonl", {**info, "代理": row, "回显档位": part.reported_effort,
                           "输入": part.usage.input_tokens, "输出": part.usage.output_tokens,
                           "推理": part.usage.reasoning_tokens})
                yield part
        except RejectedModelReply as exc:
            # 输出被截断仍是一笔真实消耗。保留原系统对本次尝试的判定。
            row = await self.receipt(exc)
            append(self.path / "模型回执.jsonl", {**info, "代理": row, "拒收": exc.reason,
                   "输入": exc.usage.input_tokens, "输出": exc.usage.output_tokens,
                   "推理": exc.usage.reasoning_tokens})
            raise
        except Exception as exc:
            self.collect()
            append(self.path / "渠道异常.jsonl", {**info, "类别": type(exc).__name__, "待核对": self.receipts[-3:]})
            if type(exc) is not RuntimeFailure or exc.code in ("FORBIDDEN", "BUDGET_EXHAUSTED"):
                self.halt("无法核实渠道或余额")
            else:
                # 非额度的临时传输失败交给原有阶段处理，不增加重试，不因单题失败跳过余题。
                try:
                    await asyncio.to_thread(quota, self.path)
                except Exception:
                    self.halt("传输异常后无法确认订阅")
            raise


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
