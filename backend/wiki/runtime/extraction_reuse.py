"""隔离复测只读取同一任务的一份提取快照。文件、疑问和成功回执分开核实。"""

from __future__ import annotations

import json
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from hashlib import sha256
from pathlib import Path, PurePosixPath
from typing import Any

from ..domain.materials import PreparedRun, digest
from ..domain.plan import Plan, validate_plan
from ..infrastructure.material_files import preparation_bytes
from .files import Issue, PageInfo, PageSnapshot, merge_issue_discovery
from .knowledge_editor import IDENTIFIER, ROOT_PATHS, header, path_for, references
from .knowledge_files import WIKI_DIRS, CandidateFiles, open_verified, read_bytes, safe_directory
from .knowledge_pages import candidate_bytes, initial_pages, issue_summaries, manifest, snapshot_bytes
from .markdown_edit import PageTextError, page_info, source_of
from .schema import DRAFT_QUESTION_FORMAT, ExtractorResult, RegisterIssue
from .resolution_round import RESOLUTION_LIMIT

# 历史正式知识规范的完整持久化字节摘要，保留原档。
# d614288e 对应通用化修订前的三期建库 25 正式产品规范。
_PREVIOUS_SCHEMA_SHA256 = frozenset({
    "7d0857eac1c2727720cd74dd7130431534a1098b69e2251219ec0e23ca31e1d9",
    "8d541d2830b32ce54f4d885c5dae2c1f12f41fc4efaf3a36b6ae8d73c30d79b1",
    "d7b1a1827fe0ea99c2e3bdd8ffd597d4b00e84b11d28a5f688ce2f17beffce60",
    "51f55ef8b8e04eabc91c8f7dd0feaf909428bac34e8107d8046c2454f21fcc3d",
    "45be5f7e9ec0ac16540da6bdfbda3d94d35e1431da167c07c3b31d1fb659bb33",
    "763e53aadbed6fcf06a46461edfe9812da6ef9809be039bc109c3258b5c62781",
    "1093321b66577b0c95efa4a8513b7bd11dd5928607a0be0a1ec012878c5485c1",
    "d614288e98dd41ef9dbdd08c13ad3a86a1fb7198678db7c8b5c97297c167d6ee",
})


def recognized_schema(page: PageSnapshot, current: PageSnapshot) -> bool:
    return page == current or (
        page.info == current.info and digest(snapshot_bytes(page)) in _PREVIOUS_SCHEMA_SHA256
    )


@dataclass(frozen=True)
class SavedExtraction:
    source: str  # 被选中的历史构建编号。
    plan: Plan  # 重新按本次清单校验过的原模型计划。
    completed: dict[str, ExtractorResult]  # 只有提交、进度和覆盖证据齐全的成功批次。
    touched: dict[str, list[str]]  # 上次各批写过的现存页号，供模型重新查读。
    baseline: str = ""  # 只读核对的清单、汇合链及终态摘要。
    isolated: int = 0  # 解疑期间涉及的非派生文件数。
    views: int = 0  # 解疑期间更新的疑问视图数。
    origins: dict[str, str] | None = None  # 各批实际取得提取回执的来源任务。
    join_seq: int = 0  # 提取汇合在档案里的顺序号。
    resolution_target: int | None = None  # 原段实际冻结的解疑目标，旧全查档案留空。
    resolution_started: bool = False  # 原档已有解疑冻结记录，即已有选题规则。
    resolution_started_issues: tuple[str, ...] = ()  # 真实开始分段编辑的原疑问，依首次操作排列。


def _require(ok: bool) -> None:
    if not ok:
        raise ValueError("原提取档案与本次输入或完成记录不一致。")


def _rows(root: Path, name: str) -> Iterator[dict[str, Any]]:
    # 逐行处理，历史模型报文不进入复测上下文，整份档案无需驻留内存。
    with open_verified(root / name) as stream:
        for seq, line in enumerate(stream, 1):
            row = json.loads(line)
            _require(isinstance(row, dict) and row["run_id"] == root.name and row["seq"] == seq)
            yield row


EMPTY_RESOLUTION_COMPLETE = "冻结的疑问队列为空，已在本地完成，无需请求模型。"


def has_resolution_handoff(events: list[dict[str, Any]]) -> bool:
    """用进度选择验档分支，已完成的范围仍由档案和候选提交核实。"""
    return any(event["agent"] == "analyzer" or (event["agent"] == "resolver" and event["message"] in (
        "解疑已完成。", EMPTY_RESOLUTION_COMPLETE,
    )) for event in events)


