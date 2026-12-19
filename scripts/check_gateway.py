"""P1 模型配置和合成探针。默认离线，仅 --live 请求项目明确选定的渠道。"""

import argparse
import json
import secrets
import subprocess
import time
from pathlib import Path
from typing import Any, Literal

import httpx
import yaml
from pydantic import BaseModel, ConfigDict, ValidationError

from backend.wiki.domain.plan import PlanViolation, validate_plan
from backend.wiki.model_route import MAGPIE_BASE_URL, MODEL as MODEL, OFFICIAL_MODEL as OFFICIAL_MODEL, ROUTE_LABEL, project_key

ROOT = Path(__file__).resolve().parents[1]
GATEWAY = "https://api.deepseek.com/" if MODEL == OFFICIAL_MODEL else MAGPIE_BASE_URL
LABELS = {
    "builder": "构建规划", "extractor": "知识提取", "resolver": "冲突消解",
    "analyzer": "知识核查", "organizer": "知识整理", "analyst": "知识库问答",
    "baseline": "原文对照",
}


class StrictModel(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class Role(StrictModel):
    reasoning_effort: Literal["high"]  # 当前所有应用角色均只允许高档


class Settings(StrictModel):
    model: str  # 唯一获准的网关模型路由
    roles: dict[str, Role]  # 应用角色与各自的请求档位


def require(condition: bool, message: str) -> None:
    if not condition:
        raise ValueError(message)


def settings() -> Settings:
    path = ROOT / "config/应用模型配置.yaml"
    config = Settings.model_validate(yaml.safe_load(path.read_text(encoding="utf-8")))
    require(config.model == MODEL and config.roles.keys() == LABELS.keys(), "模型或角色清单有误")
    return config


def check_available(config: Settings, names: list[str]) -> None:
    """只读查询网关列出的可选档位。不能把自动映射计为已验证的低档。"""
    if config.model == OFFICIAL_MODEL:
        return  # 官方接口直接使用已批准高档，无需访问本机网关。
    query = subprocess.run(
        ["magpie", "model", "efforts", config.model],
        capture_output=True, encoding="utf-8", errors="replace", timeout=10, check=True,
    )
    offered = set(query.stdout.split("·", 1)[0].replace(",", " ").split())
    for name in names:
        if config.roles[name].reasoning_effort not in offered:
            raise SystemExit(f"{LABELS[name]}请求档位未在本机网关列出，已在推理前停止")


def request_body(config: Settings, role: str, messages: list[dict[str, Any]],
                 tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    body: dict[str, Any] = {
        "model": config.model,  # 模型路由
        "reasoning_effort": config.roles[role].reasoning_effort,  # 本轮请求强度
        "messages": messages,  # 合成上下文，含本轮工具回填
        "stream": False,  # 隔离探针按完整响应验收
    }
    if config.model == OFFICIAL_MODEL:
        body["thinking"] = {"type": "enabled"}  # 官方思考模式
    if tools:
        body["tools"] = tools  # 仅提供本地定义的测试工具
    return body


def ask(client: httpx.Client, config: Settings, role: str, messages: list[dict[str, Any]],
        tools: list[dict[str, Any]] | None = None) -> dict[str, Any]:
    body = request_body(config, role, messages, tools)
    before = time.monotonic()
    response = client.post("chat/completions", json=body)
    elapsed = round((time.monotonic() - before) * 1000)
    print(f"{LABELS[role]} 请求强度={body['reasoning_effort']} HTTP {response.status_code}"
          f" 耗时={elapsed}毫秒", flush=True)
    response.raise_for_status()
    data = response.json()
    require(data.get("model") == MODEL, "响应路由与批准值不一致")
    usage = data.get("usage") or {}
    details = usage.get("completion_tokens_details") or {}
    effort = data.get("reasoning_effort")
    print("响应报告强度", effort if effort in ("low", "high") else "未知",
          "输入词元", usage.get("prompt_tokens", "未知"),
          "输出词元", usage.get("completion_tokens", "未知"),
          "推理词元", details.get("reasoning_tokens", "未知"))
    require(effort is None or effort == body["reasoning_effort"], "响应报告的思考强度不一致")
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
    for name, role in config.roles.items():
        body = request_body(config, name, [{"role": "user", "content": "离线校验"}])
        require(body["model"] == MODEL and body["reasoning_effort"] == role.reasoning_effort,
                "请求序列化错误")
    print("离线检查通过，渠道", ROUTE_LABEL, "角色数", len(config.roles))
    if not args.live:
        return
    names = {"all": ["extractor", "builder"], "tool": ["extractor"], "plan": ["builder"]}
    check_available(config, names[args.live])
    headers: dict[str, str] = {}
    if config.model == OFFICIAL_MODEL:
        key = project_key()
        if not key:
            raise SystemExit("未配置官方密钥，已在推理前停止。")
        headers["Authorization"] = f"Bearer {key}"
    with httpx.Client(base_url=GATEWAY, headers=headers, trust_env=False, follow_redirects=False, timeout=120) as client:
        models = client.get("models").raise_for_status().json()["data"]
        require(any(m.get("id") == MODEL for m in models), "网关未列出获准模型")
        if args.live in ("tool", "all"):
            tool_probe(client, config)
        if args.live in ("plan", "all"):
            plan_probe(client, config)


if __name__ == "__main__":
    try:
        main()
    except (httpx.HTTPError, KeyError, IndexError, TypeError, ValidationError, json.JSONDecodeError,
            AttributeError, yaml.YAMLError, PlanViolation) as exc:
        raise SystemExit(f"配置或网关检查失败（{type(exc).__name__}），不输出原始报文") from None
