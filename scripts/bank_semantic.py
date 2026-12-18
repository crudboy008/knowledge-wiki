"""离线语义评测。裁判给语义标签和证据，程序独立核对来源与分母。"""
from __future__ import annotations

from collections import Counter
from statistics import mean
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict

Row = dict[str, Any]
METRICS = ("知识覆盖率", "知识准确率", "知识召回率", "检索精确率",
           "答案相关性", "答案正确性", "答案完整性", "忠实度")


class Strict(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True, str_strip_whitespace=True)


class Page(Strict):
    页面: str  # 相对知识页目录的文件名
    行号: int  # 从一开始
    摘录: str  # 原行的非空子串


class Knowledge(Strict):
    收录: Literal["正确", "错误", "遗漏", "待核"]
    证据: list[Page]  # 正确和错误均须在同版知识页找到文字
    已查全库: bool  # 只有全库复核后才允许判断遗漏
    原因: str  # 非正确时必填


class Fact(Strict):
    陈述: str  # 回答中的单个可核实主张
    回答原句: str  # 最终回答中的连续摘录
    相关: bool | None  # 空值表示裁判无法确认
    正确: bool | None  # 依据适用制度判断
    制度依据: list[str]  # 制度编号:行号
    支持段落: dict[str, str] | None  # 已送达段号到原文摘录，空对象代表无支持，空值表示未知
    原因: str  # 有问题时必填


class Build(Strict):
    案例编号: str
    输入摘要: str  # 绑定本题、同版知识库及黄金清单
    知识点: dict[str, Knowledge]  # 必须覆盖全部必要知识点


class Review(Strict):
    案例编号: str
    输入摘要: str  # 另绑定答卷和已送达段落
    相关段落: list[str] | None  # 本题所有相关段落，未知时为空值
    读取依据: dict[str, dict[str, str] | None]  # 各知识点对应段号及摘录，可联合支持
    答中依据: dict[str, list[str] | None]  # 各必要结论对应的回答事实编号，按数组顺序从 F1 开始
    回答事实: list[Fact] | None  # 空列表表示确无事实，空值表示尚未拆解
    行为符合: bool | None  # 整题回答方式及应追问、拒答等行为
    行为检查: dict[str, bool | None]  # 另核对冻结的逐项行为
    说明: str  # 未通过或无法判断时记录偏差


def ratio(flags: list[bool | None], reason: str = "", empty: str = "分母为空") -> Row:
    """任一未知不能缩小分母抬高分数。空分母与缺数据分别展示。"""
    if reason or None in flags:
        return {"状态": "不可算", "原因": reason or "存在未确定的语义判定",
                "分子": None, "分母": None, "值": None}
    if not flags:
        return {"状态": "不适用", "原因": empty, "分子": 0, "分母": 0, "值": None}
    n = flags.count(True)
    return {"状态": "可算", "原因": "", "分子": n, "分母": len(flags), "值": n / len(flags)}


def _refs(items: list[str] | None, allowed: set[str]) -> bool | None:
    if items is None:
        return None
    if len(set(items)) != len(items) or not set(items) <= allowed:
        raise ValueError("段落或原文编号重复、越界")
    return bool(items)


def _check_binding(vote: Build | Review, task: Row) -> None:
    if vote.案例编号 != task["案例编号"] or vote.输入摘要 != task["输入摘要"]:
        raise ValueError("裁定与本题输入摘要不符")


def _support(evidence: dict[str, str] | None, paragraphs: Row) -> bool | None:
    if evidence is None:
        return None
    for key, quote in evidence.items():
        if key not in paragraphs or not quote or quote not in paragraphs[key]["正文"]:
            raise ValueError("段落或摘录不在实际送达正文内")
    return bool(evidence)


