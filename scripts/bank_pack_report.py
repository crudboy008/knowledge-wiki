"""从指定评测包和单轮问答档案生成二期报告。只读核验，不发题、不启动裁判。"""

import argparse
from pathlib import Path

from scripts.bank_judge import DIMENSIONS, Obj, _child, _freeze, read, validate
from scripts.bank_metrics import compute
from scripts.bank_pack import load_pack
from scripts.bank_report_v2 import write_report
from scripts.bank_trace import attach_traces


def _attempt(answer: Obj, group: Path) -> Obj:
    state = answer["状态"]
    attempt: Obj = {"number": 1, "status": "missing", "reason": state}
    if state == "系统失败":
        attempt.update(status="system_failure", score=0)
    if state not in ("已回答", "系统失败"):
        return attempt
    attempt["timing"] = {"clock": "评测客户端", "outcome": "success" if state == "已回答" else "failure",
                         "terminal_ms": answer.get("客户端观测耗时毫秒")}
    if answer.get("执行流编号"):
        attempt.update(stream_id=answer["执行流编号"], chat_id=answer["会话编号"], turn_no=answer["轮次"])
        attempt["answer"] = {"mode": "wiki", "stream_id": answer["执行流编号"], "status": answer["应用终态"],
                             "answer": answer.get("回答"), "citations": answer.get("引用", [])}
    if state == "系统失败":
        return attempt
    if "answer" not in attempt:
        raise ValueError("已回答题次缺少交付回执的执行流")
    path = _child(group, answer["案例编号"] + ".json")
    if not path.is_file():
        attempt.update(status="review", reason="已回答，尚无裁判结果")
        return attempt
    row = read(path)
    if row["案例编号"] != answer["案例编号"]:
        raise ValueError("判卷文件与答卷题号不符")
    if row["核验"] != "通过":
        attempt.update(status="review", reason=row["核验"])
        return attempt
    result = row["裁判判定"]
    validate(result, answer)
    attempt["reason"] = result["简要理由"]
    if result["状态"] == "待复核":
        attempt.update(status="review")
        return attempt
    veto = result["否决记录"]
    attempt.update(
        status="veto" if veto else ("passed" if result["最终合格"] else "failed"),
        score=result["原始总分"], deductions=result["缺漏与错误"],
        scores=[{"label": name, "score": result[name], "max": maximum} for name, maximum in DIMENSIONS.items()],
        veto_quotes=[entry["触发规则"] + " · " + entry["回答原句"] for entry in veto],
        veto_evidence=[{"document": entry["正文定位及依据"]} for entry in veto],
    )
    return attempt


def batch(pack: Path, run_dir: Path) -> Obj:
    suite = load_pack(pack)
    root = run_dir.resolve(strict=True)
    frozen = _freeze(suite, root, persist=False)
    sources = read(root / "来源映射.json")["资料"]
    questions = []
    for key, text in suite.questions.items():
        card = suite.scores[key]
        record = card["题库记录"]
        group = _child(frozen.output, card["建议组别"])
        behavior = card.get("预期行为")
        if not behavior and record["预期答案"].startswith("【预期行为】"):
            behavior = record["预期答案"].splitlines()[0].removeprefix("【预期行为】")
        questions.append({
            "id": key, "type": record.get("问题类型") or "未分类", "question": text, "planned_attempts": 1,
            "reference": {
                "original": record.get("原版预期答案（含行为）") or record["预期答案"],
                "revised": record["预期答案"], "expected_behavior": behavior,
                "reason": record.get("修订注释") or record.get("修订注释（2026-12-16）"),
            },
            "evidence_groups": card.get("必要证据组", []),
            "evidence_review": card.get("待复核原因"),
            "attempts": [_attempt(frozen.answers[key], group)],
        })
    data = {"batch_id": root.name, "scope": "知识库侧单轮评测", "questions": questions,
            "run_id": frozen.version, "source_map": sources,
            "metadata": {"版本编号": frozen.version, "评测包指纹": suite.fingerprint}}
    return compute(attach_traces(data, root))


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack", type=Path, required=True, help="评测包目录")
    parser.add_argument("--run-dir", type=Path, required=True, help="完成遍历的单轮运行目录")
    parser.add_argument("--output", type=Path, required=True, help="新报告输出目录")
    args = parser.parse_args()
    for file in write_report(batch(args.pack, args.run_dir), args.output):
        print(file)
