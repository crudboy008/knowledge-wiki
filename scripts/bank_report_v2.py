"""从离线组装的单批 JSON 生成复测清单与逐题报告，直接从本机打开。

用法：python -m scripts.bank_report_v2 批次数据.json 批次输出目录

输入：batch_id（批次编号）、scope（评测范围）、questions（题目数组），
可选 title（批次标题）、metadata（中文标签到批次元数据）。题目含 id（题号）、
type（题型）、question（原题）、planned_attempts（计划次数）、attempts（已登记题次）。
reference（两版参考及裁定）、stability（稳定性）、evidence_groups（必要证据组）及
observation（观察）有记录时提供。题次含 number（重复序号）、status（判定），其余
字段按实际记录提供。题次可带 raw_comparison（独立原文对照），不混入知识侧计数。
trace（查读事件）使用逐行日志原结构，按输入顺序显示已公开的字段。
timing（耗时）记录 clock（计时端）、outcome（执行成功或失败）、first_visible_ms
（提交至首段可见正文的毫秒数）及 terminal_ms（提交至交付或失败的毫秒数）。
accounting（用量）按 answer（问答）和 judge（裁判）分别记录请求、工具及词元。
expansion（扩展核查）的 assertions（无关断言）逐条记录原句及是否判错。
上述测量缺值留空；仅显式记录的零参与计算。
"""

import argparse
from collections import Counter
from html import escape
import json
from math import ceil, isfinite
from pathlib import Path
import re
from statistics import median
from typing import Any, TypeGuard, cast

from backend.wiki.domain.record_privacy import public_value


Obj = dict[str, Any]
CHECKLIST = "复测清单.html"
DETAILS = "逐题回答与判卷.html"

RESULTS = {
    "passed": ("合格", "good"), "failed": ("未合格", "bad"),
    "veto": ("否决", "bad"), "system_failure": ("系统失败", "bad"),
    "review": ("待复核", "warn"), "missing": ("缺测", "warn"),
}
STABILITY = {
    "stable_pass": "稳定通过", "fluctuating": "结果波动", "review": "待复核",
    "fluctuating_review": "结果波动，待复核",
    "stable_error": "稳定错误", "missing": "计划内缺测", "not_repeated": "未测稳定性",
    "unavailable": "暂不可判断",
}
METRICS = {"search": "搜索召回率", "read": "阅读覆盖率", "cite": "引用覆盖率"}
METRIC_STATUS = {"not_searched": "未搜索", "not_delivered": "未交付", "unavailable": "不可算"}
TRACE_STATUS = {"complete": "已归档", "partial": "记录不完整", "unavailable": "未采集"}
PASSING_SCORE = 80  # 首轮评分标准要求的合格总分下限，二期沿用。
TRACE_NAMES = {"search": "搜索", "read_lines": "按行读取", "list_pages": "列出页面", "list_docs": "列出原文", "wiki": "知识库",
               "raw": "原文", "done": "完成", "failed": "失败", "stopped": "已停止"}
TRACE_FIELDS = (
    "时间", "追踪号", "案例编号", "版本编号", "会话编号", "执行流编号", "会话轮次", "侧",
    "模型轮次", "序号", "工具", "调用编号", "重放", "有进展", "成功", "错误码", "原因",
    "范围", "资料目录", "实际原文区间", "最终引用定位", "批次编号", "重复序号",
    "搜索词", "指定文件", "指定目录", "文件通配式", "续页", "还有下一页", "命中数", "命中", "分类", "目录页",
    "页面", "请求起行", "请求末行", "实际起行", "实际末行", "总行数", "裁剪原因", "正文", "行段引证",
    "命中证据", "原文定位", "工具关联", "本次新增工具事件", "输入词元", "输出词元", "耗时毫秒", "词元",
    "状态", "错误说明", "最终引用编号", "未获下一轮完整回执的工具事件", "命中但未成功读取的行",
    "已读但尚无完整回执的编号", "有回执的已读未引编号", "最终引用未匹配查读回执",
)
TIMING_OUTCOMES = {"success": "执行成功", "failure": "执行失败"}
ACCOUNTING_STAGES = {"answer": "问答", "judge": "裁判"}
ACCOUNTING_FIELDS = {
    "requests": "模型请求（次）", "tool_calls": "工具调用（次）", "input_tokens": "输入词元",
    "output_tokens": "输出词元", "cached_read_tokens": "缓存读取词元（输入子项）",
    "reasoning_tokens": "推理词元（输出子项）", "missing_receipts": "缺用量回执（次）",
}


def text(value: Any) -> str:
    if value is None or value == "":
        return "未记录"
    if isinstance(value, bool):
        return "是" if value else "否"
    return escape(str(value))


def number(value: Any) -> TypeGuard[int]:
    return type(value) is int and value >= 0


def obj(value: Any) -> Obj:
    return value if isinstance(value, dict) else {}


def blocks(items: list[Any]) -> str:
    return "<ul>" + "".join(f"<li>{text(item)}</li>" for item in items) + "</ul>"


