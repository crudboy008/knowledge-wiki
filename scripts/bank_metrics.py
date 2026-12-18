"""二期离线复算。输入为同一批次的逐题报告对象，保留原判及两版参考答案。"""

import argparse
import json
from copy import deepcopy
from pathlib import Path
from typing import Any

from scripts.bank_trace import attach_traces, map_source_ranges

Row = dict[str, Any]
Span = tuple[str, str | None, int, int]  # 制度编号、版本、原文首行、原文末行。


def _span(item: Row) -> Span:
    doc, version = item["document"], item.get("version")
    start, end = item["start"], item["end"]
    if (not isinstance(doc, str) or not doc or version is not None and not isinstance(version, str)
            or type(start) is not int or type(end) is not int or not 1 <= start <= end):
        raise ValueError("原文位置不完整")
    return doc, version, start, end


def _locations(entry: Row, sources: Row) -> list[Span]:
    """从当次版本的来源映射还原中文位置，不能把知识页行号当成原文行号。"""
    return [_span(location) for location in map_source_ranges(entry, sources)]


def _covered(need: Span, actual: list[Span]) -> bool:
    # 同一制度下的相邻分页可以补齐一个依据，来自不同替代制度的半段不能拼接。
    document, version, start, end = need
    for candidate in {ver for doc, ver, _, _ in actual if doc == document and (version is None or ver == version)}:
        cursor = start
        for doc, ver, first, last in sorted(actual, key=lambda x: x[2]):
            if doc != document or ver != candidate or first > cursor:
                continue
            cursor = max(cursor, last + 1)
            if cursor > end:
                return True
    return False


def _raw_positions(event: Row, search: bool) -> list[Row]:
    if event.get("范围") != "raw":
        raise ValueError("查读回执不属于原文侧")
    if search:
        hits = event["命中"]
        if len(hits) != event["命中数"]:
            raise ValueError("原文搜索命中位置不全")
        return [{"资料编号": hit["页面"], "中文起行": hit["行号"], "中文末行": hit["末行"]} for hit in hits]
    actual = event["实际原文区间"]
    if (actual["资料编号"] != event["页面"] or actual["中文起行"] != event["实际起行"]
            or actual["中文末行"] != event["实际末行"]):
        raise ValueError("原文读取范围与工具返回不一致")
    first, last, lines = event["实际起行"], event["实际末行"], event["正文"]
    if type(first) is not int or type(last) is not int or not isinstance(lines, list) or len(lines) != last - first + 1:
        raise ValueError("原文实际正文不完整")
    return [actual]


def _tool_spans(events: list[Row], sources: Row, search: bool, side: str) -> list[Span]:
    accepted = [event for event in events if event.get("成功") is True and not event.get("重放")]
    if events and not accepted:
        raise ValueError("工具未成功完成")
    result: list[Span] = []
    for event in accepted:
        if side == "raw":
            positions = _raw_positions(event, search)
        elif search:
            hits = event["命中证据"]
            if (type(event["命中数"]) is not int or not isinstance(hits, list)
                    or len(hits) != event["命中数"] or not isinstance(event["命中"], list)):
                raise ValueError("搜索命中映射不全")
            for hit, mapped in zip(event["命中"], hits, strict=True):
                if (not hit["页面"] or type(hit["行号"]) is not int or type(hit["末行"]) is not int
                        or not 1 <= hit["行号"] <= hit["末行"] or not isinstance(mapped["证据"], list)
                        or (hit["页面"], hit["行号"], hit["末行"]) !=
                        (mapped["资源编号"], mapped["命中起行"], mapped["命中末行"])):
                    raise ValueError("命中与证据不在同一页同一位置")
            positions = [entry for hit in hits for entry in hit["证据"]]
        else:
            positions = event["原文定位"]
            first, last, lines = event["实际起行"], event["实际末行"], event["正文"]
            if (type(first) is not int or type(last) is not int or not 1 <= first <= last
                    or not isinstance(lines, list) or len(lines) != last - first + 1
                    or not isinstance(positions, list) or not isinstance(event["行段引证"], list)):
                raise ValueError("实际阅读正文不完整")
            # 跨次拼齐的引证可跨越本次边界，但必须与实际返回行相交。
            for ref in event["行段引证"]:
                if (type(ref["起行"]) is not int or type(ref["末行"]) is not int
                        or not 1 <= ref["起行"] <= ref["末行"] or ref["起行"] > last or ref["末行"] < first):
                    raise ValueError("引证未落在实际阅读行")
            if {item["编号"] for item in event["行段引证"]} != {item["编号"] for item in positions}:
                raise ValueError("查读映射不全")
        for entry in positions:
            result.extend(_locations(entry, sources))
    return result


