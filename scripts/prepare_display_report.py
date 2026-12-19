"""将同批已交付的指标、任务、裁定和答卷转为单文件报告数据。只读取显式输入。"""
from __future__ import annotations

import argparse
import hashlib
import json
import math
import re
from collections import Counter, defaultdict
from pathlib import Path
from statistics import mean
from typing import Any
from urllib.parse import unquote

from jsonschema import Draft202012Validator, FormatChecker
from jsonschema.exceptions import ValidationError

from backend.wiki.domain.record_privacy import public_value

Row = dict[str, Any]
_SCHEMA = Path(__file__).resolve().parents[1] / "contracts" / "评测报告.schema.json"
_BINDING = ("版本编号", "评测包指纹", "黄金清单摘要", "知识库摘要", "规则摘要")
_QUESTION = ("案例编号", "测试问题", "问题类型", "预期行为")
_GROUP = ("题数", "问题题数", "指标", "行为结果", "按问题统计题数")
_CITATION = ("引用编号", "库内资料编号", "制度编号", "文件名", "标准行号", "原文行号", "原文起列与末列", "定位问题")
_TERMINAL = {"已回答": "done", "系统失败": "failed", "已停止": "stopped"}
_UNANSWERED = {"缺答卷", "仅评构建", "未评", "未执行", "记录丢失", "已留痕待核对", "回执未确认", "已受理"}
_UNSAFE_KEYS = {"__proto__", "constructor", "prototype"}
_ABSOLUTE_PATH = re.compile(r"(?i)(?<![\w/])(?:[A-Z]:[\\/]|\\\\[\w.-]+\\|file://|/(?:home|Users)/)")
_AUTH_URL = re.compile(r"""(?i)[a-z][a-z0-9+.-]{1,20}://[^\s<>"']*(?:@|[?#&](?!(?:keyword|productcode)=)[^&#=\s]*"""
                       r"""(?:token|auth|key|secret|password|signature|credential|code)[^&#=\s]*=)""")
_INTERNAL_URL = re.compile(r"(?i)(?<![a-z0-9.-])(?:localhost\b|127\.\d+\.\d+\.\d+|10\.\d+\.\d+\.\d+|"
                           r"192\.168\.\d+\.\d+|172\.(?:1[6-9]|2\d|3[01])\.\d+\.\d+|\[::1\]|"
                           r"[\w.-]+\.(?:internal|local)(?=[:/?#\s]|$))")


def _require(condition: object, message: str) -> None:
    if not condition:
        raise ValueError(message)


def _object(value: object, name: str) -> Row:
    if not isinstance(value, dict):
        raise ValueError(f"{name}必须是对象")
    return value


def _array(value: object, name: str) -> list[Any]:
    if not isinstance(value, list):
        raise ValueError(f"{name}必须是数组")
    return value


def _fields(row: Row, keys: tuple[str, ...], name: str) -> Row:
    _require(all(key in row for key in keys), f"{name}缺少必需字段")
    return {key: row[key] for key in keys}


def _index(rows: list[Row], name: str) -> dict[str, Row]:
    indexed: dict[str, Row] = {}
    for row in rows:
        key = _object(row, name).get("案例编号")
        if not isinstance(key, str) or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_-]{0,63}", key):
            raise ValueError(f"{name}案例编号无效")
        _require(key not in indexed, f"{name}有重复案例编号")
        indexed[key] = row
    return indexed


def _digest(value: Any) -> str:
    """沿用产出任务和答卷的 UTF-8 规范摘要。"""
    raw = json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def _unique_object(pairs: list[tuple[str, Any]]) -> Row:
    row: Row = {}
    for key, value in pairs:
        _require(key not in row and key not in _UNSAFE_KEYS, "结构化数据包含重复或保留字段")
        row[key] = value
    return row


