"""临时问答检索过程所用的纯文本投影，与独立评测共用已脱敏的结构化事件。"""

import asyncio
import logging
import re
from typing import Any, cast

from ..domain.record_privacy import public_value
from .inquiry_port import InquiryObserver, RetrievalEvent

_LOG = logging.getLogger(__name__)
_PRIVATE_URL = re.compile(
    r"(?i)[a-z][a-z0-9+.-]{1,20}://[^\s<>\x22\x27]*"
    r"(?:@|[?#&](?:[^&#=\s]*(?:token|auth|key|secret|password|signature|credential|code)[^&#=\s]*)=)"
    r"[^\s<>\x22\x27]*"
)
_TOOL_TITLES = {
    "search": "关键词搜索", "read_lines": "读取授权行段",
    "list_pages": "列出知识页面", "list_docs": "列出原文资料",
}


def _without_auth_url(value: object) -> object:
    if isinstance(value, dict):
        return {key: _without_auth_url(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_without_auth_url(item) for item in value]
    if isinstance(value, str):
        return _PRIVATE_URL.sub("【已排除认证地址】", value)
    return value


def observe_inquiry(observer: InquiryObserver, kind: str, data: dict[str, object]) -> bool:
    try:
        observer(kind, cast(dict[str, object], public_value(_without_auth_url(data))))
    except (Exception, asyncio.CancelledError):
        _LOG.warning("问答观察事件未记录 事件=%s", kind)
        return False
    return True


def _references(items: list[dict[str, Any]]) -> str:
    if not items:
        return "本轮无新回填的工具结果。"
    return "关联工具：" + "、".join(
        f"第 {item['模型轮次']} 轮第 {item['序号']} 项"
        + (f"（{item['调用编号']}）" if item.get("调用编号") else "")
        for item in items
    )


def _source_detail(item: dict[str, Any]) -> str:
    detail = f"{item['编号']}，资料 {item['资料编号']} 中文第 {item['中文起行']}–{item['中文末行']} 行"
    if item.get("原文起行") is not None:
        detail += f"，英文原文第 {item['原文起行']}–{item['原文末行']} 行"
    return detail


def _search_scope(args: dict[str, Any]) -> str:
    if args.get("directory"):
        side = "原文" if args["scope"] == "raw" else "知识"
        return f"{side}目录 {args['directory']}"
    if args["scope"] == "raw":
        return f"原文资料 {target}" if (target := args.get("target")) else "原文资料"
    if target := args.get("target"):
        return f"知识页面 {target}"
    return "本版知识库"


def _tool_detail(name: str, args: dict[str, Any], output: dict[str, Any], observation: dict[str, Any]) -> list[str]:
    if name == "search":
        hits = output["hits"]
        files = output.get("view") == "files"
        label = "份匹配文件" if files else "条命中"
        position = "首次命中第" if files else "第"
        return [
            f"搜索词：{args['query']}。范围：{_search_scope(args)}。{'续页' if args.get('cursor') else '首查'}。",
            f"本次返回 {len(hits)} {label}。{'还有下一页。' if output.get('cursor') else '查询结束。'}",
            *(f"{hit['target']}（{hit.get('file_name', '文件名未报告')}）{position} {hit['start']} 行，"
              f"可读范围 {hit['readable_start']}–{hit['readable_end']} 行"
              for hit in hits),
            *(f"{hit['资源编号']} 第 {hit['命中起行']} 行的已登记定位：{_source_detail(item)}"
              for hit in observation.get("命中证据", []) for item in hit["证据"]),
        ]
    if name == "read_lines":
        start, end = output["start"], output["end"]
        evidence = output.get("evidence", [])
        return [
            f"{args['target']}，请求第 {args['start']}–{args['end']} 行，实际返回第 {start}–{end} 行。",
            *(["已读取至文件末尾。"] if output.get("truncation_reason") == "file_end" else []),
            *(f"{line_no} │ {line}" for line_no, line in enumerate(output["lines"], start)),
            *(f"证据 {item['citation_id']} 位于本文件第 {item['start']}–{item['end']} 行。" for item in evidence),
            *([] if evidence else ["本次读取未返回可用证据编号。"]),
            *(f"来源定位：{_source_detail(item)}" for item in observation.get("原文定位", [])),
        ]
    items = output.get("pages", output.get("docs", []))
    header = [
        f"{'续页' if args.get('cursor') else '首查'}。分类：{args.get('category') or '全部'}。返回 {len(items)} 项。"
        + ("还有下一页。" if output.get("cursor") else "目录查询结束。"),
    ]
    if args.get("pattern"):
        header.append(f"文件通配式为 {args['pattern']}。")
    if name == "list_pages":
        return [*header, *(f"{page['page_id']}　{page['title']}（{page['category']}），共 {page['line_count']} 行。"
                           + (f"用途 {page['description']}" if page.get("description") else "")
                           for page in items)]
    details: list[str] = []
    for document in items:
        details.append(f"{document['doc_id']}（{document.get('file_name', '文件名未报告')}），共 {document['line_count']} 行。")
        for fragment in document["fragments"]:
            extra = "、".join(f"{span['start']}–{span['end']}" for span in fragment.get("context", []))
            details.append(f"{fragment['fragment_id']} 第 {fragment['start']}–{fragment['end']} 行。"
                           + (f"辅助行段：{extra}。" if extra else ""))
    return [*header, *details]


class InquiryCapture:
    """按单条执行流累计临时展示和模型回执元数据。"""

    def __init__(self) -> None:
        self.events: list[RetrievalEvent] = []  # 有序展示，仅保存观察投影。
        self._usage: dict[int, int | None] = {}  # 已发送轮次及可得词元，未获完整回执时为空。
        self.incomplete = False  # 投影失败时保留已有事件，并在终态标出明细不全。

    @property
    def tokens(self) -> int | None:
        if not self._usage or any(value is None for value in self._usage.values()):
            return None
        return sum(value for value in self._usage.values() if value is not None)

    def record(self, kind: str, payload: dict[str, object]) -> None:
        data = cast(dict[str, Any], payload)
        if kind not in ("工具", "准备发送", "模型回执", "模型请求未完成"):
            return
        number = data["模型轮次"]
        if kind == "工具":
            name, receipt = data["工具"], data["回执"]
            title = _TOOL_TITLES.get(name, "工具请求被拒绝")
            lines = [f"模型第 {number} 轮，第 {data['序号']} 项。耗时 {data['耗时毫秒']} 毫秒。"]
            if data["重放"]:
                lines.append("重放已有回执。")
            if receipt["ok"]:
                lines.extend(_tool_detail(name, data["参数"], receipt["data"], data))
            else:
                lines.append(f"失败（{receipt['code']}）：{receipt['message']}")
                arguments = data["参数"]
                if name == "search" and "query" in arguments:
                    lines.append(f"搜索词：{arguments['query']}。范围：{_search_scope(arguments)}。续页。")
                elif name == "read_lines" and arguments:
                    lines.append(f"资源 {arguments['target']}，请求第 {arguments['start']}–{arguments['end']} 行。")
                elif arguments:
                    lines.append(f"目录分类：{arguments.get('category') or '全部'}。续页。")
            record: RetrievalEvent = {"title": title, "detail": "\n".join(lines)}
            if data["调用编号"]:
                record["call_id"] = data["调用编号"]
        else:
            parts = [f"模型第 {number} 轮。{_references(data.get('工具关联', []))}"]
            if kind == "准备发送":
                self._usage[number] = None
            else:
                incoming, outgoing = data.get("输入词元"), data.get("输出词元")
                self._usage[number] = None if incoming is None or outgoing is None else incoming + outgoing
                parts.append(f"等待 {data['耗时毫秒']} 毫秒。")
                parts.append(f"输入词元：{incoming if incoming is not None else '未知'}。"
                             f"输出词元：{outgoing if outgoing is not None else '未知'}。")
                if kind == "模型请求未完成":
                    parts.append("未收到可执行的完整模型回执。")
            record = {"title": "发送模型请求" if kind == "准备发送" else kind, "detail": "\n".join(parts)}
        self.events.append(record)

    def terminal(self, status: str, reason: str | None, citation_count: int = 0) -> list[RetrievalEvent] | None:
        if status == "done" and not self.events and not self.incomplete:
            return None
        title, detail = {
            "done": ("回答已交付", f"最终可见引文 {citation_count} 条，按回答中的引用顺序展示。"),
            "failed": ("问答失败", str(public_value(_without_auth_url(reason))) if reason else "本侧未能交付回答。"),
            "stopped": ("问答已停止", "保留停止前实际发生的查读及模型回执。"),
        }[status]
        events = [*self.events]
        if self.incomplete:
            events.append({"title": "检索过程记录不完整", "detail": "部分事件未能保存。获准查读和回答继续执行。"})
        events.append({"title": title, "detail": detail})
        return events
