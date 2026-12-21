"""按物理请求核对本机渠道日志与受限档案，不发起网络请求。"""

import json
from pathlib import Path
from typing import Any

from ..runtime.knowledge_files import open_verified
from .build_records import read_restricted_archive, read_restricted_content
from .material_files import json_bytes

_AUDIT_CONFLICTS = "代理冲突.jsonl"
_AUDIT_TERMINALS = ("代理终态.jsonl", "代理本地拒绝.jsonl", "模型回执.jsonl", "代理失败.jsonl")
_TERMINAL_FIELDS = ("provider", "host", "req", "model", "served", "effort", "in", "out", "reasoning",
                    "cache_read", "cache_write", "stop", "handed_on", "swapped")


def _terminal_proof(
    root: Path, audit: Path | None, incomplete: set[str], entered: dict[str, tuple[str, str | None]],
    *, live: bool = False,
) -> bytes | None:
    """按物理请求号核对档内回执及已核实的后到终态。未匹配、未核实或矛盾均待核。"""
    expected: dict[str, tuple[str, str]] = {}
    for charge in incomplete:
        agent, key = entered[charge]
        if not key or key in expected:
            return None
        expected[key] = charge, agent
    terminals: dict[str, tuple[str | None, int | None, bool, dict[str, object]]] = {}
    markers = tuple(json.dumps(key).encode() for key in expected)

    def record_terminal(key: str, receipt: dict[str, Any], local: bool) -> None:
        raw_route, raw_status = receipt.get("route_id"), receipt.get("status")
        route = str(raw_route) if type(raw_route) in (str, int) and raw_route else None
        status = raw_status if type(raw_status) is int else None
        reported = {field: receipt[field] for field in _TERMINAL_FIELDS if receipt.get(field) is not None}
        if not local and not route:
            raise ValueError("核实终态缺少路由编号。")
        previous = terminals.get(key)
        if previous:
            old_route, old_status, old_local, old_reported = previous
            if (local != old_local or route is not None and old_route not in (None, route)
                    or status is not None and old_status not in (None, status)
                    or any(field in old_reported and old_reported[field] != value for field, value in reported.items())):
                raise ValueError("同笔渠道终态冲突。")
            route, status = route or old_route, status if status is not None else old_status
            reported = {**old_reported, **reported}
        terminals[key] = route, status, local, dict(sorted(reported.items()))

    if audit is not None:
        for filename in (_AUDIT_CONFLICTS, *_AUDIT_TERMINALS):
            try:
                with open_verified(audit / filename) as stream:
                    for raw in stream:
                        if not any(marker in raw for marker in markers):
                            continue
                        row = json.loads(raw)
                        key = row.get("编号")
                        if key not in expected:
                            continue
                        if filename == _AUDIT_CONFLICTS:
                            return None
                        if row.get("已核实终态") is not True:
                            continue
                        receipt = row.get("代理") if filename == "模型回执.jsonl" else row
                        if not raw.endswith(b"\n") or not isinstance(receipt, dict) or not receipt.get("route_id"):
                            raise ValueError("后到终态缺少完整回执。")
                        record_terminal(key, receipt, filename == "代理本地拒绝.jsonl")
            except FileNotFoundError:
                continue

    matches: list[dict[str, Any]] = []
    try:
        with open_verified(root / "records/restricted.jsonl") as stream:
            kind = '"kind":"渠道确认回执"'.encode()
            for raw in stream:
                if kind in raw[:200] and any(marker in raw for marker in markers):
                    item = json.loads(raw)
                    if not raw.endswith(b"\n") or item.get("run_id") != root.name:
                        return None
                    matches.append(item)
    except FileNotFoundError:
        pass
    if matches:
        # 在途时整档尚无构建终态，只验证本笔的完整索引行、归属和正文摘要。封存后仍查整档。
        if not live and read_restricted_archive(root, expected_version=2).status != "ready":
            return None
        for item in matches:
            if item["kind"] != "渠道确认回执":
                continue
            location = item["data"]
            if not isinstance(location, dict):
                return None
            key = location.get("request_key")
            if key not in expected:
                continue
            if expected[key] != (location.get("charge_id"), location.get("agent")):
                return None
            content = read_restricted_content(root, item["content"])
            if content.get("channel_request") != key:
                return None
            if content.get("state") == "代理本机拒绝，未外发":
                if any(type(content.get(field)) is not int or content[field] != 0
                       for field in ("input_tokens", "output_tokens")):
                    return None
                record_terminal(key, {"in": 0, "out": 0}, True)
            elif content.get("state") == "上游终态已核实" and isinstance(receipt := content.get("receipt"), dict):
                record_terminal(key, receipt, False)
            else:
                return None
    routes = [route for route, _, _, _ in terminals.values() if route is not None]
    if terminals.keys() != expected.keys() or len(set(routes)) != len(routes):
        return None
    return json_bytes(dict(sorted(terminals.items())))
