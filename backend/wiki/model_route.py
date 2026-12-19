"""应用模型路由在进程启动时固定。调用方不能指定目标地址或触发自动回退。"""

import os
from pathlib import Path

import yaml

ROOT = Path(__file__).resolve().parents[2]  # 当前项目目录，读取配置不依赖启动位置。
OFFICIAL_MODEL = "deepseek-flash"  # 官方当前的 DeepSeek V4.1 Flash 模型标识。
LEGACY_MODEL = "opencode-go/deepseek-v4-pro"  # 仅保留用户明确切回时的历史路由。
MAGPIE_BASE_URL = "http://127.0.0.1:9427/v1/"  # 桌面端网关，应用、银行评测与渠道检查共用。
MAGPIE_FLASH_MODEL = "opencode-go/deepseek-v4.1-flash"  # OpenCode Go 的常规版。
BANK_MODEL = MAGPIE_FLASH_MODEL  # 独立银行评测固定为该模型。
_BANK_EVAL_FLAG = os.environ.get("WIKI_BANK_EVAL", "")
if _BANK_EVAL_FLAG not in ("", "0", "1"):
    raise ValueError("银行评测开关 WIKI_BANK_EVAL 仅允许空值、0 或 1。")
BANK_EVAL = _BANK_EVAL_FLAG == "1"  # 仅独立评测进程在启动时显式启用。
_LABELS = {
    OFFICIAL_MODEL: "DeepSeek 官方 API · DeepSeek V4.1 Flash",
    LEGACY_MODEL: "Magpie → OpenCode Go → DeepSeek V4 Pro",
    MAGPIE_FLASH_MODEL: "Magpie → OpenCode Go → DeepSeek V4.1 Flash（常规版）",
}


def allowed_models(*, bank_eval: bool) -> tuple[str, ...]:
    return (BANK_MODEL,) if bank_eval else (OFFICIAL_MODEL, LEGACY_MODEL, MAGPIE_FLASH_MODEL)


def selected_model(path: Path, *, bank_eval: bool = False) -> str:
    """只允许已实现的固定模型和渠道组合。配置不合法时不替换模型。"""
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        model = data.get("model") if isinstance(data, dict) else None
        if isinstance(model, str) and model in allowed_models(bank_eval=bank_eval):
            return model
    except (OSError, ValueError, yaml.YAMLError):
        pass
    raise ValueError("请检查项目内应用模型配置与已支持的渠道。")


MODEL_CONFIG_PATH = ROOT / "config" / ("银行评测模型配置.yaml" if BANK_EVAL else "应用模型配置.yaml")
MODEL = selected_model(MODEL_CONFIG_PATH, bank_eval=BANK_EVAL)  # 每次启动固定使用同一模型。
ROUTE_LABEL = _LABELS[MODEL]  # 对用户展示和新构建登记使用同一来源。


def project_key(path: Path = ROOT / ".env") -> str | None:
    """只读项目本地的官方凭据，不加载其他变量或用户全局环境。"""
    if MODEL != OFFICIAL_MODEL:
        return None
    try:
        if path.is_symlink() or not path.is_file():
            return None
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, ValueError):
        return None
    values = [value.strip() for line in lines for name, sep, value in [line.partition("=")]
              if sep and name.strip() == "DEEPSEEK_API_KEY"]
    if len(values) != 1:
        return None
    value = values[0]
    if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
        value = value[1:-1]
    if not value or not all("!" <= char <= "~" and char not in ("'", '"', "#") for char in value):
        return None
    return value
