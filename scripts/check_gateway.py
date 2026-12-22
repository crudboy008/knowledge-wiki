"""P1 模型配置和合成探针。默认离线，仅 --live 请求项目明确选定的渠道。"""

import argparse
import json
import secrets
import subprocess
import time
from typing import Any, Literal

import httpx
import yaml
from pydantic import BaseModel, ConfigDict

from backend.wiki.domain.plan import PlanViolation, validate_plan
from backend.wiki.model_route import (
    BANK_EVAL, BASE_URL, COMPAT_MODE, MODEL, MODEL_CONFIG_PATH, OFFICIAL_MODEL, ROUTE_LABEL, project_key,
)
from backend.wiki.runtime.protocol import EFFORT, ModelRequest, Role as ModelRole, request_body as model_body

LABELS: dict[ModelRole, str] = {
    "builder": "构建规划", "extractor": "知识提取", "resolver": "冲突消解",
    "analyzer": "知识核查", "organizer": "知识整理", "analyst": "知识库问答",
    "baseline": "原文对照",
}


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Role(StrictModel):
    reasoning_effort: Literal["high"]  # 独立银行评测的固定请求档位。


class Settings(StrictModel):
    model: str  # 唯一获准的网关模型路由
    roles: dict[str, Role] | None = None  # 独立评测角色配置，亦可读取旧应用配置。


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def settings() -> Settings:
    if COMPAT_MODE:
        return Settings(model=MODEL)
    config = Settings.model_validate(yaml.safe_load(MODEL_CONFIG_PATH.read_text(encoding="utf-8")))
    require(config.model == MODEL, "模型路由有误")
    if BANK_EVAL:
        require(config.roles is not None and config.roles.keys() == LABELS.keys(), "银行评测角色清单有误")
    return config


def check_available(config: Settings) -> None:
    """独立银行评测仍只读核对网关列出的高档。"""
    if not BANK_EVAL:
        return
    query = subprocess.run(
        ["magpie", "model", "efforts", config.model],
        capture_output=True, encoding="utf-8", errors="replace", timeout=10, check=True,
    )
    offered = set(query.stdout.split("·", 1)[0].replace(",", " ").split())
    if EFFORT not in offered:
        raise SystemExit("银行评测的高档未在本机网关列出，已在推理前停止")


