"""独立评测的逐题查读记录。只观察执行事件，不向模型、裁判或普通日志追加内容。"""

import json
import logging
import re
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from backend.wiki.application.inquiry_port import InquiryIdentity, InquiryObserver, ObserverFactory
from backend.wiki.domain.record_privacy import public_value
from scripts.bank_pack import safe_name as _case

_LOG = logging.getLogger(__name__)
Row = dict[str, Any]


def _number(value: object) -> int:
    if type(value) is not int or value < 1:
        raise ValueError("题次或会话轮次必须是正整数")
    return value


def _stream(value: object) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", value):
        raise ValueError("执行流编号无效")
    return value


def _label(value: object) -> str:
    if not isinstance(value, str) or not value.strip():
        raise ValueError("缺少批次、版本或会话编号")
    return value


def _inside(root: Path, *parts: str) -> Path:
    path = root.joinpath(*parts)
    if path.resolve() != root.resolve().joinpath(*parts):
        raise ValueError("评测记录路径不可重定向")
    return path


def _trace_path(root: Path, case: str, attempt: int, side: str, stream: str) -> Path:
    return _inside(root, "问答查读", case, str(attempt), side, f"{stream}.jsonl")


def map_source_ranges(entry: Row, sources: Row) -> list[Row]:
    """把标准行映射到真实原文行，跨原文缺口时返回多个区间。"""
    source = sources[entry["资料编号"]]
    if isinstance(source, str):
        source = {"制度编号": source}
    lines = source.get("标准行到原文的行列映射")
    start, end = entry["中文起行"], entry["中文末行"]
    if type(start) is not int or type(end) is not int or not 1 <= start <= end:
        raise ValueError("中文行段错误")
    ranges: list[tuple[int, int]] = []
    if not lines:
        ranges.append((start, end))
    else:
        for index in range(start - 1, end):
            line = lines[index][0]
            if type(line) is not int or line < 1 or ranges and line < ranges[-1][1]:
                raise ValueError("原文行号或顺序无效")
            if ranges and line <= ranges[-1][1] + 1:
                ranges[-1] = (ranges[-1][0], line)
            else:
                ranges.append((line, line))
    result: list[Row] = []
    for first, last in ranges:
        if last > source.get("原文行数", last):
            raise ValueError("原文行号越界")
        result.append({"document": source["制度编号"], "version": source.get("版本"),
                       "start": first, "end": last})
    return result


def _delivered_locations(citations: list[Row]) -> list[Row]:
    return [{"编号": item["cid"], "资料编号": item["doc_id"],
             "中文起行": item["zh"]["start"], "中文末行": item["zh"]["end"]} for item in citations]


def _attach_answer(target: Row, side: str, sources: Row) -> None:
    receipt = target.get("answer")
    if not isinstance(receipt, dict):
        return
    stream = _stream(receipt.get("stream_id"))
    if receipt.get("mode") != side or target.get("stream_id", stream) != stream:
        raise ValueError("回答回执与题次执行流或侧别不一致")
    if receipt.get("status") not in ("done", "failed", "stopped"):
        raise ValueError("只接受已经终止的应用回答回执")
    raw_citations = receipt.get("citations")
    if not isinstance(raw_citations, list) or any(not isinstance(item, dict) for item in raw_citations):
        raise ValueError("交付回执引文格式无效")
    target["stream_id"] = stream
    target["answer"] = receipt.get("answer")
    citations: list[Row] = []
    for item in raw_citations:
        try:
            ranges = map_source_ranges(_delivered_locations([item])[0], sources)
            citations.extend({"cid": item["cid"], **location, "excerpt": item["zh"].get("excerpt")}
                             for location in ranges)
        except (KeyError, IndexError, TypeError, ValueError):
            citations.append({"cid": item.get("cid"), "document": None, "mapping": "交付引文的原文位置无法映射"})
    target["citations"] = citations


def bank_observers(root: Path) -> ObserverFactory:
    """旧单题入口兼容。显式登记题次后，每条独立执行流各写一个文件。"""

    def bind(identity: InquiryIdentity) -> InquiryObserver | None:
        try:
            pointer = _inside(root, "当前题.txt").read_text("utf-8-sig").strip().splitlines()
        except FileNotFoundError:
            return None
        if len(pointer) not in (1, 2):
            raise ValueError("当前题登记必须包含题号，可另起一行填写重复序号")
        case = _case(pointer[0].strip())
        attempt = None
        if len(pointer) == 1:
            if identity.mode != "wiki":
                return None
            journal_path = _inside(root, "逐题", f"{case}.json")
            path = _inside(root, "问答查读", f"{case}.jsonl")
        else:
            index = pointer[1].strip()
            if not re.fullmatch(r"[1-9][0-9]{0,8}", index):
                raise ValueError("当前题的重复序号无效")
            attempt = int(index)
            journal_path = _inside(root, "逐题", case, f"{attempt}.json")
        journal = json.loads(journal_path.read_bytes())
        subject = journal if identity.mode == "wiki" else journal.get("原文对照")
        if identity.mode == "raw" and not isinstance(subject, dict):
            return None
        stream = _stream(identity.stream_id)
        if (journal["案例编号"] != case or journal["会话编号"] != identity.chat_id
                or journal["版本编号"] != identity.run_id
                or _number(journal.get("轮次", 1)) != identity.turn_no
                or subject.get("执行流编号", stream) != stream):
            raise ValueError("执行流与评测登记不一致")
        header = {"案例编号": case, "版本编号": identity.run_id, "会话编号": identity.chat_id,
                  "执行流编号": stream, "会话轮次": identity.turn_no, "侧": identity.mode}
        binding: Row = {}
        if attempt is not None:
            if _number(journal["重复序号"]) != attempt:
                raise ValueError("执行流与评测题次登记不一致")
            path = _trace_path(root, case, attempt, identity.mode, stream)
            binding = {**header, "日志格式": 2, "批次编号": _label(journal["批次编号"]), "重复序号": attempt}
        path.parent.mkdir(parents=True, exist_ok=True)
        trace = _Trace(path, identity.request_id, binding)
        trace.append("开始", header)
        return trace

    return bind