def _plain_data(data: Any) -> None:
    if isinstance(data, dict):
        _require(not (_UNSAFE_KEYS & data.keys()), "展示字段含有保留名称")
        for key, value in data.items():
            _plain_data(key)
            _plain_data(value)
    elif isinstance(data, list):
        for value in data:
            _plain_data(value)
    elif isinstance(data, str):
        # 检查每层，避免嵌套转义的参数绕过检查。不改动报告原文。
        for _ in range(16):
            _require(not _AUTH_URL.search(data), "展示数据含带凭据的地址")
            _require(not _ABSOLUTE_PATH.search(data) and not _INTERNAL_URL.search(data),
                     "展示数据含本机路径或内部服务地址")
            decoded = unquote(data)
            if decoded == data:
                return
            data = decoded
        raise ValueError("展示数据的地址编码层数超限")


def _validate(schema: Row, value: Row, definition: str | None = None) -> None:
    if definition is not None:
        schema = {"$defs": schema["$defs"], "$ref": f"#/$defs/{definition}"}
    try:
        Draft202012Validator(schema, format_checker=FormatChecker()).validate(value)
    except ValidationError as error:
        # 只报位置，避免把待处理原始内容回显到命令终端。
        path = ".".join(str(part) for part in error.absolute_path) or definition or "报告"
        raise ValueError(f"{path}不符合报告结构要求（{error.validator}）") from None


def _bound_verdict(verdict: Row | None, task: Row | None, label: str) -> None:
    if verdict is not None:
        _require(task is not None and verdict.get("输入摘要") == task.get("输入摘要"), f"{label}与任务摘要不符")


def _check_sample_identity(row: Row, meta: Row, label: str) -> None:
    for key, allowed in (
        ("批次编号", (meta["批次编号"],)), ("侧别", ("知识库", "wiki")), ("侧", ("wiki", "知识库")),
        ("独立作答序号", (1,)), ("重复序号", (1,)), ("轮次", (1,)),
        ("评测包指纹", (meta["评测包指纹"],)),
    ):
        if key in row:
            _require(any(type(row[key]) is type(value) and row[key] == value for value in allowed),
                     f"{label}批次、评测包、侧别或作答序号不符")


def _check_answer(score: Row, build: Row, task: Row | None, answer: Row | None, meta: Row) -> None:
    status = score["答题状态"]
    _require(isinstance(status, str) and (status in _TERMINAL or status in _UNANSWERED), "无法识别交付的答题状态")
    if answer is None:
        _require(status in ("缺答卷", "仅评构建", "未评"), "答题状态需要同批原始问答结果")
    else:
        _check_sample_identity(answer, meta, "问答结果")
        _require(answer.get("版本编号") == build["版本编号"] and answer.get("测试问题") == score["测试问题"]
                 and answer.get("状态") == status, "问答结果的版本、题干或状态不一致")
        terminal = answer.get("应用终态")
        rejected = status == "系统失败" and terminal is None and not answer.get("执行流编号")
        _require(rejected or terminal == _TERMINAL.get(status), "问答结果的状态与应用终态不一致")
        text = answer.get("回答")
        _require((text is None or isinstance(text, str)) and bool(text and text.strip()) == (status == "已回答"),
                 "问答结果的状态与正文不一致")
    if task is None:
        _require(status != "已回答" and score["查读状态"] == "无答卷", "缺少已回答题的问答任务")
        return
    _require(status == "已回答" and answer is not None, "未成功作答时不得提供问答任务")
    assert answer is not None
    _require(all(task.get(key) == value for key, value in build.items() if key != "输入摘要"),
             "问答任务与构建任务的版本、黄金标准或原文不一致")
    _require(task.get("输入摘要") == _digest({**task, "输入摘要": build["输入摘要"]}),
             "问答任务输入摘要不符")
    _require(task.get("答卷摘要") == _digest(answer) and task.get("回答") == answer["回答"]
             and task.get("答题状态") == status and task.get("查读状态") == score["查读状态"],
             "问答任务的答卷摘要、正文或状态不一致")