def fold(label: str, content: str, *, class_name: str = "") -> str:
    return f'<details class="{class_name}"><summary>{label}</summary>{content}</details>'


def fields(entries: dict[str, Any]) -> str:
    return "<dl>" + "".join(f"<dt>{text(key)}</dt><dd>{text(value)}</dd>" for key, value in entries.items()) + "</dl>"


def locators(rows: list[Obj], *, citations: bool = False) -> str:
    entries = []
    for row in rows:
        start, end = row.get("start"), row.get("end")
        position = "行段未记录"
        if number(start) and start > 0 and (end is None or number(end) and end >= start):
            position = f"第 {start} 行" if end is None or start == end else f"第 {start}–{end} 行"
        label = f'{text(row["label"])} · ' if row.get("label") else ""
        version = f' · {text(row["version"])}' if row.get("version") else ""
        mapping = f'<p class="muted">映射状态 · {text(row["mapping"])}</p>' if row.get("mapping") else ""
        excerpt = f'<blockquote>{text(row["excerpt"])}</blockquote>' if row.get("excerpt") else ""
        cid = f'<p class="muted">证据标识 · {text(row.get("cid"))}</p>' if citations else ""
        original = obj(row.get("original"))
        source = f'<p><strong>原始来源</strong></p>{locators([original])}' if citations and original else ""
        entries.append(f'<li><strong>{label}{text(row.get("document"))}</strong>{version} · {position}{cid}{mapping}{excerpt}{source}</li>')
    return '<ul class="locators">' + "".join(entries) + "</ul>" if entries else '<p class="muted">暂无已记录的可见定位。</p>'


def planned_attempts(question: Obj) -> list[Obj]:
    count = question["planned_attempts"]
    if not number(count) or count < 1:
        raise ValueError("计划次数必须为正整数")
    by_number = {}
    for attempt in question["attempts"]:
        index = attempt["number"]
        if not number(index) or not 1 <= index <= count or index in by_number or attempt["status"] not in RESULTS:
            raise ValueError(f'题次编号重复、越界或判定未知：{question["id"]}')
        comparison = attempt.get("raw_comparison")
        if comparison is not None and comparison["status"] not in RESULTS:
            raise ValueError(f'原文对照判定未知：{question["id"]}')
        by_number[index] = attempt
    return [by_number.get(index, {"number": index, "status": "missing"}) for index in range(1, count + 1)]


def stability_status(question: Obj, attempts: list[Obj]) -> str:
    if len(attempts) == 1:
        return "not_repeated"
    if any(attempt["status"] == "missing" for attempt in attempts):
        return "missing"
    status = (question.get("stability") or {}).get("status")
    return status if isinstance(status, str) and status in STABILITY else "unavailable"


def badge(status: str) -> str:
    label, kind = RESULTS[status]
    return f'<strong class="tag {kind}">{label}</strong>'


def reference(question: Obj) -> str:
    item = question.get("reference") or {}
    chosen = {"original": "采用原始答案", "revised": "采用修订答案", "unresolved": "待复核"}.get(str(item.get("adopted")))
    reasons = f'<p><strong>裁定依据</strong></p><p>{text(item.get("reason"))}</p>'
    conditions = blocks(item["conditions"]) if item.get("conditions") else '<p class="muted">未记录</p>'
    return fold("参考答案与预期行为", f'''
      <p><strong>预期行为</strong> {text(item.get("expected_behavior"))}</p>
      <div class="versions">
       <section><h3>原始参考答案</h3><p>{text(item.get("original"))}</p></section>
       <section><h3>本地修订答案</h3><p>{text(item.get("revised"))}</p></section>
      </div>
      <p><strong>裁定</strong> {text(chosen)}</p>{reasons}
      <h3>关键适用条件</h3>{conditions}
      <h3>裁定条文与位置</h3>{locators(item.get("evidence") or [])}''', class_name="reference")


def metric_value(item: Obj) -> str:
    state = item.get("status")
    counted, required = item.get("matched"), item.get("required")
    if state == "measured" and number(counted) and number(required) and 0 <= counted <= required and required > 0:
        return f"{counted} / {required} · {counted / required:.1%}"
    return METRIC_STATUS.get(str(state), "不可算")


def metrics(attempt: Obj, groups: list[Obj]) -> str:
    values = attempt.get("metrics") or {}
    cards = []
    for key, name in METRICS.items():
        value = values.get(key) or {}
        reason = f'<small>{text(value["reason"])}</small>' if value.get("reason") else ""
        cards.append(f'<div><strong>{name}</strong><span>{metric_value(value)}</span>{reason}</div>')
    rows = []
    for group in groups:
        stages = []
        for key, name in METRICS.items():
            item = values.get(key) or {}
            matched = item.get("matched_groups")
            if item.get("status") == "measured" and isinstance(matched, list):
                status = "满足" if group["id"] in matched else "未满足"
            else:
                status = METRIC_STATUS.get(str(item.get("status")), "明细未记录")
            stages.append(f'<li>{name} · {status}</li>')
        rows.append(f'<li><strong>{text(group.get("label") or group["id"])}</strong>'
                    f'<ul class="group-status">{"".join(stages)}</ul>{locators(group.get("sources") or [])}</li>')
    group_rows = "<ol>" + "".join(rows) + "</ol>" if rows else '<p class="muted">必要证据组未记录。</p>'
    return f'<p class="muted">仅用于定位问题，不计入总分。</p><div class="metrics">{"".join(cards)}</div>' + fold("必要证据组与适用行段", group_rows)


