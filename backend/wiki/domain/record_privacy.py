"""构建草稿回填和本机档案共用的凭据及私有字段隔离。"""

import json
import re

_PRIVATE = re.compile(r"(?i)^(?:reasoning_content|private_reasoning|chain_of_thought|authorization|api[-_]?key|cookie|password|secret|access_token|refresh_token|x-api-key|proxy-authorization|client_secret|token|set-cookie)$")
_HEADER = re.compile(
    r"""(?i)(?:\b(?:proxy-)?authorization|\b(?:set-)?cookie)\s*[:=][^\r\n]*"""
)
_URL_USERINFO = re.compile(r"(?i)([a-z][a-z0-9+.-]{1,20}://)[^\s/?#@]+@")
_SECRET = re.compile(
    r"(?i)(?:\b(?:Bearer|Basic)\s+\S+|\bsk-[a-z0-9_-]{8,}|(?:authorization|api[-_]?key|password|access_token|refresh_token|token|client_secret|secret|cookie|reasoning_content|private_reasoning|chain_of_thought|proxy-authorization)[\"']?\s*[:=]\s*(?:[\"'][^\"'\r\n]*[\"']|[^\s,;]+))"
)


def public_value(value: object) -> object:
    if isinstance(value, dict):
        return {k: public_value(v) for k, v in value.items() if not _PRIVATE.fullmatch(str(k))}
    if isinstance(value, (tuple, list)):
        return [public_value(item) for item in value]
    if isinstance(value, str):
        # 工具入参、回执和规划都可能被协议包成字符串，再嵌入下一轮模型报文。
        if value.lstrip().startswith(("{", "[", '"')):
            try:
                parsed = json.loads(value)
            except (ValueError, RecursionError):
                pass
            else:
                cleaned = public_value(parsed)
                if cleaned != parsed:
                    return json.dumps(cleaned, ensure_ascii=False, separators=(",", ":"))
        value = _HEADER.sub("【已排除认证头】", value)
        value = _URL_USERINFO.sub(r"\1【已排除凭据】@", value)
        return _SECRET.sub("【已排除敏感内容】", value)
    return value


def safe_draft(call_id: str, arguments: str) -> bool:
    """只回带已通过权限校验且无需隐藏敏感值的原稿，绝不修改模型自己的参数。"""
    try:
        return public_value(call_id) == call_id and public_value(arguments) == arguments
    except RecursionError:
        return False
