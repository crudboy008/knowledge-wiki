"""撤回判定从当前发布版逐页归属及原文引证建立，不用标题或导航推断贡献。"""
from collections.abc import Iterable
from dataclasses import dataclass, replace
from typing import Any

from ..domain.materials import BuildError
from ..infrastructure.append_base import DerivedBase
from ..infrastructure.withdrawal_engine import dependencies
from ..runtime.files import Issue, PageSnapshot
from ..runtime.knowledge_editor import ROOT_PATHS


@dataclass(frozen=True)
class WithdrawalPlan:
    doc_id: str  # 本次退出的原件编号。
    affected_doc_ids: tuple[str, ...]  # 首轮重新提取的存续件。
    late_doc_ids: tuple[str, ...]  # 后续补查实际发现的存续件。
    retired_page_ids: tuple[str, ...]  # 原件独占、退出本版的业务页。
    rebuild_page_ids: tuple[str, ...]  # 需根据存续原件从头生成的共享页。
    unresolved: tuple[dict[str, Any], ...]  # 有可见线索、不能唯一确定的关系。


def contributions(base: DerivedBase, pages: Iterable[PageSnapshot]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {doc.doc_id: [] for doc in base.documents}
    source = {item.cid: doc.doc_id for doc in base.documents for item in doc.citations}
    for page in pages:
        if page.info.category == "open_questions":
            continue  # 疑问视图由保留的逐条处置重新生成，不能把整册当作共享业务事实。
        owners = {source[e.id] for e in page.evidence}
        if page.source_doc_id:
            owners.add(page.source_doc_id)
        for owner in owners:
            result[owner].append(page.info.id)
    return result


def answer_after_withdrawal(issue: Issue, citations: set[str], unavailable: set[str], withdrawn: str,
                            ) -> tuple[Issue, str | None]:
    """问题仍有发现依据。分开处理旧答复证据、已另行定位的答案及纯链接变化。"""
    target = (issue.target or "").partition("#")[0]
    original = set(issue.resolution_citations)
    linked = set(issue.linked_citations)
    if (original | linked) <= citations:
        if target in unavailable and original:
            return replace(issue, review_required=True), None
        if target not in unavailable:
            return issue, None
    # 仅沿用此前已确认的完整替代定位，不从联合引证中任取一条当作充分依据。
    if (linked and linked <= citations and target
            and issue.outcome == "resolved" and not issue.review_required):
        # 仅保留原档案的存续查读位置。不为历史处置伪造本轮调用或补写新证据。
        positions = (issue.resolution_trace or "").partition("。所选依据行：")[0]
        trace = "、".join(part for part in positions.split("、") if (
            part.startswith("原文 ") and not part.startswith(f"原文 {withdrawn} ")
            or part.startswith(f"知识 {target} ") and target not in unavailable
        ))
        return replace(issue, resolution_citations=issue.linked_citations, resolution_trace=trace or None,
                       resolution_calls=(), resolution_facts=(), review_required=target in unavailable), None
    if original and original <= citations and target:
        return replace(issue, linked_citations=(), review_required=True), None
    reason = None
    if (original | linked) & citations:
        reason = f"疑问 {issue.id} 的答案仅余部分依据，已重新打开，请确认剩余材料能否独立作答。"
    return Issue(issue.id, issue.version_id, issue.fragment_id, issue.doc_id, issue.batch_id,
                 issue.stage, issue.question, issue.citations, issue.needed, question_part=issue.question_part,
                 related_issue=issue.related_issue), reason


def plan_withdrawal(base: DerivedBase, doc_id: str) -> WithdrawalPlan:
    sources = contributions(base, base.pages)
    if doc_id not in sources:
        raise BuildError(404, "NOT_FOUND", "本版找不到所选原件。")
    if len(sources) == 1:
        raise BuildError(409, "STATE_CHANGED", "最后一份原件不能撤回，当前版本仍在使用。如需暂停问答，请手动下架知识库。")
    scope = dependencies(sources, doc_id)
    touched = set(sources[doc_id])
    retired = touched.difference(scope["shared"], ROOT_PATHS)
    # 合同及修订按原件独立建页。共同贡献者仍由原函数选中，但不能重建已撤原件的专属页。
    retired.update(page.info.id for page in base.pages
                   if page.info.category == "entities" and page.source_doc_id == doc_id)
    rebuild = tuple(key for key in scope["rebuild"] if key not in retired)
    unknown: dict[str | tuple[str, str], dict[str, Any]] = {}
    pages = {p.info.id: p for p in base.pages}
    owners: dict[str, list[str]] = {}
    for doc, keys in sources.items():
        for key in keys:
            owners.setdefault(key, []).append(doc)

    def doubt(key: str, reason: str) -> None:
        unknown[key] = {"page_id": key, "name": pages[key].info.title, "reason": reason,
                        "doc_ids": list(dict.fromkeys([doc_id, *owners.get(key, ())]))}

    for parent, children in base.page_splits:
        for child in children:
            if parent in touched and child not in owners and child in pages:
                doubt(child, "拆分后没有登记可确定归属的引证，保留本页供核对。")
            if child in touched and parent not in owners and parent in pages:
                doubt(parent, "拆分前页面缺少可确认的来源，保留本页供核对。")
    retained = {c.cid for doc in base.documents if doc.doc_id != doc_id for c in doc.citations}
    unavailable = retired.union(rebuild)
    for issue in base.issues:
        if issue.doc_id == doc_id:
            continue
        _, reason = answer_after_withdrawal(issue, retained, unavailable, doc_id)
        if reason:
            key = f"questions-{issue.question_part or issue.doc_id}"
            unknown[issue.id, key] = {"page_id": key, "name": "构建疑问", "reason": reason,
                                      "doc_ids": [doc_id, issue.doc_id]}
    return WithdrawalPlan(doc_id, tuple(scope["affected"]), (), tuple(sorted(retired)), rebuild,
                          tuple(unknown.values()))


def discover(base: DerivedBase, plan: WithdrawalPlan, pages: Iterable[PageSnapshot], *,
             original: tuple[tuple[str, tuple[str, ...]], ...] = ()) -> WithdrawalPlan:
    # 本轮真实写出的贡献，与固定基版比较。原函数负责排除已处理件及递归找出其他贡献者。
    done = (*plan.affected_doc_ids, *plan.late_doc_ids)
    latest = contributions(base, pages)
    scope = dependencies(dict(original) if original else contributions(base, base.pages), plan.doc_id, extracted=done,
                         fresh={key: latest[key] for key in done})
    return replace(plan, late_doc_ids=(*plan.late_doc_ids, *scope["late"]))
