"""用已发布库的来源行映射，逐题核对三项指标的离线模拟结果。"""

from __future__ import annotations

import argparse
import csv
import json
from collections import Counter, defaultdict
from contextlib import closing
from dataclasses import dataclass
from pathlib import Path
from tempfile import TemporaryDirectory

from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from scripts.bank_eval import copy_published
from scripts.bank_metrics import Row, compute
from scripts.bank_pack import load_pack
from scripts.bank_run import EvaluationPaused, _document_rows, _inputs, _source_map


STAGES = {"search": "模拟搜索召回率", "read": "模拟阅读覆盖率", "cite": "模拟引用覆盖率"}
COLUMNS = ("题号", "判定", "原因", "必要证据组数", "发布页未覆盖组", "必要证据组与原文行段", "场景", *STAGES.values())
UNMAPPED = "合成缺失资料编号"
INCOMPLETE = "本环节数据或原文映射不完整"


@dataclass(frozen=True)
class Location:
    document: str  # 评测包的制度编号。
    version: str | None  # 已发布正文表头的版本，缺失时为空。
    first: int  # 原文起行，从一开始，含空行。
    last: int  # 原文末行，含末行。
    local_id: str  # 发布库的资料编号。
    standard_first: int  # 标准文本起行。
    standard_last: int  # 标准文本末行，含末行。

    def position(self, cid: str) -> Row:
        return {"编号": cid, "资料编号": self.local_id, "中文起行": self.standard_first, "中文末行": self.standard_last}

    def citation(self, cid: str) -> Row:
        return {"cid": cid, "document": self.document, "version": self.version, "start": self.first, "end": self.last}


@dataclass(frozen=True)
class SourceIndex:
    local_id: str  # 发布库资料编号。
    version: str | None  # 正文版本。
    standard: dict[int, tuple[int, int]]  # 原文行到标准文本区间，可包含同一原文行拆出的多行。


@dataclass(frozen=True)
class Scenario:
    name: str  # 输出中显示的模拟场景名。
    search: list[Location] | None  # 空列表表示成功空搜，空值表示未搜索。
    read: list[Location]  # 人工设定实际返回的范围。
    cite: list[Location]  # 人工设定最终交付的范围。
    missing_search_mapping: bool = False  # 模拟丢失搜索来源映射。


def _index_sources(sources: Row) -> dict[str, SourceIndex]:
    index: dict[str, SourceIndex] = {}
    for local_id, source in sources.items():
        number = source["制度编号"]
        if number in index or local_id == UNMAPPED:
            raise ValueError(f"发布库资料编号重复或占用合成标记：{number}")
        origins = source["标准行到原文的行列映射"]
        standard: dict[int, tuple[int, int]] = {}
        original_lines = (row[0] for row in origins) if origins else range(1, source["原文行数"] + 1)
        for line, original in enumerate(original_lines, 1):
            first, _ = standard.get(original, (line, line))
            standard[original] = (first, line)
        index[number] = SourceIndex(local_id, source["版本"], standard)
    return index


def _published_lines(store: KnowledgeStore, version: str, sources: Row) -> dict[str, set[int]]:
    """仅统计发布页确有引文的原文行，不将可定位的所有正文当成已被知识页覆盖。"""
    pages = json.loads((store.path(version) / "pages.json").read_bytes())["pages"]
    referenced = {item["cid"] for page in pages for item in page["evidence"]}
    with store.transaction() as conn:
        citations = {cid: (doc, start, end) for cid, doc, start, end in conn.execute(
            "SELECT cid, doc_id, line_start, line_end FROM citations WHERE run_id=?", (version,)
        )}
    if referenced - citations.keys():
        raise ValueError("发布页引文编号未登记，不能核验原文覆盖")
    lines: dict[str, set[int]] = defaultdict(set)
    for cid in referenced:
        doc, start, end = citations[cid]
        source = sources[doc]
        origins = source["标准行到原文的行列映射"]
        if not 1 <= start <= end <= (len(origins) or source["原文行数"]):
            raise ValueError(f"发布页引文 {cid} 超出登记行数")
        lines[source["制度编号"]].update(origins[i - 1][0] if origins else i for i in range(start, end + 1))
    return lines