def _originals(raw: Row, supplement: Row, established: dict[str, str]) -> Row:
    result: Row = {}
    for source in (raw, supplement):
        for location, quote in source.items():
            match = re.fullmatch(r"([A-Za-z0-9][A-Za-z0-9_-]*):([1-9][0-9]*)", location)
            _require(match and isinstance(quote, str) and quote.strip(), "依据原文的制度编号、行号或摘录无效")
            assert match is not None
            _require(established.get(location, quote) == quote, "同批同一制度行的摘录不一致")
            established[location] = quote
            result[location] = {"文档": match[1], "行号": int(match[2]), "摘录": quote}
    return result


def _citations(answer: Row | None) -> list[Row] | None:
    if answer is None:
        return None
    raw = answer.get("引用")
    locs = answer.get("引用原文定位")
    raw = None if raw is None else [_object(row, "引用") for row in _array(raw, "引用")]
    if locs is None:
        if raw == []:
            return []
        if raw is None:
            return None
        # 只保留答卷明示的引用标识。缺档时无法反推标准行或原文行。
        locs = [{"引用编号": r.get("cid"), "库内资料编号": r.get("doc_id"),
                 "定位问题": "未留存引用原文定位。"} for r in raw]
    rows = [_object(row, "引用原文定位") for row in _array(locs, "引用原文定位")]
    if raw is not None:
        _require([(row.get("引用编号"), row.get("库内资料编号")) for row in rows]
                 == [(r.get("cid"), r.get("doc_id")) for r in raw], "引用原文定位与答卷引用不一致")
    return [{key: row.get(key) for key in _CITATION} for row in rows]


def _unavailable_measurement(message: str, elapsed: Any = None) -> Row:
    return {"耗时毫秒": elapsed, "请求记录": None, "说明": message}


def _attempts(supplement: Row, answer: Row | None, status: str) -> list[Row] | None:
    elapsed = answer.get("应用耗时毫秒") if answer is not None else None
    if "作答尝试" in supplement:
        if supplement["作答尝试"] is None:
            return None
        attempts = [_object(item, "作答尝试") for item in _array(supplement["作答尝试"], "作答尝试")]
        if attempts and elapsed is not None:
            measurement = _object(attempts[-1].get("问答计量"), "问答计量")
            _require(measurement.get("耗时毫秒") == elapsed, "末次尝试与原始问答结果的应用耗时不一致")
        return attempts
    if answer is None or not (answer.get("执行流编号") or elapsed is not None):
        return None
    return [{"尝试序号": 1, "结果": status, "说明": "仅留存已知的最后一次应用问答记录。",
             "问答计量": _unavailable_measurement("未采集逐请求记录。", elapsed)}]


