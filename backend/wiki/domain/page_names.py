"""候选编辑与交付共用的待补链接名称范围，禁止路径和系统设备名。"""

import re
from collections.abc import Callable

_NAME = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*\Z")
_RESERVED = {"escalations", "skill", "schema", "index", "con", "prn", "aux", "nul", "clock"}
_URL_START = r"(?a:\b)(?:[a-zA-Z][a-zA-Z0-9+.-]*://|www\.)"
URL_PATTERN = re.compile(_URL_START + r"[^\s<>]+")
WIKI_MARKER = re.compile(r"\[\[([^\[\]\n]*)\]\]|\[\[|\]\]")
_ESCAPED_WIKI = r"\[\[[^\[\]\n]*\]\]"
_LEGACY_LITERAL = re.compile(rf"{URL_PATTERN.pattern}|\\(?:{_ESCAPED_WIKI}|.)")
# 正文句读截断普通网址，查询和片段中的同一字符可能属于值，须用空白分隔后续引证。
# 凭据检测继续使用完整网址范围。
_URL_BOUNDARY = r"\s<>。！？；，、"
_MARKUP_URL = rf"\\?{_URL_START}(?=[^{_URL_BOUNDARY}])[^{_URL_BOUNDARY}?#]*(?:[?#][^\s<>]*)?"
_MARKUP_ESCAPE = r"\\(?:\[{2,}[^\[\]\n]*\]{2,}|\[{2,}|.)"
_MARKUP_TOKEN = re.compile(rf"(?P<wiki>{WIKI_MARKER.pattern})|{_MARKUP_URL}|{_MARKUP_ESCAPE}")
_BRACKETS = str.maketrans("[]", "［］")


def markup_view(text: str, *, legacy: bool = False) -> str:
    """只供识别标记。网址和转义中的方括号按文字处理，保留原文偏移。"""
    if "\\" not in text and "://" not in text and "www." not in text:
        return text
    if legacy:
        return _LEGACY_LITERAL.sub(lambda match: match[0].translate(_BRACKETS), text)
    # 扫描时从最先出现的起点识别结构。显式知识链接不会被内部网址隐藏。
    return _MARKUP_TOKEN.sub(
        lambda match: match[0] if match["wiki"] is not None else match[0].translate(_BRACKETS), text,
    )


def replace_markers(
    pattern: re.Pattern[str], text: str, replace: Callable[[re.Match[str]], str], *, legacy: bool = False,
) -> str:
    """只替换视图中实际生效的标记，字面文本保持逐字不变。"""
    view = markup_view(text, legacy=legacy)
    if view is text:
        return pattern.sub(replace, text)
    parts: list[str] = []
    cursor = 0
    for match in pattern.finditer(view):
        parts.extend((text[cursor:match.start()], replace(match)))
        cursor = match.end()
    parts.append(text[cursor:])
    return "".join(parts)


def page_name_error(key: str) -> str | None:
    """返回固定的规范名校验原因，供候选写入定位错误。"""
    if len(key) > 128:
        return "超过一百二十八个字符。"
    if _NAME.fullmatch(key) is None:
        return "须使用小写字母和数字，词段之间可用单个连字符。"
    if key in _RESERVED or re.fullmatch(r"(com|lpt)[0-9]", key):
        return "占用了系统保留名称。"
    return None


def is_deferred_link_name(key: str) -> bool:
    """待补链接只接受裸名，例如待导入合同的页面名。"""
    return page_name_error(key) is None
