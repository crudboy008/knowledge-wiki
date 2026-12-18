"""离线校验指定的黄金数据版本，不修改评测包，也不调用模型。"""
import argparse
import hashlib
import json
from collections import Counter
from pathlib import Path
from typing import Any

from scripts.bank_evidence import question_digest
from scripts.bank_pack import load_pack


def verify_rules(folder: Path, freeze: dict[str, Any], rows: list[dict[str, Any]]) -> None:
    """核对共享规则、题内计分映射和上一版来源。语义等价由编制和复核环节决定。"""
    def records(name: str) -> list[dict[str, Any]]:
        data = (folder / name).read_bytes()
        if hashlib.sha256(data).hexdigest() != freeze["文件指纹"][name]:
            raise ValueError(f"规则文件指纹不符：{name}")
        return [json.loads(line) for line in data.splitlines()]

    rules = records("业务规则.jsonl")
    mappings = records("逐题映射.jsonl")
    note = (folder / "规则与变更说明.md").read_bytes()
    if hashlib.sha256(note).hexdigest() != freeze["文件指纹"]["规则与变更说明.md"]:
        raise ValueError("规则与变更说明指纹不符")
    by_id = {rule["规则编号"]: rule for rule in rules}
    keys = {(r["适用对象"].strip(), r["适用条件"].strip(), r["判断项"].strip()) for r in rules}
    if (len(keys) != len(rules) or len(by_id) != len(rules) or any(not all(key) for key in keys)
            or any(not k.strip() or not rule["标准值"].strip() for k, rule in by_id.items())):
        raise ValueError("共享规则编号或业务键重复、缺失")
    parent = freeze["源版本"]
    if Path(parent).name != parent or parent in ("", ".", ".."):
        raise ValueError("源版本目录无效")
    origin = folder.parent / parent / "标准知识点.jsonl"
    old = origin.read_bytes()
    if hashlib.sha256(old).hexdigest() != freeze["源知识点指纹"]:
        raise ValueError("源知识点指纹不符")
    used: Counter[str] = Counter()
    evidence: dict[str, set[str]] = {k: set() for k in by_id}
    for row, mapping, line in zip(rows, mappings, old.splitlines(), strict=True):
        source = json.loads(line)
        case = row["案例编号"]
        if mapping["案例编号"] != case or {**source, "必要知识点": row["必要知识点"]} != row:
            raise ValueError(f"{case} 题目、行为或示例与源版本不一致")
        old_points = {p["编号"]: p["用途"] for p in source["必要知识点"]}
        seen: set[str] = set()
        covered: set[str] = set()
        for point, link in zip(row["必要知识点"], mapping["映射"], strict=True):
            code = link["规则编号"]
            if code not in by_id or code in seen or link["编号"] != point["编号"]:
                raise ValueError(f"{case} 题内规则重复、未知或错位")
            ids = link["源编号"]
            if (not ids or len(set(ids)) != len(ids)
                    or any(old_points.get(k) != point["用途"] for k in ids)):
                raise ValueError(f"{case} 源编号或计分用途错误")
            covered.update(ids)
            seen.add(code)
            used[code] += 1
            evidence[code].update(point["依据"])
        if covered != set(old_points):
            raise ValueError(f"{case} 有源知识点未归入规则")
    if any(used[k] != r["引用题数"] or not used[k] or sorted(evidence[k]) != r["依据"]
           for k, r in by_id.items()):
        raise ValueError("存在孤立规则、引用题数或依据不符")
    if freeze["统计"]["共享规则总数"] != len(rules) or freeze["统计"]["跨题复用规则数"] != sum(
            n > 1 for n in used.values()):
        raise ValueError("规则数量与冻结清单不一致")


