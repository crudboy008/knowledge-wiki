"""从银行评测档案提取已获模型回执的 Wiki 正文。"""

import json
import re
from collections.abc import Iterator
from pathlib import Path
from typing import Any


_DIRECTORY_PAGES = {"_index", "_schema", "SKILL"}
_PAGE = re.compile(r"[\w-]{1,128}")
_LIST = re.compile(r"^(\s*)(?:[-+*]|\d{1,9}[.)])\s+")
_HEADING = re.compile(r"^#{1,6}(?:\s|$)")
_TABLE_SEPARATOR = re.compile(r"\|?\s*:?-+:?\s*(?:\|\s*:?-+:?\s*)*\|?")
_RULE = re.compile(r"(?:-\s*){3,}|(?:\*\s*){3,}|(?:_\s*){3,}")

Row = dict[str, Any]
Reference = tuple[int, int, str]  # 模型轮次、轮内工具序号、调用编号。


def _require(valid: bool, message: str) -> None:
    if not valid:
        raise ValueError(message)


def _positive(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("会话轮次、事件位置或正文行号无效")
    return value


def _label(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("查读日志或答卷缺少绑定编号")
    return value


def _reference(row: Row) -> Reference:
    return _positive(row.get("模型轮次")), _positive(row.get("序号")), _label(row.get("调用编号"))


def _binding(answer: Row, head: Row, wiki: Path) -> None:
    expected: Row = {key: _label(answer.get(key)) for key in ("案例编号", "版本编号", "会话编号", "执行流编号")}
    expected.update({"会话轮次": _positive(answer.get("轮次")), "侧": "wiki"})
    if wiki.parent.parent.name == "runs":
        _require(wiki.name == "wiki" and wiki.parent.name == expected["版本编号"], "Wiki 目录与答卷版本不一致")
    if "日志格式" in head:
        _require(type(head["日志格式"]) is int and head["日志格式"] == 2, "不支持该查读日志格式")
        expected.update({"日志格式": 2, "批次编号": _label(answer.get("批次编号")),
                         "重复序号": _positive(answer.get("重复序号"))})
    _check_binding(head, expected)


def _check_binding(row: Row, expected: Row) -> None:
    _require(all(type(row.get(key)) is type(value) and row.get(key) == value for key, value in expected.items()),
             "查读日志与答卷的题次、版本、会话、侧别或执行流不一致")


def _unique_object(pairs: list[tuple[str, Any]]) -> Row:
    value: Row = {}
    for key, item in pairs:
        _require(key not in value, "查读日志包含重复字段")
        value[key] = item
    return value


def _events(answer: Row, path: Path, wiki: Path) -> Iterator[Row]:
    head: Row = {}
    _require(not path.is_symlink(), "查读日志路径不可重定向")
    with path.open("rb") as stream:
        for sequence, raw in enumerate(stream, 1):
            if not raw.endswith(b"\n"):
                yield {"事件": "日志截断"}
                return
            row = json.loads(raw, object_pairs_hook=_unique_object)
            _require(isinstance(row, dict) and _positive(row.get("事件号")) == sequence, "查读日志事件编号不连续")
            trace = _label(row.get("追踪号"))
            if sequence == 1:
                _require(row.get("事件") == "开始", "查读日志缺少开始事件")
                _binding(answer, row, wiki)
                head = row
                continue
            _require(trace == head["追踪号"], "查读日志追踪号不一致")
            keys = ("日志格式", "批次编号", "重复序号", "案例编号", "版本编号", "会话编号", "执行流编号", "会话轮次", "侧")
            if "日志格式" in head:
                _check_binding(row, {key: head[key] for key in keys})
            else:
                _require(all(key in head for key in keys if key in row), "查读日志混用了绑定格式")
                _check_binding(row, {key: head[key] for key in keys if key in row})
            yield row


def _ids(value: object, expected: list[int]) -> None:
    _require(isinstance(value, list) and [_positive(item) for item in value] == expected,
             "待回填工具事件编号与查读事件不一致")


def _body_read(tool: Row) -> bool:
    return (tool["工具"] == "read_lines" and tool["成功"] is True and tool["重放"] is False
            and tool.get("页面") not in _DIRECTORY_PAGES)


def _confirmed(answer: Row, path: Path, wiki: Path) -> tuple[list[Row], str]:
    reads: list[Row] = []  # 已有完整模型回执的正文工具事件。
    pending: list[Row] = []  # 上一轮观察到的工具，等待下次模型确认。
    round_no = 0  # 最近一次准备发送或确认的模型轮次。
    sending = False  # 本轮已准备发送，仍等待本轮模型结果。
    request_failed = False
    terminal = False
    for row in _events(answer, path, wiki):
        kind = row.get("事件")
        _require(not terminal, "查读日志终态之后仍存在事件")
        if kind == "日志截断":
            break
        if kind == "工具":
            _require(not sending and not request_failed, "未获模型回包即出现工具事件")
            number, position, _ = _reference(row)
            _require(number == round_no and position == len(pending) + 1, "工具不属于上一条模型回执或序号不连续")
            _label(row.get("工具"))
            _require(type(row.get("成功")) is bool and type(row.get("重放")) is bool, "工具成功或重放标记无效")
            if row["工具"] in ("read_lines", "search") and row["成功"]:
                _require(row.get("范围") == "wiki", "成功查读工具与知识侧范围不一致")
            pending.append(row)
            continue

        if kind == "终态":
            status = row.get("状态")
            _require(status in ("done", "failed", "stopped") and status == answer.get("应用终态"),
                     "查读日志终态与答卷不一致")
            _require(status != "done" or (round_no > 0 and not request_failed), "成功终态缺少完整模型回包")
            _ids(row.get("未获下一轮完整回执的工具事件"), [tool["事件号"] for tool in pending])
            terminal = True
            continue

        _require(kind in ("准备发送", "模型回执", "模型请求未完成") and not request_failed, "查读日志事件顺序无效")
        number = _positive(row.get("模型轮次"))
        actual = row.get("工具关联")
        if not isinstance(actual, list) or not all(isinstance(item, dict) for item in actual):
            raise ValueError("查读日志工具关联结构无效")
        _ids(row.get("本次新增工具事件"), [tool["事件号"] for tool in pending])
        _require([_reference(item) for item in actual] == [_reference(tool) for tool in pending], "发送或回执的工具关联不一致")
        if kind == "准备发送":
            _require(not sending and number == round_no + 1, "准备发送轮次不连续")
            round_no = number
            sending = True
        else:
            _require(sending and number == round_no, "模型回执缺少同轮准备发送记录")
            sending = False
            request_failed = kind == "模型请求未完成"
            if not request_failed:
                reads.extend(tool for tool in pending if _body_read(tool))
                pending.clear()

    if any(_body_read(tool) for tool in pending):
        return reads, "工具已返回，送达未知"
    if not terminal or sending or pending or round_no == 0:
        return reads, "查读日志缺少完整终态或模型回执"
    if request_failed:
        return reads, "模型请求未获完整回执"
    return reads, "完整"


def _page_lines(wiki: Path, page: str) -> list[str]:
    _require(_PAGE.fullmatch(page) is not None, "查读日志中的 Wiki 页面编号无效")
    paths = sorted(wiki.rglob(f"{page}.md"))
    _require(len(paths) == 1, "Wiki 正文缺失或页面编号重复")
    location = paths[0]
    _require(location.resolve() == wiki.resolve() / location.relative_to(wiki), "Wiki 正文路径不可重定向")
    return location.read_bytes().decode("utf-8").splitlines()


def _blocks(lines: list[str]) -> Iterator[tuple[int, int]]:
    """按已发布页面的行边界识别自然段、列表项和表格行。"""
    first = 1
    if lines and lines[0] == "---":
        first = next((index + 1 for index, line in enumerate(lines[1:], 2) if line == "---"), 1)
    start = 0
    indent: int | None = None  # 列表项目正文的缩进宽度。普通自然段为空。
    navigation = False
    table = False
    for number in range(first, len(lines) + 1):
        line = lines[number - 1]
        content = line.strip()
        separator = "|" in content and bool(_TABLE_SEPARATOR.fullmatch(content))
        row = "|" in content and (table or content.startswith("|") or (
            number < len(lines) and "|" in lines[number] and bool(_TABLE_SEPARATOR.fullmatch(lines[number].strip()))))
        table = row or separator
        if content == "<!-- 系统维护区开始 -->":
            navigation = True
        skip = (navigation or not content or content.startswith("<!--") or separator
                or bool(_RULE.fullmatch(content) or _HEADING.match(content)))
        if content == "<!-- 系统维护区结束 -->":
            navigation = False
        item = _LIST.match(line)
        single = row
        if start and (skip or single or item or indent is not None and len(line) - len(line.lstrip()) < indent):
            yield start, number - 1
            start = 0
            indent = None
        if skip:
            continue
        if single:
            yield number, number
        elif not start:
            start = number
            indent = item.end() if item else None
    if start:
        yield start, len(lines)


def _segments(wiki: Path, reads: list[Row]) -> list[Row]:
    pages: dict[str, list[str]] = {}  # 各页原文。仅用来校验及确定段落边界。
    delivered_lines: dict[str, set[int]] = {}  # 每页有完整回执且与版本一致的行号。
    for tool in reads:
        page = _label(tool.get("页面"))
        start, end = _positive(tool.get("实际起行")), _positive(tool.get("实际末行"))
        body = tool.get("正文")
        _require(isinstance(body, list) and all(isinstance(line, str) for line in body), "查读日志的已送达正文缺失或格式无效")
        if page not in pages:
            pages[page] = _page_lines(wiki, page)
            delivered_lines[page] = set()
        lines = pages[page]
        _require(_positive(tool.get("总行数")) == len(lines) and start <= end <= len(lines)
                 and body == lines[start - 1:end], "日志正文、行段或总行数与指定版本的 Wiki 不一致")
        if "请求起行" in tool or "请求末行" in tool:
            _require(_positive(tool.get("请求起行")) == start and _positive(tool.get("请求末行")) >= end,
                     "实际返回的正文行段超出原工具请求")
        delivered_lines[page].update(range(start, end + 1))

    segments: list[Row] = []
    for page, lines in pages.items():
        observed = delivered_lines[page]
        for first, last in _blocks(lines):
            start = 0
            for number in range(first, last + 2):
                if number <= last and number in observed:
                    start = start or number
                elif start:
                    segments.append({"页面": page, "起行": start, "末行": number - 1,
                                     "正文": "\n".join(lines[start - 1:number - 1])})
                    start = 0
    return segments


def delivered(answer: dict[str, Any], path: Path, wiki: Path) -> tuple[list[dict[str, Any]], str]:
    """返回已证实送达的正文及完整性。搜索工具只返回定位，不能补入正文。"""
    try:
        if not wiki.is_dir():
            return [], "指定版本的 Wiki 目录缺失"
        reads, status = _confirmed(answer, path, wiki)
        return _segments(wiki, reads), status
    except FileNotFoundError:
        return [], "查读日志或 Wiki 正文缺失"
    except (UnicodeError, json.JSONDecodeError, OSError):
        return [], "查读日志或 Wiki 正文无法读取"
    except (TypeError, ValueError) as error:
        return [], f"查读证据无效：{error}"
