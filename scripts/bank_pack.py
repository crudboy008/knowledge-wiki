"""读取独立评测包。指纹覆盖清单和全部输入，盲题与判卷资料始终分开。"""

from __future__ import annotations

import hashlib
import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from backend.wiki.domain.preparation import normalize, text_lines
from scripts.bank_evidence import attach_evidence

Obj = dict[str, Any]


@dataclass(frozen=True)
class EvaluationPack:
    root: Path  # 评测包目录，只用于追溯。
    documents: dict[str, bytes]  # 正文文件名到已校验的上传字节。
    questions: dict[str, str]  # 题号到盲题原文，保持文件顺序。
    scores: dict[str, Obj]  # 题号到独立评分材料，禁止交给答题端。
    fingerprint: str  # 清单的 SHA-256，清单逐文件锁定输入内容。
    manual: str  # 本批评分通则。


def _unique(pairs: list[tuple[str, Any]]) -> Obj:
    result: Obj = {}
    for key, value in pairs:
        if key in result:
            raise ValueError(f"评测包字段重复：{key}")
        result[key] = value
    return result


def _object(data: str) -> Obj:
    value = json.loads(data, object_pairs_hook=_unique)
    if not isinstance(value, dict):
        raise ValueError("评测记录必须是对象")
    return value


def safe_name(value: Any) -> str:
    """题号和组名将用作跨平台文件名，避免目录、设备名及大小写冲突。"""
    if (not isinstance(value, str) or not re.fullmatch(r"[\w-]{1,100}", value)
            or re.fullmatch(r"CON|AUX|NUL|PRN|COM\d|LPT\d", value, re.I)):
        raise ValueError("题号或组名不适合作为文件名")
    return value


def _rows(content: bytes) -> dict[str, Obj]:
    result: dict[str, Obj] = {}
    seen: set[str] = set()
    for line in content.decode("utf-8-sig").splitlines():
        row = _object(line)
        key = safe_name(row.get("案例编号"))
        if key.casefold() in seen:
            raise ValueError(f"重复题号：{key}")
        seen.add(key.casefold())
        result[key] = row
    if not result:
        raise ValueError("评测题单不能为空")
    return result


def _local(root: Path, name: str) -> Path:
    path = root / name
    if (not name or ":" in name or "\\" in name or path == root or not path.is_relative_to(root)
            or path.relative_to(root).as_posix() != name or path.resolve() != path):
        raise ValueError(f"评测包路径越界或被重定向：{name}")
    return path


def _verify_score(key: str, question: str, score: Obj, lines: dict[str, list[str]]) -> None:
    record = score.get("题库记录")
    if (not isinstance(record, dict) or record.get("案例编号") != key or record.get("测试问题") != question
            or not isinstance(record.get("预期答案"), str) or not record["预期答案"].strip()):
        raise ValueError(f"题号、题干或参考答案不符：{key}")
    citations = score.get("正文核对")
    if not isinstance(citations, list):
        raise ValueError(f"缺少正文核对清单：{key}")
    for cite in citations:
        if not isinstance(cite, dict) or not isinstance(cite.get("文档"), str):
            raise ValueError(f"正文核对记录无效：{key}")
        source = lines.get(cite["文档"], [])
        number = cite.get("行号")
        if (type(number) is not int or not 1 <= number <= len(source)
                or not source[number - 1].strip() or source[number - 1] != cite.get("原文")):
            raise ValueError(f"评分依据与正文行不符：{key}")


