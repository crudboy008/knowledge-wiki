"""追溯展示入口先移除私有内容，再生成行号、搜索和差异。"""

import re

from .record_privacy import public_value

_OMITTED = "【已排除私有内容】"
_TAGS = r"think|thinking|analysis|reasoning|private_reasoning|system|developer"
_TAG = re.compile(rf"(?:<|&lt;)\s*(?P<close>/?)\s*(?P<tag>{_TAGS})\b[^\n<>]*?(?:>|&gt;)", re.IGNORECASE)
_PRIVATE_FIELDS = r"reasoning_content|chain_of_thought|private_reasoning|system_prompt|developer_prompt|raw_prompt|api[_-]?key"
_FIELD = re.compile(rf"(?i)(?<!\w)[\"']?(?:{_PRIVATE_FIELDS})[\"']?(?!\w)\s*[:=]")
_RAW_MESSAGES = re.compile(r"""(?i)["']messages["']\s*:\s*\[""")
_LOCAL_PATH = re.compile(r"(?<!\w)(?:[a-zA-Z]:[\\/]|\\\\[^\\\s]+[\\/])[^\s]+")


def _same_lines(text: str) -> str:
    return "\n".join(_OMITTED if line.strip() else "" for line in text.split("\n"))


def _without_private_blocks(text: str) -> str:
    stack: list[str] = []
    parts: list[str] = []
    tail = start = 0
    for tag in _TAG.finditer(text):
        name = tag["tag"].lower()
        if tag["close"]:
            if not stack or stack[-1] != name:
                continue
            stack.pop()
            if not stack:
                parts.append(_same_lines(text[start:tag.end()]))
                tail = tag.end()
        else:
            if not stack:
                start = tag.start()
                parts.append(text[tail:start])
            stack.append(name)
    if stack:
        parts.append(_same_lines(text[start:]))
    else:
        parts.append(text[tail:])
    return "".join(parts)


def trace_text(text: str) -> str:
    """处理多行私有段，再按普通凭据规则脱敏，保持物理行位置。"""
    text = _without_private_blocks(text)
    if _RAW_MESSAGES.search(text) or _FIELD.search(text):
        # 结构化私有字段的值可能延伸到后续行，保守排除整个字段所在的资料块。
        return _same_lines(text)
    text = _LOCAL_PATH.sub(_OMITTED, text)
    value = public_value(text)
    if not isinstance(value, str) or value.count("\n") != text.count("\n"):
        return _same_lines(text)
    return value.encode("utf-8", errors="replace").decode("utf-8")
