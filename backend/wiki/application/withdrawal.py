"""从只读基础版准备单件撤回的独立候选。"""

from __future__ import annotations

from dataclasses import replace
from pathlib import PurePosixPath
from typing import TYPE_CHECKING

from ..domain.materials import Batch, BuildError, PreparedRun, digest
from ..infrastructure.append_base import DerivedBase
from ..infrastructure.page_manifest import PageEntry, PageEvidence
from ..runtime.files import Issue, PageSnapshot
from ..runtime.knowledge_editor import CATEGORIES, ROOT_PATHS, header, link_page_id, links_for, path_for, references, safe_label
from ..runtime.knowledge_pages import challenged_issues, render_pages, snapshot_bytes
from .page_edit import _rewrite_links
from .withdrawal_plan import answer_after_withdrawal, contributions

if TYPE_CHECKING:
    from .withdrawal_plan import WithdrawalPlan

_Pages = dict[str, tuple[PageEntry, str]]


def _batches(
    previous: tuple[Batch, ...], withdrawn: str, affected: set[str],
) -> tuple[tuple[Batch, ...], tuple[Batch, ...]]:
    active: list[Batch] = []
    mounted: list[Batch] = []
    occupied = {batch.batch_id for batch in previous}
    for batch in previous:
        dispatch = tuple(part for part in batch.fragments if part.doc_id in affected)
        retain = tuple(part for part in batch.fragments if part.doc_id != withdrawn and part.doc_id not in affected)
        if retain:
            mounted.append(replace(batch, fragments=retain))
        if dispatch:
            batch_id = batch.batch_id
            if retain:
                # 同一个旧批横跨两个范围时，保留挂载批号及全部片段编号。
                # 派发批次使用独立编号以便核查覆盖和后续版本加载仍唯一。
                suffix = digest(batch_id.encode())[:24]
                batch_id = f"{batch_id[:94]}-re-{suffix}"
                while batch_id in occupied:
                    suffix = digest(batch_id.encode())[:24]
                    batch_id = f"{batch.batch_id[:94]}-re-{suffix}"
                occupied.add(batch_id)
            active.append(replace(batch, batch_id=batch_id, fragments=dispatch))
    return tuple(active), tuple(mounted)


def _issues(
    previous: tuple[Issue, ...], plan: WithdrawalPlan, batches: tuple[Batch, ...], citations: set[str],
) -> tuple[Issue, ...]:
    by_fragment = {part.fragment_id: batch.batch_id for batch in batches for part in batch.fragments}
    unavailable = set(plan.retired_page_ids) | set(plan.rebuild_page_ids)
    retained = {
        issue.id: answer_after_withdrawal(issue, citations, unavailable, plan.doc_id)[0]
        for issue in previous
        if issue.fragment_id in by_fragment
        and set(issue.citations) <= citations
    }
    answered = {key for key, item in retained.items() if item.outcome == "resolved" and not item.review_required}
    return tuple(replace(issue, batch_id=by_fragment[issue.fragment_id],
                         related_issue=issue.related_issue if issue.related_issue in answered else None)
                 for issue in retained.values())


def _entry(
    page: PageSnapshot, links: tuple[str, ...], splits: tuple[str, ...] = (),
) -> PageEntry:
    info = page.info
    return PageEntry(
        page_id=info.id, title=info.title, category=CATEGORIES[info.category], description=info.description,
        aliases=info.aliases, path=f"wiki/{path_for(info, page.source_doc_id).as_posix()}",
        source_doc_id=page.source_doc_id, links=links, split_pages=splits,
        evidence=tuple(PageEvidence(cid=proof.id, start=proof.span.start, end=proof.span.end) for proof in page.evidence),
    )


def _base_pages(base: DerivedBase) -> _Pages:
    links, splits = dict(base.page_links), dict(base.page_splits)
    return {page.info.id: (_entry(page, links.get(page.info.id, ()), splits.get(page.info.id, ())),
                           snapshot_bytes(page).decode("utf-8")) for page in base.pages}


def _question_pages(
    base: DerivedBase, issues: tuple[Issue, ...], source_names: dict[str, str], unavailable: set[str],
) -> tuple[set[str], dict[str, PageSnapshot]]:
    def by_page(items: tuple[Issue, ...]) -> dict[str, tuple[Issue, ...]]:
        grouped: dict[str, list[Issue]] = {}
        for issue in items:
            key = f"questions-{issue.question_part or issue.doc_id}"
            grouped.setdefault(key, []).append(issue)
        return {key: tuple(group) for key, group in grouped.items()}

    old_groups, new_groups = by_page(base.issues), by_page(issues)
    changed = {key for key in old_groups if old_groups[key] != new_groups.get(key)}
    current = {q.id: q for q in issues}
    old_links = challenged_issues({q.id: q for q in base.issues})
    new_links = challenged_issues(current)
    changed.update(key for key, rows in new_groups.items()
                   if any(old_links.get(q.id) != new_links.get(q.id) for q in rows))
    if not changed:
        return set(), {}
    snapshots = {page.info.id: page for page in base.pages if page.info.id not in unavailable}
    # 反证可能来自别册，按完整关系和终稿定位计算，只替换变化的疑问册。
    refreshed = render_pages(snapshots, current, frozenset(), source_names,
                             organized=True, inherited=frozenset(current))
    return changed - new_groups.keys(), {key: refreshed[key] for key in changed & new_groups.keys()}