def evaluate(gold: Row, pages: dict[str, list[str]], sources: dict[str, str],
             build_task: Row, task: Row, build: Build | None, review: Review | None) -> Row:
    """单题单次。本函数不访问网络、模型、系统状态或历史分数。"""
    points = {p["编号"]: p["陈述"] for p in gold["必要知识点"]}
    required = {p["编号"] for p in gold["必要知识点"] if p["用途"] == "必要结论"}
    behaviors = {b["编号"]: b["陈述"] for b in gold["行为检查"]}
    state: dict[str, str] = {}
    issues: list[Row] = []
    result: dict[str, Row] = {}

    def issue(label: str, key: str, detail: str, evidence: Any = None) -> None:
        issues.append({"问题": label, "位置": key, "说明": detail, "证据": evidence})

    if build:
        _check_binding(build, build_task)
        if build.知识点.keys() != points.keys():
            raise ValueError("构建裁定没有逐一覆盖知识点")
        for key, item in build.知识点.items():
            state[key] = item.收录
            if item.收录 in ("正确", "错误") and not item.证据:
                raise ValueError("收录判断缺少知识页证据")
            if item.收录 == "遗漏" and (not item.已查全库 or item.证据):
                raise ValueError("未查全库或已有收录证据，不能判遗漏")
            for p in item.证据:
                lines = pages.get(p.页面, [])
                if not 1 <= p.行号 <= len(lines) or not p.摘录 or p.摘录 not in lines[p.行号-1]:
                    raise ValueError("知识页原文摘录与行号不符")
            if item.收录 != "正确":
                if not item.原因:
                    raise ValueError("缺少构建问题原因")
                issue("构建" + item.收录, key, points[key] + "。" + item.原因, item.model_dump())
    build_error = "缺构建裁定" if not build else ("收录状态待核" if "待核" in state.values() else "")
    correct = [k for k, v in state.items() if v == "正确"]
    result["知识覆盖率"] = ratio([v != "遗漏" for v in state.values()], build_error)
    result["知识准确率"] = ratio([v == "正确" for v in state.values() if v != "遗漏"],
                               build_error, "未收录任何必要知识点")
    answer = task["回答"]
    missing = "" if answer else task["答题状态"]
    paragraphs = task["送达段落"]
    trace_error = "" if task["查读状态"] == "完整" else task["查读状态"]
    if review is None:
        for name in METRICS[2:]:
            reason = missing or "缺问答裁定"
            result[name] = ratio([], reason)
        behavior = "未评"
    else:
        _check_binding(review, task)
        if missing:
            raise ValueError("未成功作答不得判卷")
        if (review.读取依据.keys() != points.keys() or review.答中依据.keys() != required
                or review.行为检查.keys() != behaviors.keys()):
            raise ValueError("读取、答中或行为裁定与对应的冻结编号不一致")
        refs = set(paragraphs)
        related = review.相关段落
        _refs(related, refs)
        reads = {k: _support(v, paragraphs) for k, v in review.读取依据.items()}
        if trace_error and (related is not None or any(v is not None for v in reads.values())):
            raise ValueError("缺完整查读证据时读取与相关段落必须留空")
        for k, hit in reads.items():
            if hit and state.get(k) in ("遗漏", "错误"):
                raise ValueError("正确知识已送达，与构建裁定矛盾")
            if hit and related is not None and not set(review.读取依据[k] or []) <= set(related):
                raise ValueError("支持必要知识的段落不能标为无关")
            if hit is False and k in correct:
                issue("检索遗漏", k, points[k], build.知识点[k].model_dump() if build else None)
        result["知识召回率"] = ratio([reads[k] for k in correct], build_error or trace_error,
                                   "库内无正确收录的必要知识点")
        result["检索精确率"] = ratio([p in (related or []) for p in paragraphs],
                                   trace_error or ("段落相关性待核" if related is None else ""),
                                   "没有送达正文段落")
        if related is not None:
            for pid in sorted(refs - set(related)):
                issue("无关查读", pid, "送达段落与本题无关", paragraphs[pid])
        facts = review.回答事实 or []
        fact_error = "事实拆分待核" if review.回答事实 is None else ""
        indexed = {f"F{i}": fact for i, fact in enumerate(facts, 1)}
        coverage: list[bool | None] = []
        for k, ids in review.答中依据.items():
            hit = _refs(ids, set(indexed))
            for fid in ids or []:
                fact = indexed[fid]
                if fact.正确 is False or fact.相关 is False:
                    raise ValueError("答中依据不能引用错误或无关事实")
                if fact.正确 is None or fact.相关 is None:
                    hit = None
            coverage.append(hit)
            if hit is False and not fact_error:
                issue("已读未答对" if reads[k] else "未答对", k, points[k], review.读取依据[k])
        result["答案完整性"] = ratio(coverage, fact_error if required else "",
                                   empty="仅核行为或知识依据，无必要回答结论")
        statements: set[str] = set()
        for i, f in enumerate(facts, 1):
            if not f.陈述 or f.陈述 in statements or not f.回答原句 or f.回答原句 not in answer:
                raise ValueError("事实重复、为空或原句不在答卷")
            statements.add(f.陈述)
            if not _refs(f.制度依据, set(sources)) and f.正确 is not None:
                raise ValueError("事实正误缺制度依据，应待核")
            if trace_error and f.支持段落 is not None:
                raise ValueError("缺完整查读证据时不能判忠实度")
            supported = _support(f.支持段落, paragraphs)
            for label, flag in (("回答越界", f.相关), ("事实错误", f.正确), ("无依据生成", supported)):
                if flag is False:
                    if not f.原因:
                        raise ValueError("事实异常缺少原因")
                    issue(label, f"F{i}", f.原因, f.model_dump())
        for name, flags in [
            ("答案相关性", [f.相关 for f in facts]),
            ("答案正确性", [f.正确 for f in facts]),
            ("忠实度", [bool(f.支持段落) if f.支持段落 is not None else None for f in facts]),
        ]:
            result[name] = ratio(flags, fact_error or (trace_error if facts and name == "忠实度" else ""),
                                 "回答无可核实事实")
        checks = [review.行为符合, *review.行为检查.values()]
        behavior = "不符合" if False in checks else "待核" if None in checks else "符合"
        if behavior != "符合":
            if not review.说明:
                raise ValueError("行为偏差或待核需给原因")
            issue("回答行为" + behavior, "整题", review.说明, review.行为检查)
    # 即使其他材料缺失，也能独立确认这些分母为空。
    if not required:
        result["答案完整性"] = ratio([], empty="仅核行为或知识依据，无必要回答结论")
    if not build_error and not correct:
        result["知识召回率"] = ratio([], empty="库内无正确收录的必要知识点")
    if not trace_error and not paragraphs:
        result["检索精确率"] = ratio([], empty="没有送达正文段落")
    return {"案例编号": gold["案例编号"], "测试问题": gold["测试问题"], "问题类型": gold["问题类型"],
            "预期行为": gold["预期行为"], "行为结果": behavior, "答题状态": task["答题状态"],
            "查读状态": task["查读状态"], "指标": {k: result[k] for k in METRICS}, "问题": issues}


def summarize(rows: list[Row]) -> Row:
    """逐题等权。保留未参与平均的数量、题号和原因。"""
    scores: Row = {}
    for key in METRICS:
        valid = []
        skipped: list[Row] = []
        for row in rows:
            m = row["指标"][key]
            if m["状态"] == "可算":
                valid.append(m["值"])
            else:
                skipped.append({"案例编号": row["案例编号"], "状态": m["状态"], "原因": m["原因"]})
        scores[key] = {"逐题均值": mean(valid) if valid else None, "可算": len(valid),
                       **{s: sum(x["状态"] == s for x in skipped) for s in ("不可算", "不适用")},
                       "未计入": skipped}
    return {"题数": len(rows), "指标": scores, "行为结果": dict(Counter(r["行为结果"] for r in rows)),
            "问题题数": sum(bool(r["问题"]) for r in rows),
            "按问题统计题数": dict(Counter(k for r in rows for k in {x["问题"] for x in r["问题"]}))}