def _read_trace(path: Path, expected: Row, legacy: bool) -> tuple[list[Row], str]:
    """核对日志凭据与连续前缀，截断保留已观察段供审阅。"""
    rows: list[Row] = []
    tools: set[tuple[int, int]] = set()  # 本流已观察到的模型轮次与工具项序号。
    with path.open("rb") as stream:
        for sequence, raw in enumerate(stream, 1):
            try:
                row = json.loads(raw)
            except (UnicodeDecodeError, ValueError):
                break
            if not isinstance(row, dict) or not raw.endswith(b"\n"):
                break
            if sequence == 1 and row.get("事件") != "开始":
                break
            if (sequence == 1 or not legacy) and any(
                type(row.get(key)) is not type(value) or row.get(key) != value for key, value in expected.items()
            ):
                raise ValueError("查读日志与评测批次、题次、版本、会话、侧别或执行流不一致")
            if (type(row.get("事件号")) is not int or row["事件号"] != sequence
                    or not isinstance(row.get("追踪号"), str) or not row["追踪号"].strip()
                    or rows and (row["追踪号"] != rows[0]["追踪号"]
                                 or row.get("事件") == "开始" or rows[-1]["事件"] == "终态")
                    or row.get("事件") not in ("开始", "工具", "准备发送", "模型回执", "模型请求未完成", "终态")):
                break
            if not legacy:
                if row["事件"] == "工具":
                    try:
                        position = (_number(row["模型轮次"]), _number(row["序号"]))
                    except (KeyError, ValueError):
                        break
                    if position in tools:
                        break
                    tools.add(position)
                elif row["事件"] in ("准备发送", "模型回执", "模型请求未完成"):
                    try:
                        references = [(_number(item["模型轮次"]), _number(item["序号"])) for item in row["工具关联"]]
                    except (KeyError, TypeError, ValueError):
                        break
                    if any(position not in tools for position in references):
                        break
            rows.append(row)
        else:
            if rows and rows[-1].get("事件") == "终态" and rows[-1].get("状态") in ("done", "failed", "stopped"):
                return rows, "complete"
    return rows, "partial"


def attach_traces(payload: Row, root: Path) -> Row:
    """按显式登记的流回填报告数据，保留知识侧与原文侧各自的查读记录。"""
    result = deepcopy(payload)
    seen: set[str] = set()
    for question in result["questions"]:
        case = _case(question["id"])
        for attempt in question["attempts"]:
            number = _number(attempt["number"])
            for side, target in (("wiki", attempt), ("raw", attempt.get("raw_comparison"))):
                if target is None:
                    continue
                _attach_answer(target, side, result.get("source_map", {}))
                stream = target.get("stream_id")
                if stream is None:
                    target.update(trace=[], trace_status="unavailable")
                    continue
                stream = _stream(stream)
                if stream in seen:
                    raise ValueError("同一执行流被重复登记为多个题次或两侧")
                seen.add(stream)
                chat, turn = _label(attempt.get("chat_id")), _number(attempt.get("turn_no", 1))
                if target.get("chat_id", chat) != chat or target.get("turn_no", turn) != turn:
                    raise ValueError("同一题次的对照侧须绑定知识侧会话和轮次")
                expected = {"案例编号": case, "版本编号": _label(result["run_id"]), "会话编号": chat,
                            "执行流编号": stream, "会话轮次": turn, "侧": side}
                path = _trace_path(root, case, number, side, stream)
                legacy = not path.is_file() and number == 1 and side == "wiki"
                if legacy:
                    path = _inside(root, "问答查读", f"{case}.jsonl")
                else:
                    expected.update({"日志格式": 2, "批次编号": _label(result["batch_id"]), "重复序号": number})
                try:
                    trace, status = _read_trace(path, expected, legacy)
                except FileNotFoundError:
                    trace, status = [], "unavailable"
                target.update(trace=trace, trace_status=status)
    return result


