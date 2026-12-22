"""应用模型路由在进程启动时固定。调用方不能指定目标地址或触发自动回退。"""

import os
import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from hashlib import sha256
from ipaddress import ip_address
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

import yaml

ROOT = Path(__file__).resolve().parents[2]  # 当前项目目录，读取配置不依赖启动位置。
OFFICIAL_MODEL = "deepseek-flash"  # 官方当前的 DeepSeek V4.1 Flash 模型标识。
LEGACY_MODEL = "opencode-go/deepseek-v4-pro"  # 仅保留用户明确切回时的历史路由。
MAGPIE_BASE_URL = "http://127.0.0.1:9427/v1/"  # 桌面端网关，应用、银行评测与渠道检查共用。
MAGPIE_FLASH_MODEL = "opencode-go/deepseek-v4.1-flash"  # OpenCode Go 的常规版。
DASHSCOPE_BASE_URL = "https://dashscope.aliyuncs.com/compatible-mode/v1"  # 阿里云百炼北京地域。
DASHSCOPE_MODEL = "qwen-plus"  # 兼容路由缺省模型。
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


_COMPAT_FIELDS = frozenset({"LLM_MODEL", "LLM_BASE_URL", "LLM_API_KEY", "DASHSCOPE_API_KEY"})
_CONFIG_ERROR = "模型配置无效。请核对本机 .env 和进程环境中的模型、地址及对应密钥。"
_MODEL_NAME = re.compile(r"[A-Za-z0-9_][A-Za-z0-9_.:/@+-]{0,255}")
_AUTHORITY = re.compile(r"(?:[A-Za-z0-9.-]+|\[[A-Fa-f0-9:.]+\])(?::[0-9]+)?")
_URL_PATH = re.compile(r"(?:/[A-Za-z0-9_.~-]+)*")


def _local_values(path: Path, names: frozenset[str]) -> dict[str, str]:
    """只读取受支持的字段，拒绝重复定义，不执行插值或加载环境。"""
    try:
        if path.is_symlink():
            raise ValueError(_CONFIG_ERROR)
        if not path.exists():
            return {}
        lines = path.read_text(encoding="utf-8-sig").splitlines()
    except (OSError, ValueError):
        raise ValueError(_CONFIG_ERROR) from None
    values = {}
    for line in lines:
        name, separator, value = line.partition("=")
        name = name.strip().removeprefix("export ").strip()
        if name not in names:
            continue
        if not separator or name in values:
            raise ValueError(_CONFIG_ERROR)
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        values[name] = value
    return values


def _credential(value: str) -> str | None:
    if value and not all("!" <= char <= "~" and char not in ("'", '"', "#") for char in value):
        raise ValueError(_CONFIG_ERROR)
    return value or None


def _endpoint(raw: str) -> tuple[str, bool]:
    """验证并规范化兼容端点，只允许本机回环地址通过 HTTP。"""
    try:
        if not raw.isascii() or any(char.isspace() or ord(char) < 33 or ord(char) >= 127 for char in raw):
            raise ValueError(_CONFIG_ERROR)
        url = urlsplit(raw)
        host, port = url.hostname, url.port
        path = url.path.rstrip("/")
        if (not host or not _AUTHORITY.fullmatch(url.netloc) or url.scheme not in ("http", "https")
                or any(char in raw for char in "@?#\\")
                or not _URL_PATH.fullmatch(path) or any(part in (".", "..") for part in path.split("/"))):
            raise ValueError(_CONFIG_ERROR)
        try:
            address = ip_address(host)
        except ValueError:
            if not re.fullmatch(r"[a-z0-9](?:[a-z0-9-]*[a-z0-9])?(?:\.[a-z0-9](?:[a-z0-9-]*[a-z0-9])?)*", host):
                raise ValueError(_CONFIG_ERROR) from None
            local = host == "localhost"
        else:
            local = address.is_loopback
        if (url.scheme == "http" and not local) or port == 0:
            raise ValueError(_CONFIG_ERROR)
        authority = f"[{host}]" if ":" in host else host
        if port is not None and port != (443 if url.scheme == "https" else 80):
            authority = f"{authority}:{port}"
        if not path.endswith("/v1"):
            path += "/v1"
        return urlunsplit((url.scheme, authority, path, "", "")), local
    except ValueError:
        raise ValueError(_CONFIG_ERROR) from None