def _span_text(source: Row) -> str:
    first, last = source["start"], source["end"]
    lines = str(first) if first == last else f"{first}–{last}"
    return f"{source['document']}（版本 {source['version'] or '不限'}，原文第 {lines} 行）"


def _validate_groups(score: Row) -> tuple[list[Row], str]:
    groups = score.get("必要证据组")
    if not isinstance(groups, list):
        raise ValueError("评分包缺少有效的必要证据组数组")
    reason = score.get("待复核原因", "")
    if not isinstance(reason, str) or bool(groups) == bool(reason.strip()):
        raise ValueError("必要证据组与待复核原因需且仅需提供一项")
    ids: set[str] = set()
    for group in groups:
        if (not isinstance(group, dict) or not isinstance(group.get("id"), str) or not group["id"].strip()
                or not isinstance(group.get("label"), str) or not group["label"].strip()
                or not isinstance(group.get("sources"), list) or not group["sources"]):
            raise ValueError("必要证据组缺少编号、说明或候选来源")
        if group["id"] in ids:
            raise ValueError(f"必要证据组编号重复：{group['id']}")
        ids.add(group["id"])
        for source in group["sources"]:
            if (not isinstance(source, dict) or not isinstance(source.get("document"), str)
                    or not source["document"].strip() or "version" not in source
                    or (source["version"] is not None and
                        (not isinstance(source["version"], str) or not source["version"].strip()))
                    or type(source.get("start")) is not int or type(source.get("end")) is not int
                    or not 1 <= source["start"] <= source["end"]):
                raise ValueError(f"证据组 {group['id']} 的制度、版本或原文行段无效")
    return groups, reason.strip()


def _resolve(source: Row, index: dict[str, SourceIndex]) -> Location:
    document, version, first, last = (source[key] for key in ("document", "version", "start", "end"))
    actual = index.get(document)
    if actual is None:
        raise ValueError(f"{_span_text(source)}在该发布库中无对应制度")
    if version is not None and actual.version != version:
        raise ValueError(f"{_span_text(source)}与发布版本 {actual.version or '未登记'} 不符")
    for line in range(first, last + 1):
        if line not in actual.standard:
            raise ValueError(f"{_span_text(source)}缺少第 {line} 行的发布库标准行映射")
    return Location(document, actual.version, first, last, actual.local_id,
                    actual.standard[first][0], actual.standard[last][1])


def _scenarios(alternatives: list[list[Location]], index: dict[str, SourceIndex]) -> list[Scenario]:
    all_first = [sources[0] for sources in alternatives]
    all_last = [sources[-1] for sources in alternatives]
    first = all_first[:1]
    scenarios = [
        Scenario("全命中", all_first, all_first, all_first),
        Scenario("成功空搜及无阅读引用", [], [], []),
        Scenario("分环节混合命中", first, all_first, all_last[1:]),
        Scenario("全部搜读且仅引用首组首条", all_first, all_first, first),
        Scenario("直接阅读未搜索", None, all_first, all_first),
        Scenario("重复命中同组", first * 2, first * 2, first * 2),
        Scenario("仅搜索映射缺失", first, all_first, all_first, missing_search_mapping=True),
    ]
    for i, sources in enumerate(alternatives, 1):
        for j, source in enumerate(sources, 1):
            # 独立使用每一个候选，也能检验同一区间同时满足多组的情况。
            scenarios.append(Scenario(f"第 {i} 组第 {j} 个来源单独命中", [source], [source], [source]))
    first_range = all_first[0]
    first_source = index[first_range.document]
    needed_lines = {
        line for group in alternatives for source in group if source.document == first_range.document
        for line in range(source.first, source.last + 1)
    }
    distractor = next((line for line in first_source.standard if line not in needed_lines), None)
    if distractor is not None:
        wrong = _resolve({**first_range.citation(""), "start": distractor, "end": distractor}, index)
        scenarios.append(Scenario("同一制度非目标行", [wrong], [wrong], [wrong]))
    first_range = next((source for group in alternatives for source in group if source.last > source.first), first_range)
    if first_range.first < first_range.last:
        fragment = _resolve({**first_range.citation(""), "end": first_range.last - 1}, index)
        last_line = _resolve({**first_range.citation(""), "start": first_range.last}, index)
        scenarios.extend([Scenario("区间差一行", [fragment], [fragment], [fragment]),
                          Scenario("相邻区间拼齐", [fragment, last_line], [fragment, last_line], [fragment, last_line])])
    return scenarios