def _prepare_sample(
    score: Row, build: Row, task: Row | None, build_verdict: Row | None, review: Row | None, answer: Row | None,
    supplement: Row | None, meta: Row, originals: dict[str, str],
) -> Row:
    gold = _object(build.get("黄金标准"), "黄金标准")
    question = _fields(score, _QUESTION, "逐题记录")
    _require(_fields(gold, _QUESTION, "黄金标准") == question, "黄金标准与逐题记录不一致")
    _require(all(build.get(key) == meta[key] for key in _BINDING), "构建任务的版本或批次摘要不一致")
    _require(build.get("输入摘要") == _digest({key: value for key, value in build.items() if key != "输入摘要"}),
             "构建任务输入摘要不符")
    _check_answer(score, build, task, answer, meta)
    _bound_verdict(build_verdict, build, "构建裁定")
    _bound_verdict(review, task, "问答裁定")
    build_digest = build["输入摘要"]
    inquiry_digest = task["输入摘要"] if task is not None else None
    if supplement is not None:
        _require(supplement.keys() <= {"构建任务摘要", "问答任务摘要", "依据原文", "作答尝试", "判卷计量"},
                 "逐题展示补充出现未约定字段")
        _require(_fields(supplement, ("构建任务摘要", "问答任务摘要"), "逐题展示补充")
                 == {"构建任务摘要": build_digest, "问答任务摘要": inquiry_digest}, "逐题展示补充的任务摘要不一致")
    supplement = supplement or {}

    paragraphs = _object(task.get("送达段落"), "送达段落") if task is not None else None
    if paragraphs == {} and score["查读状态"] != "完整":
        paragraphs = None
    if paragraphs is not None:
        paragraph_ids = [f"P{i}" for i in range(1, len(paragraphs) + 1)]
        _require(paragraphs.keys() == set(paragraph_ids), "送达段落编号不连续")
        paragraphs = {key: paragraphs[key] for key in paragraph_ids}
    sources = _originals(_object(build.get("依据原文"), "依据原文"),
                         _object(supplement.get("依据原文", {}), "补充依据原文"), originals)
    return {
        **question, "侧别": meta["侧别"], "独立作答序号": meta["计划次数"],
        **_fields(score, ("行为结果", "答题状态", "查读状态", "指标"), "逐题记录"),
        "问题": [_fields(_object(item, "问题"), ("问题", "位置", "说明"), "问题")
               for item in _array(score.get("问题"), "问题")],
        "参考答案": gold.get("修订参考答案"),
        "必要知识点": [_fields(_object(point, "知识点"), ("编号", "陈述", "用途", "依据"), "知识点")
                  for point in _array(gold.get("必要知识点"), "必要知识点")],
        "行为检查": [_fields(_object(check, "行为检查"), ("编号", "陈述", "依据"), "行为检查")
                 for check in _array(gold.get("行为检查"), "行为检查")],
        "依据原文": sources, "实际回答": task["回答"] if task is not None else None,
        "引用": _citations(answer), "送达段落": paragraphs,
        "构建任务摘要": build_digest, "问答任务摘要": inquiry_digest, "构建裁定": build_verdict, "问答裁定": review,
        "作答尝试": _attempts(supplement, answer, score["答题状态"]),
        "判卷计量": supplement.get("判卷计量", _unavailable_measurement("独立裁判未记录逐题用量与耗时。")),
    }


def _validate_group(rows: list[Row], summary: Row, metrics: tuple[str, ...]) -> None:
    _require(len(rows) == summary["题数"] and sum(bool(row["问题"]) for row in rows) == summary["问题题数"],
             "交付汇总的题数或问题题数与逐题不一致")
    _require(Counter(row["行为结果"] for row in rows) == summary["行为结果"]
             and Counter(tag for row in rows for tag in {item["问题"] for item in row["问题"]}) == summary["按问题统计题数"],
             "交付汇总的行为或问题计数与逐题不一致")
    for key in metrics:
        actual = summary["指标"][key]
        values, skipped = [], {}
        for row in rows:
            metric = row["指标"][key]
            state, numerator, denominator, value = (metric[field] for field in ("状态", "分子", "分母", "值"))
            if state == "可算":
                _require(numerator is not None and denominator is not None and 0 <= numerator <= denominator
                         and denominator > 0 and value is not None and math.isclose(value, numerator / denominator,
                                                                                   rel_tol=0, abs_tol=1e-15),
                         "分子、分母与已交付指标值不一致")
                values.append(value)
            else:
                expected = None if state == "不可算" else 0
                _require(metric["原因"].strip() and value is None and numerator == denominator == expected,
                         "指标缺失状态及原因不一致")
                skipped[row["案例编号"]] = (state, metric["原因"])
        exclusions = {item["案例编号"]: (item["状态"], item["原因"]) for item in actual["未计入"]}
        avg = actual["逐题均值"]
        _require(len(exclusions) == len(actual["未计入"]) and exclusions == skipped and len(values) == actual["可算"]
                 and all(actual[state] == sum(value[0] == state for value in skipped.values())
                         for state in ("不可算", "不适用"))
                 and ((avg is None if not values else avg is not None and math.isclose(mean(values), avg,
                                                                                      rel_tol=0, abs_tol=1e-15))),
                 f"{key}的交付汇总与逐题不一致")


