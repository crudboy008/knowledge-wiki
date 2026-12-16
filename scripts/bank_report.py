"""生成离线逐题核对页与统计清单。只读已有应答和判分，不触发任何推理。"""

from __future__ import annotations

from collections import Counter
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
import json

from backend.wiki.model_route import BANK_MODEL
from backend.wiki.domain.preparation import normalize, text_lines
from scripts.bank_channel import RUN, now, routed
from scripts.bank_judge import (
    DIMENSIONS,
    GROUPS,
    PACK,
    SCORE,
    Obj,
    digest,
    read,
    rows,
    validate,
    write,
)

_CONTINUATIONS = ("核查接续", "整理接续")


def load_rows(path: Path) -> list[Obj]:
    return rows(path) if path.exists() else []


def _optional(path: Path) -> Obj:
    return read(path) if path.exists() else {}


def stats(records: list[Obj]) -> Obj:
    count = len(records)
    passed = [x for x in records if x["合格"] is True]
    scored = [x for x in records if x["合格"] is not None]
    pending = count - len(scored)
    return {
        "题数": count,
        "已判含系统失败": len(scored),
        "合格": len(passed),
        "未合格": sum(x["合格"] is False for x in records),
        "待处理": pending,
        "系统失败": sum(x["状态"] == "系统失败" for x in records),
        "否决": sum(bool(x["否决"]) for x in scored),
        "合格证据零分": sum(x["判定"]["证据支持"] == 0 for x in passed),
        "合格证据满分": sum(x["判定"]["证据支持"] == 20 for x in passed),
        "平均分": round(sum(x["判定"]["原始总分"] for x in scored) / len(scored), 2) if scored else None,
        "证据满分": sum(x["判定"]["证据支持"] == 20 for x in scored),
        "确认合格率下界": round(100 * len(passed) / count, 2),
        "可能合格率上界": round(100 * (len(passed) + pending) / count, 2),
        "维度合计": {d: sum(x["判定"][d] for x in scored) for d in DIMENSIONS},
    }


def result(pack: Obj, answer: Obj, output: Path | None) -> Obj:
    key = pack["案例编号"]
    doc: Obj = {}
    status = answer["状态"]
    verdict = None
    if status == "系统失败" and not answer.get("回答"):
        verdict = {
            **pack["空白输出"],
            **{k: 0 for k in DIMENSIONS},
            "状态": status,
            "原始总分": 0,
            "原始等级": "错误",
            "最终合格": False,
            "简要理由": "请求确认失败且无答案，按手册记零。",
        }
    elif status == "已回答":
        path = output / pack["建议组别"] / f"{key}.json" if output is not None else None
        if path is not None and path.exists():
            doc = read(path)
            if doc["案例编号"] != key:
                raise ValueError("判卷文件的记录与对应案例编号不同")
            if doc["核验"] == "通过":
                validate(doc["裁判判定"], answer)
                verdict = doc["裁判判定"]
                status = verdict["状态"]
            else:
                status = doc["核验"]
        else:
            status = "待判卷"
    return {
        "案例编号": key,
        "题型": pack["题库记录"]["问题类型"],
        "组别": pack["建议组别"],
        "问题": answer["测试问题"],
        "状态": status,
        "合格": verdict["最终合格"] if verdict else None,
        "否决": bool(verdict and verdict["否决记录"]),
        "判定": verdict,
        "回答": answer.get("回答"),
        "引用": answer.get("引用", []),
        "原文定位": answer.get("引用原文定位", []),
        "问答耗时毫秒": answer.get("应用耗时毫秒"),
        "错误": answer.get("错误") or doc.get("原因"),
        "判卷计量": doc.get("计量"),
    }