def _same_inputs(root: Path, target: Path | None, run: PreparedRun) -> None:
    _require(bool(IDENTIFIER.fullmatch(root.name)) and root.name != run.run_id)
    if run.resume_stage == "resolver":
        for directory in WIKI_DIRS:
            safe_directory(root / "wiki" / directory)
    for name, payload in zip(("sources.json", "batches.json"), preparation_bytes(run), strict=True):
        old = json.loads(read_bytes(root / name))
        new = json.loads(payload if target is None else read_bytes(target / name))
        if run.resume_stage == "resolver":
            _require(new == json.loads(payload))
        _require(old.pop("run_id") == root.name and new.pop("run_id") == run.run_id and old == new)
    for doc in run.documents:
        source = root / "source" / doc.doc_id
        for path, data in ((source / "zh.input", doc.source.zh_bytes), (source / "en.txt", doc.source.en_bytes),
                           (source / "original.bin", doc.source.original_bytes),
                           (root / "text" / f"{doc.doc_id}.txt", doc.text.encode())):
            if data is not None:
                _require(read_bytes(path) == data)


def _page(text: str, system: dict[str, PageSnapshot], name: str) -> PageSnapshot:
    lines = tuple(text.removesuffix("\n").split("\n"))
    relative = PurePosixPath(name.removeprefix("wiki/"))
    key = next((key for key, path in ROOT_PATHS.items() if path == relative.as_posix()), relative.stem)
    source = None
    try:
        if key in system:
            base = system[key].info
            source = system[key].source_doc_id
        else:
            category, source, segment = source_of(key)
            base = PageInfo(key, category, key, source_segment=segment)
        info = page_info(base, lines)
    except PageTextError as failure:
        raise ValueError("档案页首与候选路径不一致。") from failure
    if key in system and (lines == system[key].lines or lines[:len(header(base))] == header(base)):
        info = base  # 旧系统页可能曾以固定标题生成用途，保留旧快照元数据。
    _require(name == "wiki/" + path_for(info, source).as_posix())
    return PageSnapshot(info, lines, () if info.category == "schema" else references(lines), source)


def _source_proof(
    path: Path, plan: Plan, inherited: dict[str, ExtractorResult],
) -> tuple[str | None, dict[str, ExtractorResult]]:
    """前驱只证明每批实际成功，绝不装入早期失败任务的残缺候选目录。"""
    _require(validate_plan(read_bytes(path / "plan.json").decode(), plan.steps[0].inputs) == plan)
    dispatch: set[tuple[str, int]] = set()
    receipts: dict[tuple[str, int], ExtractorResult] = {}
    completed: dict[str, int] = {}
    previous: dict[str, ExtractorResult] = {}
    parent = None
    confirmed = False
    joined = ""
    final = ""
    extracted: list[str] | None = None
    for row in _rows(path, "records/trace.jsonl"):
        kind, data = row["kind"], row["data"]
        _require(not final)
        if row["seq"] == 1:
            _require(kind == "构建请求" and data["confirmed"] is True)
            parent = data.get("resume_run_id")
        if kind == "规划通过":
            _require(not confirmed and data["plan"] == plan.as_payload())
            if data.get("fresh_extraction") is True:
                _require(parent is not None and data.get("source") == parent)
                parent = None
            confirmed = True
        if kind in ("实际派发", "复用核对", "尝试完成") or (
            kind in ("工具回执", "通用文件核验") and data["tool"] == "finish" and data["result"].get("ok")
        ):
            batch, number = key = (data["batch"], data["attempt"])
            _require(not joined and data["agent"] == "extractor" and batch in plan.steps[0].inputs)
            if kind in ("实际派发", "复用核对"):
                _require(key not in dispatch)
                dispatch.add(key)
                if kind == "复用核对":
                    _require(bool(parent) and data["source"] == parent and batch not in previous)
                    previous[batch] = receipts[key] = ExtractorResult.model_validate(data["result"])
            elif kind == "尝试完成":
                _require(key in receipts and batch not in completed and receipts[key] == inherited[batch])
                completed[batch] = number
            else:
                _require(key in dispatch and key not in receipts)
                receipts[key] = ExtractorResult.model_validate(data["result"]["data"])
        elif kind == "阶段汇合":
            _require(not joined and data["agent"] == "extractor" and data["completed"] == list(completed)
                     and data["expected"] == list(plan.steps[0].inputs))
            joined = data["status"]
        elif kind == "程序核对":
            _require(not data["checked"] and extracted is None)
            extracted = data["extracted"]
        elif kind == "构建终态":
            final = data["status"]
    _require(confirmed and final == joined and final in ("failed", "cancelled") and completed.keys() == inherited.keys())
    _require(extracted == sorted(f for r in inherited.values() for f in r.fragments))
    events = list(_rows(path, "events.jsonl"))
    _require(events[-1]["status"] == final and sorted((e["batch"], e["attempt"]) for e in events
             if e.get("batch_state") == "succeeded" and e["agent"] == "extractor") == sorted(completed.items()))
    return parent, previous