def load_pack(path: Path) -> EvaluationPack:
    """从包内清单解析角色和相对路径。正文目录中不能混入题单或未声明文件。"""
    root = path.resolve(strict=True)
    manifest = _local(root, "评测包.json").read_bytes()
    spec = _object(manifest.decode("utf-8-sig"))
    if type(spec.get("格式版本")) is not int or spec["格式版本"] not in (1, 2):
        raise ValueError("不支持的评测包格式")
    roles: tuple[str, ...] = ("正文目录", "盲测问题", "逐题评分包", "裁判手册")
    if spec["格式版本"] == 2:
        roles += ("必要证据裁定",)
    if any(not isinstance(spec.get(role), str) for role in roles) or len({spec[k] for k in roles}) != len(roles):
        raise ValueError("评测包缺少独立的输入路径")
    hashes = spec.get("文件指纹")
    if not isinstance(hashes, dict) or not all(spec[k] in hashes for k in roles[1:]):
        raise ValueError("评测包输入缺少文件指纹")
    folder = _local(root, spec["正文目录"])
    documents: dict[str, bytes] = {}
    data: dict[str, bytes] = {}
    codes: set[str] = set()
    for name, expected in hashes.items():
        file = _local(root, name)
        if not file.is_file():
            raise ValueError(f"评测文件缺失：{name}")
        content = file.read_bytes()
        if hashlib.sha256(content).hexdigest() != expected:
            raise ValueError(f"评测文件指纹不符：{name}")
        if file.parent == folder:
            code, sep, _ = file.name.partition("_")
            if (not sep or file.suffix != ".md" or not re.fullmatch(r"[A-Za-z0-9-]+", code)
                    or code.casefold() in codes or not content.decode("utf-8-sig").strip()):
                raise ValueError(f"正文编号重复或正文无效：{name}")
            codes.add(code.casefold())
            documents[file.name] = content
        else:
            data[name] = content
    if not documents or set(documents) != {p.name for p in folder.iterdir()}:
        raise ValueError("正文目录与指纹清单不一致")
    if not all(spec[k] in data for k in roles[1:]):
        raise ValueError("评分材料或题单不得放入正文目录")
    manual = data[spec["裁判手册"]].decode("utf-8-sig")
    if not manual.strip():
        raise ValueError("裁判手册为空")
    blind = _rows(data[spec["盲测问题"]])
    scores = _rows(data[spec["逐题评分包"]])
    if blind.keys() != scores.keys():
        raise ValueError("盲题与逐题评分包题号集合不同")
    if blind.keys() & {"filter", "count", "search"} or any(f"{key}-1" in blind for key in blind):
        raise ValueError("题号与报告保留位置冲突")
    lines = {name: text_lines(normalize(raw)) for name, raw in documents.items()}
    questions: dict[str, str] = {}
    groups: dict[str, str] = {}
    for key, row in blind.items():
        question = row.get("测试问题")
        if set(row) != {"案例编号", "测试问题"} or not isinstance(question, str) or not question.strip():
            raise ValueError(f"盲题只能含题号和非空原题：{key}")
        questions[key] = question
        score = scores[key]
        _verify_score(key, question, score, lines)
        if {"必要证据组", "待复核原因", "证据组裁定"} & score.keys():
            raise ValueError(f"{key} 必要证据只能从独立裁定表加载")
        group = safe_name(score.setdefault("建议组别", "默认组"))
        if groups.setdefault(group.casefold(), group) != group:
            raise ValueError("判卷组名存在大小写冲突")
        rules = score.setdefault("裁判通则", manual)
        if not isinstance(rules, str) or not rules.strip():
            raise ValueError(f"裁判通则无效：{key}")
        template = score.setdefault("空白输出", {
            "案例编号": key, "状态": "待处理", "命中要点": [], "缺漏与错误": [], "证据对应": [], "否决记录": [],
            "核心结论": None, "适用条件": None, "证据支持": None, "有据陈述": None, "回答行为": None,
            "原始总分": None, "原始等级": None, "最终合格": None, "简要理由": None,
        })
        if not isinstance(template, dict) or template.get("案例编号") != key:
            raise ValueError(f"判卷模板与本题编号不符：{key}")
    if spec["格式版本"] == 2:
        attach_evidence(data[spec["必要证据裁定"]], scores, lines)
    return EvaluationPack(root, documents, questions, scores, hashlib.sha256(manifest).hexdigest(), manual)