def _same_locations(left: list[Span], right: list[Span]) -> bool:
    return all(_covered(span, [other for other in right if other[:2] == span[:2]]) for span in left)


def _citation_spans(citations: list[Row], trace: list[Row], sources: Row, complete: bool) -> list[Span]:
    actual = [_span(citation) for citation in citations]
    if not complete:
        return actual
    final = trace[-1]
    expected_ids = final["最终引用编号"]
    if (final["状态"] != "done" or not isinstance(expected_ids, list)
            or any(not isinstance(cid, str) or not cid.strip() for cid in expected_ids)
            or len(set(expected_ids)) != len(expected_ids)
            or set(final.get("最终引用未匹配查读回执", [])) & set(expected_ids)):
        raise ValueError("终态引用未能与查读回执对应")
    by_id: dict[str, list[Span]] = {}
    for citation, span in zip(citations, actual, strict=True):
        by_id.setdefault(citation["cid"], []).append(span)
    if list(by_id) != expected_ids:
        raise ValueError("交付引文编号与终态不一致")
    recorded = final.get("最终引用定位")
    if recorded is None:
        # 旧完整日志仅在实际读段中有登记映射时可以核对最终引用。
        recorded = [item for event in trace if event.get("工具") == "read_lines" and event.get("成功") is True
                    and not event.get("重放") for item in event.get("原文定位", []) if item["编号"] in expected_ids]
    references: dict[str, list[Span]] = {}
    for item in recorded:
        references.setdefault(item["编号"], []).extend(_locations(item, sources))
    if references.keys() != by_id.keys():
        raise ValueError("最终引用位置缺失或与终态不一致")
    for cid in expected_ids:
        observed, claimed = references[cid], by_id[cid]
        if not _same_locations(observed, claimed) or not _same_locations(claimed, observed):
            raise ValueError("交付引文原文行段与回执不一致")
    return actual


def metrics(groups: list[Row], attempt: Row, sources: Row, *, side: str = "wiki") -> Row:
    trace = attempt.get("trace") or []
    complete = (attempt.get("trace_status") == "complete" and len(trace) >= 2
                and trace[0].get("事件") == "开始" and trace[-1].get("事件") == "终态"
                and trace[0].get("侧", "wiki") == side
                and all(row.get("事件号") == i and row.get("追踪号") == trace[0].get("追踪号")
                        for i, row in enumerate(trace, 1)))
    results: Row = {}
    for stage, tool in (("search", "search"), ("read", "read_lines"), ("cite", None)):
        row: Row = {"status": "unavailable", "matched": None, "required": len(groups) or None,
                    "matched_groups": [], "reason": "未确定必要证据组"}
        results[stage] = row
        if not groups:
            continue
        try:
            needs = {g["id"]: [_span(item) for item in g["sources"]] for g in groups}
            if len(needs) != len(groups) or not all(needs.values()) or not all(needs):
                raise ValueError("证据组重复或为空")
            if tool:
                if not complete:
                    row.update(reason="查读记录缺失或不连续")
                    continue
                events = [r for r in trace if r.get("事件") == "工具" and r.get("工具") == tool]
                if not events and trace[-1].get("状态") != "done":
                    row.update(reason="任务未完成，无法判断本环节")
                    continue
                if not events and stage == "search":
                    row.update(status="not_searched", reason="未搜索")
                    continue
                actual = _tool_spans(events, sources, stage == "search", side)
            else:
                if attempt.get("status") in ("system_failure", "missing"):
                    row.update(status="not_delivered", reason="未交付回答")
                    continue
                actual = _citation_spans(attempt["citations"], trace, sources, complete)
            for doc, version, _, _ in actual:
                if not version and any(s[0] == doc and s[1] for values in needs.values() for s in values):
                    raise ValueError("缺少适用版本")
            matched = [key for key, alternatives in needs.items()
                       if any(_covered(item, actual) for item in alternatives)]
            row.update(status="measured", matched=len(matched), matched_groups=matched, reason="")
        except (KeyError, TypeError, IndexError, ValueError):
            row.update(reason="本环节数据或原文映射不完整")
    return results


