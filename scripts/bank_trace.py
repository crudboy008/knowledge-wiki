"""独立评测的逐题查读记录。只观察执行事件，不向模型、裁判或普通日志追加内容。"""

import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.wiki.application.inquiry_port import InquiryIdentity, InquiryObserver, ObserverFactory
from backend.wiki.domain.record_privacy import public_value

_LOG = logging.getLogger(__name__)


def bank_observers(root: Path) -> ObserverFactory:
    """在受理时用单题登记核对会话与版本，只绑定一次，不靠时间猜题号。"""

    def bind(identity: InquiryIdentity) -> InquiryObserver | None:
        if identity.mode != "wiki":
            return None
        case = (root / "当前题.txt").read_text("utf-8-sig").strip()
        if not re.fullmatch(r"[A-Z]+-[0-9]{3}", case):
            raise ValueError("题号与评测格式不一致")
        journal = json.loads((root / "逐题" / f"{case}.json").read_bytes())
        if (journal["案例编号"] != case or journal["会话编号"] != identity.chat_id
                or journal["版本编号"] != identity.run_id or identity.turn_no != 1):
            raise ValueError("单题执行与评测登记不一致")
        folder = root / "问答查读"
        folder.mkdir(exist_ok=True)
        if folder.resolve() != root.resolve() / folder.name:
            raise ValueError("问答查读目录不可重定向")
        trace = _Trace(folder / f"{case}.jsonl", identity.request_id)
        trace.append("开始", {
            "案例编号": case, "版本编号": identity.run_id, "会话编号": identity.chat_id,
            "执行流编号": identity.stream_id, "会话轮次": identity.turn_no, "侧": identity.mode,
        })
        return trace

    return bind


class _Trace:
    """只累计编号与位置。执行了工具、准备发送、模型正常回包是三个不同事实。"""

    def __init__(self, path: Path, request_id: str) -> None:
        self.path = path  # 本次执行独占的逐行记录。
        self.request_id = request_id  # 与普通错误日志共用的追踪号。
        self.seq = 0  # 流内事件序号，从一开始。
        self.closed = False  # 写失败或终态后停止记录，不影响问答。
        self.pending: list[int] = []  # 上一轮工具事件序号，下一次发送时供核对。
        self.hits: set[tuple[str, int]] = set()  # 本地搜索返回的命中位置。
        self.read: set[tuple[str, int]] = set()  # 本地成功按行读取的位置。
        self.available: set[str] = set()  # 随请求传输并收齐响应的可用引证编号。
        self.batch: set[str] = set()  # 待确认回填的引证编号，至多一轮，不缓存正文。

    def append(self, kind: str, fields: dict[str, Any]) -> None:
        # 首次排他创建，旧题记录不可覆盖。之后每个事件单独关闭，异常退出仍能核对前缀。
        item = {"时间": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "事件号": self.seq + 1, "追踪号": self.request_id, "事件": kind, **fields}
        if self.path.is_symlink():
            raise ValueError("诊断文件不可重定向")
        with self.path.open("a" if self.seq else "x", encoding="utf-8") as stream:
            stream.write(json.dumps(public_value(item), ensure_ascii=False, allow_nan=False) + "\n")
        self.seq += 1

    def __call__(self, kind: str, event: dict[str, Any]) -> None:
        if self.closed:
            return
        try:
            self._observe(kind, event)
        except Exception:
            self.closed = True
            _LOG.warning("问答查读日志中断，缺少终态时不可据此推断未命中 追踪号=%s", self.request_id)

    def _observe(self, kind: str, event: dict[str, Any]) -> None:
        if kind == "工具":
            receipt = event["回执"]
            data = receipt.get("data", {}) if receipt["ok"] else {}
            args = event["参数"]
            fields = {key: event[key] for key in ("模型轮次", "序号", "工具", "调用编号", "重放", "有进展", "耗时毫秒")}
            fields.update(成功=receipt["ok"], 错误码=receipt.get("code"), 原因=receipt.get("message"))
            if event["工具"] in ("search", "list_pages") and receipt["ok"]:
                fields.update(续页=bool(args.get("cursor")), 还有下一页=bool(data.get("cursor")))
                if event["工具"] == "search":
                    hits = [{"页面": h["target"], "行号": h["start"], "总行数": h["line_count"],
                             "可读起行": h["readable_start"], "可读末行": h["readable_end"]} for h in data["hits"]]
                    fields.update(搜索词=args["query"], 命中数=len(hits), 命中=hits)
                    self.hits.update((h["页面"], h["行号"]) for h in hits)
                else:
                    fields.update(分类=args.get("category"), 目录页=[
                        {"页面": p["page_id"], "标题": p["title"], "别名": p["aliases"],
                         "分类": p["category"], "总行数": p["line_count"]} for p in data["pages"]
                    ])
            elif event["工具"] == "read_lines":
                fields.update(页面=args.get("target"), 请求起行=args.get("start"), 请求末行=args.get("end"),
                              实际起行=data.get("start"), 实际末行=data.get("end"), 总行数=data.get("line_count"),
                              裁剪原因=data.get("truncation_reason"), 正文=data.get("lines", []),
                              行段引证=[{"编号": e["citation_id"], "起行": e["start"], "末行": e["end"]}
                                    for e in data.get("evidence", [])])
                if receipt["ok"]:
                    self.read.update((args["target"], n) for n in range(data["start"], data["end"] + 1))
                    self.batch.update(e["citation_id"] for e in data["evidence"])
            self.append(kind, fields)
            self.pending.append(self.seq)
        elif kind in ("准备发送", "模型回执"):
            self.append(kind, {"模型轮次": event["模型轮次"], "本次新增工具事件": self.pending})
            if kind == "模型回执":
                self.available.update(self.batch)
                self.batch.clear()
                self.pending.clear()
        elif kind == "终态":
            cited = event["最终引用编号"]
            self.append(kind, {
                "状态": event["状态"], "错误码": event["错误码"], "最终引用编号": cited,
                "未获下一轮完整回执的工具事件": self.pending,
                "命中但未成功读取的行": [{"页面": p, "行号": n} for p, n in sorted(self.hits - self.read)],
                "已读但尚无完整回执的编号": sorted(self.batch - self.available),
                "有回执的已读未引编号": sorted(self.available.difference(cited)),
                "最终引用未匹配查读回执": sorted(set(cited) - self.available),
            })
            self.closed = True