def trace_fields(event: Obj) -> str:
    filtered = cast(Obj, public_value({key: event[key] for key in TRACE_FIELDS if key in event}))
    values: Obj = {}
    for key, value in filtered.items():
        if key == "正文" and isinstance(value, list) and value and all(isinstance(line, str) for line in value):
            # 只有实际返回正文时附真实行号。没有定位时原样保留返回文本。
            first = filtered.get("实际起行")
            values[key] = "\n".join(f"{index}  {line}" for index, line in enumerate(value, first)) if number(first) and first else "\n".join(value)
        elif isinstance(value, list) and value and all(isinstance(row, dict) for row in value):
            values[key] = "\n".join(" · ".join(f"{label} {data}" for label, data in row.items()) for row in value)
        elif isinstance(value, (list, dict)):
            values[key] = json.dumps(value, ensure_ascii=False, indent=2) if value else "无记录项"
        elif key in ("工具", "侧", "状态") and isinstance(value, str):
            values[key] = TRACE_NAMES.get(value, value)
        else:
            values[key] = value
    return fields(values)


def trace_log(attempt: Obj) -> str:
    events = attempt.get("trace") or []
    status = TRACE_STATUS.get(str(attempt.get("trace_status")), "记录完整性未知" if events else "未采集")
    rows = []
    for event in events:
        name = public_value(event.get("事件"))
        tool = public_value(event.get("工具"))
        if name == "工具" and isinstance(tool, str):
            name = TRACE_NAMES.get(tool, tool)
        failed = " · 失败" if event.get("成功") is False else ""
        rows.append(f'<li><h4>{text(event.get("事件号"))} · {text(name)}{failed}</h4>{trace_fields(event)}</li>')
    content = '<ol class="timeline" role="list">' + "".join(rows) + "</ol>" if rows else '<p class="muted">暂无可显示的工具事件。</p>'
    return fold("逐步查读日志", f'<p class="muted">{status}</p>{content}')


def judgement(attempt: Obj) -> str:
    sections = []
    for score in attempt.get("scores") or []:
        sections.append(f'<tr><th scope="row">{text(score.get("label"))}</th>'
                        f'<td>{text(score.get("score"))} / {text(score.get("max"))}</td>'
                        f'<td>{text(score.get("reason"))}</td></tr>')
    body = '<p class="muted">评分分项未记录。</p>'
    if sections:
        body = ('<div class="table-box"><table><thead><tr><th>评分分项</th><th>得分 / 满分</th><th>评分理由</th>'
                '</tr></thead><tbody>' + "".join(sections) + "</tbody></table></div>")
    deductions = attempt.get("deductions") or []
    veto_quotes = attempt.get("veto_quotes") or []
    veto_evidence = attempt.get("veto_evidence") or []
    return (f'<p><strong>判卷理由</strong> {text(attempt.get("reason"))}</p>{body}'
            + (fold("扣分依据", blocks(deductions)) if deductions else "")
            + (fold("否决原句与条文依据", blocks(veto_quotes) + locators(veto_evidence)) if veto_quotes or veto_evidence else ""))


def observed_timing(attempt: Obj) -> tuple[str, str, int | None, int | None] | None:
    timing = obj(attempt.get("timing"))
    clock, outcome = timing.get("clock"), timing.get("outcome")
    if not isinstance(clock, str) or not clock.strip() or not isinstance(outcome, str) or outcome not in TIMING_OUTCOMES:
        return None
    first, terminal = timing.get("first_visible_ms"), timing.get("terminal_ms")
    last = terminal if number(terminal) else None
    visible = first if number(first) and (last is None or first <= last) else None
    return clock, outcome, visible, last


def observed_expansion(attempt: Obj) -> list[Obj] | None:
    answer = attempt.get("answer")
    entries = obj(attempt.get("expansion")).get("assertions")
    if not isinstance(answer, str) or not answer.strip() or not isinstance(entries, list):
        return None
    for row in entries:
        if (not isinstance(row, dict) or not isinstance(row.get("text"), str) or not row["text"].strip()
                or row.get("error") is not None and type(row["error"]) is not bool):
            return None
    return entries