def request_body(config: Settings, role: ModelRole, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    request = ModelRequest(role, tuple(messages), tuple(tools or ()))
    require(request.model == config.model, "探针模型与应用路由不一致")
    return model_body(request, stream=False, bank_eval=BANK_EVAL, compatible=COMPAT_MODE)


def gateway_url() -> str:
    if not COMPAT_MODE and MODEL == OFFICIAL_MODEL:
        return "https://api.deepseek.com/"
    return BASE_URL



def ask(client: httpx.Client, config: Settings, role: ModelRole, messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    body = request_body(config, role, messages, tools)
    before = time.monotonic()
    response = client.post("chat/completions", json=body)
    elapsed = round((time.monotonic() - before) * 1000)
    print(f"{LABELS[role]} 请求强度={body.get('reasoning_effort', '渠道默认')} HTTP {response.status_code}"
          f" 耗时={elapsed}毫秒", flush=True)
    response.raise_for_status()
    data = response.json()
    reported_model = data.get("model")
    if COMPAT_MODE:
        require(reported_model is None or (isinstance(reported_model, str) and bool(reported_model.strip())),
                "响应模型标识格式无效")
        require(data.get("error") is None and data.get("code") in (None, "", 0, "0"), "服务返回错误")
    else:
        require(reported_model == config.model, "响应路由与批准值不一致")
    usage = data.get("usage") or {}
    details = usage.get("completion_tokens_details") or {}
    effort = data.get("reasoning_effort")
    tokens = (usage.get("prompt_tokens"), usage.get("completion_tokens"), details.get("reasoning_tokens"))
    input_tokens, output_tokens, reasoning_tokens = (
        value if type(value) is int and value >= 0 else "未知" for value in tokens
    )
    print("响应报告强度", effort if effort in ("low", "high") else "未知",
          "输入词元", input_tokens, "输出词元", output_tokens, "推理词元", reasoning_tokens)
    if BANK_EVAL:
        require(effort is None or effort == EFFORT, "响应报告的思考强度不一致")
    message: dict[str, Any] = data["choices"][0]["message"]
    require(message.get("role") == "assistant", "响应角色错误")
    return message


def tool_probe(client: httpx.Client, config: Settings) -> None:
    messages: list[dict[str, Any]] = [{
        "role": "user",
        "content": "只调用一次 read_sample 查询编号 A。得到工具结果后只输出验证码，不加其他内容。",
    }]
    tools: list[dict[str, Any]] = [{"type": "function", "function": {
        "name": "read_sample", "description": "按编号读取合成测试验证码",
        "parameters": {"type": "object", "properties": {"id": {"type": "string"}},
                       "required": ["id"], "additionalProperties": False},
    }}]
    first = ask(client, config, "extractor", messages, tools)
    calls = first["tool_calls"]
    require(len(calls) == 1, "工具调用次数错误")
    call = calls[0]
    require(call["type"] == "function" and isinstance(call["id"], str) and bool(call["id"])
            and call["function"]["name"] == "read_sample"
            and json.loads(call["function"]["arguments"]) == {"id": "A"}, "非预期的工具或参数")
    # 仅在请求通过检查后生成随机值。保留原消息用于协议回填，不打印模型推理。
    code = secrets.token_hex(8)
    messages.extend([first, {"role": "tool", "tool_call_id": call["id"], "content": code}])
    final = ask(client, config, "extractor", messages, tools)
    require(not final.get("tool_calls") and final["content"].strip() == code, "回填结果不匹配")
    print("T7 工具往返通过")


def check_plan(content: str) -> None:
    validate_plan(content, ("batch-03", "batch-17"))


def plan_probe(client: httpx.Client, config: Settings) -> None:
    prompt = (
        "给两个合成批次 batch-03、batch-17 制定知识库构建计划。只返回 JSON 对象，唯一键 steps 是阶段数组。"
        "每阶段只含 id、agent、inputs、depends_on、task。id 和 agent 均用角色英文名，task 为中文任务。"
        "inputs 是批次名数组，全局操作为空数组。depends_on 为直接前置阶段 id 数组，首阶段为空数组。"
        "每个角色一个阶段，顺序为 extractor 逐批提取全部材料，resolver 全局解疑，"
        "analyzer 逐批核查全部材料，organizer 全局整理。每阶段只依赖上一步。"
    )
    result = ask(client, config, "builder", [{"role": "user", "content": prompt}])
    check_plan(result["content"])
    print("T8 原始计划通过严格校验，未执行计划")


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", choices=["tool", "plan", "all"], help="按选项发起真实合成请求")
    args = parser.parse_args()
    config = settings()
    official = not COMPAT_MODE and config.model == OFFICIAL_MODEL
    for name in LABELS:
        body = request_body(config, name, [{"role": "user", "content": "离线校验"}])
        require(body["model"] == config.model, "请求模型序列化错误")
        if official:
            require(body.get("thinking") == {"type": "enabled"}, "固定官方直连思考开关有误")
        else:
            require("thinking" not in body, "当前渠道请求不应指定思考开关")
        if BANK_EVAL:
            require(body.get("reasoning_effort") == EFFORT, "评测请求档位有误")
        else:
            require("reasoning_effort" not in body, "应用请求不应指定档位")
    print("离线检查通过，渠道", "兼容模型服务" if COMPAT_MODE else ROUTE_LABEL, "角色数", len(LABELS))
    if not args.live:
        return
    check_available(config)
    key = project_key() if COMPAT_MODE or official else None
    if official and not key:
        raise SystemExit("未配置官方密钥，已在推理前停止。")
    headers = {"Authorization": f"Bearer {key}"} if key else {}
    with httpx.Client(base_url=gateway_url(), headers=headers, trust_env=False, follow_redirects=False, timeout=120) as client:
        if not COMPAT_MODE:
            models = client.get("models").raise_for_status().json()["data"]
            require(any(m.get("id") == config.model for m in models), "网关未列出获准模型")
        if args.live in ("tool", "all"):
            tool_probe(client, config)
        if args.live in ("plan", "all"):
            plan_probe(client, config)


if __name__ == "__main__":
    try:
        main()
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValueError,
            AttributeError, OSError, subprocess.SubprocessError, yaml.YAMLError, PlanViolation) as exc:
        raise SystemExit(f"配置或网关检查失败（{type(exc).__name__}），不输出原始报文") from None