def audit_data() -> tuple[list[Obj], Obj]:
    # 主控只核对结构，正文和标准答案不出现在被测系统的请求中。
    questions = rows(PACK / "盲测问题.jsonl")
    packages = rows(SCORE / "02-逐题评分包.jsonl")
    refs = rows(PACK / "评分依据-本地修订版.jsonl")
    texts = {
        p.name: text_lines(normalize(p.read_bytes())) for p in (PACK / "仅正文-Markdown-14份").glob("*.md")
    }
    ids = set()
    checks = 0
    for q, p, r in zip(questions, packages, refs, strict=True):
        code = q["案例编号"]
        if (
            code in ids
            or p["案例编号"] != code
            or r != p["题库记录"]
            or r["案例编号"] != code
            or q["测试问题"] != r["测试问题"]
            or set(q) != {"案例编号", "测试问题"}
        ):
            raise ValueError("盲题与评分包、修订题库不一致")
        ids.add(code)
        for cite in p["正文核对"]:
            if texts[cite["文档"]][int(cite["行号"]) - 1] != cite["原文"]:
                raise ValueError("评分包引文映射不一致")
            checks += 1
    groups = Counter(p["建议组别"] for p in packages)
    if len(ids) != 81 or len(texts) != 14 or groups != Counter({g: 27 for g in GROUPS}):
        raise ValueError("分组或数量缺失")
    return packages, {
        "问题匹配": len(ids),
        "评分材料引文逐行匹配": checks,
        "正文": len(texts),
        "判卷分组": dict(groups),
    }


def usage(requests: list[Obj], receipts: list[Obj]) -> Obj:
    req = {x["编号"]: x for x in requests}
    if len(req) != len(requests):
        raise ValueError("请求编号重复")
    for x in requests:
        if (x["请求模型"] != BANK_MODEL or x["请求档位"] != "high" or x["角色"] == "baseline"
                or (x["角色"] == "analyst") != (x["题号"] is not None)):
            raise ValueError("实际请求偏离指定路由或任务")
    seen = set()
    for x in receipts:
        if x["编号"] not in req or x["编号"] in seen or not routed(x["代理"]) or x["代理"]["status"] != 200:
            raise ValueError("回执身份或唯一性异常")
        if (
            x["请求模型"] != BANK_MODEL
            or x["请求档位"] != "high"
            or x.get("回显档位") not in (None, "high")
            or x["角色"] != req[x["编号"]]["角色"]
            or x["题号"] != req[x["编号"]]["题号"]
        ):
            raise ValueError("实际调用偏离指定路由或任务")
        seen.add(x["编号"])
    if len({x["代理"]["route_id"] for x in receipts}) != len(receipts):
        raise ValueError("完整回执的代理编号重复")
    return {
        "请求": len(requests),
        "完整回执": len(receipts),
        "缺失回执": len(req) - len(seen),
        "输入": sum(x["输入"] for x in receipts),
        "输出": sum(x["输出"] for x in receipts),
        "已报告推理": sum(x["推理"] or 0 for x in receipts),
        "缓存读取": sum(x["代理"]["cache_read"] or 0 for x in receipts),
        "上游回显档位": sum(x.get("回显档位") is not None for x in receipts),
        "代理处理毫秒之和": sum(x["代理"]["ms"] for x in receipts),
        "角色请求": dict(Counter(x["角色"] for x in requests)),
        "金额": None,
    }


_UNRECEIVED = ("代理本地拒绝", "上游中断", "上游其他失败", "未核对提交")


def _failed_proxy(row: Obj) -> Obj:
    proxy = row.get("代理", row)
    if not isinstance(proxy, dict):
        raise ValueError("失败或本地拒绝回执的代理记录格式无效")
    return proxy


def _interruption(root: Path, requests: list[Obj], receipts: list[Obj]) -> Obj:
    """用本段已正式归档的脱敏证据说明缺回执的提交。"""
    missed = len(requests) - len(receipts)
    audit = _optional(root / "中断核对.json")
    if audit:
        local = audit["代理本地拒绝"]
        interrupted = audit["上游中断"]
        other = audit.get("上游其他失败", 0)
        if audit["提交"] != len(requests) or audit["完整回执"] != len(receipts):
            raise ValueError("中断核对与本段实际请求记录不一致")
    else:
        local_rows = [_failed_proxy(row) for row in load_rows(root / "代理本地拒绝.jsonl")]
        failed_rows = [_failed_proxy(row) for row in load_rows(root / "代理失败.jsonl")]
        local = len(local_rows)
        local_ids = {row["route_id"] for row in local_rows if row.get("route_id") is not None}
        failure_ids = [row["route_id"] for row in failed_rows if row.get("route_id") is not None]
        if (len(local_ids) != sum(row.get("route_id") is not None for row in local_rows)
                or len(set(failure_ids)) != len(failure_ids)
                or {row["代理"]["route_id"] for row in receipts} & (local_ids | set(failure_ids))):
            raise ValueError("失败、拒绝或完整回执的代理编号重复")
        upstream = [row for row in failed_rows
                    if row.get("route_id") not in local_ids and row.get("provider") == "opencode-go"
                    and row.get("host") == "opencode.ai" and row.get("req") == BANK_MODEL]
        interrupted = sum(row.get("status") == 499 for row in upstream)
        other = len(upstream) - interrupted
    if (any(type(count) is not int or count < 0 for count in (local, interrupted, other))
            or local + interrupted + other > missed):
        raise ValueError("缺回执的已核对分类超过本段提交数")
    return {
        "代理本地拒绝": local,
        "上游中断": interrupted,
        "上游其他失败": other,
        "未核对提交": missed - local - interrupted - other,
        "缺用量的上游请求": interrupted + other,
    }