def attempt_expansion(attempt: Obj) -> str:
    assertions = observed_expansion(attempt)
    if assertions is None:
        return '<p class="muted">无可用的人工扩展标注。</p>'
    if not assertions:
        return '<p>已人工检查，未标出无关扩展断言。</p>'
    rows = []
    for row in assertions:
        finding = "错误断言" if row.get("error") is True else "未判错" if row.get("error") is False else "错误判定未记录"
        rows.append(f'<li><strong>{finding}</strong><blockquote>{text(row["text"])}</blockquote><p>{text(row.get("reason"))}</p></li>')
    return '<ul>' + "".join(rows) + '</ul>'


def attempt_measurements(attempt: Obj) -> str:
    timing = observed_timing(attempt)
    timing_html = '<p class="muted">计时端或执行结果未记录。</p>'
    if timing:
        clock, outcome, first, terminal = timing
        timing_html = fields({"计时端": clock, "执行结果": TIMING_OUTCOMES[outcome],
                              "首段可见耗时（毫秒）": first, "交付或失败耗时（毫秒）": terminal})
    stages = []
    accounting = obj(attempt.get("accounting"))
    for key, label in ACCOUNTING_STAGES.items():
        record = obj(accounting.get(key))
        stages.append(f'<h4>{label}用量</h4>')
        if record.get("status") == "not_run":
            stages.append('<p>未执行。</p>')
        else:
            stages.append(fields({label: record.get(key) if number(record.get(key)) else None
                                  for key, label in ACCOUNTING_FIELDS.items()}))
    legacy = attempt.get("usage")
    if legacy:
        stages.append('<h4>原有用量记录</h4>' + fields(legacy))
    return timing_html + "".join(stages)


def attempt_body(attempt: Obj, groups: list[Obj]) -> str:
    score = f'{text(attempt["score"])} 分' if attempt.get("score") is not None else "分数未记录"
    heading = f'{badge(attempt["status"])} <span>{score}</span>'
    if attempt["status"] == "missing":
        return f'<p>{heading}</p><p class="muted">此计划位置尚无题次结果。</p>'
    conditions = blocks(attempt["conditions"]) if attempt.get("conditions") else "<p>未记录</p>"
    return f'''<p>{heading}</p><h4>实际回答</h4><p class="answer">{text(attempt.get("answer"))}</p>
      <h4>核心结论与关键条件</h4><p>{text(attempt.get("conclusion"))}</p>{conditions}
      {judgement(attempt)}{fold("交付引文与原文位置", locators(attempt.get("citations") or [], citations=True))}
      <h4>查读指标</h4>{metrics(attempt, groups)}{trace_log(attempt)}
      {fold("性能与用量", attempt_measurements(attempt))}{fold("无关扩展核查", attempt_expansion(attempt))}'''


def question_details(question: Obj, attempts: list[Obj]) -> str:
    qid = text(question["id"])
    stable = question.get("stability") or {}
    state = STABILITY[stability_status(question, attempts)]
    passed = sum(attempt["status"] == "passed" for attempt in attempts)
    groups = question.get("evidence_groups") or []
    attempts_html = []
    for attempt in attempts:
        index = attempt["number"]
        label = RESULTS[attempt["status"]][0]
        compare = attempt.get("raw_comparison")
        raw = fold("原文对照 · 独立结果", attempt_body(compare, groups)) if compare else ""
        attempts_html.append(f'<section id="{qid}-{index}" class="attempt" data-attempt>'
                             + fold(f"第 {index} 次 · {label}", attempt_body(attempt, groups) + raw, class_name="attempt-fold") + "</section>")
    compared = f'<p>已比较题次 · {text(stable["compared"])}</p>' if stable.get("compared") is not None else ""
    reason = f'<p>{text(stable["reason"])}</p>' if stable.get("reason") else ""
    return f'''<article class="case" id="{qid}" data-case>
      <div class="case-meta"><h2>{qid}</h2><span>{text(question["type"])}</span>
      <a href="{CHECKLIST}#{qid}">返回复测清单</a></div>
      <details data-question><summary>回答与判卷</summary>
      <pre class="question">{text(question["question"])}</pre>{reference(question)}
      <section class="stability"><h3>同题稳定性</h3><p>{state} · 已合格 {passed} / 计划 {len(attempts)} 次</p>{compared}{reason}</section>
      {"".join(attempts_html)}</details></article>'''


