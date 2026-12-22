"""只读核对旧版每次发送另建会话、渠道编号独立生成的已终止后继。"""
from __future__ import annotations

import json
import re
from collections import defaultdict
from hashlib import sha256
from pathlib import Path
from typing import Any, Iterator

from ..model_route import BANK_MODEL
from ..runtime.knowledge_files import open_verified
from .build_records import RESTRICTED_INDEX, RESTRICTED_MANIFEST, _json_object, read_restricted_content

Row = dict[str, Any]
Scope = tuple[object, object, object]


def _require(ok: object) -> None:
    if not ok:
        raise ValueError("旧版发送与回执缺少唯一、完整的对应证据。")


def unsent(status: Row) -> bool:
    """必须有同笔调用方在发送前写下的明确终态，缺日志不能证明未发。"""
    return (status.get("handed_to_transport") is False and status.get("complete") is False
            and "gateway_http_status" in status and status["gateway_http_status"] is None
            and status.get("upstream_status") == "未调用应用传输")


def late_terminal(response: str, usage: list[Row], audit: list[Row]) -> Row:
    """用响应号找代理路由，再核对独立留存的终态。拒绝跨号、重复与部分匹配。"""
    hits = [row for row in usage if row.get("response_id") == response]
    _require(response and len(hits) == 1)
    hit = hits[0]
    route = hit.get("route_id")
    _require(route and sum(str(r.get("route_id")) == str(route) for r in usage) == 1)
    saved = [r for r in audit if r.get("route_id") == route]
    _require(len(saved) == 1)
    row = saved[0]
    _require(hit.get("provider") == "opencode-go" and hit.get("host") == "opencode.ai"
             and hit.get("ep") == "/v1/chat/completions" and hit.get("providerKeyId")
             and hit.get("req") == BANK_MODEL and hit.get("effort") == "high"
             and hit.get("served") in (BANK_MODEL, BANK_MODEL.split("/", 1)[1])
             and hit.get("status") == 200 and hit.get("tries") in (None, 1)
             and not any(hit.get(k) for k in ("swapped", "handed_on", "rejected")))
    for field in ("provider", "host", "req", "model", "served", "effort", "status", "tries",
                  "in", "out", "reasoning", "cache_read", "cache_write", "swapped", "handed_on", "stop"):
        _require(row.get(field) == hit.get(field))
    _require(all(type(row.get(k)) is int and row[k] >= 0 for k in ("in", "out")))
    return row


def _rows(path: Path) -> Iterator[Row]:
    with open_verified(path) as stream:
        for raw in stream:
            _require(raw.endswith(b"\n"))
            yield _json_object(raw)