_restore: ContextVar[PreparedRun | None] = ContextVar("获准恢复解疑的本次构建", default=None)


@contextmanager
def resolver_restore(run: PreparedRun | None) -> Iterator[None]:
    """执行图核实入口和来源后，仅在本次工作线程调用期间准许装入候选。"""
    token = _restore.set(run)
    try:
        yield
    finally:
        _restore.reset(token)


def _verify_projection_delta(
    recorded: dict[str, str], pages: dict[str, PageSnapshot],
    entries: dict[str, str], tool_entries: dict[str, str | None], removals: dict[str, str],
) -> None:
    """补回 SQLite 已提交但文件记录尚未写出的当次动作。"""
    verified: set[str] = set()
    actual = {f"wiki/{p.as_posix()}": digest(b) for p, b in candidate_bytes(pages).items()}
    for key, page in pages.items():
        path = f"wiki/{path_for(page.info, page.source_doc_id).as_posix()}"
        if actual[path] != recorded.get(path):
            _require(entries.get("page:" + key) == tool_entries.get("page:" + key))
            verified.add(path)
    verified.update(path for path in recorded.keys() - actual.keys() if removals.get(path) == recorded[path])
    _require({path for path in recorded.keys() | actual.keys() if recorded.get(path) != actual.get(path)} <= verified)