def _candidate_pages(
    base: DerivedBase, plan: WithdrawalPlan, pages: _Pages, issues: tuple[Issue, ...],
    source_names: dict[str, str], citations: set[str], *, model_work: bool,
) -> _Pages:
    retired, rebuild = set(plan.retired_page_ids), set(plan.rebuild_page_ids)
    if retired & ROOT_PATHS.keys():
        raise BuildError(409, "INVALID_RESULT", "固定知识页须保留，不能作为退出页面。")
    lost_questions, refreshed = _question_pages(base, issues, source_names, retired | rebuild)
    retired.update(lost_questions)
    reset = rebuild & ROOT_PATHS.keys()
    for key in ROOT_PATHS.keys() & pages.keys():
        fixed_citations = {item.cid for item in pages[key][0].evidence}
        if fixed_citations - citations and (key in rebuild or not fixed_citations & citations):
            reset.add(key)
        if key in reset and (
            key == "_schema" or not model_work and (not fixed_citations or fixed_citations & citations)
        ):
            raise BuildError(409, "INVALID_RESULT", "固定知识页同时保留其他依据或不能按现有规则重写。")
    if not model_work and rebuild - reset:
        raise BuildError(409, "INVALID_RESULT", "共享页仍需要重写，不能通过本地整理完成撤回。")

    known = {key: entry for key, (entry, _) in pages.items()}
    remaining = {key: entry for key, entry in known.items() if key not in retired}
    # 重写页未必沿用旧文件裸名。已登记的入链提前绑定到原稳定页号。
    for key in rebuild.intersection(remaining) - reset:
        entry = remaining[key]
        stable_path = PurePosixPath(entry.path).with_name(f"{key}.md").as_posix()
        remaining[key] = entry.model_copy(update={"path": stable_path})
    output: _Pages = {}
    for key, (entry, body) in pages.items():
        if key in retired or (key in rebuild and key not in reset):
            continue
        if key in reset:
            # 固定页保留身份及规范页首，旧正文不进入模型。
            info = next(page.info for page in base.pages if page.info.id == key)
            entry = entry.model_copy(update={"links": (), "evidence": ()})
            body = "\n".join(header(info)) + "\n"
        elif key in refreshed:
            refreshed_page = refreshed[key]
            links = tuple(link_page_id(name) for name in links_for(refreshed_page.lines)
                          if link_page_id(name) in remaining)
            entry = _entry(refreshed_page, links, entry.split_pages)
            body = snapshot_bytes(refreshed_page).decode("utf-8")
        if (retired | rebuild).intersection(entry.links):
            links, linked_body = _rewrite_links(entry, body, known, remaining, stable_link_ids=True)
            evidence = entry.evidence
            if linked_body != body:
                evidence = tuple(PageEvidence(cid=item.id, start=item.span.start, end=item.span.end)
                                 for item in references(linked_body.splitlines()))
            entry = entry.model_copy(update={"links": links, "evidence": evidence})
            body = linked_body
        if retired.intersection(entry.split_pages):
            entry = entry.model_copy(update={"split_pages": tuple(target for target in entry.split_pages
                                                                   if target not in retired)})
        if (entry.source_doc_id is not None and entry.source_doc_id not in source_names
                or any(item.cid not in citations for item in entry.evidence)):
            raise BuildError(409, "INVALID_RESULT", "拟继承知识页仍指向退出原件。", (key,))
        output[key] = entry, body
    if "_index" in reset:
        entry, body = output["_index"]
        targets = tuple(key for key in output if key not in ("_index", "skill"))
        catalog = ["", "## 从哪里开始", "- 按相应主题查阅下方目录。", "", "## 逐文件目录"]
        for key in targets:
            target = output[key][0]
            catalog.append(f"- [[{key}]] — {safe_label(target.description or target.title)}")
        output["_index"] = entry.model_copy(update={"links": targets}), body + "\n".join(catalog) + "\n"
    return output