def historical_proof(root: Path, audit: Path, log: Path, entered: dict[str, tuple[str, str | None]],
                     scopes: dict[str, Scope], incomplete: set[str], unknown: set[Scope]) -> bytes:
    """仅识别完整的旧版独立渠道编号。返回证据摘要，永不回写历史、重试或调用网关。"""
    with open_verified(root / RESTRICTED_MANIFEST) as manifest:
        header = _json_object(manifest.read())
        _require(header.get("run_id") == root.name and header.get("version") == 2)
    stamp = sha256()
    keys = {key: charge for charge, (_, key) in entered.items() if key}
    _require(len(keys) == len(entered))
    events: dict[str, list[Row]] = defaultdict(list)
    by_scope: dict[Scope, list[str]] = defaultdict(list)
    with open_verified(root / RESTRICTED_INDEX) as stream:
        for index, raw in enumerate(stream, 1):
            stamp.update(raw)
            item = _json_object(raw)
            _require(raw.endswith(b"\n") and item["seq"] == index and item["run_id"] == root.name)
            item.pop("inline", None)  # 只留索引，按需从已校验的位置复取相关正文。
            loc = item["data"]
            if not isinstance(loc, dict):
                raise ValueError("旧受限记录缺少定位。")
            key = loc.get("request_key")
            if not key:
                continue
            scope = (loc.get("agent"), loc.get("batch"), loc.get("attempt"))
            if key in keys:
                _require(scope == scopes[keys[key]] and loc.get("charge_id") in (None, keys[key]))
            if item["kind"] == "模型输入与组装":
                _require(key not in events)
                by_scope[scope].append(key)
            events[key].append(item)
    _require(set(keys) <= events.keys())

    def content(key: str, kind: str) -> Row:
        matches = [r for r in events[key] if r["kind"] == kind]
        _require(len(matches) == 1)
        return read_restricted_content(root, matches[0]["content"])

    # 旧版的未明事件只标角色尝试。用同一尝试最后的组装、预留、未发送终态和失败闭合。
    preflight = set()
    for scope in unknown:
        ordered = by_scope[scope]
        _require(len(ordered) >= 2 and ordered[-2] in keys and keys[ordered[-2]] not in incomplete)
        key = ordered[-1]
        _require(key not in keys and [e["kind"] for e in events[key]] ==
                 ["模型输入与组装", "计量预留", "网关传输终态", "轮次请求失败"])
        charge = events[key][1]["data"]["charge_id"]
        _require(charge and charge not in entered and all(
            e["data"].get("charge_id") == charge for e in events[key][1:]))
        _require(unsent(content(key, "网关传输终态")))
        preflight.add(key)
    # 同时停止的其他批次可能在排队时已分配计量号。只接纳有明确取消事件、
    # 尚未准备报文且全部渠道发送记录均能独立配平的未发送尝试。
    for key in events.keys() - keys.keys() - preflight:
        sequence = [e["kind"] for e in events[key]]
        _require(sequence in (["模型输入与组装", "计量预留", "轮次请求中断"],
                              ["模型输入与组装", "计量预留", "网关传输终态", "轮次请求中断"]))
        _require(content(key, "轮次请求中断").get("code") == "CANCELLED")
        charge = events[key][1]["data"]["charge_id"]
        _require(charge and charge not in entered and all(e["data"].get("charge_id") == charge
                                                          for e in events[key][1:]))
        if "网关传输终态" in sequence:
            _require(unsent(content(key, "网关传输终态")))

    sent = [r for r in _rows(audit / "模型请求.jsonl") if "会话摘要" not in r]
    successful = [r for r in _rows(audit / "模型回执.jsonl") if "会话摘要" not in r]
    _require(len(sent) == len({r["编号"] for r in sent}) == len(keys))
    _require(all(re.fullmatch("[0-9a-f]{24}", row["编号"]) for row in sent))
    owners = {r["编号"]: r["角色"] for r in sent}
    receipts = {r["编号"]: r["代理"]["route_id"] for r in successful}
    _require(len(receipts) == len(successful) == len(set(receipts.values())))
    used: set[str] = set()
    late_ids: set[str] = set()
    local = 0
    for key, charge in keys.items():
        items = events[key]
        kinds = [r["kind"] for r in items]
        _require(kinds.count("拟交传输报文") == kinds.count("网关传输终态") == 1)
        if "渠道确认回执" in kinds:
            proof = content(key, "渠道确认回执")
            channel = proof["channel_request"]
            _require(channel not in used and owners[channel] == entered[charge][0])
            used.add(channel)
            if charge not in incomplete:
                _require(proof["state"] == "上游终态已核实" and receipts[channel] == proof["receipt"]["route_id"])
                continue
            _require(channel not in receipts and proof["state"] == "代理本机拒绝，未外发"
                     and all(type(proof.get(k)) is int and proof[k] == 0 for k in ("input_tokens", "output_tokens")))
            local += 1
            continue
        terminal = content(key, "网关传输终态")
        _require(charge in incomplete and terminal.get("handed_to_transport") is True
                 and terminal.get("gateway_http_status") == 200 and terminal.get("complete") is False
                 and "轮次请求中断" in kinds)
        ids = set()
        for item in items:
            if item["kind"] == "网关接收片段":
                capture = read_restricted_content(root, item["content"])
                frames = capture["frames"]
                if not isinstance(frames, list):
                    raise ValueError("中断传输未留可对照的帧。")
                for frame in frames:
                    text = frame["data"].strip()
                    if text and text != "[DONE]":
                        identifier = json.loads(text).get("id")
                        if identifier:
                            _require(isinstance(identifier, str))
                            ids.add(identifier)
        _require(len(ids) == 1 and not ids.intersection(late_ids))
        late_ids.update(ids)
    _require(len(owners.keys() - used) == len(late_ids) and receipts.keys() <= used)
    if local:
        refusals = [r for r in _rows(audit / "代理本地拒绝.jsonl") if "编号" not in r]
        _require(len(refusals) == local == len({r["route_id"] for r in refusals})
                 and all(r["in"] == r["out"] == 0 and r["provider"] == "magpie" for r in refusals))
    if late_ids:
        late = [r for r in _rows(audit / "代理终态.jsonl") if "编号" not in r]
        _require(len(late) == len(late_ids))
        proxy = list(_rows(log))
        for response in sorted(late_ids):
            final = late_terminal(response, proxy, late)
            _require(final["route_id"] not in receipts.values())
            stamp.update(json.dumps(final, sort_keys=True).encode())
    return stamp.digest()