def _attempt(case: str, run_id: str, number: int, scenario: Scenario) -> Row:
    trace: list[Row] = [{"事件": "开始", "案例编号": case, "执行流编号": f"{case}:{number}", "版本编号": run_id,
                         "重复序号": number, "侧": "wiki"}]
    if scenario.search is not None:
        hits: list[Row] = [{"资源编号": "模拟页", "命中起行": i, "命中末行": i, "证据": [location.position(f"s-{i}")]}
                for i, location in enumerate(scenario.search, 1)]
        returned = [{"页面": "模拟页", "行号": i, "末行": i} for i in range(1, len(hits) + 1)]
        if scenario.missing_search_mapping:
            hits[0]["证据"][0]["资料编号"] = UNMAPPED
        trace.append({"事件": "工具", "工具": "search", "成功": True, "命中数": len(hits), "命中": returned, "命中证据": hits})
    reading = [location.position(f"r-{i}") for i, location in enumerate(scenario.read, 1)]
    if reading:
        refs = [{"编号": entry["编号"], "起行": i, "末行": i} for i, entry in enumerate(reading, 1)]
        trace.append({"事件": "工具", "工具": "read_lines", "成功": True, "原文定位": reading, "行段引证": refs,
                      "实际起行": 1, "实际末行": len(refs), "页面": "模拟页", "正文": ["模拟行"] * len(refs)})

    # 引文展现实际交付的定位，可与读取范围不同。这里显式提供终态结构化定位。
    citations = [location.citation(f"c-{i}") for i, location in enumerate(scenario.cite, 1)]
    final_positions = [location.position(item["cid"]) for location, item in zip(scenario.cite, citations, strict=True)]
    trace.append({"事件": "终态", "状态": "done", "最终引用编号": [item["cid"] for item in citations],
                  "最终引用定位": final_positions})
    for i, event in enumerate(trace, 1):
        event.update(事件号=i, 追踪号=f"{case}:{number}")
    return {"number": number, "status": "review", "trace_status": "complete", "trace": trace, "citations": citations}


def _expected(groups: list[Row], scenario: Scenario, stage: str) -> Row:
    """用设定的原文行集合独立计算预期，无需查读日志或生产指标代码。"""
    required = len(groups) or None
    row: Row = {"status": "unavailable", "matched": None, "required": required, "matched_groups": [],
                "reason": "未确定必要证据组"}
    if not groups:
        return row
    if stage == "search" and scenario.search is None:
        return {**row, "status": "not_searched", "reason": "未搜索"}
    if stage == "search" and scenario.missing_search_mapping:
        return {**row, "reason": INCOMPLETE}
    observed: dict[tuple[str, str | None], set[int]] = defaultdict(set)
    for location in getattr(scenario, stage) or []:
        observed[location.document, location.version].update(range(location.first, location.last + 1))

    def satisfies(source: Row) -> bool:
        required_lines = set(range(source["start"], source["end"] + 1))
        return any(required_lines <= lines for (doc, version), lines in observed.items()
                   if doc == source["document"] and (source["version"] is None or version == source["version"]))

    hits = [group["id"] for group in groups if any(satisfies(source) for source in group["sources"])]
    return {**row, "status": "measured", "matched": len(hits), "matched_groups": hits, "reason": ""}


def _display(result: Row) -> str:
    if result["status"] != "measured":
        required = f"（分母 {result['required']}）" if result["required"] else ""
        state = "未搜索" if result["status"] == "not_searched" else f"不可算（{result['reason']}）"
        return f"{state}{required}"
    groups = "、".join(result["matched_groups"]) or "无"
    return f"{result['matched']}/{result['required']}（命中组 {groups}）"


