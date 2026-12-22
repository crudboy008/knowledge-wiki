"""只读汇总专用网页的本机审计目录，不连接代理，不回显单笔内容。"""
from __future__ import annotations

import argparse
import json
import sys
from collections import defaultdict
from collections.abc import Iterable, Iterator
from pathlib import Path
from statistics import median
from typing import Any, TypeGuard

if not __package__:
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from backend.wiki.infrastructure.audit_append import read_audit_lines

Row = dict[str, Any]
_ROLES = {"builder", "extractor", "analyzer", "resolver", "organizer"}


def _valid(value: object) -> TypeGuard[int]:
    return type(value) is int and value >= 0


def _group(rows: list[Row]) -> Row:
    total = cached = missing = 0
    latencies: list[int] = []
    for row in rows:
        usage = row["代理"]
        tokens, hits = row.get("输入"), usage.get("cache_read")
        if _valid(tokens) and _valid(hits) and hits <= tokens:
            total += tokens
            cached += hits
        else:
            missing += 1
        latency = usage.get("ttft_ms")
        if type(latency) is int and latency >= 0:
            latencies.append(latency)
    return {"成功回执": len(rows), "缓存计量缺口": missing,
            "总输入": total if not missing else None, "缓存读取": cached if not missing else None,
            "非缓存输入": total - cached if not missing else None,
            "缓存读取占比": cached / total if total and not missing else None,
            "首词元样本": len(latencies), "首词元毫秒中位数": median(latencies) if latencies else None}


def summarize(receipts: Iterable[Row]) -> dict[str, dict[str, Row]]:
    """只对已核验的成功回执计算加权命中率，旧记录没有轮次时只进入合计。"""
    seen: dict[str, Row] = {}
    routes: dict[str, str] = {}
    phases: dict[str, list[Row]] = defaultdict(list)
    for row in receipts:
        role = row.get("角色")
        if role not in _ROLES or "拒收" in row:
            continue
        key = row.get("编号")
        route = row["代理"].get("route_id")
        if not key or not route or routes.setdefault(str(route), key) != key:
            raise ValueError("无法唯一匹配请求与代理路由。")
        if key in seen:
            if seen[key] != row:
                raise ValueError("同一请求的回执相互矛盾。")
            continue
        seen[key] = row
        phases[role].append(row)
    return {role: {"合计": _group(rows), "首轮": _group([r for r in rows if r.get("轮次") == 1]),
                   "后续轮": _group([r for r in rows if r.get("轮次", 0) > 1])}
            for role, rows in phases.items()}


def _read(path: Path) -> Iterator[Row]:
    for line in read_audit_lines(path):
        if not line.endswith(b"\n"):
            raise ValueError("审计记录没有完整行。")
        yield json.loads(line)


def report(directory: Path) -> Row:
    """用请求编号对账，未取得可归属终态的请求不推定已失败或未计费。"""
    # 请求记录总在发送前保存。先读各终态，再取请求，避免把采集期间新到的合法回执视为孤立。
    receipts: dict[str, Row] = {}
    for row in _read(directory / "模型回执.jsonl"):
        if row.get("角色") in _ROLES and receipts.setdefault(row["编号"], row) != row:
            raise ValueError("同一请求的回执相互矛盾。")
    alternate_names = ("代理本地拒绝", "代理失败", "代理终态")
    alternates = [(name, row) for name in alternate_names for row in _read(directory / (name + ".jsonl"))
                  if row.get("已核实终态") is True]
    sent: dict[str, Row] = {}
    for row in _read(directory / "模型请求.jsonl"):
        if row.get("角色") in _ROLES and sent.setdefault(row["编号"], row) != row:
            raise ValueError("同一请求的发送记录相互矛盾。")
    if any(row.get("编号") in sent for row in _read(directory / "代理冲突.jsonl")):
        raise ValueError("存在已记录的代理归属冲突。")
    # 一笔收费只允许一个归属，缺失终态、明确未交付、成功交付分别对账。
    terminals: dict[str, tuple[str, Row]] = {}
    owners: dict[str, str] = {}

    def register(key: str, kind: str, receipt: Row) -> None:
        if key not in sent:
            raise ValueError("渠道回执缺少发送记录。")
        route = receipt.get("route_id")
        if not route or owners.setdefault(str(route), key) != key:
            raise ValueError("代理路由缺失或重复归属。")
        stamp = {field: receipt.get(field) for field in ("route_id", "in", "out", "cache_read", "cache_write", "status")}
        terminal = (kind, stamp)
        if terminals.setdefault(key, terminal) != terminal:
            raise ValueError("同一请求出现相互冲突的终态。")

    for row in receipts.values():
        request = sent.get(row["编号"], {})
        if any(row.get(field) is not None and request.get(field) is not None and row[field] != request[field]
               for field in ("角色", "轮次")):
            raise ValueError("回执与请求的角色或轮次不符。")
        register(row["编号"], "模型拒收" if "拒收" in row else "成功", row["代理"])
    for name, row in alternates:
        if row.get("编号") in sent:
            register(row["编号"], name, row)
    phases = summarize(receipts.values())
    result: Row = {"阶段": phases, "请求": len(sent)}
    for kind in ("模型拒收", *alternate_names):
        result[kind] = sum(label == kind for label, _ in terminals.values())
    result["未配齐终态"] = len(sent.keys() - terminals.keys())
    for key, request in sent.items():
        phase = phases.setdefault(request["角色"], {})
        groups = ["合计"]
        if request.get("轮次"):
            groups.append("首轮" if request["轮次"] == 1 else "后续轮")
        kind, usage = terminals.get(key, ("未配齐终态", {}))
        for group in groups:
            stats = phase.setdefault(group, _group([]))
            if kind != "成功":
                stats[kind] = stats.get(kind, 0) + 1
            if usage and kind != "成功":
                for src, dst in (("in", "未交付代理输入"), ("cache_read", "未交付缓存读取"), ("out", "未交付输出")):
                    value = usage.get(src)
                    if _valid(value):
                        stats[dst] = stats.get(dst, 0) + value
                    else:
                        stats[dst + "缺口"] = stats.get(dst + "缺口", 0) + 1
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="本机单个专用网页审计目录")
    print(json.dumps(report(parser.parse_args().directory), ensure_ascii=False, indent=2))