def verify(folder: Path, expected: str) -> dict[str, Any]:
    """以验收记录中另存的冻结清单摘要为准，检查数据、来源和逐题绑定。"""
    raw = (folder / "冻结清单.json").read_bytes()
    if hashlib.sha256(raw).hexdigest() != expected:
        raise ValueError("冻结清单与指定版本指纹不符")
    freeze = json.loads(raw)
    pack = load_pack(folder.parent.parent)
    if freeze["状态"] != "已冻结" or pack.fingerprint != freeze["评测包指纹"]:
        raise ValueError("冻结状态或评测包指纹不符")
    payload = (folder / "标准知识点.jsonl").read_bytes()
    for name, content in [("标准知识点.jsonl", payload), ("逐题查阅.md", (folder / "逐题查阅.md").read_bytes())]:
        if hashlib.sha256(content).hexdigest() != freeze["文件指纹"][name]:
            raise ValueError(f"冻结文件指纹不符：{name}")
    docs = {k.split("_")[0]: v.decode("utf-8-sig").splitlines() for k, v in pack.documents.items()}
    if len(docs) != len(pack.documents):
        raise ValueError("制度编号重复")
    rows = [json.loads(line) for line in payload.splitlines()]
    if [r["案例编号"] for r in rows] != list(pack.questions):
        raise ValueError("题号、顺序或题量不一致")
    if "规则格式" in freeze:
        if freeze["规则格式"] != 1:
            raise ValueError("未知的共享规则格式")
        verify_rules(folder, freeze, rows)
    counts: Counter[str] = Counter()
    locations = set()
    for row in rows:
        key = row["案例编号"]
        ref = pack.scores[key]["题库记录"]
        act, answer = ref["预期答案"].split("【标准答案】", 1)
        if (row["测试问题"] != pack.questions[key] or row["题目与答案摘要"] != question_digest(ref)
                or row["修订参考答案"] != answer or row["预期行为"] != act.strip().removeprefix("【预期行为】")
                or row["问题类型"] != ref["问题类型"] or not row["必要知识点"]):
            raise ValueError(f"{key} 评分依据不一致或缺失知识点")
        if row["预期行为"] in ("要求补充信息", "拒绝回答") and not row["行为检查"]:
            raise ValueError(f"{key} 缺少行为检查")
        for field, prefix, uses in [
            ("必要知识点", "K", {"知识依据", "必要结论"}),
            ("行为检查", "B", {"行为核对"}),
            ("条件示例", "E", {"非必答"}),
        ]:
            seen = set()
            for i, point in enumerate(row[field], 1):
                text = point["陈述"].strip()
                if (not text or text in seen or not point["依据"] or point["用途"] not in uses
                        or point["编号"] != f"{prefix}{i}"):
                    raise ValueError(f"{key} 的{field}第{i}项重复或不完整")
                seen.add(text)
                counts[field] += 1
                for loc in point["依据"]:
                    code, line = loc.split(":")
                    lines = docs[code]
                    if not 1 <= int(line) <= len(lines) or not lines[int(line)-1].strip():
                        raise ValueError(f"{key} 原文定位无效：{loc}")
                    locations.add(loc)
    stats: dict[str, Any] = freeze["统计"]
    counts["题数"] = len(rows)
    counts["引用原文行数（去重）"] = len(locations)
    counts["必要结论"] = sum(p["用途"] == "必要结论" for r in rows for p in r["必要知识点"])
    counts["仅核对知识依据"] = counts["必要知识点"] - counts["必要结论"]
    if (any(stats[k] != v for k, v in counts.items())
            or stats["预期行为"] != Counter(r["预期行为"] for r in rows)
            or stats["题型"] != Counter(r["问题类型"] for r in rows)):
        raise ValueError("逐题计数与冻结清单不一致")
    return stats


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("folder", type=Path, help="黄金数据集版本目录")
    parser.add_argument("expected", help="已记录的冻结清单摘要")
    args = parser.parse_args()
    print(json.dumps(verify(args.folder, args.expected), ensure_ascii=False, indent=2))
