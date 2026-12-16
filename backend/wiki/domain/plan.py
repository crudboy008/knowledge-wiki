"""校验原始构建计划，保留模型选择的真实批次次序。"""

import json
import re
from dataclasses import dataclass
from typing import Literal

Stage = Literal["extractor", "resolver", "analyzer", "organizer"]

_STAGES: tuple[Stage, ...] = ("extractor", "resolver", "analyzer", "organizer")
_STEP_FIELDS = {"id", "agent", "inputs", "depends_on", "task"}
_BATCH_ID = re.compile(r"[\w-]{1,128}\Z", re.ASCII)
_CHINESE_CHARACTER = re.compile(r"[\u3400-\u9fff\uf900-\ufaff\U00020000-\U000323af]")


class PlanViolation(ValueError):
    """只报告未满足的规则，避免回显模型原始报文。"""


@dataclass(frozen=True)
class PlanStep:
    agent: Stage  # 当前计划角色，也用作计划步骤编号。
    inputs: tuple[str, ...]  # 当前阶段的有序批次编号，全局阶段为空。
    depends_on: tuple[Stage, ...]  # 直接前置阶段，首个阶段为空。
    task: str  # 模型给出的中文任务，只作为传给对应角色的文字。


@dataclass(frozen=True)
class Plan:
    steps: tuple[PlanStep, ...]  # 已校验的原始步骤顺序。

    def as_payload(self) -> dict[str, object]:
        return {
            "steps": [
                {
                    "id": step.agent,
                    "agent": step.agent,
                    "inputs": list(step.inputs),
                    "depends_on": list(step.depends_on),
                    "task": step.task,
                }
                for step in self.steps
            ],
        }


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields: dict[str, object] = {}
    for key, value in pairs:
        if key in fields:
            raise PlanViolation("构建计划存在重复字段。")
        fields[key] = value
    return fields


def _reject_constant(_: str) -> object:
    raise PlanViolation("构建计划包含非标准 JSON 数值。")


def validate_plan(content: str, batches: tuple[str, ...]) -> Plan:
    """先校验原始 JSON，再按本轮清单核对角色、依赖和批次边界。"""
    allowed = set(batches)
    if not allowed or len(allowed) != len(batches) or any(not _BATCH_ID.fullmatch(batch) for batch in batches):
        raise PlanViolation("本轮批次清单为空、重复或含不合法编号。")
    try:
        raw: object = json.loads(content, object_pairs_hook=_unique_pairs, parse_constant=_reject_constant)
    except PlanViolation:
        raise
    except (ValueError, RecursionError):
        raise PlanViolation("构建计划必须为单个严格 JSON 对象。") from None
    if not isinstance(raw, dict) or set(raw) != {"steps"}:
        raise PlanViolation("构建计划只允许包含步骤数组。")
    steps = raw["steps"]
    if not isinstance(steps, list) or len(steps) != len(_STAGES):
        raise PlanViolation("构建计划必须包含提取、解疑、核查、整理四个步骤。")

    validated: list[PlanStep] = []
    previous: tuple[Stage, ...] = ()
    for agent, step in zip(_STAGES, steps, strict=True):
        if not isinstance(step, dict) or set(step) != _STEP_FIELDS:
            raise PlanViolation("计划步骤存在缺失或额外字段。")
        if step["id"] != agent or step["agent"] != agent:
            raise PlanViolation("计划角色或排列不合法，应依次为提取、解疑、核查和整理。")
        if step["depends_on"] != list(previous):
            raise PlanViolation("计划步骤的直接依赖不合法。")
        inputs = step["inputs"]
        if not isinstance(inputs, list) or any(not isinstance(batch, str) for batch in inputs):
            raise PlanViolation("步骤输入必须为批次编号数组。")
        if agent in ("extractor", "analyzer"):
            if len(inputs) != len(allowed) or set(inputs) != allowed:
                raise PlanViolation("提取和核查必须各完整覆盖本轮批次，且不能重复或越界。")
        elif inputs:
            raise PlanViolation("解疑和整理不允许声明批次。")
        task = step["task"]
        if not isinstance(task, str) or not _CHINESE_CHARACTER.search(task):
            raise PlanViolation("每个计划步骤都需要非空中文任务描述。")
        validated.append(PlanStep(agent, tuple(inputs), previous, task))
        previous = (agent,)
    return Plan(tuple(validated))