def question_card(question: Obj, attempts: list[Obj]) -> str:
    qid = text(question["id"])
    statuses = list(dict.fromkeys(attempt["status"] for attempt in attempts))
    tags = "".join(badge(status) for status in statuses)
    deductions = []
    for attempt in attempts:
        notes = attempt.get("deductions") or []
        quotes = attempt.get("veto_quotes") or []
        if notes or quotes:
            deductions.append(f'<h3>第 {attempt["number"]} 次</h3>{blocks(notes + quotes)}')
    group = " ".join(statuses)
    state = STABILITY[stability_status(question, attempts)]
    observation = f'<p><strong>观察</strong> {text(question["observation"])}</p>' if question.get("observation") else ""
    extra = fold("扣分与否决依据", "".join(deductions)) if deductions else ""
    hidden = " hidden" if statuses == ["passed"] else ""
    original = escape(json.dumps(question["question"], ensure_ascii=False))
    return f'''<article class="case" id="{qid}" data-case data-group="{group}" data-original="{original}"{hidden}>
      <div class="case-meta"><h2><a href="#{qid}">{qid}</a></h2><span>{text(question["type"])}</span>{tags}</div>
      <pre class="question">{text(question["question"])}</pre>
      <div class="actions"><button type="button" data-copy>复制原题</button>
       <a href="{DETAILS}#{qid}" target="_blank" rel="noopener">回答与判卷</a><span data-copy-status role="status"></span></div>
      {reference(question)}{observation}<p class="muted">同题稳定性 · {state}</p>{extra}</article>'''


def metric_summary(attempts: list[Obj]) -> str:
    rows = []
    for key, label in METRICS.items():
        counts: Counter[str] = Counter()
        measured = []
        for attempt in attempts:
            item = (attempt.get("metrics") or {}).get(key) or {}
            if attempt["status"] == "missing":
                counts["未执行"] += 1
            elif metric_value(item).endswith("%"):
                measured.append(item["matched"] / item["required"])
            else:
                counts[metric_value(item)] += 1
        mean = f"{sum(measured) / len(measured):.1%}" if measured else "不可算"
        reasons = " · ".join(f"{state} {count}" for state, count in counts.items())
        rows.append(f'<li>{label} · {mean} · 有效题次 {len(measured)}{(" · " + reasons) if reasons else ""}</li>')
    return '<ul>' + "".join(rows) + "</ul>"


def timing_summary(attempts: list[Obj]) -> str:
    series: dict[str, dict[str, list[tuple[int | None, int | None]]]] = {}
    unassigned = 0
    for attempt in attempts:
        timing = observed_timing(attempt)
        if timing is None:
            unassigned += 1
            continue
        clock, outcome, first, terminal = timing
        series.setdefault(clock, {}).setdefault(outcome, []).append((first, terminal))
    rows = []
    for clock, outcomes in series.items():
        for outcome, label in TIMING_OUTCOMES.items():
            observed = outcomes.get(outcome, [])
            for index, metric in enumerate(("首段可见正文", "交付或失败")):
                values = sorted(value for pair in observed if (value := pair[index]) is not None)
                count = len(values)
                middle = f"{median(values):g}" if values else "未记录"
                p95 = str(values[ceil(0.95 * count) - 1]) if values else "未记录"
                rows.append(f'<tr><th scope="row">{text(clock)} · {label} · {metric}</th><td>{count}</td>'
                            f'<td>{len(observed) - count}</td><td>{middle}</td><td>{p95}</td></tr>')
    table = ('<div class="table-box"><table><thead><tr><th>同端测量</th><th>样本数</th><th>无样本记录</th>'
             '<th>中位数（毫秒）</th><th>第 95 百分位（毫秒）</th></tr></thead><tbody>'
             + "".join(rows) + '</tbody></table></div>') if rows else '<p class="muted">暂无可分组的耗时记录。</p>'
    return (f'<h3>耗时</h3><p>计时端或执行结果未记录 {unassigned} 题次。</p>{table}'
            '<p class="muted">从提交起计时。第 95 百分位取升序排列后最先达到该百分位的样本。</p>')


def accounting_summary(attempts: list[Obj]) -> str:
    stages = []
    for stage, name in ACCOUNTING_STAGES.items():
        all_records = [obj(obj(attempt.get("accounting")).get(stage)) for attempt in attempts]
        records = [record for record in all_records if record.get("status") != "not_run"]
        entries = {}
        for key, label in ACCOUNTING_FIELDS.items():
            values = [record[key] for record in records if number(record.get(key))]
            total = str(sum(values)) if values else "未记录"
            entries[label] = f"{total} · 有记录 {len(values)} · 缺值 {len(records) - len(values)} 题次"
        pairs = [(record["cached_read_tokens"], record["input_tokens"]) for record in records
                 if number(record.get("cached_read_tokens")) and number(record.get("input_tokens"))
                 and record["cached_read_tokens"] <= record["input_tokens"]]
        cached = sum(pair[0] for pair in pairs)
        inputs = sum(pair[1] for pair in pairs)
        ratio = f"{cached} / {inputs} · {cached / inputs:.1%}" if inputs else "不可算"
        entries["缓存读取占比"] = f"{ratio} · 有配对计量 {len(pairs)} · 未能配对 {len(records) - len(pairs)} 题次"
        stages.append(f'<h3>{name}用量</h3><p>明确未执行 {len(all_records) - len(records)} 题次。</p>{fields(entries)}')
    return "".join(stages) + '<p class="muted">合计仅含已记录值。缓存与推理词元为子项。缺回执次数仅统计明确记录的次数。</p>'