def between(a: str | None, b: str | None) -> float | None:
    if not a or not b:
        return None
    return round((datetime.fromisoformat(b) - datetime.fromisoformat(a)).total_seconds(), 3)


def _window(records: list[Obj], first: str, last: str) -> float | None:
    first_seen = [x[first] for x in records if x.get(first)]
    last_seen = [x[last] for x in records if x.get(last)]
    if not first_seen or not last_seen:
        return None
    return between(min(first_seen, key=datetime.fromisoformat), max(last_seen, key=datetime.fromisoformat))


@dataclass(frozen=True)
class _Segment:
    name: str  # 报告中的运行片段名称。
    root: Path  # 本段档案根目录。
    version: str  # 各段共用的源构建编号。
    state: Obj  # 本段应用构建状态接口快照。
    requests: list[Obj]  # 本段提交记录。
    receipts: list[Obj]  # 本段完整网络用量回执。
    quota_samples: list[Obj]  # 本段订阅余额采样。

    @classmethod
    def read(cls, name: str, root: Path, version: str, state: Obj) -> _Segment:
        if state and state["run_id"] != version:
            raise ValueError(f"{name}的发布版本与原构建编号不同")
        return cls(name, root, version, state, load_rows(root / "模型请求.jsonl"),
                   load_rows(root / "模型回执.jsonl"), load_rows(root / "订阅额度.jsonl"))

    def construction(self) -> Obj:
        folder = self.root / "data" / "runs" / self.version
        status = self.state.get("status")
        doc = _optional(folder / "report.json") if status in {"ready", "failed", "incomplete", "cancelled"} else {}
        batches = _optional(folder / "batches.json") if self.state else {}
        pages = _optional(folder / "pages.json") if status == "ready" else {}
        timing = _optional(self.root / "接续记录.json") if self.name in _CONTINUATIONS else {}
        return {
            "目录": "." if self.name == "首段" else self.root.name,
            "终态": status,
            "阶段": self.state.get("phase"),
            "批次": len(batches["batches"]) if batches else None,
            "发布页数": len(pages["pages"]) if pages else None,
            "预计覆盖片段": doc.get("expected"),
            "已核查片段": doc.get("covered"),
            "未通过核查的片段": self.state.get("unchecked") or doc.get("unchecked") or [],
            "失败原因": doc.get("failures") or [],
            "完整性检查": doc.get("checks") or [],
            "执行摘要": _optional(self.root / "执行摘要.json").get("说明"),
            "构建耗时秒": between(timing.get("开始时间"), timing.get("结束时间")) if timing
            else between(self.state.get("created_at"), self.state.get("finished_at")) if self.name == "首段"
            else None,
        }

    def meter(self) -> Obj:
        return {
            **usage(self.requests, self.receipts),
            **_interruption(self.root, self.requests, self.receipts),
            "订阅首次采样": self.quota_samples[0] if self.quota_samples else None,
            "订阅末次采样": self.quota_samples[-1] if self.quota_samples else None,
        }


def _judge_files(output: Path, summary_file: Path, source_map: Path, published: bool) -> Path | None:
    lock = output / "判前冻结.json"
    if not lock.exists():
        return None
    if not published:
        raise ValueError("未发布的运行片段出现判前冻结")
    frozen = read(lock)
    files = (
        summary_file,
        SCORE / "02-逐题评分包.jsonl",
        SCORE / "00-裁判手册.md",
        source_map,
        Path(__file__).with_name("bank_judge.py"),
    )
    if frozen != {file.name: digest(file) for file in files}:
        raise ValueError("判卷后输入发生变化")
    return output