def stability(attempts: list[Row], planned: int) -> Row:
    judged = [a for a in attempts if a["status"] in ("passed", "failed", "veto")]
    passed = sum(a["status"] == "passed" for a in judged)
    status, reason = "unavailable", "缺少可比的结论或关键条件"
    if planned < 2:
        status, reason = "not_repeated", "未安排复测"
    elif len(attempts) != planned or any(a["status"] in ("missing", "system_failure") for a in attempts):
        status, reason = "missing", "计划内缺测或系统失败"
    elif len(judged) != planned:
        status, reason = "review", "存在待复核题次"
    elif 0 < passed < planned:
        status, reason = "fluctuating", "合格和未合格并存"
    elif all(a.get("conclusion") and isinstance(a.get("conditions"), list) for a in judged):
        signatures = {(a["conclusion"], frozenset(a["conditions"])) for a in judged}
        if len(signatures) > 1:
            status, reason = "fluctuating_review", "核心结论或关键条件不同，待复核"
        else:
            status, reason = ("stable_pass" if passed else "stable_error"), "核心结论和关键条件一致"
    return {"status": status, "passed": passed, "compared": len(judged), "reason": reason}


def compute(payload: Row) -> Row:
    result = deepcopy(payload)
    ids: set[str] = set()
    streams: set[str] = set()
    for question in result["questions"]:
        if question["id"] in ids:
            raise ValueError("题号重复")
        ids.add(question["id"])
        seen: set[int] = set()
        planned = question["planned_attempts"]
        if type(planned) is not int or planned < 1:
            raise ValueError("计划次数须为正整数")
        for attempt in question["attempts"]:
            number = attempt["number"]
            if type(number) is not int or not 1 <= number <= planned or number in seen:
                raise ValueError("题次重复或超出计划")
            seen.add(number)
            for side, side_attempt in (("wiki", attempt), ("raw", attempt.get("raw_comparison"))):
                if side_attempt is None:
                    continue
                trace = side_attempt.get("trace") or []
                if trace:
                    first = trace[0]
                    stream = first.get("执行流编号")
                    if (first.get("案例编号") != question["id"] or not stream or stream in streams
                            or first.get("侧", "wiki") != side
                            or first.get("重复序号", number) != number
                            or side_attempt.get("stream_id", stream) != stream
                            or result.get("run_id", first.get("版本编号")) != first.get("版本编号")):
                        raise ValueError("查读记录重复或与题次、版本、侧别不匹配")
                    streams.add(stream)
                side_attempt["metrics"] = metrics(question.get("evidence_groups") or [], side_attempt,
                                                  result.get("source_map", {}), side=side)
                if not question.get("evidence_groups") and question.get("evidence_review"):
                    for measurement in side_attempt["metrics"].values():
                        measurement["reason"] = question["evidence_review"]
        question["stability"] = stability(question["attempts"], planned)
    return result


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--trace-root", type=Path, help="有显式执行流登记时，从该批次根目录回填查读日志")
    args = parser.parse_args()
    payload = json.loads(args.input.read_bytes())
    computed = compute(attach_traces(payload, args.trace_root) if args.trace_root is not None else payload)
    with args.output.open("x", encoding="utf8") as target:
        json.dump(computed, target, ensure_ascii=False, indent=2, allow_nan=False)
