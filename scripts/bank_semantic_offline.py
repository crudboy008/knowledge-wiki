"""在新目录生成明确标记的合成问答、回执和裁定，离线检查八项计数，绝不调用模型。"""
from __future__ import annotations

import argparse
import json
from pathlib import Path
from typing import Any

from scripts.bank_semantic import METRICS, Row
from scripts.bank_semantic_eval import execute, read_rows, write
from scripts.bank_pack import load_pack
from scripts.check_bank_gold import verify


def trace(answer: Row, page: str, body: list[str]) -> list[Row]:
    """模拟单次完整正文读取，末行未读。"""
    head = {k: answer[k] for k in ("案例编号", "版本编号", "会话编号", "执行流编号")}
    initial: Row = {"模型轮次": 1, "工具关联": [], "本次新增工具事件": []}
    tool = {"模型轮次": 1, "序号": 1, "调用编号": "工具一"}
    receipt = {"模型轮次": 2, "工具关联": [tool], "本次新增工具事件": [4]}
    rows = [
        {"事件": "开始", **head, "会话轮次": 1, "侧": "wiki"},
        {"事件": "准备发送", **initial}, {"事件": "模型回执", **initial},
        {"事件": "工具", **tool, "工具": "read_lines", "成功": True, "重放": False, "范围": "wiki",
         "页面": page, "实际起行": 1, "实际末行": len(body)-1, "总行数": len(body), "正文": body[:-1]},
        {"事件": "准备发送", **receipt}, {"事件": "模型回执", **receipt},
        {"事件": "终态", "状态": "done", "未获下一轮完整回执的工具事件": []},
    ]
    return [{**r, "事件号": n, "追踪号": answer["执行流编号"]} for n, r in enumerate(rows, 1)]


def simulate(gold: Path, sha: str, out: Path) -> Row:
    """每题加入一段无关正文；多知识点题故意漏读并漏答最后一点。"""
    verify(gold, sha)
    pack = load_pack(gold.parent.parent)
    ids = set(pack.questions)
    standard = read_rows(gold / "标准知识点.jsonl", ids)
    out.mkdir(parents=True, exist_ok=False)
    run = out / "模拟轮次"
    version = "模拟-隔离库"
    wiki = run / "data/runs" / version / "wiki"
    (wiki / "entities").mkdir(parents=True)
    (run / "问答查读").mkdir()
    write(run / "离线模拟标记", "本目录全部为模拟记录，不得作为实际问答或模型判断。")
    write(run / "评测包锁定.json", {"评测包指纹": pack.fingerprint, "指定已发布版本": version})
    answers, builds, reviews = [], [], []
    targets: dict[str, list[tuple[int, int]]] = {}
    for i, (key, g) in enumerate(standard.items(), 1):
        points = g["必要知识点"]
        selected = points[:-1] if len(points) > 1 else points
        required = [p for p in points if p["用途"] == "必要结论"]
        stated = [p for p in selected if p["用途"] == "必要结论"]
        page = f"demo{i}"
        lines = ["- 无关模拟段落"] + ["- " + p["陈述"] for p in points]
        if len(points) == 1:
            lines.append("- 模拟未读行")
        write(wiki / "entities" / f"{page}.md", "\n".join(lines) + "\n")
        answer = {"案例编号": key, "版本编号": version, "测试问题": g["测试问题"], "状态": "已回答",
                  "应用终态": "done", "会话编号": f"模拟会话{i}", "轮次": 1, "执行流编号": f"模拟流{i}",
                  "回答": "。".join([g["行为要求"]] + [p["陈述"] for p in stated + g["行为检查"]])}
        answers.append(answer)
        write(run / "问答查读" / f"{key}.jsonl", trace(answer, page, lines))
        total, hits, given = len(points), len(selected), len(stated)
        targets[key] = [(total, total), (total, total), (hits, total), (hits, hits+1),
                        (given, given), (given, given), (given, len(required)), (given, given)]
    write(run / "问答结果.jsonl", answers)
    tasks = out / "模拟任务"
    execute(gold, sha, wiki, run, tasks, mock=True)
    build_rows = read_rows(tasks / "构建模板.jsonl", ids)
    review_rows = read_rows(tasks / "问答模板.jsonl", ids)
    for i, (key, g) in enumerate(standard.items(), 1):
        b, r = build_rows[key], review_rows[key]
        facts: list[dict[str, Any]] = []
        related: list[str] = []
        points = g["必要知识点"]
        for n, p in enumerate(points, 2):
            kid, statement = p["编号"], p["陈述"]
            b["知识点"][kid] = {"收录": "正确", "已查全库": False, "原因": "",
                              "证据": [{"页面": f"entities/demo{i}.md", "行号": n, "摘录": statement}]}
            read = n <= max(len(points), 2)
            refs = {f"P{n}": statement} if read else {}
            related.extend(refs)
            r["读取依据"][kid] = refs
            if p["用途"] == "必要结论":
                r["答中依据"][kid] = [f"F{len(facts)+1}"] if read else []
                if read:
                    facts.append({"陈述": statement, "回答原句": statement, "相关": True, "正确": True,
                                  "制度依据": p["依据"], "支持段落": refs, "原因": ""})
        r.update(相关段落=related, 回答事实=facts, 行为符合=True, 说明="模拟行为",
                 行为检查=dict.fromkeys(r["行为检查"], True))
        builds.append(b)
        reviews.append(r)
    bv, rv = out / "模拟构建裁定.jsonl", out / "模拟问答裁定.jsonl"
    write(bv, builds)
    write(rv, reviews)
    report = out / "模拟报告"
    summary = execute(gold, sha, wiki, run, report, bv, rv, mock=True)
    actual = read_rows(report / "逐题.jsonl", ids)
    if actual.keys() != targets.keys():
        raise ValueError("模拟结果缺题")
    for key, expected in targets.items():
        for name, (a, b_count) in zip(METRICS, expected, strict=True):
            m = actual[key]["指标"][name]
            if (m["分子"], m["分母"], m["状态"], m["值"]) != (
                a, b_count, "可算" if b_count else "不适用", a/b_count if b_count else None
            ):
                raise ValueError(f"{key} {name} 不符合预期 {a}/{b_count}：{m}")
    write(out / "验证.json", {"性质": summary["性质"], "题数": len(actual),
                             "逐项比对通过": len(actual)*len(METRICS), "冻结摘要": sha})
    return summary


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gold", type=Path)
    parser.add_argument("sha")
    parser.add_argument("out", type=Path)
    args = parser.parse_args()
    result = simulate(args.gold, args.sha, args.out)
    print(json.dumps({k: {n: v[n] for n in ("可算", "不可算", "不适用")}
                      for k, v in result["指标"].items()}, ensure_ascii=False))