def _judging(records: list[Obj], output: Path | None) -> Obj:
    judged = [r["判卷计量"] for r in records if r.get("判卷计量")]
    reported = [j["用量"] for j in judged if j.get("用量")]
    return {
        "请求": len(list(output.glob("*/*.已送"))) if output is not None else 0,
        "已记录终态": len(judged),
        "完整回执": len(reported),
        "输入": sum(j["inputTokens"] for j in reported),
        "输出": sum(j["outputTokens"] for j in reported),
        "已报告推理": sum(j.get("reasoningOutputTokens", 0) for j in reported),
        "缓存读取": sum(j.get("cachedInputTokens", 0) for j in reported),
        "墙钟秒": _window(judged, "启动", "结束"),
        "金额": None,
    }


def _answer_records(
    segment: _Segment, packages: list[Obj], audit: Obj,
) -> tuple[list[Obj], list[Obj], Path | None]:
    version = segment.version
    published = segment.state.get("status") == "ready"
    summary_file = segment.root / "问答结果.jsonl"
    source_path = segment.root / "来源映射.json"
    source_map = _optional(source_path)
    if source_map and source_map["版本编号"] != version:
        raise ValueError("来源映射的版本与发布编号不同")
    output = _judge_files(segment.root / "独立判卷", summary_file, source_path, published)
    by_id = {p["案例编号"]: p for p in packages}
    answers = rows(summary_file) if summary_file.exists() else [
        {"案例编号": key, "测试问题": pack["题库记录"]["测试问题"], "状态": "未执行", "版本编号": version}
        for key, pack in by_id.items()
    ]
    if len(answers) != len(by_id) or {a["案例编号"] for a in answers} != set(by_id):
        raise ValueError("记录重复或缺失")
    if not published and any(a.get("提问尝试时间") or a.get("回答") for a in answers):
        raise ValueError("未发布的运行片段出现问答记录")
    source_docs = source_map.get("资料", {})
    texts = {p.name: text_lines(normalize(p.read_bytes()))
             for p in (PACK / "仅正文-Markdown-14份").glob("*.md")}
    sessions = set()
    checks, problems = 0, []
    records = []
    for a in answers:
        key = a["案例编号"]
        p = by_id[key]
        if a["测试问题"] != p["题库记录"]["测试问题"] or a["版本编号"] not in (version, None):
            raise ValueError("答案题号或版本不符")
        if "提问尝试时间" in a:
            if a["会话编号"] in sessions or a["版本编号"] != version:
                raise ValueError("会话或版本未隔离")
            sessions.add(a["会话编号"])
        r = result(p, a, output)
        for c, l in zip(r["引用"], r["原文定位"], strict=True):
            if _citation_matches(c, l, source_docs, texts):
                checks += 1
            else:
                problems.append([key, l["引用编号"]])
        records.append(r)
    audit.update({"独立已提问会话": len(sessions), "可见引用逐行匹配": checks, "可见引用定位异常": problems,
                  "冻结输入复核": output is not None})
    return answers, records, output


def _citation_matches(cite: Obj, loc: Obj, source_docs: Obj, texts: dict[str, list[str]]) -> bool:
    filename = loc.get("文件名")
    source = source_docs.get(cite["doc_id"], {})
    if ("原文行号" not in loc or filename not in texts or source.get("文件名") != filename
            or source.get("制度编号") != loc.get("制度编号")
            or cite["doc_id"] != loc.get("库内资料编号") or cite["cid"] != loc["引用编号"]):
        return False
    start, end = loc["原文行号"]
    lines = texts[filename]
    if not 1 <= start <= end <= len(lines):
        return False
    snippet = lines[start - 1:end]
    if loc.get("原文起列与末列") is not None:
        first, last = loc["原文起列与末列"]
        snippet[-1] = snippet[-1][:last]
        snippet[0] = snippet[0][first:]
    excerpt = cite["zh"]["excerpt"]
    return isinstance(excerpt, str) and excerpt == "\n".join(snippet)