def expansion_summary(attempts: list[Obj]) -> str:
    answered = [attempt for attempt in attempts if isinstance(attempt.get("answer"), str) and attempt["answer"].strip()]
    checked = [rows for attempt in answered if (rows := observed_expansion(attempt)) is not None]
    claims = [row for rows in checked for row in rows]
    errors = sum(row.get("error") is True for row in claims)
    unknown = sum(row.get("error") is None for row in claims)
    if not checked:
        assertions = error_ratio = "不可算"
    else:
        assertions = f"{len(claims)} / {len(checked)}"
        error_ratio = f"{errors} / {len(checked)}" if not unknown else f"已判错 {errors} 条 · 完整比值不可算"
    return (f'<h3>无关扩展核查</h3><p>有回答 {len(answered)} 题次 · 已人工检查 {len(checked)} 题次 · '
            f'缺少可用标注 {len(answered) - len(checked)} 题次。</p>'
            + fields({"无关断言条数 / 已检查题次": assertions, "扩展错误条数 / 已检查题次": error_ratio,
                      "错误判定未记录的断言（条）": unknown if checked else None})
            + '<p class="muted">同一题次可出现多条断言。必要条件不计入无关扩展。</p>')


def measurement_summary(attempts: list[Obj]) -> str:
    observed = [attempt for attempt in attempts if attempt["status"] != "missing"]
    return (f'<p>已登记结果 {len(observed)} 题次 · 计划缺测 {len(attempts) - len(observed)} 题次。</p>'
            + timing_summary(observed) + accounting_summary(observed) + expansion_summary(observed))


def summary(questions: list[tuple[Obj, list[Obj]]]) -> str:
    attempts = [attempt for _, rows in questions for attempt in rows]
    statuses = Counter(attempt["status"] for attempt in attempts)
    stable = Counter(stability_status(question, rows) for question, rows in questions)
    total = len(attempts)
    passed = statuses["passed"]
    pending = statuses["review"] + statuses["missing"]
    interval = f"{passed / total:.1%}–{(passed + pending) / total:.1%}" if total else "不可算"
    scores = [attempt["score"] for attempt in attempts if attempt["status"] not in ("missing", "review")
              and type(attempt.get("score")) in (int, float) and isfinite(attempt["score"])]
    mean = f"{sum(scores) / len(scores):.1f} 分 · 有效题次 {len(scores)}" if scores else "未记录"
    cards = ''.join(f'<div><strong>{label}</strong><span>{statuses[key]}</span></div>' for key, (label, _) in RESULTS.items())
    stability = ' · '.join(f'{label} {stable[key]} 题' for key, label in STABILITY.items() if stable[key])
    comparable = stable["stable_pass"] + stable["fluctuating"] + stable["stable_error"]
    ratio = f'{stable["stable_pass"]} / {comparable} 题' if comparable else "暂无完整可判的重复题"
    raw = [attempt["raw_comparison"] for attempt in attempts if attempt.get("raw_comparison")]
    original = (f'<h3>原文对照指标</h3><p class="muted">仅统计已登记的原文对照题次 {len(raw)}。</p>'
                f'{metric_summary(raw)}') if raw else ""
    breakdown = fold("检索指标汇总", '<p class="muted">按有效题次平均，仅用于定位问题，不计入总分。</p>'
                     + metric_summary(attempts) + original)
    measurements = fold("知识侧耗时、用量与扩展核查", measurement_summary(attempts))
    if raw:
        measurements += fold("原文侧耗时、用量与扩展核查", measurement_summary(raw))
    return f'''<section aria-label="批次结果"><h2>知识侧评测结果</h2>
      <p>题目 {len(questions)} · 计划题次 {total} · 合格率区间 {interval}（按计划题次） · 平均分 {mean}</p>
      <div class="metrics">{cards}</div>
      <h3>同题稳定性</h3><p>稳定通过 · {ratio}</p><p>{stability or '暂无记录'}</p>
      {breakdown}{measurements}</section>'''


def controls(questions: list[tuple[Obj, list[Obj]]]) -> str:
    choices = {"attention": "未合格、待复核与缺测", "all": "全部", **{key: item[0] for key, item in RESULTS.items()}}
    options = "".join(f'<option value="{key}">{name}</option>' for key, name in choices.items())
    sections = []
    for status, label in (("system_failure", "系统失败"), ("veto", "高分否决"), ("review", "待复核")):
        links = [f'<a href="#{text(question["id"])}">{text(question["id"])}</a>'
                 for question, attempts in questions if any(focus_attempt(attempt, status) for attempt in attempts)]
        if links:
            sections.append(f'<p><strong>{label}</strong> {" · ".join(links)}</p>')
    return f'''<section class="toolbar" aria-label="筛选题目">
      <label>结果筛选 <select id="filter">{options}</select></label>
      <label>题号或题干 <input type="search" id="search" autocomplete="off"></label>
      <p id="count" role="status"></p></section><nav aria-label="重点题目">{"".join(sections)}</nav>'''


