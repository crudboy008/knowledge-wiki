"""仅供独立五批续接核验。证明解疑响应已到但未交付，保留旧笔占位和未知用量。"""
import json
from hashlib import sha256
from pathlib import Path
from typing import Any

from ..model_route import BANK_MODEL
from ..runtime.knowledge_files import open_verified
from .build_records import read_restricted_archive, read_restricted_content


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("解疑断流的来源、唯一性或计量边界未能确认。")


def _read(path: Path) -> list[dict[str, Any]]:
    with open_verified(path) as stream:
        return [json.loads(line) for line in stream]


def verify_interruption(root: Path, prior: Path, log: Path) -> tuple[str, str]:
    """返回唯一中断的计量号、预览核对摘要。绝不核销此笔，亦不执行未交付工具。"""
    rows = _read(root / "records/trace.jsonl")
    _require(all(row["run_id"] == root.name and row["seq"] == i for i, row in enumerate(rows, 1)))
    sent = [r["data"] for r in rows if r["kind"] == "进入发送"]
    ends = [r["data"] for r in rows if r["kind"] == "传输结束"]
    missing, = [r for r in rows if r["kind"] == "送达终态未明"]
    pos = missing["seq"] - 1
    _require([r["kind"] for r in rows[pos-4:pos+2]] ==
             ["进入发送", "模型请求", "传输结束", "解疑中断实核", "送达终态未明", "尝试失败"])
    _require(all(r["data"]["agent"] == "resolver" for r in rows[pos-4:pos+2]))
    _require(not any(r["kind"] in ("受限记录缺口", "解疑逐问提交", "解疑暂存文件变更")
                     or (r["kind"] == "文件变更" and r["data"].get("agent") == "resolver"
                         and r["data"]["operation"] != "更新疑问视图") for r in rows))
    last = sent[-1]
    charge, key = last["charge_id"], last["request_key"]
    _require(bool(charge and key) and rows[pos-4]["data"] == last and ends[-1]["charge_id"] == charge)
    _require(ends[-1]["complete"] is False and all(r["complete"] is True for r in ends[:-1]))
    charges = {r["charge_id"] for r in sent}
    _require(len(charges) == len(sent) == len(ends) and charges == {r["charge_id"] for r in ends})
    requests = _read(prior / "模型请求.jsonl")
    receipts = _read(prior / "模型回执.jsonl")
    keys = {r["request_key"] for r in sent}
    _require(len(keys) == len(sent) == len(requests) == len(receipts) + 1)
    _require({r["编号"] for r in requests} == keys and {r["编号"] for r in receipts} == keys - {key})
    _require(all(r["已核实终态"] is True for r in receipts))
    failure, = _read(prior / "渠道异常.jsonl")
    wait, = _read(prior / "等待代理终态.jsonl")
    interrupted, = _read(prior / "代理中断.jsonl")
    _require(wait["编号"] == failure["编号"] == requests[-1]["编号"] == key and wait["占用许可数"] == 1)
    _require(failure["角色"] == "resolver" and failure["轮次"] == last["round"]
             and failure["分类"] == "读取超时" and failure["收到完成标识"] is False
             and failure["HTTP状态"] == 200 and not failure["渠道拒绝"])
    _require(interrupted["status"] == 499 and interrupted["上游状态"] == 200
             and interrupted["异常类别"] == "agent_canceled")
    route = interrupted["route_id"]
    _require(bool(route) and route not in {r["代理"]["route_id"] for r in receipts})
    with open_verified(log) as stream:
        stream.seek(requests[-1]["日志起点"])
        relevant = [v for line in stream if (v := json.loads(line)).get("route_id") == route]
    proxy, = relevant
    _require(proxy["status"] == 499 and proxy["upstream_status"] == 200 and proxy["err_type"] == "agent_canceled"
             and proxy["req"] == BANK_MODEL and proxy["provider"] == "opencode-go" and proxy["host"] == "opencode.ai"
             and proxy["ep"] == "/v1/chat/completions" and proxy["effort"] == "high"
             and not any(proxy.get(k) for k in ("handed_on", "rejected", "swapped")))
    _require(sha256(proxy["native_session"].encode()).hexdigest()[:32] == requests[-1]["会话摘要"] == failure["会话摘要"])
    archive = read_restricted_archive(root, expected_version=2)
    _require(archive.status == "ready")
    part: list[dict[str, Any]] = []
    for item in archive.items:
        location = item["data"]
        if not isinstance(location, dict):
            raise ValueError("受限记录定位无效")
        if location.get("request_key") == key:
            part.append(item)
    _require([r["kind"] for r in part] ==
             ["模型输入与组装", "计量预留", "拟交传输报文", "网关接收片段", "网关传输终态", "轮次请求失败"])
    _require(part[0]["data"]["charge_id"] is None and part[0]["data"]["agent"] == "resolver")
    _require(all(r["data"]["charge_id"] == charge and r["data"]["agent"] == "resolver" for r in part[1:]))
    transport = read_restricted_content(root, part[4]["content"])
    _require(transport["handed_to_transport"] is True and transport["complete"] is False
             and transport["gateway_http_status"] == 200)
    partial = read_restricted_content(root, part[3]["content"])
    frames = partial["frames"]
    if not isinstance(frames, list):
        raise ValueError("响应帧清单无效")
    _require(partial["complete"] is False and partial["unfinished_bytes"] == 0
             and len(frames) == failure["已读帧数"] > 1 and bool(proxy["response_id"]))
    for i, frame in enumerate(frames):
        data = json.loads(frame["data"])
        choice, = data["choices"]
        _require(data["id"] == proxy["response_id"] and not choice.get("finish_reason")
                 and not data.get("usage") and not data.get("error"))
        delta = choice["delta"]
        _require(delta == {"role": "assistant"} if not i else
                 set(delta) == {"reasoning"} and isinstance(delta["reasoning"], str) and bool(delta["reasoning"]))
    stamp = sha256(json.dumps([root.name, key, charge, part[3]["content"], failure, interrupted,
                               wait, proxy], sort_keys=True).encode()).hexdigest()
    return charge, stamp