def main(root: Path = RUN) -> None:
    packages, audit = audit_data()
    original = read(root / "构建状态.json")
    version = original["run_id"]
    first = _Segment.read("首段", root, version, original)
    segments = [first]
    for name in _CONTINUATIONS:
        continuation = root / name
        if continuation.is_dir():
            segments.append(_Segment.read(name, continuation, version, _optional(continuation / "构建状态.json")))
    answer_segment = segments[-1]
    process = {segment.name: segment.construction() for segment in segments}
    answers, records, output = _answer_records(answer_segment, packages, audit)
    requests = [row for segment in segments for row in segment.requests]
    receipts = [row for segment in segments for row in segment.receipts]
    segments_usage = {segment.name: segment.meter() for segment in segments}
    cumulative = usage(requests, receipts)
    for kind in (*_UNRECEIVED, "缺用量的上游请求"):
        cumulative[kind] = sum(meter[kind] for meter in segments_usage.values())
    metrics: dict[str, Obj] = {"应用累计": cumulative}
    for name, qa in [("构建", False), ("问答", True)]:
        sent = [x for x in requests if (x["角色"] == "analyst") == qa]
        received = [x for x in receipts if (x["角色"] == "analyst") == qa]
        metrics[name] = usage(sent, received)
        for segment in segments:
            segments_usage[segment.name][name] = usage(
                [row for row in segment.requests if (row["角色"] == "analyst") == qa],
                [row for row in segment.receipts if (row["角色"] == "analyst") == qa],
            )
    probes = [path for path in root.parent.glob("合成预检-*") if path.is_dir()]
    metrics["合成预检"] = usage(
        [row for probe in probes for row in load_rows(probe / "模型请求.jsonl")],
        [row for probe in probes for row in load_rows(probe / "模型回执.jsonl")],
    )
    construction_seconds = [process[segment.name]["构建耗时秒"] for segment in segments]
    for segment, seconds in zip(segments, construction_seconds, strict=True):
        construction_usage = segments_usage[segment.name]["构建"]
        construction_usage["墙钟秒"] = seconds
        if segment.name in _CONTINUATIONS:
            recorded = [row for row in segment.requests + segment.receipts if row["角色"] != "analyst"]
            construction_usage["首末请求或回执跨度秒"] = _window(recorded, "时间", "时间")
    metrics["构建"]["墙钟秒"] = (
        round(sum(construction_seconds), 3) if all(value is not None for value in construction_seconds) else None
    )
    attempts = [a for a in answers if a.get("提问尝试时间")]
    metrics["问答"]["墙钟秒"] = _window(attempts, "提问尝试时间", "记录时间")
    segments_usage[answer_segment.name]["问答"]["墙钟秒"] = metrics["问答"]["墙钟秒"]
    for row in records:
        key = row["案例编号"]
        row["问答用量"] = usage(
            [x for x in requests if x["题号"] == key], [x for x in receipts if x["题号"] == key]
        )
    metrics["判卷"] = _judging(records, output)
    quota_samples = [sample for segment in segments for sample in segment.quota_samples]
    final = process[segments[-1].name]
    overview = {
        "生成时间": now(),
        "版本编号": version,
        "已发布": final["终态"] == "ready",
        "构建终态": final["终态"],
        "批次": final["批次"] if final["批次"] is not None else process[first.name]["批次"],
        "发布页数": final["发布页数"],
        "预计覆盖片段": final["预计覆盖片段"],
        "已核查片段": final["已核查片段"],
        "构建失败": final["失败原因"],
        "构建分段": process,
        "问答结果目录": answer_segment.root.relative_to(root).as_posix(),
        "用量": metrics,
        "用量分段": segments_usage,
        "订阅首次采样": quota_samples[0] if quota_samples else None,
        "订阅末次采样": quota_samples[-1] if quota_samples else None,
        "核验": audit,
        "全体": stats(records),
        "分题型": {
            k: stats([r for r in records if r["题型"] == k])
            for k in dict.fromkeys(r["题型"] for r in records)
        },
        "待处理": [x["案例编号"] for x in records if x["合格"] is None],
        "否决": [x["案例编号"] for x in records if x["否决"]],
        "系统失败": [x["案例编号"] for x in records if x["状态"] == "系统失败"],
    }
    write(root / "评测统计.json", overview)
    (root / "逐题核验.jsonl").write_text(
        "".join(json.dumps(x, ensure_ascii=False) + "\n" for x in records), "utf8"
    )
    template = Path(__file__).with_name("银行制度评测报告模板.html").read_text("utf8")
    data = json.dumps({"概要": overview, "明细": records}, ensure_ascii=False).replace("<", r"\u003c")
    (root / "银行制度评测报告.html").write_text(template.replace("/*REPORT_DATA*/null", data), "utf8")
    print(json.dumps({k: overview[k] for k in ("已发布", "发布页数", "全体", "核验")}, ensure_ascii=False))


if __name__ == "__main__":
    main()