def focus_attempt(attempt: Obj, status: str) -> bool:
    if attempt["status"] != status:
        return False
    score = attempt.get("score")
    return status != "veto" or isinstance(score, (int, float)) and isfinite(score) and score >= PASSING_SCORE


STYLE = """
*{box-sizing:border-box}body{margin:0;background:#f5f2e9;color:#302c25;font:16px/1.65 'Microsoft YaHei',sans-serif}
main{max-width:1100px;margin:auto;padding:26px 22px 96px}header{padding:18px 0 24px;border-bottom:1px solid #d9d0bf}
h1,h2,h3,h4{margin:0 0 8px;line-height:1.4;overflow-wrap:anywhere}h1{font-size:clamp(26px,5vw,40px)}
h2{font-size:22px}h3{font-size:17px}h4{font-size:16px;margin-top:16px}p{margin:8px 0 13px}
a{color:#82432c;text-underline-offset:3px}a:focus-visible,button:focus-visible,summary:focus-visible{outline:2px solid #9a4f32;outline-offset:3px}
button,input,select{font:inherit;color:inherit;background:#fffdfa;border:1px solid #cfc3ac;border-radius:7px;padding:5px 9px}
button,summary{cursor:pointer}.muted,small{color:#665e50}.case,.toolbar,.metrics>div{background:#fffdf8;border:1px solid #e1d8c8;border-radius:10px}
.case{margin:14px 0;padding:18px;scroll-margin:18px}.case:target,.attempt:target{outline:2px solid #a96044}
.case-meta,.actions,.toolbar{display:flex;align-items:center;gap:8px 14px;flex-wrap:wrap}.case-meta h2{margin:0}.actions{margin:12px 0}
.tag{border-radius:20px;padding:1px 9px;font-size:14px}.good{background:#e9efe2;color:#305333}.bad{background:#f6e3de;color:#7e3029}.warn{background:#f4e8cf;color:#745213}
.question,.answer,dd,blockquote{white-space:pre-wrap;overflow-wrap:anywhere}.question{margin:12px 0;font:600 18px/1.65 'Microsoft YaHei',sans-serif}
.toolbar{padding:13px;margin-top:20px}.toolbar p{margin:0}.toolbar label{white-space:nowrap}.toolbar input{max-width:100%}
details{border-top:1px solid #ddd4c4;padding:8px 0;margin-top:8px}summary{font-weight:650;color:#73462f}
details[open]>summary{margin-bottom:10px}.attempt{margin-top:12px;scroll-margin:12px}.attempt-fold{background:#faf6ed;padding:10px 13px;border-radius:8px}
.stability{padding:10px 12px;border-left:3px solid #b9906b;background:#f6eddf;margin-top:13px}.stability p:last-child{margin-bottom:0}
.versions,.metrics{display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,145px),1fr));gap:9px;margin:10px 0 16px}
.versions section,.metrics>div{min-width:0;padding:10px}.versions p,li{white-space:pre-wrap;overflow-wrap:anywhere}
.metrics span,.metrics small{display:block}.metrics span{font-size:17px}.locators{padding-inline-start:22px}.group-status{display:flex;gap:4px 22px;flex-wrap:wrap}
blockquote{margin:5px 0 12px;border-left:3px solid #c38a66;padding:5px 12px;background:#f6efe1}
dl{display:grid;grid-template-columns:minmax(90px,26%) minmax(0,1fr);gap:3px 12px;margin:8px 0}dt{font-weight:600;overflow-wrap:anywhere}dd{margin:0}
.timeline{list-style:none;padding-left:0}.timeline>li{border-bottom:1px solid #ddd4c4;padding-bottom:8px}.timeline h4{margin-top:5px}
.table-box{max-width:100%;overflow:auto}table{width:100%;border-collapse:collapse}td,th{border-bottom:1px solid #ddd4c4;text-align:left;padding:6px}
@media(max-width:620px){main{padding:16px 11px 68px}.case{padding:12px}.toolbar{align-items:start;flex-direction:column}.toolbar label{white-space:normal}.versions{grid-template-columns:1fr}.attempt-fold{padding:7px}dl{grid-template-columns:1fr;gap:0}dd{margin-bottom:6px}}
"""


