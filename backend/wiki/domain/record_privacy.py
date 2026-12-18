"""构建草稿回填和本机档案共用的凭据及私有字段隔离。"""

import json
import re
from urllib.parse import unquote

from .page_names import URL_PATTERN

_PRIVATE_NAMES = (
    r"reasoning_content|private_reasoning|chain_of_thought|(?:proxy-)?authorization|(?:x-)?api[-_]?key|"
    r"(?:set-)?cookie|password|secret|access_token|refresh_token|client_secret|token"
)
# 配置名可能带服务前缀。下划线属于正则的单词字符，不能靠单词边界识别。
_PRIVATE = re.compile(rf"(?i)(?:.*[-_])?(?:{_PRIVATE_NAMES})")
_HEADER = re.compile(
    r"""(?i)(?<![a-z0-9])(?:(?:proxy-)?authorization|(?:set-)?cookie)["']?\s*[:=][^\r\n]*"""
)
_URL_USERINFO = re.compile(r"(?i)([a-z][a-z0-9+.-]{1,20}://)[^\s/?#@]+@")
_SECRET = re.compile(
    rf"""(?i)(?:\b(?:Bearer|Basic)\s+\S+|(?<![a-z0-9])sk-[a-z0-9_-]{{8,}}|"""
    rf"""(?<![a-z0-9])(?:{_PRIVATE_NAMES})["']?\s*[:=]\s*(?:"(?:\\.|[^"\\\r\n])*"|'(?:\\.|[^'\\\r\n])*'|[^\s,;]+))"""
)
_ESCAPE = re.compile(r'\\(?:u[0-9a-fA-F]{4}|["\\/bfnrt])')


def _unique_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    value = dict(pairs)
    if len(value) != len(pairs):
        raise ValueError("重复字段")
    return value


def _scrub_plain(value: str) -> str:
    value = _HEADER.sub("【已排除认证头】", value)
    value = _URL_USERINFO.sub(r"\1【已排除凭据】@", value)
    return _SECRET.sub("【已排除敏感内容】", value)


def _scrub_text(value: str) -> str:
    # 网址中的编码字段和普通参数采用同一判断。只用于识别，不改写正常网址。
    if "%" in value and ("://" in value or "www." in value):
        def scrub_address(match: re.Match[str]) -> str:
            address = unquote(match[0])
            return match[0] if _scrub_plain(address) == address else "【已排除认证地址】"
        value = URL_PATTERN.sub(scrub_address, value)
    return _scrub_plain(value)


def _escaped_secret(value: str) -> bool:
    # 每层的反斜杠至少翻倍。限制解包轮数，超出范围按不能确认安全处理。
    for _ in range(16):
        decoded = _ESCAPE.sub(lambda match: json.loads('"' + match[0] + '"'), value)
        if decoded == value:
            return False
        if _scrub_text(decoded) != decoded:
            return True
        value = decoded
    return _ESCAPE.search(value) is not None


def public_value(value: object) -> object:
    if isinstance(value, dict):
        return {
            k: public_value(v) for k, v in value.items()
            if not _PRIVATE.fullmatch(str(k)) and public_value(k) == k
        }
    if isinstance(value, (tuple, list)):
        return [public_value(item) for item in value]
    if isinstance(value, str):
        # 工具入参、回执和规划都可能被协议包成字符串，再嵌入下一轮模型报文。
        if value.lstrip().startswith(("{", "[", '"')):
            try:
                parsed = json.loads(value, object_pairs_hook=_unique_fields)
                cleaned = public_value(parsed)
            except ValueError:
                # 参数语法失败也要留档。对残缺 JSON 识别转义过的敏感字段，避免保留残缺的密文或私有文本。
                if _scrub_text(value) != value or _escaped_secret(value):
                    return "【已排除含敏感内容的损坏参数】"
            except RecursionError:
                return "【已排除超出安全解析深度的内容】"
            else:
                if cleaned != parsed:
                    serialized = json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
                    return serialized.encode("utf-8", errors="backslashreplace").decode("utf-8")
                return value
        if _ESCAPE.search(value) is not None and _escaped_secret(value):
            return "【已排除含敏感内容的转义文本】"
        return _scrub_text(value)
    return value


def safe_to_echo(value: str) -> bool:
    """判断失败原文是否可以原样回填到同一次模型尝试。"""
    try:
        return public_value(value) == value
    except RecursionError:
        return False