def _retained_documents(
    base: DerivedBase, plan: WithdrawalPlan,
) -> tuple[dict[str, str], set[str], set[str]]:
    source_names = {doc.doc_id: doc.source.display_name for doc in base.documents}
    if plan.doc_id not in source_names:
        raise BuildError(404, "NOT_FOUND", "基础版内没有该原件。")
    del source_names[plan.doc_id]
    if not source_names:
        raise BuildError(409, "STATE_CHANGED", "最后一份原件不能撤回，当前版本仍在使用。")
    affected = set(plan.affected_doc_ids) | set(plan.late_doc_ids)
    if not affected <= source_names.keys():
        raise BuildError(409, "INVALID_RESULT", "撤回重提取范围包含不可用的原件。")
    citations = {cite.cid for doc in base.documents if doc.doc_id in source_names for cite in doc.citations}
    return source_names, affected, citations


def prepare_withdrawal(run_id: str, base: DerivedBase, plan: WithdrawalPlan) -> PreparedRun:
    """为模型构建或本地整理准备材料，原始基础版仍供预览与历史查阅。"""
    source_names, affected, citations = _retained_documents(base, plan)
    active, mounted = _batches(base.batches, plan.doc_id, affected)
    if {part.doc_id for batch in active for part in batch.fragments} != affected:
        raise BuildError(409, "INVALID_RESULT", "撤回重提取范围缺少可执行分片。")
    issues = _issues(base.issues, plan, (*active, *mounted), citations)
    pages = _candidate_pages(base, plan, _base_pages(base), issues, source_names, citations, model_work=bool(active))
    snapshots = {page.info.id: page for page in base.pages}
    seed = []
    for key, (entry, body) in pages.items():
        prior = snapshots[key]
        if body == snapshot_bytes(prior).decode("utf-8"):
            seed.append(prior)
        else:
            lines = tuple(body.splitlines())
            evidence = () if prior.info.category == "schema" else references(lines)
            seed.append(replace(prior, lines=lines, evidence=evidence, inherited_bytes=body.encode("utf-8")))
    documents = tuple(doc for doc in base.documents if doc.doc_id in source_names)
    inherited_batches = {part.fragment_id: batch.batch_id for batch in mounted for part in batch.fragments}
    unchecked = tuple(replace(item, batch_id=inherited_batches[item.fragment_id])
                      for item in base.unchecked if item.fragment_id in inherited_batches)
    manifest = base.manifest.model_copy(update={"documents": tuple(
        doc for doc in base.manifest.documents if doc.doc_id in source_names
    )})
    filtered = replace(
        base, manifest=manifest, documents=documents, batches=(*mounted, *active), pages=tuple(seed), issues=issues,
        unchecked=unchecked, page_splits=tuple((key, entry.split_pages) for key, (entry, _) in pages.items()
                                               if entry.split_pages),
        page_links=tuple((key, entry.links) for key, (entry, _) in pages.items() if entry.links),
    )
    original = tuple((doc, tuple(keys)) for doc, keys in contributions(base, base.pages).items())
    return PreparedRun(run_id, documents, active, derived_base=filtered, inherited_batches=mounted,
                       operation="withdraw_source", withdrawal=plan, withdrawal_sources=original)


def promote_withdrawal(run: PreparedRun, added: tuple[str, ...]) -> PreparedRun:
    """只提升挂载件，已执行批次的编号和内容保持原样。"""
    plan, base = run.withdrawal, run.derived_base
    if not plan or not base or not added or len(added) != len(set(added)):
        raise ValueError("撤回补查范围不完整或重复。")
    active, mounted = _batches(run.inherited_batches, plan.doc_id, set(added))
    if {part.doc_id for batch in active for part in batch.fragments} != set(added):
        raise ValueError("只能补查尚未派发的存续原件。")
    occupied = {batch.batch_id for batch in (*run.batches, *mounted)}
    batches = list(run.batches)
    for batch in active:
        key = batch.batch_id
        while key in occupied:
            key = "late-" + digest(key.encode())[:32]
        occupied.add(key)
        batches.append(replace(batch, batch_id=key))
    dispatch = tuple(batches)
    moved = {part.fragment_id: batch.batch_id for batch in dispatch for part in batch.fragments}
    updated = replace(base, batches=(*mounted, *dispatch),
                      unchecked=tuple(gap for gap in base.unchecked if gap.fragment_id not in moved),
                      issues=tuple(replace(q, batch_id=moved.get(q.fragment_id, q.batch_id)) for q in base.issues))
    return replace(run, batches=dispatch, inherited_batches=mounted, derived_base=updated,
                   withdrawal=replace(plan, late_doc_ids=(*plan.late_doc_ids, *added)))


def maintained_pages(base: DerivedBase, plan: WithdrawalPlan, pages: _Pages) -> _Pages:
    """仅本地整理，使用已经核验的基版页面清单与原始正文。"""
    source_names, affected, citations = _retained_documents(base, plan)
    if affected:
        raise BuildError(409, "INVALID_RESULT", "撤回仍需重提取，不能只整理继承页面。")
    _, mounted = _batches(base.batches, plan.doc_id, affected)
    issues = _issues(base.issues, plan, mounted, citations)
    return _candidate_pages(base, plan, pages, issues, source_names, citations, model_work=False)