def _check_question(case: str, score: Row, run_id: str, sources: Row, index: dict[str, SourceIndex],
                    published_lines: dict[str, set[int]] | None = None) -> Row:
    row: Row = {"题号": case, "判定": "失败"}
    try:
        groups, reason = _validate_groups(score)
        row["必要证据组数"] = len(groups)
        row["必要证据组与原文行段"] = "\n".join(
            f"{group['id']}（{group['label']}）：" + " 或 ".join(map(_span_text, group["sources"])) for group in groups
        )
        alternatives = [[_resolve(source, index) for source in group["sources"]] for group in groups]
        if published_lines is not None and groups:
            missing = [g["id"] for g, choices in zip(groups, alternatives, strict=True)
                       if not any(set(range(loc.first, loc.last + 1)) <= published_lines.get(loc.document, set())
                                  for loc in choices)]
            row["发布页未覆盖组"] = "、".join(missing) or "无"
        scenarios = _scenarios(alternatives, index) if groups else [Scenario("证据组待复核", [], [], [])]
        row["场景"] = "\n".join(scenario.name for scenario in scenarios)
        attempts = [_attempt(case, run_id, i, scenario) for i, scenario in enumerate(scenarios, 1)]
        payload = {"run_id": run_id, "source_map": sources, "questions": [{
            "id": case, "planned_attempts": len(attempts), "attempts": attempts, "evidence_groups": groups, "evidence_review": reason,
        }]}
        results = compute(payload)["questions"][0]["attempts"]
    except ValueError as exc:
        row["原因"] = str(exc)
        return row

    mismatches = []
    for stage, column in STAGES.items():
        actual_values = []
        for scenario, result in zip(scenarios, results, strict=True):
            actual = result["metrics"][stage]
            expected = _expected(groups, scenario, stage)
            # 类型也要相等，避免把布尔值当作 0 或 1，或把零命中当作不可算。
            if reason:
                expected["reason"] = reason
            if (actual != expected or type(actual["matched"]) is not type(expected["matched"])
                    or type(actual["required"]) is not type(expected["required"])):
                mismatches.append(f"{scenario.name} {column}，预期 {_display(expected)}，实测 {_display(actual)}")
            actual_values.append(f"{scenario.name}：{_display(actual)}")
        row[column] = "\n".join(actual_values)
    if mismatches:
        row["原因"] = "\n".join(mismatches)
    else:
        row.update(判定="待复核" if reason else "通过", 原因=reason)
    return row


def check(pack: Path, published: Path, output: Path) -> Row:
    suite = load_pack(pack)
    output = output.resolve()
    if output.is_relative_to(suite.root) or output.is_relative_to(published.resolve()):
        raise ValueError("核验输出必须位于评测包与发布库之外")
    with TemporaryDirectory(prefix="wiki-evidence-check-") as directory:
        root = Path(directory)
        version = copy_published(published, root / "data", suite)
        with closing(KnowledgeStore(root / "data")) as store:
            detail = BuildRepository(store).detail(version)
            sources = _source_map(root, version, _document_rows(detail, _inputs(suite)[0]))
            published_lines = _published_lines(store, version, sources)
        index = _index_sources(sources)
        rows = [_check_question(case, suite.scores[case], version, sources, index, published_lines) for case in suite.questions]

    output.parent.mkdir(parents=True, exist_ok=True)
    with output.open("x", encoding="utf-8-sig", newline="") as target:
        writer = csv.DictWriter(target, fieldnames=COLUMNS)
        writer.writeheader()
        writer.writerows(rows)
    counts = Counter(row["判定"] for row in rows)
    return {"核验范围": "发布库来源定位与离线模拟指标", "评测包指纹": suite.fingerprint, "发布库版本": version,
            "发布库来源数": len(sources), "题数": len(rows), "通过": counts["通过"], "待复核": counts["待复核"],
            "发布页部分缺组": [r["题号"] for r in rows if r.get("发布页未覆盖组") not in (None, "无")],
            "失败": counts["失败"], "报告": str(output)}


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack", type=Path, required=True, help="评测包目录")
    parser.add_argument("--published-data", type=Path, required=True, help="独立已发布库的数据目录")
    parser.add_argument("--output", type=Path, required=True, help="新建逐题 CSV 的路径")
    args = parser.parse_args()
    try:
        result = check(args.pack, args.published_data, args.output)
    except (ValueError, OSError, EvaluationPaused) as exc:
        parser.exit(1, f"离线核验失败：{exc}\n")
    print(json.dumps(result, ensure_ascii=False, indent=2))
    return int(result["失败"] > 0)


if __name__ == "__main__":
    raise SystemExit(main())
