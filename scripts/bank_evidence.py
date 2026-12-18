"""把评测包内已核定的逐题依据转换为指标分母。只接收题库和正文，不接收实际答卷。"""

import csv
import hashlib
import io
import json
import re
from typing import Any

Obj = dict[str, Any]
COLUMNS = ["案例编号", "题目与答案摘要", "必要依据", "裁定说明"]


def question_digest(record: Obj) -> str:
    """绑定题干和本地参考答案，避免复用题号后旧裁定误套新问题。"""
    data = json.dumps([record["测试问题"], record["预期答案"]], ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


def source_version(code: str, body: str) -> str | None:
    """与发布来源映射使用同一版本，正文表头优先于文件名。"""
    header = re.search(r"(?m)^制度编号\s+([^|\n]+?)\s*\|\s*版本\s+([^|\n]+)", body)
    return header[2].strip() if header and header[1].strip() == code else None


def compile_groups(key: str, expression: str, texts: dict[str, list[str]],
                   versions: dict[str, str | None]) -> list[Obj]:
    """空格分隔必要事实，竖线连接同一事实的等效条文。行号从一开始，两端均包含。"""
    groups = []
    used: set[tuple[str, int, int]] = set()
    for number, clause in enumerate(expression.split(), 1):
        positions = []
        for item in clause.split("|"):
            match = re.fullmatch(r"([A-Za-z0-9-]+):([1-9][0-9]*)(?:-([1-9][0-9]*))?", item)
            if not match:
                raise ValueError(f"{key} 必要依据格式错误：{item}")
            code = match[1]
            first, last = int(match[2]), int(match[3] or match[2])
            lines = texts.get(code, [])
            if (not 1 <= first <= last <= len(lines) or not lines[first - 1].strip() or not lines[last - 1].strip()
                    or (code, first, last) in used):
                raise ValueError(f"{key} 必要依据缺失、越界、空白或重复：{item}")
            used.add((code, first, last))
            positions.append({"document": code, "version": versions[code], "start": first, "end": last})
        groups.append({"id": f"G{number}", "label": f"依据组 {number}", "sources": positions})
    if not groups:
        raise ValueError(f"{key} 必要依据为空，未决须明确标记并说明原因")
    return groups


def attach_evidence(data: bytes, scores: dict[str, Obj], lines: dict[str, list[str]]) -> None:
    """逐题校验清单完整性、题干及版本绑定。待复核不能混入数值分母。"""
    texts = {name.partition("_")[0]: body for name, body in lines.items()}
    versions = {code: source_version(code, "\n".join(body)) for code, body in texts.items()}
    rows = csv.reader(io.StringIO(data.decode("utf-8-sig")), delimiter="\t", strict=True)
    if next(rows, []) != COLUMNS:
        raise ValueError("必要证据裁定表头不完整")
    seen = set()
    for row in rows:
        if len(row) != len(COLUMNS):
            raise ValueError(f"必要证据裁定表第 {rows.line_num} 行列数错误")
        key, digest, expression, reason = row
        if key not in scores or key in seen:
            raise ValueError(f"必要证据裁定表题号重复或未知：{key}")
        seen.add(key)
        card = scores[key]
        if digest != question_digest(card["题库记录"]) or not reason.strip():
            raise ValueError(f"{key} 题干或参考答案已变化，或缺少裁定说明")
        if expression == "?":
            card.update(必要证据组=[], 待复核原因=reason)
        else:
            card.update(必要证据组=compile_groups(key, expression, texts, versions), 证据组裁定=reason)
    if scores.keys() != seen:
        raise ValueError("缺少必要证据裁定：" + "、".join(sorted(scores.keys() - seen)))


def require_evidence(scores: dict[str, Obj]) -> None:
    missing = [key for key, card in scores.items() if not card.get("必要证据组") and not card.get("待复核原因")]
    if missing:
        raise ValueError("未登记必要证据组或待复核原因，禁止启动评测：" + "、".join(missing))
