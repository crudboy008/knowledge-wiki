"""集中解疑首次冻结。仅接收已完成来源核对和编号合并的本轮候选条目。"""

from collections.abc import Mapping
from dataclasses import dataclass

from .files import Issue
from .knowledge_pages import challenged_issues

# 负责人确认的全库选题数量。模型决定价值顺序，程序只核对实际处置。
RESOLUTION_LIMIT = 10


def resolution_groups(issues: Mapping[str, Issue], frozen: frozenset[str]) -> dict[str, list[str]]:
    groups: dict[str, list[str]] = {"resolved": [], "unresolvable": [], "still_open": []}
    for key in sorted(frozen):
        groups[issues[key].outcome].append(key)
    return groups


def checked_count(groups: Mapping[str, list[str]]) -> int:
    return len(groups["resolved"]) + len(groups["unresolvable"])


@dataclass(frozen=True)
class ResolutionRound:
    pending: dict[str, Issue]  # 按合并次序排列的本轮初始待查问题。
    skipped: dict[str, Issue]  # 已经核实有效、沿用原处置的基版问题。


def freeze(issues: Mapping[str, Issue], *, inherited: frozenset[str] = frozenset(),
           verified: Mapping[str, Issue] | None = None) -> ResolutionRound:
    """首次入队，不用于恢复。有效性由上游核验，凭据必须对应同一份不可变的处置。"""
    if not inherited.issubset(issues):
        raise ValueError("待核对的基版问题缺失，不能冻结清单。")
    challenged = challenged_issues(issues) if inherited else {}
    pending: dict[str, Issue] = {}
    skipped: dict[str, Issue] = {}
    for key, issue in issues.items():
        if key != issue.id:
            raise ValueError("本轮题号与登记条目不一致。")
        if key not in inherited:
            pending[key] = issue
        elif (issue.outcome == "resolved" and not issue.review_required and key not in challenged
              and issue.target and (issue.linked_citations or issue.resolution_citations)
              and verified is not None and verified.get(key) == issue):
            skipped[key] = issue
        else:
            # 只复制发现信息。查读、缺口、旧回链和本轮有效处置不能混用。
            pending[key] = Issue(
                issue.id, issue.version_id, issue.fragment_id, issue.doc_id, issue.batch_id, issue.stage,
                issue.question, issue.citations, issue.needed, related_issue=issue.related_issue,
                question_part=issue.question_part,
            )
    return ResolutionRound(pending, skipped)