def _validate_evidence(sample: Row) -> None:
    points, behaviors = sample["必要知识点"], sample["行为检查"]
    point_ids = {item["编号"] for item in points}
    behavior_ids = {item["编号"] for item in behaviors}
    required = {item["编号"] for item in points if item["用途"] == "必要结论"}
    originals = sample["依据原文"]
    _require(len(point_ids) == len(points) and len(behavior_ids) == len(behaviors)
             and all(set(item["依据"]) <= originals.keys() for item in [*points, *behaviors]),
             "知识点或行为检查编号重复，或缺少对应制度原文")

    builds = sample["构建裁定"]
    if builds is not None:
        _require(builds["知识点"].keys() == point_ids, "构建裁定的知识点编号不一致")
        for item in builds["知识点"].values():
            if item["收录"] == "遗漏":
                _require(item["已查全库"] and not item["证据"], "构建遗漏缺少全库核对")
            elif item["收录"] in ("正确", "错误"):
                _require(item["证据"], "构建收录判断缺少知识页证据")
    else:
        _require(all(sample["指标"][key]["状态"] == "不可算" for key in ("知识覆盖率", "知识准确率")),
                 "缺构建裁定却提供可用的构建指标")

    paragraphs = sample["送达段落"] or {}
    complete = sample["查读状态"] == "完整"
    _require((not complete or sample["送达段落"] is not None)
             and all(p["起行"] <= p["末行"] for p in paragraphs.values()), "送达段落编号、行号或缺失状态异常")
    for row in sample["引用"] or []:
        spans = (row["标准行号"], row["原文行号"])
        _require(all(s is None or s[0] <= s[1] for s in spans), "引用行号区间异常")
        _require(row["定位问题"] or (row["制度编号"] and all(s is not None for s in spans)), "引用定位缺少说明")

    review = sample["问答裁定"]
    if review is None:
        _require(sample["行为结果"] == "未评" and all(score["状态"] != "可算" for key, score in sample["指标"].items()
                                                    if key not in ("知识覆盖率", "知识准确率")),
                 "缺问答裁定却提供已核对的问答结果")
        return
    _require(review["读取依据"].keys() == point_ids and review["答中依据"].keys() == required
             and review["行为检查"].keys() == behavior_ids, "问答裁定的知识点或行为检查编号不一致")
    checks = [review["行为符合"], *review["行为检查"].values()]
    _require(sample["行为结果"] == ("不符合" if False in checks else "待核" if None in checks else "符合"),
             "逐题行为结果与裁定不一致")
    related = review["相关段落"]
    if related is not None:
        _require(complete and len(set(related)) == len(related) and set(related) <= paragraphs.keys(),
                 "相关段落缺少完整查读记录、重复或超出本题")
    facts = review["回答事实"] or []
    for fact in facts:
        _require(fact["回答原句"] in sample["实际回答"] and set(fact["制度依据"]) <= originals.keys()
                 and (fact["正确"] is None or fact["制度依据"]), "回答事实缺少本题原句或制度依据")
    for reading in [*review["读取依据"].values(), *(fact["支持段落"] for fact in facts)]:
        if reading is not None:
            _require(complete and all(key in paragraphs and quote in paragraphs[key]["正文"]
                                      for key, quote in reading.items()), "支持摘录与本题已送达正文不一致")
    indexed = {f"F{i}": fact for i, fact in enumerate(facts, 1)}
    for refs in review["答中依据"].values():
        if refs is not None:
            _require(len(set(refs)) == len(refs) and all(fid in indexed and indexed[fid]["正确"] is not False
                                                        and indexed[fid]["相关"] is not False for fid in refs),
                     "答中依据引用了重复、无效或错误的事实")