class _Trace:
    """只累计编号与位置。执行了工具、准备发送、模型正常回包是三个不同事实。"""

    def __init__(self, path: Path, request_id: str, binding: Row) -> None:
        self.path = path  # 本次执行独占的逐行记录。
        self.request_id = request_id  # 与普通错误日志共用的追踪号。
        self.binding = binding  # 新版日志逐行备份绑定键，避免不同执行的事件误拼。
        self.seq = 0  # 流内事件序号，从一开始。
        self.closed = False  # 写失败或终态后停止记录，不影响问答。
        self.pending: list[int] = []  # 上一轮工具事件序号，下一次发送时供核对。
        self.hits: set[tuple[str, int]] = set()  # 本地搜索返回的命中位置。
        self.read: set[tuple[str, int]] = set()  # 本地成功按行读取的位置。
        self.available: set[str] = set()  # 随请求传输并收齐响应的可用引证编号。
        self.batch: set[str] = set()  # 待确认回填的引证编号，至多一轮，不缓存正文。

    def append(self, kind: str, fields: dict[str, Any]) -> None:
        # 首次排他创建，旧题记录不可覆盖。之后每个事件单独关闭，异常退出仍能核对前缀。
        item = {**fields, **self.binding, "时间": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
                "事件号": self.seq + 1, "追踪号": self.request_id, "事件": kind}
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
            if receipt["ok"]:
                fields.update({key: event[key] for key in ("命中证据", "原文定位", "实际原文区间") if key in event})
            if event["工具"] == "search" and "query" in args:
                if args.get("directory"):
                    fields["指定目录"] = args["directory"]
                fields.update(搜索词=args["query"], 指定文件=args.get("target"), 范围=args.get("scope"),
                              续页=bool(args.get("cursor")))
            if event["工具"] in ("list_pages", "list_docs") and args.get("pattern"):
                fields["文件通配式"] = args["pattern"]
            if event["工具"] in ("search", "list_pages") and receipt["ok"]:
                fields.update(续页=bool(args.get("cursor")), 还有下一页=bool(data.get("cursor")))
                if event["工具"] == "search":
                    hits = [{"页面": h["target"], "行号": h["start"], "末行": h["end"], "总行数": h["line_count"],
                             "可读起行": h["readable_start"], "可读末行": h["readable_end"]} for h in data["hits"]]
                    fields.update(命中数=len(hits), 命中=hits)
                    self.hits.update((h["页面"], line) for h in hits for line in range(h["行号"], h["末行"] + 1))
                else:
                    fields.update(分类=args.get("category"), 目录页=[
                        {"页面": p["page_id"], "标题": p["title"], "别名": p["aliases"],
                         "分类": p["category"], "总行数": p["line_count"]} for p in data["pages"]
                    ])
            elif event["工具"] == "list_docs" and receipt["ok"]:
                fields.update(续页=bool(args.get("cursor")), 还有下一页=bool(data.get("cursor")),
                              资料目录=data["docs"])
            elif event["工具"] == "read_lines":
                fields.update(范围=args.get("scope"), 页面=args.get("target"), 请求起行=args.get("start"), 请求末行=args.get("end"),
                              实际起行=data.get("start"), 实际末行=data.get("end"), 总行数=data.get("line_count"),
                              裁剪原因=data.get("truncation_reason"), 正文=data.get("lines", []),
                              行段引证=[{"编号": e["citation_id"], "起行": e["start"], "末行": e["end"]}
                                    for e in data.get("evidence", [])])
                if receipt["ok"]:
                    self.read.update((args["target"], n) for n in range(data["start"], data["end"] + 1))
                    self.batch.update(e["citation_id"] for e in data["evidence"])
            self.append(kind, fields)
            self.pending.append(self.seq)
        elif kind in ("准备发送", "模型回执", "模型请求未完成"):
            # 只有完整回包才能确认本批回填。失败时保留待确认事件。
            keys = ("模型轮次", "工具关联", "输入词元", "输出词元", "耗时毫秒")
            self.append(kind, {**{key: event[key] for key in keys if key in event}, "本次新增工具事件": self.pending})
            if kind == "模型回执":
                self.available.update(self.batch)
                self.batch.clear()
                self.pending.clear()
        elif kind == "终态":
            cited = event["最终引用编号"]
            self.append(kind, {
                **{key: event[key] for key in ("耗时毫秒", "词元", "错误说明") if key in event},
                **({"最终引用定位": _delivered_locations(event["引文"])} if "引文" in event else {}),
                "状态": event["状态"], "错误码": event["错误码"], "最终引用编号": cited,
                "未获下一轮完整回执的工具事件": self.pending,
                "命中但未成功读取的行": [{"页面": p, "行号": n} for p, n in sorted(self.hits - self.read)],
                "已读但尚无完整回执的编号": sorted(self.batch - self.available),
                "有回执的已读未引编号": sorted(self.available.difference(cited)),
                "最终引用未匹配查读回执": sorted(set(cited) - self.available),
            })
            self.closed = True