SCRIPT = """
const cases = [...document.querySelectorAll('[data-case]')];
const filter = document.querySelector('#filter');
const search = document.querySelector('#search');
const count = document.querySelector('#count');
function render(retain) {
  if (!filter) return;
  const filterValue = filter.value;
  const query = search.value.trim().toLowerCase();
  let visible = 0;
  for (const card of cases) {
    const groups = card.dataset.group.split(' ');
    const matching = filterValue === 'all' || (filterValue === 'attention' ? groups.some(group => group !== 'passed') : groups.includes(filterValue));
    const searchable = card.id + ' ' + card.querySelector('.question').textContent;
    card.hidden = card !== retain && (!matching || !searchable.toLowerCase().includes(query));
    if (!card.hidden) visible++;
  }
  count.textContent = `当前显示 ${visible} / ${cases.length} 题`;
}
function revealAnchor() {
  let anchor;
  try { anchor = decodeURIComponent(location.hash.slice(1)); } catch { return; }
  const target = document.getElementById(anchor);
  const card = target?.closest('[data-case]');
  if (!card) return;
  render(card);
  const question = card.querySelector('[data-question]');
  if (question) question.open = true;
  const attempt = target.matches('[data-attempt]') ? target : card.querySelector('[data-attempt]');
  if (attempt) attempt.querySelector('details').open = true;
  requestAnimationFrame(() => target.scrollIntoView({block: 'start'}));
}
filter?.addEventListener('change', () => render());
search?.addEventListener('input', () => render());
addEventListener('hashchange', revealAnchor);
for (const link of document.querySelectorAll('a[href^="#"]')) {
  link.addEventListener('click', () => { if (link.hash === location.hash) revealAnchor(); });
}
for (const button of document.querySelectorAll('[data-copy]')) {
  button.addEventListener('click', async () => {
    const card = button.closest('[data-case]');
    const question = JSON.parse(card.dataset.original);
    const status = card.querySelector('[data-copy-status]');
    try {
      await navigator.clipboard.writeText(question);
      status.textContent = '已复制原题';
    } catch {
      const copy = document.createElement('textarea');
      copy.setAttribute('aria-label', '原题');
      copy.value = question;
      card.querySelector('.actions').append(copy);
      copy.select();
      let copied = false;
      try { copied = document.execCommand('copy'); } catch {}
      if (copied) { copy.remove(); button.focus(); }
      status.textContent = copied ? '已复制原题' : '原题已选中，可手动复制';
    }
  });
}
render();
revealAnchor();
"""


def document(batch: Obj, label: str, content: str, other_page: str, other_label: str) -> str:
    title = text(batch.get("title") or "银行制度评测")
    meta = fields(batch["metadata"]) if batch.get("metadata") else ""
    return f'''<!doctype html><html lang="zh-CN"><head><meta charset="utf-8">
    <meta name="viewport" content="width=device-width, initial-scale=1">
    <meta http-equiv="Content-Security-Policy" content="default-src 'none'; style-src 'unsafe-inline'; script-src 'unsafe-inline'; base-uri 'none'; form-action 'none'">
    <title>{title} · {label}</title><style>{STYLE}</style></head><body><main><header>
    <p class="muted">批次 {text(batch["batch_id"])}</p><h1>{title} · {label}</h1>
    <p>{text(batch["scope"])}</p>{meta}<a href="{other_page}">{other_label}</a></header>
    {content}</main><script>{SCRIPT}</script></body></html>'''


def write_report(payload: Obj, output_dir: Path) -> tuple[Path, Path]:
    """按批保存为一对相对链接页面，已有报告由调用方另行归档。"""
    for key in ("batch_id", "scope"):
        if not isinstance(payload[key], str) or not payload[key].strip():
            raise ValueError("批次编号和评测范围须明确填写")
    questions = []
    ids = set()
    for question in payload["questions"]:
        qid = question["id"]
        if not isinstance(qid, str) or not re.fullmatch(r"[\w-]{1,100}", qid) or qid in ids:
            raise ValueError("题号重复或无法用作直达锚点")
        if not isinstance(question["question"], str) or not question["question"].strip():
            raise ValueError(f"原题为空：{qid}")
        ids.add(qid)
        questions.append((question, planned_attempts(question)))
    attempt_ids = {f'{question["id"]}-{attempt["number"]}' for question, attempts in questions for attempt in attempts}
    if ids & attempt_ids or ids & {"count", "filter", "search"}:
        raise ValueError("题号与页面内置锚点冲突")
    overview = summary(questions) + controls(questions)
    cards = '<section aria-label="评测题目">' + "".join(question_card(q, rows) for q, rows in questions) + "</section>"
    details = '<section aria-label="逐题问答">' + "".join(question_details(q, rows) for q, rows in questions) + "</section>"
    outputs = (Path(output_dir) / CHECKLIST, Path(output_dir) / DETAILS)
    contents = (document(payload, "复测清单", overview + cards, DETAILS, "逐题回答与判卷"),
                document(payload, "逐题回答与判卷", details, CHECKLIST, "复测清单"))
    Path(output_dir).mkdir(parents=True, exist_ok=True)
    created = []
    try:
        for path, content in zip(outputs, contents, strict=True):
            with path.open("x", encoding="utf-8", newline="\n") as stream:
                created.append(path)
                stream.write(content)
    except OSError:
        for path in created:
            path.unlink()
        raise
    return outputs


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("input", type=Path, help="离线组装后的单批 JSON 文件")
    parser.add_argument("output", type=Path, help="保存本批复测清单和逐题报告的目录")
    args = parser.parse_args()
    data = json.loads(args.input.read_text(encoding="utf-8-sig"))
    for path in write_report(data, args.output):
        print(path)


if __name__ == "__main__":
    main()