def _compatible_route(path: Path, environment: Mapping[str, str]) -> tuple[str, str, str | None] | None:
    local_values = _local_values(path, _COMPAT_FIELDS)
    explicit = {name: environment[name] for name in _COMPAT_FIELDS if name in environment}
    values = local_values | explicit
    if not any(values.values()) and not any(local_values.values()):
        return None
    model = values.get("LLM_MODEL") or DASHSCOPE_MODEL
    base_url, local = _endpoint(values.get("LLM_BASE_URL") or DASHSCOPE_BASE_URL)
    if not _MODEL_NAME.fullmatch(model):
        raise ValueError(_CONFIG_ERROR)
    if base_url == DASHSCOPE_BASE_URL:
        generic_key = values.get("LLM_API_KEY", "")
        if generic_key and "LLM_BASE_URL" in explicit and "LLM_API_KEY" not in explicit:
            # 进程环境改地址时，只继承本机配置中原本就绑定到百炼的通用密钥。
            original_url = local_values.get("LLM_BASE_URL") or DASHSCOPE_BASE_URL
            try:
                original_url, _ = _endpoint(original_url)
            except ValueError:
                original_url = ""
            if original_url != base_url:
                generic_key = ""
        key = _credential(generic_key or values.get("DASHSCOPE_API_KEY", ""))
    else:
        # 自定义地址只取同一配置来源中的通用密钥，避免覆盖地址时带走另一处的密钥。
        source = explicit if "LLM_BASE_URL" in explicit else local_values
        key = _credential(source.get("LLM_API_KEY", ""))
        if "LLM_API_KEY" in explicit and "LLM_BASE_URL" not in explicit:
            if explicit["LLM_API_KEY"]:
                raise ValueError(_CONFIG_ERROR)
            key = None
    if key is None and not local:
        raise ValueError(_CONFIG_ERROR)
    if key and (key in base_url or key in model):
        raise ValueError(_CONFIG_ERROR)
    return model, base_url, key


MODEL_CONFIG_PATH = ROOT / "config" / ("银行评测模型配置.yaml" if BANK_EVAL else "应用模型配置.yaml")
_COMPAT_ROUTE = None if BANK_EVAL else _compatible_route(ROOT / ".env", os.environ)
COMPAT_MODE = _COMPAT_ROUTE is not None  # 是否使用显式配置的 OpenAI 兼容路由。
if _COMPAT_ROUTE is None:
    MODEL = selected_model(MODEL_CONFIG_PATH, bank_eval=BANK_EVAL)
    MAGPIE_MODE = MODEL in (LEGACY_MODEL, MAGPIE_FLASH_MODEL)
    BASE_URL = MAGPIE_BASE_URL.rstrip("/") if MAGPIE_MODE else "https://api.deepseek.com/v1"
    ROUTE_LABEL = _LABELS[MODEL]
else:
    MODEL, BASE_URL, _ = _COMPAT_ROUTE
    MAGPIE_MODE = False
    ROUTE_LABEL = f"兼容模型服务 · {BASE_URL} · {MODEL}"


def project_key(path: Path = ROOT / ".env") -> str | None:
    """只有当前渠道可获得自己的凭据。兼容路由与密钥在加载时一起固定。"""
    if _COMPAT_ROUTE is not None:
        return _COMPAT_ROUTE[2]
    if BANK_EVAL or MODEL != OFFICIAL_MODEL:
        return None
    try:
        values = _local_values(path, frozenset({"DEEPSEEK_API_KEY"}))
        return _credential(values.get("DEEPSEEK_API_KEY", ""))
    except ValueError:
        return None


@dataclass(frozen=True)
class Connection:
    """授权和发送使用同一份不可变连接。密钥不进入摘要及对象显示。"""

    endpoint: str
    model: str
    api_key: str | None = field(repr=False)
    require_key: bool = True
    pass_reasoning: bool = False
    thinking: bool = False
    session_extension: bool = False
    large_default_stream: bool = False

    @property
    def destination_digest(self) -> str:
        identity = ("openai-chat-completions", self.endpoint, self.model)
        return sha256("\0".join(identity).encode("utf-8")).hexdigest()

    @property
    def ready(self) -> bool:
        return self.api_key is not None or not self.require_key


def application_connection(read_key: Callable[[], str | None] = project_key) -> Connection:
    """把本机便捷配置转换为 OpenAI 聊天补全连接能力。"""
    if BANK_EVAL:
        raise ValueError("独立银行评测使用原渠道。")
    if COMPAT_MODE:
        _, local = _endpoint(BASE_URL)
        return Connection(f"{BASE_URL}/chat/completions", MODEL, read_key(), require_key=not local)
    if MODEL in (LEGACY_MODEL, MAGPIE_FLASH_MODEL):
        extension = os.environ.get("WIKI_MAGPIE_SESSION", "")
        if extension not in ("", "0", "1"):
            raise ValueError("WIKI_MAGPIE_SESSION 仅允许空值、0 或 1。")
        return Connection(f"{BASE_URL}/chat/completions", MODEL, None, require_key=False,
                          pass_reasoning=True, session_extension=extension == "1",
                          large_default_stream=MODEL == MAGPIE_FLASH_MODEL)
    return Connection("https://api.deepseek.com/chat/completions", MODEL, read_key(),
                      pass_reasoning=True, thinking=True, large_default_stream=True)
