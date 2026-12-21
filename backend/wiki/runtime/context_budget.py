"""建库请求容量和完整工具轮次。只读计算，不改动当前对话。"""

import json
from dataclasses import dataclass, replace

from .protocol import Json, JsonObject, ModelRequest, RuntimeFailure, request_bytes

# 沿用项目已登记的模型规格。渠道实测若更小，由入口覆盖；费用预留不参与可用余量计算。
MODEL_WINDOW = 1_000_000  # 当前模型标称总词元容量，尚非代理校准结果。
MODEL_OUTPUT = 65_536  # 当前模型默认输出上限，含推理词元。


@dataclass(frozen=True)
class Window:
    capacity: int  # 有效上下文上限，单位词元。
    output: int  # 下一次响应的预留词元，含推理。
    margin: int  # 渠道协议与计数校准误差的余量，单位词元。
    growth: int  # 下一组工具回填预留，按字节保守折合词元。

    @property
    def available(self) -> int:
        if min(self.capacity, self.output, self.margin, self.growth) <= 0:
            raise RuntimeFailure("CONTEXT_EXCEEDED")
        return self.capacity - self.output - self.margin - self.growth


@dataclass(frozen=True)
class Shortened:
    request: ModelRequest  # 已验证可装入的独立新输入。
    cut: int  # 原对话中保留后缀的首条下标，包含指令与任务的偏移。


def estimate(current: ModelRequest, previous: ModelRequest | None = None, usage: int | None = None) -> int:
    """只用上一笔总输入校准相同的前缀。没有有效用量时按紧凑报文逐字节预留。"""
    size = request_bytes(current)
    if (previous is None or type(usage) is not int or usage <= 0 or previous.role != current.role
            or previous.tools != current.tools or previous.max_tokens != current.max_tokens
            or previous.stream_text != current.stream_text
            or current.messages[:len(previous.messages)] != previous.messages):
        return size
    return usage + max(0, size - request_bytes(previous))


def boundaries(messages: tuple[JsonObject, ...]) -> list[int]:
    """验证全部轮次及回执归属。中间任何缺口均禁止静默裁掉。"""
    if len(messages) < 2 or [m.get("role") for m in messages[:2]] != ["system", "user"]:
        raise RuntimeFailure("CONTEXT_EXCEEDED")
    result = []
    index = 2
    while index < len(messages):
        message = messages[index]
        index += 1
        if message.get("role") == "user":
            result.append(index)
            continue
        calls = message.get("tool_calls")
        if message.get("role") != "assistant" or not isinstance(calls, list) or not calls:
            raise RuntimeFailure("CONTEXT_EXCEEDED")
        pending = {c["id"] for c in calls if isinstance(c, dict) and isinstance(c.get("id"), str) and c["id"]}
        if len(pending) != len(calls):
            raise RuntimeFailure("CONTEXT_EXCEEDED")
        while pending:
            if index >= len(messages):
                raise RuntimeFailure("CONTEXT_EXCEEDED")
            item = messages[index]
            key = item.get("tool_call_id")
            if item.get("role") != "tool" or not isinstance(key, str) or key not in pending:
                raise RuntimeFailure("CONTEXT_EXCEEDED")
            pending.remove(key)
            index += 1
        result.append(index)
    return result


def compact(request: ModelRequest, window: Window, progress: JsonObject) -> Shortened:
    """保持系统指令、原任务及工具定义，只在完整轮次之间切换，优先保留最长近期后缀。"""
    cuts = boundaries(request.messages)
    note: JsonObject = {"role": "user", "content": json.dumps(
        {"程序核实进度": progress, "接续要求": "仅以工具实际查读为据，缺少原文或版本变化时重新查读。"},
        ensure_ascii=False, separators=(",", ":"))}
    low, high = 0, len(cuts)
    best = None
    while low < high:
        mid = (low + high) // 2
        cut = cuts[mid]
        candidate = replace(request, messages=(*request.messages[:2], note, *request.messages[cut:]))
        if estimate(candidate) <= window.available:
            high = mid
            best = Shortened(candidate, cut)
        else:
            low = mid + 1
    if not best or request_bytes(best.request) >= request_bytes(request):
        raise RuntimeFailure("CONTEXT_EXCEEDED")
    return best


def _visible_lookup(data: JsonObject, name: str) -> JsonObject | None:
    """只摘录公开查读字段，额外嵌套数据、调用入参和私有推理不进入新请求。"""
    if name == "read":
        lines = data.get("lines")
        if not isinstance(lines, list) or not all(isinstance(line, str) for line in lines):
            return None
        result: JsonObject = {"lines": lines}
        for key in ("file_path", "start", "end", "revision", "next_start"):
            if isinstance(data.get(key), (int, str)):
                result[key] = data[key]
        return result
    hits = data.get("hits")
    if name != "grep" or not isinstance(hits, list):
        return None
    visible: list[Json] = []
    for hit in hits:
        if not isinstance(hit, dict) or not isinstance(hit.get("text"), str):
            return None
        visible.append({k: v for k, v in hit.items() if k in ("file_path", "line", "text", "column", "truncated")
                        and isinstance(v, (int, str))})
    return {"hits": visible}


def summary_input(messages: tuple[JsonObject, ...], progress: JsonObject, window: Window) -> ModelRequest | None:
    """仅复杂单题切掉多次查读时摘要。只取已交付的可见查读内容，不带工具参数或推理。"""
    from .prompts.product import SUMMARY

    if progress.get("待查数") != 1:
        return None
    boundaries(messages)
    lookups: list[JsonObject] = []
    names: dict[str, str] = {}
    for message in messages[2:]:
        if message.get("role") == "assistant":
            calls = message.get("tool_calls")
            assert isinstance(calls, list)
            names = {str(c["id"]): str(fn.get("name")) for c in calls
                     if isinstance(c, dict) and isinstance(fn := c.get("function"), dict)}
        if message.get("role") != "tool" or names.get(str(message.get("tool_call_id"))) not in ("read", "grep"):
            continue
        try:
            item = json.loads(str(message.get("content")))
        except ValueError:
            continue
        if isinstance(item, dict) and item.get("ok") is True and isinstance(item.get("data"), dict):
            visible = _visible_lookup(item["data"], names[str(message["tool_call_id"])])
            if visible is not None:
                lookups.append(visible)
    if len(lookups) < 2:
        return None
    content = json.dumps({"程序进度": progress, "只读查证材料": lookups}, ensure_ascii=False, separators=(",", ":"))
    request = ModelRequest("resolver", ({"role": "system", "content": SUMMARY}, {"role": "user", "content": content}))
    return request if estimate(request) <= window.available else None