def load_extraction(
    root: Path, target: Path | None, run: PreparedRun, *, general_materials: bool = False,
    committed: dict[str, str] | None = None,
    local_tools: dict[tuple[str, str | None, int], list[dict[str, Any]]] | None = None,
    local_candidate: dict[str, str] | None = None,
) -> tuple[SavedExtraction, dict[str, PageSnapshot], dict[str, Issue]]:
    """从已失败的提取任务恢复已提交内容，保留原始任务，禁止复用其他阶段的读取授权。"""
    root = root.absolute()
    resolving = run.resume_stage == "resolver"
    _require((committed is None and not run.resume_receipt) or (resolving and bool(committed) and bool(run.resume_receipt)))
    submissions: dict[str, dict[str, Any]] = {}
    finished_questions = False  # 工具收尾已成功，图节点仍可能在上报前被中断。
    _require(target is not None or run.resume_run_id == root.name)
    # 无目标目录为服务端只读预览。恢复写入还须与执行图核实的同一个任务对象匹配。
    _require(not resolving or (run.resume_run_id == root.name and (target is None or _restore.get() is run)))
    _same_inputs(root, target, run)
    events = list(_rows(root, "events.jsonl"))
    empty_progress = any(event["agent"] == "resolver" and event["message"] == EMPTY_RESOLUTION_COMPLETE
                         for event in events)
    batches = {b.batch_id: {p.fragment_id for p in b.fragments} for b in run.batches}
    parts = {p.fragment_id: (b.batch_id, p.doc_id) for b in run.batches for p in b.fragments}
    evidence = {c.cid: d.doc_id for d in run.documents for c in d.citations}
    plan = validate_plan(read_bytes(root / "plan.json").decode(), tuple(batches))
    system = initial_pages(general_materials=general_materials)
    inherited, retained = run.derived_base.start_issues(run.run_id) if run.derived_base else ({}, frozenset())
    if run.derived_base:
        system.update({page.info.id: page for page in run.derived_base.pages if page.info.id != "_schema"})
    pages: dict[str, PageSnapshot] = {}
    revisions: dict[str, int] = {}
    has_local_proof = local_tools is not None and local_candidate is not None
    local_tools = local_tools or {}
    from .operation_journal import unpack

    local_groups: dict[str, str | None] = {}
    local_removals: dict[str, str] = {}
    local_results: dict[tuple[str, int], ExtractorResult] = {}
    for (role, batch, number), tools in local_tools.items():
        for tool in tools:
            if tool["source"] != root.name:
                continue
            for group in tool["changes"]:
                for key in group["before"].keys() | group["after"].keys():
                    local_groups[key] = group["after"].get(key)
                    if local_groups[key] is None and key.startswith("page:"):
                        deleted, _, _, _ = unpack({key: group["before"][key]})
                        page = deleted[key[5:]]
                        path = f"wiki/{path_for(page.info, page.source_doc_id).as_posix()}"
                        local_removals[path] = digest(snapshot_bytes(page))
            if role == "extractor" and batch is not None and tool["tool"] == "finish":
                if (result := tool["result"].get("finished")) is not None:
                    _require((batch, number) not in local_results)
                    local_results[batch, number] = ExtractorResult.model_validate(result)

    replay = None
    if resolving and committed is not None:
        from .restore_resolved import ResolutionReplay

        replay = ResolutionReplay(run)
    verified_issues: dict[str, Issue] = {}
    issues: dict[str, Issue] = inherited.copy()
    discoveries: dict[str, tuple[str, int]] = {}  # 本次新建草稿的归集回执，旧档或继承项不在此列。
    touched: dict[str, list[str]] = {name: [] for name in batches}
    hashes: dict[str, str] = {}
    receipts: dict[tuple[str, int], ExtractorResult] = {}
    succeeded: dict[str, int] = {}
    confirmed_plan = False
    joined: dict[str, Any] = {}
    audit: dict[str, Any] = {}
    terminal = ""
    prior: str | None = None
    reused: set[str] = set()
    starts: set[tuple[str, int]] = set()
    join_seq = 0
    isolated: set[str] = set()
    views: set[str] = set()
    tail_hashes: dict[str, str] = {}
    review_joined = False  # 只有已完整结束解疑的候选可从核查继续。
    empty_verified = False  # 清单确认为空且已有本地完成记录，无需模型收尾。
    resolver_requested = False  # 空队列分支须能与实际请求档案相符。
    resolution_started = False
    resolution_target: int | None = None
    resolution_delivered = False
    started_issues: dict[str, None] = {}

    def restore_resolution_scope(data: dict[str, Any]) -> None:
        nonlocal resolution_started, resolution_target
        _require(not resolution_started and data["issue_ids"] == sorted(issues.keys() - retained))
        resolution_started = True
        if "target" in data:
            target = data["target"]
            _require(type(target) is int and target == min(RESOLUTION_LIMIT, len(issues.keys() - retained)))
            carried = data.get("started_issue_ids", [])
            _require(isinstance(carried, list) and all(isinstance(key, str) for key in carried)
                     and len(carried) == len(set(carried)) and set(carried) <= issues.keys())
            started_issues.update(dict.fromkeys(carried))
            resolution_target = target
    resolution = 0  # 依次核实派发、中断、汇合、程序核对及终态。
    resolution_stop = ""  # 用户取消或执行失败，必须与对应汇合、终态一致。
    before_resolver = False
    held_seen = False
    pending: set[str] = set()
    sent: set[str] = set()

    def restore_issue(issue_id: str, batch: str, args: RegisterIssue, *, frozen_text: bool = False) -> None:
        owner, doc = parts[args.fragment_id]
        _require(owner == batch and issue_id not in issues and bool(IDENTIFIER.fullmatch(issue_id))
                 and all(cid in evidence for cid in args.citations) and args.related_issue is None)
        question = args.question if frozen_text else " ".join(args.question.split())
        issues[issue_id] = Issue(issue_id, run.run_id, args.fragment_id, doc, owner, "extractor",
                                 question, tuple(args.citations), args.needed)

    seed_logged = False
    for row in _rows(root, "records/trace.jsonl"):
        kind, data = row["kind"], row["data"]
        batch, attempt = data.get("batch"), data.get("attempt")
        _require(not terminal)
        if resolving and row["seq"] == 1:
            _require(kind == "构建请求")
        if kind == "构建请求":
            _require(row["seq"] == 1)
            prior = data.get("resume_run_id")
            if resolving:
                _require(data.get("confirmed") is True and data.get("resume_stage") in (None, "extractor")
                         and data.get("base_run_id") in (None, run.derived_base.run_id if run.derived_base else None)
                         and not data.get("keep_ids"))
            continue
        if resolving:
            _require(kind != "受限记录缺口")
            if kind == "送达终态未明":
                # 仅在专用入口已交叉核对唯一的解疑中断、旧名额仍预留时恢复此前提取。
                _require(bool(run.held_charge and run.held_charge in sent and not pending and joined)
                         and resolution == 1 and not held_seen and data["agent"] == "resolver")
                held_seen = True
        if resolving and kind == "模型请求":
            if joined and data["agent"] == "resolver":
                _require(not empty_verified)
                resolver_requested = True
            _require(bool(data["charge_id"]) and data["charge_id"] not in sent)
            sent.add(data["charge_id"])
            pending.add(data["charge_id"])
        if resolving and kind == "传输结束":
            pending.remove(data["charge_id"])
        if resolving and joined and run.review_origin:
            # 提取汇合后的候选另由同任务提交链重建，这里只复核阶段归属与冻结边界。
            _require(data.get("agent") in (None, "resolver", "analyzer", "organizer") or kind == "未启动")
            _require(kind not in ("规划通过", "复用核对", "接续派发"))
            if kind == "解疑冻结清单":
                _require(not review_joined)
                restore_resolution_scope(data)
                empty_verified = not issues and empty_progress and not resolver_requested
            if kind == "阶段汇合" and data["agent"] == "resolver":
                _require(not review_joined and (data["status"] == "candidate" or (
                    empty_verified and data["status"] in ("cancelled", "failed", "incomplete")
                )))
                review_joined = data["status"] == "candidate"
            if data.get("agent") == "analyzer" and kind != "未启动":
                _require(review_joined)
            if kind == "程序核对":
                audit = data
            elif kind == "构建终态":
                _require((review_joined or empty_verified) and not pending)
                terminal = data["status"]
            continue
        if resolving and joined:
            # 尾段只能用来验证失败边界。任何改动都不得写入已冻结的提取候选。
            if kind != "未启动":
                _require(data.get("agent") in (None, "resolver"))
            _require(kind not in ("复用核对", "规划通过", "尝试完成", "接续派发"))
            if kind == "解疑逐问提交":
                _require(committed is not None and resolution == 1 and data["issue_id"] in issues)
                key = data["issue_id"]
                if replay is not None:
                    original = verified_issues.get(key, issues[key])
                    validated = replay.verify(data, original, pages, revisions)
                    if validated is not None:
                        _require(original.payload() == data["before"])
                        verified_issues[key] = validated
                submissions[key] = data["result"]
            if kind == "解疑暂存文件变更" and replay is not None:
                replay.stage(data, pages, revisions, system)
            if kind == "解疑已送达查读" and replay is not None:
                replay.sent_feedback(data)
            if kind == "解疑冻结清单":
                _require(resolution == 1)
                restore_resolution_scope(data)
            elif kind == "解疑完成实核":
                _require(resolution == 1 and not resolution_delivered)
                resolution_delivered = True
            elif kind == "实际派发":
                _require(resolution == 0 and data["agent"] == "resolver" and data.get("batch") is None)
                resolution = 1
            elif kind == "文件变更":
                path = data["path"]
                _require(resolution == 1 and data["operation"] != "处置疑问"
                         and data["before_sha256"] == tail_hashes.get(path))
                if data["after"] is None:
                    _require(path in tail_hashes and data["after_sha256"] is None)
                    del tail_hashes[path]
                else:
                    _require(digest(data["after"].encode()) == data["after_sha256"])
                    tail_hashes[path] = data["after_sha256"]
                (views if path.startswith("wiki/open_questions/") else isolated).add(path)
            elif kind in ("工具回执", "通用文件核验") and data["result"].get("ok"):
                if replay is not None:
                    if kind == "通用文件核验":
                        replay.prepare(data, pages, revisions)
                    else:
                        replay.confirm(data)
                _require(data["tool"] != "resolve_issue" or (
                    kind == "通用文件核验" and data["result"]["data"]["issue_id"] in verified_issues))
                if data["tool"] == "finish":
                    _require(resolution == 1 and committed is not None)
                    finished_questions = True
                if (resolution_target is not None and data["tool"] == "edit" and
                        (key := data["result"]["data"].get("pending_question")) is not None):
                    _require(resolution == 1 and key in issues)
                    started_issues[key] = None
            elif kind in ("尝试失败", "尝试中断", "派发前中断"):
                _require(resolution == (0 if kind == "派发前中断" else 1) and data["agent"] == "resolver"
                         and not data.get("retry", False) and data.get("batch") is None)
                before_resolver = kind == "派发前中断"
                resolution_stop = "failed" if kind == "尝试失败" else "cancelled"
                resolution = 2
            elif kind == "阶段汇合":
                _require(resolution == 2 and data["agent"] == "resolver" and data["status"] == resolution_stop
                         and data["completed"] == [])
                resolution = 3
            elif kind == "程序核对":
                _require(resolution == 3 and not data["analyzed"] and data["snapshot"] == tail_hashes)
                audit = data
                resolution = 4
            elif kind == "构建终态":
                _require(resolution == 4 and data["status"] == resolution_stop and not pending)
                terminal = data["status"]
                resolution = 5
            continue
        if kind == "继承边界":
            base = run.derived_base
            _require(base is not None and not seed_logged and prior is None
                     and data["base_run_id"] == base.run_id
                     and data["documents"] == [doc.doc_id for doc in base.documents]
                     and data["issue_ids"] == sorted(inherited) and data["retained"] == sorted(retained))
            _require(all(pages.get(key) == page for key, page in system.items() if key != "_schema"))
            seed_logged = True
        elif kind == "规划通过":
            _require(not confirmed_plan and data["plan"] == plan.as_payload())
            if resolving or prior is not None:
                _require(data.get("source") == prior)
            if data.get("fresh_extraction") is True:
                _require(prior is not None and not reused)
                prior = None  # 前驱只提供规划断点，全部批次在本段首次提取。
            confirmed_plan = True
        elif kind == "复用候选":
            if not resolving and prior is None and run.resume_run_id is None:
                # 旧隔离入口在规划通过之前登记复用候选，构建请求没有来源字段。
                prior = data["source"]
            _require(data["source"] == prior)
            # 复测再次中断时也能携带原疑问和修改位置，无需访问更早的任务。
            for item in data["issues"]:
                restore_issue(item["id"], item["batch"], RegisterIssue.model_validate(item["arguments"]),
                              frozen_text=data.get("frozen_question_text") is True)
            for name, keys in data["touched"].items():
                touched[name].extend(keys)
        elif kind == "文件变更":
            # 路径从已解析的页号派生，档案中自带的路径从不用于打开文件。
            name = data["path"]
            _require(data["before_sha256"] == hashes.get(name))
            if data["after"] is None:
                del hashes[name]
                del pages[_page(data["before"], system, name).info.id]
                continue
            page = _page(data["after"], system, name)
            key = page.info.id
            _require(name == "wiki/" + path_for(page.info, page.source_doc_id).as_posix())
            hashes[name] = digest(snapshot_bytes(page))
            _require(hashes[name] == data["after_sha256"])
            pages[key] = page
            revisions[key] = revisions.get(key, 0) + 1
            if data.get("call_id") and key not in touched[batch]:
                touched[batch].append(key)
        elif kind in ("实际派发", "复用核对"):
            _require(data["agent"] == "extractor" and batch in batches)
            _require((batch, attempt) not in starts and batch not in succeeded)
            starts.add((batch, attempt))
            if kind == "复用核对":
                _require(prior is not None and data["source"] == prior and batch not in reused)
                reused.add(batch)
                receipts[batch, attempt] = ExtractorResult.model_validate(data["result"])
        elif kind in ("工具回执", "通用文件核验") and data["result"].get("ok") is True:
            value = data["result"]["data"]
            if data["tool"] == "finish":
                _require((batch, attempt) in starts and (batch, attempt) not in receipts)
                receipts[batch, attempt] = ExtractorResult.model_validate(value)
                if (batch, attempt) in local_results:
                    _require(local_results[batch, attempt] == receipts[batch, attempt])
            elif data["tool"] == "register_issue" and not data.get("replay"):
                args = RegisterIssue.model_validate_json(data["arguments"])
                key = value["issue_id"]
                draft_format = value.get("draft_format")
                _require(draft_format is None or (draft_format == DRAFT_QUESTION_FORMAT
                         and type(value.get("draft_line")) is int and value["draft_line"] > 0
                         and "draft_revision" in value and not args.citations and not args.needed
                         and not value.get("updated")))
                if value["registered"]:
                    restore_issue(key, batch, args, frozen_text=draft_format == DRAFT_QUESTION_FORMAT)
                    if "draft_revision" in value:
                        discoveries[key] = batch, attempt
                elif value.get("updated"):
                    prior_issue = issues[key]
                    _require(parts[args.fragment_id] == (batch, prior_issue.doc_id)
                             and prior_issue.fragment_id == args.fragment_id and prior_issue.question == " ".join(args.question.split())
                             and args.related_issue is None and set(args.citations) <= evidence.keys())
                    updated = merge_issue_discovery(prior_issue, args)
                    _require(updated != prior_issue)
                    issues[key] = updated
        elif kind == "尝试完成":
            _require(data["agent"] == "extractor" and batch in batches and batch not in succeeded)
            scope = (batch, attempt)
            if scope not in receipts and scope in local_results:
                receipts[scope] = local_results[scope]
            _require(scope in starts and scope in receipts)
            succeeded[batch] = attempt
        elif kind == "排除未确认批次的新增疑问":
            omitted = sorted(key for key, (owner, number) in discoveries.items() if succeeded.get(owner) != number)
            _require(bool(omitted) and data["issue_ids"] == omitted)
            for key in omitted:
                del issues[key]
                del discoveries[key]
        elif kind == "阶段汇合":
            _require(data["agent"] == "extractor" and not joined)
            joined = data
            join_seq = row["seq"]
            tail_hashes = hashes.copy()
        elif kind == "程序核对":
            audit = data
        elif kind == "构建终态":
            terminal = data["status"]

    _require(not run.derived_base or seed_logged or prior is not None)
    _require(all(succeeded.get(owner) == number for owner, number in discoveries.values()))
    crashed = bool(run.interruption)
    if crashed:
        _require(not terminal and not pending and run.interruption in ("failed", "cancelled"))
        terminal = run.interruption
    _require(confirmed_plan and (terminal in ("failed", "cancelled") or run.review_origin and terminal == "incomplete"))
    if joined:
        _require(joined["status"] == ("candidate" if resolving else terminal)
                 and joined["expected"] == list(plan.steps[0].inputs) and joined["completed"] == list(succeeded))
    else:
        # 缺汇合事件时只接受启动时已核实的进程中断。成功批仍须逐笔匹配实际完成和工具交付。
        _require(crashed and not resolving and run.resume_stage == "extractor")
    _require((resolving or crashed and not audit or audit["snapshot"] == hashes) and system.keys() <= pages.keys()
             and recognized_schema(pages["_schema"], system["_schema"]))
    frozen = frozenset(issues.keys() - retained) if resolving else frozenset()
    effective_target = len(frozen) if resolution_target is None else resolution_target
    if committed is not None:
        from .knowledge_pages import unlocatable_resolutions

        restored, current, _, _ = unpack(committed)
        _require(current.keys() == issues.keys() and not unlocatable_resolutions(restored, current))
        restored_hashes = {f"wiki/{p.as_posix()}": digest(b) for p, b in candidate_bytes(restored).items()}
        if restored_hashes != tail_hashes:
            _require(crashed and bool(local_groups))
            _verify_projection_delta(tail_hashes, restored, committed, local_groups, local_removals)
            tail_hashes = restored_hashes
        for key, original in issues.items():
            item = current[key]
            _require(item.version_id == root.name and (
                item.fragment_id, item.doc_id, item.batch_id, item.stage, item.question, item.citations, item.needed,
            ) == (
                original.fragment_id, original.doc_id, original.batch_id, original.stage, original.question,
                original.citations, original.needed,
            ))
            if key in submissions:
                _require(submissions[key] == item.payload())
            if key in retained:
                _require(replace(item, version_id=run.run_id) == inherited[key])
            elif item.outcome != "still_open":
                _require(bool(item.reason and item.resolution_calls and item.resolution_trace))
                if item.outcome == "unresolvable":
                    _require(bool(item.resolution_needed))
                else:
                    _require(bool(item.resolution_citations) and set(item.resolution_citations) <= evidence.keys())
            issues[key] = replace(item, version_id=run.run_id)
    checked = frozenset(key for key in frozen if issues[key].outcome != "still_open")
    if finished_questions:
        _require(bool(issues) and len(checked) >= effective_target and started_issues.keys() <= checked)
    if not run.review_origin and (audit or not crashed):
        # 排序结果未单独提交，只能以已有有效处置核对最新轮的报告展示。
        selected = frozen if resolution_target is None else checked
        summaries = issue_summaries(issues, frozenset() if before_resolver else selected,
                                    pending_selection=resolution_target is not None and not resolution_delivered)
        _require(audit["report"]["issues"] == list(summaries))
    if resolving:
        _require(held_seen == (run.held_charge is not None))
        _require(((review_joined or empty_verified) if run.review_origin
                  else (resolution == 5 and (bool(issues) or terminal == "cancelled") or crashed))
                 and set(succeeded) == set(batches))
        _require({f"wiki/{p.as_posix()}": digest(b) for p, b in candidate_bytes(pages).items()} == hashes)
    elif local_candidate is not None and (crashed or (
            has_local_proof and not succeeded and run.resume_stage == "extractor" and terminal == "failed"
    )):
        restored, stored_issues, _, _ = unpack(local_candidate)
        _require(all(item.version_id == root.name for item in stored_issues.values()))
        _verify_projection_delta(hashes, restored, local_candidate, local_groups, local_removals)
        if not crashed:
            CandidateFiles(root / "wiki").check(candidate_bytes(restored))
        rebound = {key: replace(item, version_id=run.run_id) for key, item in stored_issues.items()}
        _require(issues == rebound)
        for (role, batch, _), tools in local_tools.items():
            if role == "extractor" and batch in touched:
                for tool in tools:
                    if tool["source"] == root.name:
                        for group in tool["changes"]:
                            for key in group["after"]:
                                if key.startswith("page:") and key[5:] in restored and key[5:] not in touched[batch]:
                                    touched[batch].append(key[5:])
        pages = restored
    else:
        CandidateFiles(root / "wiki").check(candidate_bytes(pages))
    manifest(pages, run.run_id, evidence)
    progress = [(e["batch"], e["attempt"]) for e in events
                if e["agent"] == "extractor" and e.get("batch_state") == "succeeded"]
    _require(len(progress) == len(succeeded) and set(progress) == set(succeeded.items()))
    if resolving:
        _require(events[-1]["status"] == terminal and any(e["agent"] == "resolver" for e in events)
                 and (run.review_origin or not any(e["agent"] == "organizer" for e in events))
                 and run.review_origin == has_resolution_handoff(events))
    if run.resume_run_id is not None and not resolving:
        verified_zero_success = (
            run.resume_stage == "extractor" and has_local_proof and not succeeded
            and terminal == "failed" and bool(joined) and bool(starts)
            and events[-1].get("status") == terminal
            and all(event["agent"] in (None, "builder", "extractor") for event in events)
        )
        _require(root.name == run.resume_run_id and (
            0 < len(succeeded) < len(batches) or verified_zero_success or run.resume_stage == "extractor" and (
                crashed or terminal == "cancelled" and len(succeeded) == len(batches))))
    completed: dict[str, ExtractorResult] = {}
    covered: set[str] = set()
    for name, number in succeeded.items():
        result = receipts[name, number]
        _require(len(result.fragments) == len(batches[name]) and set(result.fragments) == batches[name]
                 and set(result.issues or ()) <= issues.keys()
                 and all(gap.fragment_id in batches[name] for gap in result.no_facts))
        completed[name] = result
        covered.update(result.fragments)
    if audit or not crashed:
        _require(audit["extracted"] == sorted(covered) and (run.review_origin or not audit["checked"]))
    else:
        _require(events[-1]["status"] == terminal)
    for name, keys in touched.items():
        touched[name] = [key for key in keys if key in pages]
    origins = dict.fromkeys(completed, root.name)
    if resolving:
        _require(prior == next(iter(run.resume_ancestors), None))
        inherited = {b: completed[b] for b in reused}
        for ancestor in run.resume_ancestors:
            _require(ancestor == prior and bool(IDENTIFIER.fullmatch(ancestor)) and ancestor != root.name)
            previous = root.parent / ancestor
            for name in ("sources.json", "batches.json"):
                current, old = (json.loads(read_bytes(r / name)) for r in (root, previous))
                _require(current.pop("run_id") == root.name and old.pop("run_id") == ancestor and current == old)
            for batch_id in inherited:
                origins[batch_id] = ancestor
            prior, inherited = _source_proof(previous, plan, inherited)
        _require(not inherited and prior is None)
    inputs = [digest(read_bytes(root / name)) for name in ("sources.json", "batches.json")] if resolving else []
    stamp = sha256(json.dumps([root.name, inputs, plan.as_payload(), join_seq, hashes, tail_hashes, origins,
                              {k: v.model_dump(mode="json") for k, v in completed.items()},
                              [i.payload() for i in issues.values()], sorted(isolated), sorted(views)],
                              sort_keys=True, ensure_ascii=False).encode()).hexdigest() if resolving else ""
    if run.resume_stage == "extractor":
        # 本次任务号会变化，因此只绑定原档案及已核对的内容，不使用新副本的版本号。
        stamp = digest(json.dumps([root.name, plan.as_payload(), join_seq, hashes, succeeded,
                                  {k: v.model_dump(mode="json") for k, v in completed.items()}],
                                  sort_keys=True, ensure_ascii=False).encode())
    started = tuple(key for key in started_issues if issues[key].outcome == "still_open")
    if resolution_target is not None:
        stamp = digest(json.dumps([stamp, resolution_target, started], ensure_ascii=False).encode())
    if committed is not None:
        stamp = digest((stamp + run.resume_receipt).encode())
        pages = restored
    if resolving and target is not None:
        _require(run.resume_baseline == stamp)
    return SavedExtraction(root.name, plan, completed, touched, stamp, len(isolated), len(views), origins,
                           join_seq, resolution_target, resolution_started or resolver_requested, started), pages, issues