def _validate_measurement(item: Row, seen: set[tuple[str, str]]) -> None:
    if item["请求记录"] is None or item["耗时毫秒"] is None:
        _require(item["说明"].strip(), "未采集的计量缺少说明")
    for request in item["请求记录"] or []:
        identity = (request["运行段编号"], request["请求编号"])
        _require(identity not in seen, "同一运行段与请求编号重复")
        seen.add(identity)
        tokens = (request["输入"], request["输出"])
        if request["回执"] == "完整":
            _require(all(value is not None for value in tokens), "完整回执缺少输入或输出词元")
        else:
            _require(request["缺失原因"], "部分或缺失回执未说明原因")
        for part, total in zip((request["缓存读取"], request["推理"]), tokens, strict=True):
            _require(part is None or total is None or part <= total, "词元子项超过输入或输出总量")


def _validate_report(report: Row, metrics: tuple[str, ...]) -> None:
    meta, build, rows, summary = (report[key] for key in ("元数据", "构建", "逐题", "汇总"))
    _require(build["版本编号"] == meta["版本编号"], "构建详情与报告版本不一致")
    _require(meta["计划题数"] == len(rows) and meta["实际完成次数"] == sum(r["答题状态"] == "已回答" for r in rows),
             "元数据的计划题数或实际完成次数与逐题不一致")
    events: set[tuple[str, int]] = set()
    requests: set[tuple[str, str]] = set()
    for stage in build["阶段"] or []:
        _validate_measurement(stage["计量"], requests)
        for event in stage["检查记录"] or []:
            identity = (event["运行段编号"], event["事件序号"])
            _require(identity not in events, "构建段的事件序号重复")
            events.add(identity)
    groups: dict[str, list[Row]] = defaultdict(list)
    for sample in rows:
        groups[sample["问题类型"]].append(sample)
        _validate_evidence(sample)
        _validate_measurement(sample["判卷计量"], requests)
        attempts = sample["作答尝试"]
        if attempts is not None:
            _require([row["尝试序号"] for row in attempts] == list(range(1, len(attempts) + 1))
                     and (attempts[-1]["结果"] == sample["答题状态"] if attempts else sample["答题状态"] != "已回答"),
                     "作答尝试序号或末次尝试状态不一致")
            for attempt in attempts:
                _validate_measurement(attempt["问答计量"], requests)
    _require(groups.keys() == summary["分题型"].keys(), "交付汇总的题型集合与逐题不一致")
    _validate_group(rows, summary, metrics)
    for name, group in groups.items():
        _validate_group(group, summary["分题型"][name], metrics)


def prepare_report(
    summary: Row, scores: list[Row], build_tasks: list[Row], display: Row, *,
    inquiry_tasks: list[Row] | None = None, build_verdicts: list[Row] | None = None,
    inquiry_verdicts: list[Row] | None = None, answers: list[Row] | None = None,
) -> Row:
    """使用交付数据组装报告。校验来源匹配和指标一致性，不调用裁判或更改计数。"""
    schema = _object(json.loads(_SCHEMA.read_text(encoding="utf-8")), "报告结构")
    _require(display.keys() <= {"元数据", "构建", "逐题"} and "元数据" in display, "展示补充缺少元数据或含未约定字段")
    meta = _object(display["元数据"], "元数据")
    _validate(schema, meta, "元数据")
    _require(all(summary.get(key) == meta[key] for key in _BINDING), "交付汇总与元数据的版本或批次摘要不符")
    nature = summary.get("性质")
    _require(nature in ("离线模拟，非业务实测", "离线归档核对，未调用模型")
             and (meta["数据性质"] == "模拟" or nature != "离线模拟，非业务实测"), "评测材料的性质缺失或与展示标记不符")

    scored, builds = _index(scores, "逐题"), _index(build_tasks, "构建任务")
    inquiry = _index(inquiry_tasks or [], "问答任务")
    built, judged = _index(build_verdicts or [], "构建裁定"), _index(inquiry_verdicts or [], "问答裁定")
    raw = _index(answers or [], "原始问答结果")
    extras = _object(display.get("逐题", {}), "逐题展示补充")
    _require(list(scored) == list(builds), "计划题号或顺序与构建任务不一致")
    _require(all(rows.keys() <= scored.keys() for rows in (inquiry, built, judged, raw, extras)), "交付材料含计划外题号")
    _require(summary.get("构建裁定摘要") == _digest(built) and summary.get("问答裁定摘要") == _digest(judged),
             "交付的裁定集合与汇总摘要不一致")

    originals: dict[str, str] = {}
    samples = [_prepare_sample(score, builds[key], inquiry.get(key), built.get(key), judged.get(key), raw.get(key),
                               _object(extras[key], "逐题展示补充") if key in extras else None, meta, originals)
               for key, score in scored.items()]
    groups = _object(summary.get("分题型"), "分题型汇总")
    report = {
        "元数据": meta,
        "构建": display.get("构建", {"版本编号": meta["版本编号"], "说明": "未采集构建阶段及检查记录。", "阶段": None}),
        "汇总": {**_fields(summary, _GROUP, "汇总"), "分题型": {
            name: _fields(_object(group, "分题型汇总"), _GROUP, "分题型汇总") for name, group in groups.items()
        }},
        "逐题": samples,
    }
    _plain_data(report)
    _require(public_value(report) == report, "展示数据含凭据、认证字段或私有内容")
    _validate(schema, report)
    _validate_report(report, tuple(schema["$defs"]["样本"]["properties"]["指标"]["required"]))
    return report


