"""从同版发布物读取疑问最终状态，以冻结和处置记录恢复各轮范围。"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, TypedDict

from ..domain.materials import BuildError
from ..domain.page_names import markup_view
from ..domain.wiki_layout import QUESTION_READ_BODY, QUESTION_READ_ENTRY, QUESTION_READ_PAGE
from ..runtime.protocol import RuntimeFailure

if TYPE_CHECKING:
    from ..infrastructure.version_reader import VersionReader
    from .reader import PublishedPage, PublishedReading

IssueStatus = Literal["resolved", "unresolvable", "unselected", "added", "unknown", "still_open"]


class IssueItem(TypedDict):
    issue_id: str  # 版本内疑问编号，跨追加版本保持不变。
    doc_id: str  # 发现来源资料编号，无法还原时为空字符串。
    question: str  # 发布视图中的疑问原文。
    status: IssueStatus  # 当前或该轮的有效处置。
    selected: bool  # 是否在该轮确实进入集中解疑。
    reason: str | None  # 发布视图中的处置依据或未处理说明。
    needed: str | None  # 处置后仍待补齐，或登记时的待核事项。
    page_id: str | None  # 已核实存在的同版知识页编号。
    anchor: str | None  # 已核实存在于该页的 fact-... 锚名。
    citations: list[str]  # 同版疑问页已登记、可回查的处置证据编号。


class IssueRound(TypedDict):
    run_id: str  # 可直接打开的已发布版本编号。
    label: str  # 中文轮次名称。
    candidate_count: int | None  # 本轮冻结待查条数，无法还原为空。
    selected_count: int | None  # 本轮确实入选条数，无法还原为空。
    checked_count: int | None  # 入选后得出解决或材料不足结论的条数，无法还原为空。
    items: list[IssueItem]  # 仅本轮确实入选的问题快照。


class RunIssues(TypedDict):
    run_id: str  # 请求的已发布版本编号。
    rounds: list[IssueRound]  # 从早到晚，含当前轮。
    items: list[IssueItem]  # 当前版本全部疑问去重后的最新有效状态。
    warnings: list[str]  # 历史缺口的中文提示。


_MAX_ROUNDS = 64
_QUESTION_PAGE = re.compile(r"questions-(d[0-9]+)(?:-.*)?\Z")
_ID_LINE = re.compile(r"- 疑问编号：([A-Za-z0-9_-]{1,128})\s*\Z")
_DISCOVERY = re.compile(r"- 发现于(提取|核查)，资料 ([A-Za-z0-9_-]+)，")
_NEEDED = re.compile(r"- 待核事项或待补材料：(.*)\Z")
_STATUS = re.compile(r"- (已解决|当前材料不足|未处理|待复核)：(.*)\Z")
_STILL_NEEDED = re.compile(r"- 处置后仍待补齐：(.*)\Z")
_LOCATION = re.compile(r"- 处置依据定位：(.*)\Z")
_PLAIN_BACKLINK = re.compile(r"- 原处置回链：(.*)\Z")
_BASIS = re.compile(r"- 查证依据：(.*)\Z")
_LINK = re.compile(r"\[\[([A-Za-z0-9_-]{1,128})\]\]")
_ANCHOR = re.compile(r"\]\([^)\s]*#(fact-[a-f0-9]{32})\)")
_CITATION = re.compile(r"(?<!\[)\[(d[0-9]+-c[0-9]+)\](?![\](])")

_ADDED = "核查新增，留待后续构建"
_UNSELECTED = "未进入集中解疑的处理范围"


def _body_lines(markdown: str) -> list[str]:
    lines = markdown.splitlines()
    if lines and lines[0].removeprefix("\ufeff").strip() == "---":
        end = next((i for i, line in enumerate(lines[1:], 1) if line.strip() == "---"), None)
        if end is not None:
            return lines[end + 1:]
    return lines


def _details(pages: Mapping[str, PublishedPage]) -> dict[str, list[str]]:
    """按首段编号拼接派生续页，返回该题完整段落。"""
    parts: dict[str, dict[int, tuple[str, str]]] = {}
    for page in pages.values():
        if match := QUESTION_READ_PAGE.fullmatch(page.page_id):
            stem = page.page_id.rsplit("-", 1)[0]
            fragment = page.markdown.removesuffix("\n").partition("\n" + QUESTION_READ_BODY + "\n")[2]
            parts.setdefault(stem, {})[int(match[3])] = (page.page_id, fragment)
    result: dict[str, list[str]] = {}
    for stem, numbered in parts.items():
        if sorted(numbered) != list(range(1, len(numbered) + 1)):
            continue  # 续页不连续时不拼接，按缺失处理。
        result[f"{stem}-1"] = "".join(numbered[n][1] for n in sorted(numbered)).split("\n")
    return result


def _anchored_fact(page: PublishedPage, marker: str, cited: set[str]) -> bool:
    lines = _body_lines(page.markdown)
    if lines.count(marker) != 1:
        return False
    row = lines.index(marker) + 1
    return row < len(lines) and bool(cited.intersection(page.citations, _CITATION.findall(markup_view(lines[row]))))

def _parse_section(
    lines: list[str], issue_id: str, question: str, doc_hint: str,
    pages: Mapping[str, PublishedPage], allowed: frozenset[str],
) -> IssueItem:
    stage = doc_id = needed = raw = reason = still = None
    page_id = anchor = None
    citations: list[str] = []
    for line in lines:
        text = line.strip()
        if match := _DISCOVERY.match(text):
            stage, doc_id = match[1], match[2]
        elif match := _NEEDED.fullmatch(text):
            needed = match[1].strip() or None
        elif raw is None and (match := _STATUS.fullmatch(text)):
            raw, reason = match[1], match[2].strip() or None
        elif match := _STILL_NEEDED.fullmatch(text):
            still = match[1].strip() or None
        elif (match := _LOCATION.fullmatch(text)) or (match := _PLAIN_BACKLINK.fullmatch(text)):
            rest = match[1]
            links = [key for key in _LINK.findall(rest) if key in pages]
            found = _ANCHOR.search(rest)
            if found and links:
                marker = f'<a id="{found[1]}"></a>'
                # 同版页保留唯一的正式锚标，下一行也要保留该处置的登记引证。
                cited = set(_CITATION.findall(rest)) & allowed
                matches = [key for key in links if _anchored_fact(pages[key], marker, cited)]
                owner = matches[0] if len(matches) == 1 else None
                if owner is not None:
                    page_id, anchor = owner, found[1]
            if page_id is None and links:
                page_id = links[0]
            citations.extend(cid for cid in _CITATION.findall(rest) if cid in allowed)
        elif match := _BASIS.fullmatch(text):
            citations.extend(cid for cid in _CITATION.findall(match[1]) if cid in allowed)

    status: IssueStatus
    if raw == "已解决":
        status = "resolved"
    elif raw == "当前材料不足":
        status = "unresolvable"
    elif raw == "待复核":
        status = "still_open"
        page_id = anchor = None  # 原回链已失效，不提供跳转。
    elif raw == "未处理":
        if reason == _ADDED and stage == "核查":
            status = "added"
        elif reason == _UNSELECTED:
            status = "unselected"
        else:
            status = "still_open"
        page_id = anchor = None
        citations = []
    else:
        status = "unknown"
        page_id = anchor = None
        citations = []
    if status == "resolved" and page_id is None:
        anchor = None
    item: IssueItem = {
        "issue_id": issue_id, "doc_id": doc_id or doc_hint, "question": question, "status": status,
        "selected": False, "reason": reason, "needed": still or needed, "page_id": page_id,
        "anchor": anchor, "citations": list(dict.fromkeys(citations)),
    }
    return item


def _parse_version(pages_tuple: tuple[PublishedPage, ...]) -> dict[str, IssueItem]:
    pages = {page.page_id: page for page in pages_tuple}
    details = _details(pages)
    parsed: dict[str, IssueItem] = {}
    for page in pages_tuple:
        found = _QUESTION_PAGE.fullmatch(page.page_id)
        if page.category != "构建疑问" or found is None or QUESTION_READ_PAGE.fullmatch(page.page_id):
            continue
        lines = _body_lines(page.markdown)
        starts = [i for i in range(len(lines) - 1)
                  if lines[i].startswith("## ") and _ID_LINE.fullmatch(lines[i + 1].strip())]
        for index, start in enumerate(starts):
            end = starts[index + 1] if index + 1 < len(starts) else len(lines)
            section = lines[start:end]
            issue_id = _ID_LINE.fullmatch(section[1].strip())[1]  # type: ignore[index]
            if issue_id in parsed:
                continue  # 同版重复登记只计一次。
            question = section[0][3:].strip()
            allowed = frozenset(page.citations)
            entry = next((m for line in section if (m := QUESTION_READ_ENTRY.fullmatch(line.strip()))), None)
            if entry is not None:
                key = entry[1]
                body = details.get(key)
                if body is None:
                    parsed[issue_id] = {
                        "issue_id": issue_id, "doc_id": found[1], "question": question, "status": "unknown",
                        "selected": False, "reason": None, "needed": None, "page_id": None, "anchor": None,
                        "citations": [],
                    }
                    continue
                heads = [i for i, line in enumerate(body) if line.startswith("## ")]
                section = body[heads[0]:] if heads else body
                question = section[0][3:].strip() if heads else question
                prefix = key.rsplit("-", 1)[0] + "-"
                allowed = frozenset(cid for pid, item in pages.items() if pid.startswith(prefix)
                                    for cid in item.citations)
            parsed[issue_id] = _parse_section(section, issue_id, question, found[1], pages, allowed)
    return parsed


_REPORT_ITEM = re.compile(r"(已解决|当前材料不足|未处理|待复核) · ([A-Za-z0-9_-]{1,128}) · (.*)")
_REPORT_STATUS: Mapping[str, IssueStatus] = {
    "已解决": "resolved", "当前材料不足": "unresolvable", "未处理": "unknown", "待复核": "still_open",
}
_REPORT_COUNTS = re.compile(
    r"集中解疑完成时已解决 ([0-9]+) 项、材料不足 ([0-9]+) 项、未处理 ([0-9]+) 项\Z",
)
_ARCHIVE_ERRORS = (OSError, RuntimeFailure, ValueError, TypeError, KeyError, AttributeError, RecursionError)


@dataclass
class _Trace:
    frozen: frozenset[str] | None = None
    full_selection: bool = False
    selected: set[str] = field(default_factory=set)
    checked: frozenset[str] | None = None


@dataclass(frozen=True)
class _Lineage:
    report: dict[str, Any]
    base: str | None
    segments: tuple[str, ...]
    incomplete: bool


def _trace_ids(value: object) -> frozenset[str]:
    if (not isinstance(value, list) or any(not isinstance(item, str) or not item for item in value)
            or len(value) != len(set(value))):
        raise ValueError("疑问档案的编号清单不完整。")
    return frozenset(value)


def _read_trace(root: Path) -> _Trace:
    from ..infrastructure.trace_archive import _record, trace_path
    from ..runtime.knowledge_files import open_verified

    scope = _Trace()
    with open_verified(trace_path(root)) as stream:
        expected = 0
        while (row := _record(stream)) is not None:
            expected += 1
            if row.get("run_id") != root.name or row.get("seq") != expected:
                raise ValueError("疑问档案的构建或序号不符。")
            kind = row.get("kind")
            data = row["data"]
            if kind == "解疑冻结清单":
                if scope.frozen is not None:
                    raise ValueError("同一任务出现多份疑问冻结清单。")
                scope.frozen = _trace_ids(data["issue_ids"])
                scope.full_selection = "target" not in data
                scope.selected.update(_trace_ids(data.get("started_issue_ids", [])))
            elif kind == "解疑完成实核":
                groups = data["groups"]
                resolved = _trace_ids(groups["resolved"])
                insufficient = _trace_ids(groups["unresolvable"])
                still_open = _trace_ids(groups["still_open"])
                combined = resolved | insufficient | still_open
                if len(combined) != len(resolved) + len(insufficient) + len(still_open):
                    raise ValueError("同一疑问出现多个处置结论。")
                if scope.frozen is not None and combined != scope.frozen:
                    raise ValueError("疑问处置汇总与冻结清单不符。")
                scope.checked = resolved | insufficient
                scope.selected.update(scope.checked)
            elif kind == "解疑逐问提交":
                item = data["result"]
                issue_id = data["issue_id"]
                if (not isinstance(issue_id, str) or issue_id != item.get("issue_id")
                        or item.get("outcome") not in ("resolved", "unresolvable", "still_open")):
                    raise ValueError("逐问处置与疑问编号不符。")
                scope.selected.add(issue_id)
            elif (kind in ("工具回执", "通用文件核验") and data.get("agent") == "resolver"
                    and data.get("tool") == "edit"):
                result = data.get("result", {})
                issue_id = result.get("data", {}).get("pending_question") if result.get("ok") is True else None
                if isinstance(issue_id, str):
                    scope.selected.add(issue_id)
    if scope.frozen is not None and not scope.selected <= scope.frozen:
        raise ValueError("疑问选题超出冻结清单。")
    if scope.full_selection and scope.frozen is not None:
        scope.selected.update(scope.frozen)
    return scope


def _report_only_items(report: dict[str, Any], parsed: dict[str, IssueItem]) -> None:
    for line in report.get("issues", []):
        match = _REPORT_ITEM.fullmatch(line)
        if match is None or match[2] in parsed or " · " not in match[3]:
            continue
        raw, issue_id = match[1], match[2]
        question, _, reason = match[3].partition(" · ")
        if raw == "已解决":
            reason = re.sub(r" · \[\[[A-Za-z0-9_-]+\]\]\Z", "", reason)
        status = _REPORT_STATUS[raw]
        parsed[issue_id] = {
            "issue_id": issue_id, "doc_id": "", "question": question, "status": status, "selected": False,
            "reason": reason or None, "needed": None, "page_id": None, "anchor": None, "citations": [],
        }


def _lineage(reader: VersionReader, run_id: str) -> _Lineage:
    from ..infrastructure.library_repository import run_library
    from ..infrastructure.material_files import read_verified
    from ..infrastructure.resume_history import _head, resume_catalog, resume_paths

    store = reader._store
    with store.transaction() as db:
        library = run_library(db, run_id)
        registered = db.execute(
            "SELECT sha256 FROM published_files WHERE run_id=? AND relative_path='report.json'", (run_id,),
        ).fetchone()
        derived = db.execute("SELECT base_run_id,library_id FROM run_derivations WHERE run_id=?", (run_id,)).fetchone()
        catalog = resume_catalog(db)
    report = json.loads(read_verified(store.path(run_id), "report.json", registered[0])) if registered else {}
    append = report.get("append")
    report_base = append.get("base_run_id") if isinstance(append, dict) else None
    base = derived["base_run_id"] if derived is not None else report_base
    incomplete = (not registered or (derived is not None and derived["library_id"] != library)
                  or (report_base is not None and report_base != base))
    if base is not None and (incomplete or catalog.owners.get(base) != library):
        base, incomplete = None, True

    paths, invalid, _, _ = resume_paths(catalog, library_id=library)
    path = paths.get(run_id, (run_id,))
    segments = list(path[:path.index(run_id) + 1])
    incomplete |= run_id in invalid
    if any(store.get_run(prior).status not in ("failed", "cancelled", "incomplete") for prior in segments[:-1]):
        segments, incomplete = [run_id], True
    # 早期提取续接只登记在已确认的构建请求首行。只核对当前祖先链，不扫描其他库或失败任务。
    seen = set(segments)
    while not incomplete and len(seen) < _MAX_ROUNDS:
        try:
            request = _head(store.path(segments[0]), limit=256 * 1024)
        except _ARCHIVE_ERRORS:
            break
        prior = request.get("resume_run_id")
        if prior is None:
            break
        if (request.get("confirmed") is not True or request.get("resume_stage") is not None
                or not isinstance(prior, str) or prior in seen or catalog.owners.get(prior) != library
                or prior in invalid or prior in paths
                or store.get_run(prior).status not in ("failed", "cancelled", "incomplete")):
            incomplete = True
            break
        segments.insert(0, prior)
        seen.add(prior)
    return _Lineage(report, base, tuple(segments), incomplete)


def _collect_scope(
    reader: VersionReader, version: str, lineage: _Lineage, parsed: dict[str, IssueItem],
) -> tuple[IssueRound, bool]:
    frozen: frozenset[str] | None = None
    selected: set[str] = set()
    confirmed: frozenset[str] | None = None
    complete_selection = False
    scope_uncertain = lineage.incomplete
    for segment in lineage.segments:
        try:
            trace = _read_trace(reader._store.path(segment))
        except FileNotFoundError:
            # 一个发布段可能全量复用前驱的处置且没有自己的档案。
            scope_uncertain |= segment != version
            continue
        except _ARCHIVE_ERRORS:
            scope_uncertain = True
            continue
        if trace.frozen is not None:
            scope_uncertain |= frozen is not None and frozen != trace.frozen
            frozen = trace.frozen
        selected.update(trace.selected)
        complete_selection |= trace.full_selection or trace.checked is not None
        if trace.checked is not None:
            confirmed = trace.checked

    outside_scope = frozen is not None and not selected <= frozen
    selection_uncertain = scope_uncertain or outside_scope or bool(selected - parsed.keys())
    if frozen is not None:
        selected.intersection_update(frozen)
    selected.intersection_update(parsed)
    candidate_count = len(frozen) if frozen is not None and not scope_uncertain else None
    checked_count = len(confirmed) if confirmed is not None and not scope_uncertain else None
    for line in reversed(lineage.report.get("checks", [])):
        if audited := _REPORT_COUNTS.fullmatch(line):
            count = int(audited[1]) + int(audited[2])
            checked_count = count if checked_count is None or checked_count == count else None
            if candidate_count is not None and candidate_count != count + int(audited[3]):
                candidate_count = None
                selection_uncertain = True
            break
    if candidate_count == 0 and not selection_uncertain:
        checked_count = 0
        complete_selection = True
    if checked_count is not None and checked_count > len(selected):
        selection_uncertain = True
    selected_count = len(selected) if complete_selection and not selection_uncertain else None
    for key, item in parsed.items():
        item["selected"] = key in selected
        if item["selected"] and item["status"] in ("added", "unselected"):
            item["status"] = "still_open"
            item["reason"] = "已进入集中解疑，尚无处置结论。"
        elif item["status"] == "added" and frozen is not None and key in frozen and selected_count is not None:
            item["status"] = "unselected"
            item["reason"] = _UNSELECTED
    return {
        "run_id": version, "label": "", "candidate_count": candidate_count,
        "selected_count": selected_count, "checked_count": checked_count,
        "items": [item for item in parsed.values() if item["selected"]],
    }, any(count is None for count in (candidate_count, selected_count, checked_count))


def read_issues(reader: PublishedReading, run_id: str) -> RunIssues:
    from ..infrastructure.version_reader import VersionReader

    warnings: list[str] = []
    rounds: list[IssueRound] = []
    current = _parse_version(reader.read_pages(run_id))  # 现行发布校验失败时沿用读取接口错误。
    version = run_id
    parsed = current
    seen: set[str] = set()
    while version not in seen and len(seen) < _MAX_ROUNDS:
        seen.add(version)
        if isinstance(reader, VersionReader):
            try:
                lineage = _lineage(reader, version)
            except _ARCHIVE_ERRORS:
                lineage = _Lineage({}, None, (), True)
            _report_only_items(lineage.report, parsed)
            round_, incomplete = _collect_scope(reader, version, lineage, parsed)
        else:
            lineage = _Lineage({}, None, (), True)
            round_ = {
                "run_id": version, "label": "", "candidate_count": None, "selected_count": None,
                "checked_count": None, "items": [],
            }
            incomplete = True
        rounds.append(round_)
        if incomplete:
            warnings.append("部分轮次的冻结、入选或处置记录缺失，未核实的计数显示为未知。")
        if lineage.base is None:
            break
        version = lineage.base
        try:
            base_items = _parse_version(reader.read_pages(version))
        except (BuildError, *_ARCHIVE_ERRORS):
            warnings.append("更早的已发布版本不可读取，历史轮次可能不完整。")
            break
        for key in parsed.keys() & base_items.keys():
            if parsed[key]["status"] == "added":
                parsed[key]["status"] = "still_open"
                parsed[key]["reason"] = "继承自基版，仍待查证。"
        parsed = base_items
    else:
        warnings.append("版本继承链无法完整核对，历史轮次可能不完整。")
    rounds.reverse()
    for number, round_ in enumerate(rounds, 1):
        suffix = "（当前版本）" if round_["run_id"] == run_id else ""
        round_["label"] = f"第 {number} 轮{suffix}"
    if any(value["status"] == "unknown" for value in current.values()):
        warnings.append("部分疑问的最终处置缺失，状态显示为未知。")
    return {
        "run_id": run_id, "rounds": rounds, "items": [value for value in current.values()],
        "warnings": list(dict.fromkeys(warnings)),
    }