def _read_object(path: Path) -> Row:
    return _object(json.loads(path.read_text("utf-8-sig"), object_pairs_hook=_unique_object), "交付对象")


def _read_rows(path: Path | None) -> list[Row]:
    if path is None:
        return []
    with path.open(encoding="utf-8-sig") as stream:
        return [_object(json.loads(line, object_pairs_hook=_unique_object), "交付记录") for line in stream]


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(
        description=__doc__,
        epilog=("展示补充的元数据使用报告契约全部字段，构建可省略。逐题补充按案例编号填写，"
                "每项同时提供构建任务摘要、问答任务摘要（无问答任务填 null），并可提供依据原文、作答尝试、判卷计量。"
                "依据原文用‘制度编号:标准行号’为键，值为同批原文行。缺失计量使用空值并给说明。"
                "所有输入均须来自同一已交付批次，输出只创建新文件。"),
    )
    for option, help_text in {
        "summary": "八项指标汇总 JSON", "scores": "全批逐题 JSONL", "build-tasks": "计划顺序的构建任务 JSONL",
        "inquiry-tasks": "成功作答的问答任务 JSONL", "build-verdicts": "构建裁定 JSONL",
        "inquiry-verdicts": "问答裁定 JSONL", "answers": "同批原始问答结果 JSONL",
        "display": "展示补充 JSON，含完整元数据、可选构建及按案例编号组织的逐题补充",
        "out": "须不存在的报告数据输出文件",
    }.items():
        parser.add_argument(f"--{option}", type=Path, help=help_text,
                            required=option in ("summary", "scores", "build-tasks", "display", "out"))
    args = parser.parse_args(argv)
    try:
        report = prepare_report(
            _read_object(args.summary), _read_rows(args.scores), _read_rows(args.build_tasks), _read_object(args.display),
            inquiry_tasks=_read_rows(args.inquiry_tasks), build_verdicts=_read_rows(args.build_verdicts),
            inquiry_verdicts=_read_rows(args.inquiry_verdicts), answers=_read_rows(args.answers),
        )
        content = json.dumps(report, ensure_ascii=False, indent=2, allow_nan=False) + "\n"
        with args.out.open("x", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
    except (OSError, TypeError, ValueError) as error:
        if isinstance(error, FileExistsError):
            parser.error("输出文件已存在")
        if isinstance(error, OSError):
            parser.error("输入不可读或输出路径不可写")
        parser.error(str(error))


if __name__ == "__main__":
    main()
