"""执行真实工具角色并管理一套待发布的候选知识。"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from contextlib import ExitStack
from collections.abc import Callable, Mapping
from dataclasses import dataclass, replace
from difflib import SequenceMatcher
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from ..infrastructure.review_resume import RestoredReview

from ..application.build_ports import AppendEvidence, CandidateAudit, EventSink, Progress, Stage, StageTask
from ..application.build_records import record
from ..domain.materials import PreparedRun, digest
from ..model_route import BANK_EVAL
from .prompts import product
from ..domain.preparation import text_lines
from .extraction_reuse import EMPTY_RESOLUTION_COMPLETE, SavedExtraction, load_extraction
from .files import _BATCH_READ_GAP_LIMIT
from .files import Document, Evidence, FileTools, Fragment, Issue, Page, PageSnapshot, QuestionDraft, RuntimeContext, Span
from .knowledge_editor import IDENTIFIER, KnowledgeEditor, path_for
from .knowledge_files import CandidateFiles, QuestionDraftFiles, read_bytes
from .knowledge_pages import (
    initial_pages, issue_summaries, manifest, redirect_issue_resolutions, render_pages, snapshot_bytes,
    pending_links, observed_splits, legacy_render_pages, unlocatable_resolutions,
)
from .resolution_round import RESOLUTION_LIMIT, checked_count, freeze, resolution_groups
from .operation_journal import _pack as pack_candidate, current_action, stage as stage_operation, unpack
from .resolution_workspace import ResolutionIsolationFailure, project_resolution
from .loop import BUILD_TOOL_TITLES, BuildToolFailure, ToolLoop, ToolStallFailure
from .batch_diagnostic import BatchDiagnostic, BatchDraftFailure
from .limits import current_meter
from .prompts.knowledge import SYSTEM, general_prompt
from .protocol import JsonObject, RejectedModelReply, Role, RuntimeFailure
from .restore_resolved import OrganizerHandoff, load_resolved
from .review_checkpoint import ReviewProof, ReviewRead, stale_reads
from .schema import AnalyzerResult, ExtractorResult, RESULTS

_STAGE_TITLE = {"extractor": "提取", "resolver": "解疑", "analyzer": "核查", "organizer": "整理"}
_KNOWLEDGE_WRITERS: frozenset[Role] = frozenset(("extractor", "resolver", "analyzer", "organizer"))
_GUIDE_WRITERS: frozenset[Role] = frozenset(("analyzer", "organizer"))


@dataclass(frozen=True)
class _SerializedPage:
    snapshot: PageSnapshot  # 当前已提交修订的不可变快照。
    path: Path  # 文件路径与源资料同页绑定。
    content: bytes  # 原序列化器按 UTF-8 写出的完整内容。
    content_digest: str  # 仅用于期望值，实际磁盘正文仍独立核验。

    @classmethod
    def from_page(cls, page: PageSnapshot) -> _SerializedPage:
        content = snapshot_bytes(page)
        return cls(page, path_for(page.info, page.source_doc_id), content, digest(content))


def _candidate_file_bytes(serialized: Mapping[str, _SerializedPage]) -> dict[Path, bytes]:
    return {entry.path: entry.content for entry in serialized.values()}


class _SharedAttempt:
    def __init__(self, worker: KnowledgeWorker) -> None:
        self.worker = worker  # 所属构建唯一候选区。
        self.review_reads: list[ReviewRead] = []  # 只保留实际交付给角色的行段摘要。
        self._observed_pages: set[tuple[str, int, Span]] = set()  # 已归档的模型候选页查读位置和修订号。
        self._observed_issues: set[tuple[str, int]] = set()  # 已归档的疑问编号和修订号。
        self.resolving = False  # 仅新版集中解疑使用独立正文工作区。
        self.resolver_pages: dict[str, PageSnapshot] = {}  # 按页保存角色现行工作正文。
        self.resolver_revisions: dict[str, int] = {}  # 与正式候选修订分开，绑定角色实际查读。
        self.resolver_origins: dict[str, tuple[int | None, ...]] = {}  # 正文逐行来源，空值代表进入解疑前已有。
        self.resolver_sequence = 0  # 本次集中解疑工作区的单调修改序号。
        self.resolver_submissions: dict[str, int] = {}  # 每个疑问的最后生效提交序号。
        self.resolver_page_submissions: dict[str, int] = {}  # 每页前一个有效提交序号，与工作修改序号区分。
        self.active = True  # 失败或完成后立刻关闭写权限。

    def pages(self) -> tuple[Page, ...]:
        if self.resolving:
            return self.worker._authorized_pages(self.resolver_pages, self.resolver_revisions)
        return self.worker._authorized_pages()

    def issues(self) -> tuple[Issue, ...]:
        return tuple(self.worker._issues.values())

    def issue_revision(self, issue_id: str) -> int:
        return self.worker._issue_revisions.get(issue_id, 0)

    def question_draft(self, path: str) -> QuestionDraft:
        if not self.active or self.worker._unsafe:
            raise RuntimeFailure("FORBIDDEN")
        return self.worker._drafts.get(path)

    def save_question_draft(
        self, path: str, expected: int, content: str | None, call_id: str | None,
    ) -> QuestionDraft:
        if not self.active or self.worker._unsafe:
            raise RuntimeFailure("FORBIDDEN")
        try:
            return self.worker._drafts.save(path, expected, content, call_id)
        except (OSError, UnicodeError):
            self.worker._unsafe = True
            raise RuntimeFailure("FORBIDDEN") from None

    def observe(self, page: Page, span: Span, lines: tuple[str, ...], call_id: str | None) -> None:
        key = (page.info.id, page.revision, span)
        if key not in self._observed_pages:
            record("读入候选页修订", page_id=page.info.id, revision=page.revision, start=span.start, end=span.end,
                   call_id=call_id)
            self._observed_pages.add(key)
            self.review_reads.append(ReviewRead.capture(page.info.id, page.revision, span, lines,
                                                        page.evidence, page.source_doc_id))

    def review_gaps(self) -> tuple[tuple[str, Span], ...]:
        """只提示仍可原位重读的失效区间。仅在本次核查提交前核对。"""
        result: list[tuple[str, Span]] = []
        pages = self.worker._pages
        for item in stale_reads(tuple(self.review_reads), pages):
            page = pages.get(item.key)
            if page is None:
                continue
            if (item.key == "_index" and page.info.category == "index" and page.lines
                    and not page.evidence and page.source_doc_id is None and item.end > len(page.lines)):
                result.append((item.key, Span(1, len(page.lines))))
            elif 1 <= item.start <= item.end <= len(page.lines):
                result.append((item.key, Span(item.start, item.end)))
            else:
                continue
            if len(result) >= _BATCH_READ_GAP_LIMIT:
                break
        return tuple(dict.fromkeys(result))

    def observe_issue(self, issue: Issue, call_id: str | None) -> None:
        revision = self.worker._issue_revisions.get(issue.id, 1)
        key = (issue.id, revision)
        if key not in self._observed_issues:
            record("读入构建疑问修订", issue_id=issue.id, revision=revision, call_id=call_id)
            self._observed_issues.add(key)

    def dependencies(self) -> dict[str, object]:
        return {"pages": sorted((key, revision, span.start, span.end)
                                for key, revision, span in self._observed_pages),
                "issues": sorted(self._observed_issues)}

    def commit(
        self, pages: tuple[PageSnapshot, ...], removed: tuple[str, ...], issues: tuple[Issue, ...],
        operation: str, call_id: str | None,
    ) -> None:
        if not self.active or self.worker._unsafe:
            raise RuntimeFailure("FORBIDDEN")
        if self.resolving:
            if removed or issues:
                raise RuntimeFailure("FORBIDDEN")
            for page in pages:
                self._stage_resolution_page(page, operation, call_id)
            return
        following: dict[str, PageSnapshot | None] = {key: None for key in removed}
        following.update((item.info.id, item) for item in pages)
        self.worker._commit(following, {item.id: item for item in issues}, operation, call_id, self.dependencies())

    def _resolver_transaction(self) -> None:
        action = current_action.get()
        if action is None or action.is_enlisted(self):
            return
        fields: tuple[dict[str, Any], ...] = (self.resolver_pages, self.resolver_revisions, self.resolver_origins,
                  self.resolver_submissions, self.resolver_page_submissions)
        previous = tuple(values.copy() for values in fields)
        sequence = self.resolver_sequence

        def rollback() -> None:
            for values, before in zip(fields, previous, strict=True):
                values.clear()
                values.update(before)
            self.resolver_sequence = sequence

        action.enlist(self, rollback)

    def replay_tool_effects(self, effects: list[dict[str, Any]]) -> None:
        """恢复已生效的角色内草稿和解疑工作区，候选正文由候选提交链恢复。"""
        for effect in effects:
            kind, data = effect["kind"], effect["data"]
            if kind == "疑问草稿变更":
                self.worker._drafts.restore(data["path"], data["revision"], data["before"], data["after"])
                continue
            if not self.resolving or data["sequence"] != self.resolver_sequence + 1:
                raise RuntimeFailure("INVALID_RESULT")
            self.resolver_sequence = data["sequence"]
            if kind == "解疑暂存文件变更":
                key, snapshot, origins = effect["recovery"]
                pages, _, revisions, _ = unpack({"page:" + key: snapshot})
                page, revision = pages[key], revisions[key]
                if (len(origins) != len(page.lines) or revision != data["after_revision"]
                        or digest(snapshot_bytes(page)) != data["after_sha256"]):
                    raise RuntimeFailure("INVALID_RESULT")
                previous = self.resolver_pages.get(key)
                if previous is not None and digest(snapshot_bytes(previous)) != data["before_sha256"]:
                    raise RuntimeFailure("INVALID_RESULT")
                self.resolver_pages[key] = page
                self.resolver_revisions[key] = revision
                self.resolver_origins[key] = tuple(origins)
            elif kind == "解疑逐问提交":
                self.resolver_submissions[data["issue_id"]] = self.resolver_sequence
                for item in data["changes"]:
                    self.resolver_page_submissions[item["page_id"]] = self.resolver_sequence
            else:
                raise RuntimeFailure("INVALID_RESULT")

    def _stage_resolution_page(self, page: PageSnapshot, operation: str, call_id: str | None) -> None:
        from .archive import current_call

        key = page.info.id
        previous = self.resolver_pages.get(key, self.worker._pages.get(key))
        if previous == page:
            return
        old_revision = self.resolver_revisions.get(key, self.worker._revisions.get(key, 0))
        before, after = (snapshot_bytes(previous) if previous is not None else None), snapshot_bytes(page)
        self._resolver_transaction()
        self.resolver_sequence += 1
        call_id = call_id or current_call.get()
        self.resolver_pages[key] = page
        self.resolver_revisions[key] = old_revision + 1
        prior_lines = previous.lines if previous is not None else ()
        previous_origins = self.resolver_origins.get(key, (None,) * len(prior_lines))
        origins: list[int | None] = [self.resolver_sequence] * len(page.lines)
        for old_start, new_start, size in SequenceMatcher(None, prior_lines, page.lines, autojunk=False).get_matching_blocks():
            origins[new_start:new_start + size] = previous_origins[old_start:old_start + size]
        self.resolver_origins[key] = tuple(origins)
        try:
            data = dict(sequence=self.resolver_sequence, call_id=call_id, operation=operation,
                        path=f"wiki/{path_for(page.info, page.source_doc_id).as_posix()}", before_revision=old_revision,
                        after_revision=old_revision + 1, before=None if before is None else before.decode(), after=after.decode(),
                        before_sha256=None if before is None else digest(before), after_sha256=digest(after))
            action = current_action.get()
            if action is None:
                record("解疑暂存文件变更", **data)
            else:
                action.note_effect("解疑暂存文件变更", recovery=(key, pack_candidate(page, old_revision + 1), origins), **data)
        except (OSError, UnicodeError):
            self.worker._unsafe = True
            raise ResolutionIsolationFailure() from None

    def submit_resolution(self, issue: Issue, rows: tuple[int, ...], proofs: list[JsonObject]) -> None:
        from .archive import current_call

        if not self.active or not self.resolving or self.worker._unsafe:
            raise RuntimeFailure("FORBIDDEN")
        worker = self.worker
        self._resolver_transaction()
        changes: dict[str, PageSnapshot | None] = {}
        revisions: list[dict[str, object]] = []
        try:
            if issue.target is not None and issue.target in self.resolver_pages:
                key = issue.target
                before = worker._pages.get(key)
                working = self.resolver_pages[key]
                after = project_resolution(before, working, rows, set(worker._pages) | {key})
                if after != before:
                    changes[key] = after
                    old = snapshot_bytes(before) if before is not None else None
                    new = snapshot_bytes(after)
                    work_origins = self.resolver_origins[key]
                    origins = {line: seq for line, seq in zip(working.lines, work_origins, strict=True) if seq is not None}
                    relevant_changes = {origins[line] for line in after.lines if line in origins
                                        and (before is None or line not in before.lines)}
                    prior_lines = before.lines if before is not None else ()
                    edits = [{"start": left + 1, "before": prior_lines[left:right], "after": after.lines[start:end]}
                             for tag, left, right, start, end in SequenceMatcher(
                                 None, prior_lines, after.lines, autojunk=False,
                             ).get_opcodes() if tag != "equal"]
                    revisions.append({"page_id": key, "path": f"wiki/{path_for(after.info, after.source_doc_id).as_posix()}",
                                      "before_revision": worker._revisions.get(key, 0),
                                      "after_revision": worker._revisions.get(key, 0) + 1,
                                      "work_revision": self.resolver_revisions[key],
                                      "work_sequences": sorted(relevant_changes),
                                      "previous_submission": self.resolver_page_submissions.get(key),
                                      "before_sha256": None if old is None else digest(old), "after_sha256": digest(new),
                                      "edits": edits})
            candidate = {**worker._pages, **{key: page for key, page in changes.items() if page is not None}}
            issues = {item.id: item for item in worker._issues.values() if item.target in changes}
            issues[issue.id] = issue
            if unlocatable_resolutions(candidate, issues):
                raise ResolutionIsolationFailure()
            previous = worker._issues[issue.id]
            issue_revision = worker._issue_revisions.get(issue.id, 1)
            call_id = current_call.get()
            worker._commit(changes, {issue.id: issue}, "解疑处置生效", call_id, self.dependencies(),
                           {"rows": rows, "proofs": proofs, "changes": revisions, "sequence": self.resolver_sequence + 1})
            self.resolver_sequence += 1
            data = dict(issue_id=issue.id, sequence=self.resolver_sequence, call_id=call_id,
                        before_revision=issue_revision, after_revision=issue_revision + 1,
                        previous_submission=self.resolver_submissions.get(issue.id), before=previous.payload(),
                        result=issue.payload(), rows=rows, facts=issue.resolution_facts, trace=issue.resolution_trace,
                        proofs=proofs, changes=revisions)
            action = current_action.get()
            if action is None:
                record("解疑逐问提交", **data)
            else:
                action.note_effect("解疑逐问提交", **data)
            self.resolver_submissions[issue.id] = self.resolver_sequence
            for key in changes:
                self.resolver_page_submissions[key] = self.resolver_sequence
        except (OSError, UnicodeError, RuntimeFailure):
            worker._unsafe = True
            raise ResolutionIsolationFailure() from None

    def finish_resolution(self, groups: dict[str, list[str]]) -> None:
        worker = self.worker
        if unlocatable_resolutions({**worker._pages, **self.resolver_pages}, worker._issues):
            raise RuntimeFailure("INVALID_RESULT")
        try:
            worker._commit(self.resolver_pages, {}, "解疑成功交付正文", reads=self.dependencies())
            record("解疑完成实核", groups=groups)
        except (OSError, UnicodeError, RuntimeFailure):
            worker._unsafe = True
            raise ResolutionIsolationFailure() from None

    def discard_resolution(self) -> None:
        isolated = [key for key, page in self.resolver_pages.items() if self.worker._pages.get(key) != page]
        if isolated:
            record("隔离解疑未交付文件", page_ids=sorted(isolated),
                   work_revisions={key: self.resolver_revisions[key] for key in isolated})


class KnowledgeWorker:
    """各批独立工具上下文，同步共享已核验的局部编辑。"""

    _public_file_tools = True

    def __init__(self, loop: ToolLoop, run: PreparedRun, raw_root: Path, wiki_root: Path, emit: EventSink) -> None:
        from .build_files import fragment_file_key

        self._loop = loop  # 角色使用已注入的运行时模型适配器。
        self._run = run  # 外发确认后的本次构建快照。
        self._raw_root = raw_root.absolute()  # 本次中文标准文本的受控根目录。
        self._files = CandidateFiles(wiki_root.absolute())  # 本次知识文件的受控根目录。
        if self._raw_root.is_relative_to(self._files.root) or self._files.root.is_relative_to(self._raw_root):
            raise RuntimeFailure("FORBIDDEN")
        self._emit = emit  # 由应用持久化的脱敏进度出口。
        self._active: set[tuple[Stage, str | None]] = set()  # 正在运行的角色及批次，防止重复派发。
        self._unsafe = False  # 单次提交后无法确认候选文件或其变更档案的完整性。
        self._revisions: dict[str, int] = {}  # 每页已提交的候选修订号。
        self._issue_revisions: dict[str, int] = {}  # 每个已提交的共享疑问修订号。
        self._pages: dict[str, PageSnapshot] = {}  # 已写盘并回读的候选快照。
        self._serialized_pages: dict[str, _SerializedPage] = {}  # 只保留各页当前提交，不累积历史修订。
        self._issues: dict[str, Issue] = {}  # 成功合入的疑问，按发现次序保存。
        self._inherited_issues, self._inherited_resolved = (
            run.derived_base.start_issues(run.run_id) if run.derived_base else ({}, frozenset())
        )
        self._new_discoveries: set[str] = set()  # 仅本轮草稿首次登记的编号，排除继承条目和既有处置。
        self._selected: frozenset[str] = frozenset()  # 集中解疑实际选中的疑问编号。
        self._resolved_counts: tuple[int, int, int] = (0, 0, 0)  # 集中解疑结束时三类处置数量。
        self._resolver_interruption: str | None = None  # 只保存可公开的中断原因。
        self._resolver_finished = False  # 只有解疑成功完成才按完成口径汇总。
        self._resolver_target: int | None = None  # 按十项选题时实际需要完成的项数。
        self._resolution_progress: str | None = None  # 已对外发布的最新脱敏进度。
        self._resolver_started = False  # 集中解疑只进入一次，失败也不重新打开。
        self._resolver_frozen: frozenset[str] = frozenset()  # 解疑阶段开始时的完整逐号对账范围。
        self._organizer_started = False  # 整理不重复进入。
        self._before_organizing: dict[str, PageSnapshot] = {}  # 整理开始时的不可变快照，供拆分查证。
        self._organizer_read: set[str] = set()
        self._organizer_written: set[str] = set()
        self._organized = False  # 整理已通过工具及文件核验。
        self._organizer_handoff: OrganizerHandoff | None = None  # 仅同一任务的中断整理可消耗一次此交接。
        self._extracted: set[str] = set()  # 成功完整提取的不同正文片段编号。
        self._checked: set[str] = set()  # 成功完整核查的不同正文片段编号。
        self._no_facts: dict[tuple[Stage, str], str] = {}  # 角色与片段对应的无事实理由。
        self._source_names = {doc.doc_id: doc.source.display_name for doc in run.documents}
        self._evidence_text: dict[str, tuple[str, str]] = {}  # 证据编号对应资料和原文可核对行段。

        self._batches: dict[str, frozenset[str]] = {}  # 本次准备阶段确认的批次及正文片段编号。
        self._retry_errors: dict[tuple[Stage, str], str | BatchDiagnostic] = {}  # 首轮失败的固定原因或脱敏位置。
        self._documents = self._bind_documents()
        self._issue_sources = {part.id: fragment_file_key(doc, part) for doc in self._documents for part in doc.fragments}
        draft_root = self._files.root.parent / "question_drafts"
        if (self._files.root == draft_root or self._raw_root.is_relative_to(draft_root)
                or draft_root.is_relative_to(self._raw_root)):
            raise RuntimeFailure("FORBIDDEN")
        self._drafts = QuestionDraftFiles(draft_root, tuple(self._issue_sources.values()))
        self._expected = frozenset(part for parts in self._batches.values() for part in parts)
        self.saved: SavedExtraction | None = None  # 当前任务核验通过的提取快照。
        self.review_overlay: RestoredReview | None = None  # 只由服务端受理时核准。
        self.resume_committed: dict[str, str] | None = None  # 当前事务核实的原段逐题提交副本。
        self.resume_local_tools: dict[tuple[str, str | None, int], list[dict[str, Any]]] | None = None
        self.resume_local_candidate: dict[str, str] | None = None
        self.resume_root: Path | None = None  # 仅由受理后的服务按同库任务编号派生。

    def restore_extraction(self, source: Path) -> SavedExtraction:
        """只给新任务装入一份候选。批次覆盖由图节点逐批核对后再登记。"""
        if self.saved is not None or self._pages or self._active:
            raise RuntimeFailure("FORBIDDEN")
        self._check_raw()
        saved, pages, issues = load_extraction(source, self._files.root.parent, self._run,
                                               general_materials=self._loop.general_materials, committed=self.resume_committed,
                                               local_tools=self.resume_local_tools, local_candidate=self.resume_local_candidate)
        if self._run.resume_segment:
            overlay = self.review_overlay
            if (not overlay or overlay.stamp != self._run.segment_stamp
                    or tuple(sorted(overlay.checks)) != self._run.resumed_checks):
                raise RuntimeFailure("INVALID_RESULT")
            pages, issues = overlay.pages, overlay.issues
        # 原汇合点已按旧文本和摘要逐件核实。运行规范只在新副本更新，
        # 防止核查回读历史规范时又收到已经撤销的草稿分列提示。
        current_schema = initial_pages(general_materials=self._loop.general_materials)["_schema"]
        if pages["_schema"] != current_schema:
            record("续接规范更新", previous=digest(snapshot_bytes(pages["_schema"])),
                   current=digest(snapshot_bytes(current_schema)))
            pages = {**pages, "_schema": current_schema}
        self._files.initialize()
        self._commit(pages, issues, "复用已提交候选")
        record("复用候选", source=saved.source, touched=saved.touched, frozen_question_text=True, issues=[
            {"id": issue.id, "batch": issue.batch_id, "arguments": {
                "fragment_id": issue.fragment_id, "question": issue.question,
                "citations": list(issue.citations), "needed": issue.needed,
            }} for issue in issues.values() if issue.id not in self._inherited_issues
        ])
        self.saved = saved
        return saved

    def restore_resolved(self, source: Path) -> None:
        """同一构建从隔离档案恢复，仅继续尚无成功覆盖的核查。"""
        self._restore_candidate(source, organizing=False)

    def restore_organizing(self, source: Path) -> None:
        """沿用已完成的实际核查和已提交的整理写入，继续原整理尝试。"""
        self._restore_candidate(source, organizing=True)

    def _restore_candidate(self, source: Path, *, organizing: bool) -> None:
        target = self._files.root.parent.resolve()
        archive = source.resolve()
        if (self.saved is not None or self._pages or self._active or self._unsafe
                or self._raw_root.resolve() != target / "text" or self._files.root.resolve() != target / "wiki"
                or target.is_relative_to(archive) or archive.is_relative_to(target)):
            raise RuntimeFailure("FORBIDDEN")
        self._check_raw()
        checkpoint = load_resolved(source.absolute(), target, self._run, organizing=organizing)
        serialized = {key: _SerializedPage.from_page(page) for key, page in checkpoint.pages.items()}
        files = _candidate_file_bytes(serialized)
        self._files.initialize()
        group = stage_operation({}, {}, checkpoint.pages, checkpoint.issues,
                                {k: n - 1 for k, n in checkpoint.page_revisions.items()},
                                {k: n - 1 for k, n in checkpoint.issue_revisions.items()}, "复用已解疑候选", None)
        self._files.commit({}, files)
        if group:
            record("提交候选操作", group_id=group)
        try:
            # 原记录保留各次提交及其前后内容。装入本机隔离目录仅登记对原操作的引用。
            handoff = checkpoint.organizer
            record("接续恢复整理候选" if handoff else "接续恢复已解疑候选", source=self._run.run_id,
                   checkpoint_seq=handoff.sequence if handoff else checkpoint.sequence,
                   carried_sequences=list(checkpoint.carried),
                   snapshot={f"wiki/{path.as_posix()}": digest(content) for path, content in files.items()})
        except (OSError, UnicodeError):
            self._unsafe = True
            raise RuntimeFailure("FORBIDDEN") from None
        self._pages, self._issues = checkpoint.pages, checkpoint.issues
        self._serialized_pages = serialized
        self._revisions, self._issue_revisions = checkpoint.page_revisions, checkpoint.issue_revisions
        self._selected, self._resolved_counts = checkpoint.selected, checkpoint.counts
        self._resolver_started = self._resolver_finished = True
        self._organizer_handoff = checkpoint.organizer
        self._organizer_started = checkpoint.organizer is not None
        self._extracted = {part for result in checkpoint.extraction.values() for part in result.fragments}
        self._checked = {part for result in checkpoint.analysis.values() for part in result.fragments}
        self._no_facts = {("extractor", gap.fragment_id): gap.reason
                          for result in checkpoint.extraction.values() for gap in result.no_facts}
        self._no_facts.update({("analyzer", gap.fragment_id): gap.reason
                               for result in checkpoint.analysis.values() for gap in result.no_facts})

    def next_withdrawal_sources(self) -> tuple[str, ...]:
        from ..application.withdrawal_plan import discover

        plan, base = self._run.withdrawal, self._run.derived_base
        if plan is None or base is None or not self._run.withdrawal_sources or not self._run.inherited_batches:
            return ()
        expanded = discover(base, plan, tuple(self._pages.values()), original=self._run.withdrawal_sources)
        return expanded.late_doc_ids[len(plan.late_doc_ids):]

    def bind_withdrawal(self, run: PreparedRun) -> None:
        """提取汇合后再更新工作者授权。保留原件、已提交页面及已完成记录。"""
        if not run.withdrawal or self._resolver_started or self._active or run.run_id != self._run.run_id:
            raise RuntimeFailure("INVALID_RESULT")
        self._run = run
        self._evidence_text.clear()
        self._documents = self._bind_documents()
        self._expected = frozenset(part for parts in self._batches.values() for part in parts)
        moved = {p.fragment_id: b.batch_id for b in run.batches for p in b.fragments}
        changes = {k: replace(q, batch_id=moved[q.fragment_id]) for k, q in self._issues.items()
                   if q.fragment_id in moved and moved[q.fragment_id] != q.batch_id}
        if changes:
            self._commit({}, changes, "撤回补查更新疑问批次")

    def _bind_documents(self) -> tuple[Document, ...]:
        if not IDENTIFIER.fullmatch(self._run.run_id) or len(self._source_names) != len(self._run.documents):
            raise RuntimeFailure("INVALID_RESULT")
        doc_evidence: dict[str, tuple[Evidence, ...]] = {}
        sizes: dict[str, int] = {}
        for doc in self._run.documents:
            if not IDENTIFIER.fullmatch(doc.doc_id):
                raise RuntimeFailure("INVALID_RESULT")
            lines = text_lines(doc.text)
            sizes[doc.doc_id] = len(lines)
            evidence: list[Evidence] = []
            for citation in doc.citations:
                span = Span(*citation.zh)
                if (citation.doc_id != doc.doc_id or not IDENTIFIER.fullmatch(citation.cid)
                        or citation.cid in self._evidence_text or not Span(1, len(lines)).covers(span)):
                    raise RuntimeFailure("INVALID_RESULT")
                self._evidence_text[citation.cid] = (doc.doc_id, "\n".join(lines[span.start - 1:span.end]))
                evidence.append(Evidence(citation.cid, span))
            doc_evidence[doc.doc_id] = tuple(evidence)

        fragments: defaultdict[str, list[Fragment]] = defaultdict(list)
        identifiers: set[str] = set()
        assigned_citations: set[str] = set()
        batch_ids: set[str] = set()
        active_batches = {batch.batch_id for batch in self._run.batches}
        for batch in (*self._run.inherited_batches, *self._run.batches):
            if not IDENTIFIER.fullmatch(batch.batch_id) or batch.batch_id in batch_ids or not batch.fragments:
                raise RuntimeFailure("INVALID_RESULT")
            batch_ids.add(batch.batch_id)
            if batch.batch_id in active_batches:
                self._batches[batch.batch_id] = frozenset(part.fragment_id for part in batch.fragments)
            for part in batch.fragments:
                span = Span(part.start, part.end)
                context = tuple(Span(*position) for position in part.context)
                size = sizes.get(part.doc_id, 0)
                expected = tuple(item.id for item in doc_evidence.get(part.doc_id, ()) if span.covers(item.span))
                if (not IDENTIFIER.fullmatch(part.fragment_id) or part.fragment_id in identifiers
                        or not Span(1, size).covers(span) or any(not Span(1, size).covers(value) for value in context)
                        or not expected or expected != part.citation_ids or assigned_citations.intersection(expected)):
                    raise RuntimeFailure("INVALID_RESULT")
                identifiers.add(part.fragment_id)
                assigned_citations.update(expected)
                fragments[part.doc_id].append(Fragment(part.fragment_id, batch.batch_id, span, context,
                                                       part.source_header, part.segment, part.segment_count))
        if not identifiers or assigned_citations != self._evidence_text.keys() or fragments.keys() != sizes.keys():
            raise RuntimeFailure("INVALID_RESULT")
        for parts in fragments.values():
            ordered = sorted(parts, key=lambda part: part.span.start)
            if any(previous.span.end >= current.span.start for previous, current in zip(ordered, ordered[1:])):
                raise RuntimeFailure("INVALID_RESULT")
        return tuple(Document(doc.doc_id, self._run.run_id, Path(doc.doc_id + ".txt"), tuple(fragments[doc.doc_id]),
                              doc_evidence[doc.doc_id], source_digest=digest(doc.text.encode("utf-8")))
                     for doc in self._run.documents)

    def _check_raw(self) -> None:
        for source, authorized in zip(self._run.documents, self._documents, strict=True):
            if read_bytes(self._raw_root / authorized.path) != source.text.encode("utf-8"):
                raise RuntimeFailure("INVALID_RESULT")

    @staticmethod
    def _checkpoint(stop: asyncio.Event) -> None:
        if stop.is_set():
            raise RuntimeFailure("CANCELLED")
        meter = current_meter()
        if meter is not None:
            meter.check_dispatch()
            meter.checkpoint()

    def _authorize(self, stage: StageTask) -> frozenset[str]:
        role = stage.agent
        expected = self._batches.get(stage.batch) if stage.batch is not None else None
        if role in ("extractor", "analyzer"):
            if expected is None or stage.attempt not in (1, 2):
                raise RuntimeFailure("FORBIDDEN")
            covered = self._extracted if role == "extractor" else self._checked
            if covered.intersection(expected) or (role == "extractor" and self._resolver_started):
                raise RuntimeFailure("INVALID_RESULT")
            if role == "analyzer" and (not self._resolver_started or self._organizer_started
                                       or (not BANK_EVAL and not self._resolver_finished)
                                       or ("resolver", None) in self._active):
                raise RuntimeFailure("INVALID_RESULT")
            return expected
        if stage.batch is not None or stage.attempt != 1 or self._extracted != self._expected:
            raise RuntimeFailure("FORBIDDEN")
        if role == "resolver" and not self._resolver_started:
            return frozenset()
        if (role == "organizer" and self._resolver_started and self._checked
                and (not self._organizer_started or self._organizer_handoff is not None)
                and not any(agent == "analyzer" for agent, _ in self._active)):
            return frozenset()
        raise RuntimeFailure("INVALID_RESULT")

    def _authorized_pages(
        self, working: Mapping[str, PageSnapshot] | None = None, revisions: Mapping[str, int] | None = None,
    ) -> tuple[Page, ...]:
        pages: list[Page] = []
        for item in (self._pages if working is None else {**self._pages, **working}).values():
            category = item.info.category
            writers = (_GUIDE_WRITERS if category in ("index", "guide") else
                       frozenset() if category in ("schema", "open_questions") else _KNOWLEDGE_WRITERS)
            evidence = () if category == "open_questions" else item.evidence
            entry = self._serialized_pages.get(item.info.id)
            if entry is None or entry.snapshot is not item:
                entry = _SerializedPage.from_page(item)
            pages.append(Page(item.info, self._run.run_id, "candidate", entry.path,
                              evidence, writers, item.source_doc_id, content_digest=entry.content_digest,
                              revision=(revisions or {}).get(item.info.id, self._revisions.get(item.info.id, 1))))
        return tuple(pages)

    def _resolution_groups(self) -> dict[str, list[str]]:
        return resolution_groups(self._issues, self._resolver_frozen)

    def _update_resolution_selection(self, groups: dict[str, list[str]]) -> None:
        if self._resolver_target is not None:
            self._selected = frozenset((*groups["resolved"], *groups["unresolvable"]))

    async def _emit_resolution_progress(self) -> None:
        if self._resolver_target is None:
            return
        groups = self._resolution_groups()
        checked = checked_count(groups)
        remaining = max(0, self._resolver_target - checked)
        unresolved = len(groups["still_open"])
        total = len(self._resolver_frozen)
        message = f"解疑进度：已查 {checked} / {self._resolver_target} 项，待查名额 {remaining} 项，未处理 {unresolved} 项（全清单 {total} 项）。"
        if self._resolver_finished:
            message += f"其中未入选 {unresolved} 项。"
        if message != self._resolution_progress:
            await self._emit(Progress("解疑", message, "resolver"))
            self._resolution_progress = message

    def _task_text(self, stage: StageTask, handoff: OrganizerHandoff | None = None) -> str:
        verified = [batch for batch, parts in self._batches.items() if parts.issubset(self._checked)]
        directory = f"batches/{stage.batch}/" if stage.batch is not None else "batches/"
        resolution = "集中解疑已完成" if self._resolver_finished else "集中解疑未完成，请核对已有处置和未处理疑问"
        replacements = {
            "批次目录": directory, "知识库目录": "wiki/", "批次数": str(len(self._batches)),
            "解疑状态": resolution, "核查者总数": str(len(self._batches)), "已完成数": str(len(verified)),
        }
        instruction = stage.task
        for label, value in replacements.items():
            instruction = instruction.replace("{" + label + "}", value)
        task: dict[str, object] = {"任务": instruction, "知识库目录": "wiki/"}
        if self._run.withdrawal is not None:
            task["撤回重写页"] = self._run.withdrawal.rebuild_page_ids
            task["撤回退出页"] = self._run.withdrawal.retired_page_ids
        elif base := self._run.derived_base:
            task["维护范围"] = {
                "基版": base.run_id, "继承原件": [doc.doc_id for doc in base.documents],
                "本轮新增原件": [doc.doc_id for doc in self._run.documents[len(base.documents):]],
                "说明": "继承原件供查证。提取与核查只交付本轮新件，集中解疑和整理覆盖整个候选。",
            }
        if stage.batch is not None or stage.agent == "resolver":
            task["原文目录"] = directory
        if stage.agent == "resolver":
            task["实际冻结疑问数"] = len(self._resolver_frozen)
            if self._resolver_target is not None:
                checked = checked_count(self._resolution_groups())
                task["本轮目标数"] = self._resolver_target
                task["本轮已有有效处置数"] = checked
                task["本轮剩余名额"] = max(0, self._resolver_target - checked)
            prior_segment = self.review_overlay or self.saved
            if (prior_segment and self._resolver_target is None and not BANK_EVAL
                    and (self.review_overlay or self.saved and self.saved.resolution_started)):
                task["原轮续接"] = "原段已冻结全查，本次沿用该范围和已核实处置，查完原段剩余编号。"
            elif any(self._issues[key].outcome != "still_open" for key in self._resolver_frozen):
                task["原轮续接"] = "保留已核实的处置并计入原轮已查数，收尾按全部冻结编号统计。"
            if prior_segment and prior_segment.resolution_started_issues:
                task["原段已开始且仍待查的编号"] = [key for key in prior_segment.resolution_started_issues
                                                      if key in self._resolver_frozen and self._issues[key].outcome == "still_open"]
        if stage.agent == "analyzer":
            task["解疑状态"] = resolution
            if stage.batch and ("analyzer", stage.batch) in self._retry_errors:
                task["前次失败续作"] = (
                    "保留已提交的更正。按原任务核查本批原文及当前页，发现错漏才修改并回读。"
                )
            if self._resolver_frozen and not self._resolver_finished:
                task["按已生效处置实核数量"] = {outcome: len(ids) for outcome, ids in self._resolution_groups().items()}
        if stage.agent == "organizer":
            task["核查总数"] = len(self._batches)
            task["实际完成数"] = len(verified)
            if self._public_file_tools and not BANK_EVAL:
                task["原文目录"] = directory
                task["原文查阅"] = "仅按需查读本次获准挂载的原件。"
            if self.review_overlay:
                task["接续整理"] = "从现有候选接续，遵守全部整理要求。已完整准确的内容无需为改写措辞而重写。"
            if handoff is not None:
                task["同一整理尝试接续"] = {
                    "已提交编辑的页面": handoff.writes,
                    "接续要求": "从当前已提交的候选接续。先查读要修改的文件，编辑后按回执回读。",
                }
        if stage.agent == "extractor" and stage.batch and self.saved is not None:
            task["前次已写入的相关页"] = [
                {"page_id": key, "line_count": len(self._pages[key].lines)}
                for key in self.saved.touched[stage.batch] if key in self._pages
            ]
            task["前次本批已登记的疑问编号"] = [q.id for q in self._issues.values() if q.batch_id == stage.batch]
            task["复测指引"] = ("之前没有完整结束，已提交的修改仍在。先读规范和本批原文，再核对已有页中引用本批的行。可同轮读多个短页。"
                               "已有的事实和疑问无需重复创建，只纠错、补缺并回读变更，确认本批完整后提交。")
        if stage.batch is not None and stage.attempt == 2:
            key = (stage.agent, stage.batch)
            error = self._retry_errors.get(key)
            guidance = ("前次尝试已关闭，已提交的页面和事实仍在。请按原文回执核对本批已有疑问草稿，编辑或撤销误写。"
                        "重新读取规范、本批正文和相关页，核对已有内容，只补写或纠正缺项，局部编辑后回读。")
            if isinstance(error, BatchDiagnostic):
                task["上次中止原因"] = str(error)
                task["补跑指引"] = guidance + error.correction + "重新完整提交本批。条目序号对应前一次提交的原始分组数组。"
            else:
                task["上次中止原因"] = error or "未通过阶段检查"
                task["补跑指引"] = guidance
        return json.dumps(task, ensure_ascii=False)

    def _commit(
        self, changes: Mapping[str, PageSnapshot | None], issues: Mapping[str, Issue | None],
        operation: str, call_id: str | None = None, reads: object = (), evidence: object = (),
    ) -> None:
        from .archive import record_change

        next_pages = self._pages.copy()
        serialized = self._serialized_pages.copy()
        for key, page in changes.items():
            if page is None:
                next_pages.pop(key, None)
                serialized.pop(key, None)
            elif page != self._pages.get(key):
                next_pages[key] = page
                serialized[key] = _SerializedPage.from_page(page)
        next_issues = self._issues.copy()
        for key, issue in issues.items():
            if issue is None:
                next_issues.pop(key, None)
            else:
                next_issues[key] = issue
        previous = _candidate_file_bytes(self._serialized_pages)
        following = _candidate_file_bytes(serialized)
        if len(following) != len(next_pages):
            raise RuntimeFailure("INVALID_RESULT")
        if ("organizer", None) in self._active and call_id is not None:
            self._organizer_written.update(key for key in changes if self._pages.get(key) != next_pages.get(key))
        group = stage_operation(self._pages, self._issues, next_pages, next_issues, self._revisions,
                                self._issue_revisions, operation, call_id, reads, evidence)
        action = current_action.get()
        if action is not None:
            saved_pages, saved_issues, saved_serialized = self._pages, self._issues, self._serialized_pages
            saved_revisions, saved_issue_revisions = self._revisions.copy(), self._issue_revisions.copy()

            def restore() -> None:
                self._pages, self._issues, self._serialized_pages = saved_pages, saved_issues, saved_serialized
                self._revisions, self._issue_revisions = saved_revisions, saved_issue_revisions

            def prepare(stack: ExitStack) -> Callable[[], None]:
                contents = _candidate_file_bytes(self._serialized_pages)
                if previous == contents:
                    return lambda: None
                install = stack.enter_context(self._files.prepare(previous, contents))

                def project() -> None:
                    try:
                        install()
                    except (OSError, RuntimeFailure):
                        try:
                            self._files.repair_projection(previous, contents)
                        except (OSError, RuntimeFailure):
                            self._unsafe = True
                            raise

                return project

            if group:
                action.enlist(self, restore, prepare)
                for key in changes:
                    if key in next_pages:
                        action.pages[self._run.run_id, key] = next_pages[key]
                    else:
                        action.pages.pop((self._run.run_id, key), None)
        elif previous != following:
            try:
                self._files.commit(previous, following)
            except (OSError, RuntimeFailure):
                # 文件层只恢复此操作。无法核实前态时停止使用该候选，保留文件供本机诊断。
                try:
                    self._files.check(previous)
                except (OSError, RuntimeFailure):
                    self._unsafe = True
                    raise RuntimeFailure("FORBIDDEN") from None
                raise
        if group and action is None:
            try:
                record("提交候选操作", group_id=group)
            except (OSError, RuntimeFailure):
                self._unsafe = True
                raise RuntimeFailure("FORBIDDEN") from None
        for key in changes:
            if self._pages.get(key) != next_pages.get(key):
                self._revisions[key] = self._revisions.get(key, 0) + 1
        for key in issues:
            if self._issues.get(key) != next_issues.get(key):
                self._issue_revisions[key] = self._issue_revisions.get(key, 0) + 1
        self._pages, self._issues = next_pages, next_issues
        self._serialized_pages = serialized
        def archive_changes() -> None:
            try:
                for path in sorted(previous.keys() | following.keys()):
                    before, after = previous.get(path), following.get(path)
                    if before != after:
                        record_change(f"wiki/{path.as_posix()}", before.decode() if before is not None else None,
                                      after.decode() if after is not None else None, operation, call_id)
            except (OSError, UnicodeError):
                self._unsafe = True
                raise RuntimeFailure("FORBIDDEN") from None

        if action is None:
            archive_changes()
        elif group:
            action.after_commit(archive_changes)

    async def execute(self, stage: StageTask, stop: asyncio.Event) -> None:
        key = (stage.agent, stage.batch)
        if self._unsafe or key in self._active:
            raise RuntimeFailure("FORBIDDEN")
        sharing = _SharedAttempt(self)
        self._active.add(key)
        try:
            await self._execute(stage, stop, sharing)
        except BaseException as failure:
            if stage.agent == "resolver" and self._resolver_started and not self._resolver_finished:
                if isinstance(failure, RuntimeFailure):
                    self._resolver_interruption = str(failure)
                elif isinstance(failure, asyncio.CancelledError) or stop.is_set():
                    self._resolver_interruption = "任务已取消"
                else:
                    self._resolver_interruption = "执行中断，请查阅构建记录"
                groups = self._resolution_groups()
                self._update_resolution_selection(groups)
                if sharing.resolving:
                    try:
                        sharing.discard_resolution()
                        record("解疑中断实核", groups=groups, reason=self._resolver_interruption)
                    except (OSError, UnicodeError):
                        self._unsafe = True
                    if self._unsafe:
                        raise ResolutionIsolationFailure() from None
            if stage.attempt == 1 and stage.batch is not None and isinstance(failure, RuntimeFailure):
                reason: str | BatchDiagnostic
                if isinstance(failure, BatchDraftFailure):
                    reason = failure.diagnostic
                elif isinstance(failure, (BuildToolFailure, RejectedModelReply, ToolStallFailure)):
                    reason = str(failure)
                else:
                    reason = str(RuntimeFailure(failure.code))
                self._retry_errors[stage.agent, stage.batch] = reason
            if isinstance(failure, (OSError, UnicodeError)):
                raise RuntimeFailure("TOOL_ERROR") from None
            raise
        finally:
            sharing.active = False
            self._active.discard(key)

    async def _execute(self, stage: StageTask, stop: asyncio.Event, sharing: _SharedAttempt) -> None:
        self._checkpoint(stop)
        expected = self._authorize(stage)
        if stage.agent == "analyzer" and stage.attempt == 1 and stage.batch and stage.batch in self._run.resumed_checks:
            proof = self.review_overlay.checks[stage.batch] if self.review_overlay else None
            if not proof or set(proof.result.fragments) != expected:
                raise RuntimeFailure("INVALID_RESULT")
            record("核查提交依据", proof=proof.payload())
            self._no_facts.update({("analyzer", gap.fragment_id): gap.reason for gap in proof.result.no_facts})
            self._checked.update(expected)
            return
        prior = (self.saved.completed.get(stage.batch)
                 if stage.agent == "extractor" and stage.batch and self.saved is not None else None)
        if prior is not None and self._run.resume_stage == "resolver":
            # 已验证并装入完整提取汇合点。解疑开始前再整体核对一次。
            if set(prior.fragments) != expected or stage.attempt != 1:
                raise RuntimeFailure("INVALID_RESULT")
            self._no_facts.update({(stage.agent, gap.fragment_id): gap.reason for gap in prior.no_facts})
            self._extracted.update(expected)
            return
        self._check_raw()
        if not self._pages and self._run.derived_base is not None:
            base = self._run.derived_base
            starting = {page.info.id: page for page in base.pages}
            starting["_schema"] = initial_pages(general_materials=self._loop.general_materials)["_schema"]
            self._files.initialize()
            self._commit(starting, self._inherited_issues, "装入已核实的基础版")
            record("继承边界", base_run_id=base.run_id, documents=[doc.doc_id for doc in base.documents],
                   issue_ids=sorted(self._inherited_issues), retained=sorted(self._inherited_resolved))
        if not self._pages:
            starting = (render_pages if self._public_file_tools else legacy_render_pages)(
                initial_pages(general_materials=self._loop.general_materials), {}, frozenset(), self._source_names,
            )
            self._files.initialize()
            self._commit(starting, {}, "初始化候选")
        self._files.check(_candidate_file_bytes(self._serialized_pages))
        if prior is not None:
            if set(prior.fragments) != expected or stage.attempt != 1:
                raise RuntimeFailure("INVALID_RESULT")
            self._no_facts.update({(stage.agent, gap.fragment_id): gap.reason for gap in prior.no_facts})
            self._extracted.update(expected)
            return
        frozen: dict[str, Issue] = {}
        started_issues: tuple[str, ...] = ()
        if stage.agent == "resolver":
            try:
                eligible = {key: item for key, item in self._issues.items()
                            if key not in self._inherited_resolved and (
                                not self.review_overlay or item.stage == "extractor" or key in self._inherited_issues
                            )}
                frozen = freeze(eligible).pending
            except ValueError as error:
                raise RuntimeFailure("INVALID_RESULT") from error
            self._resolver_frozen = frozenset(frozen)
            self._resolver_started = True
            if self._public_file_tools:
                self._selected = self._resolver_frozen
                if not BANK_EVAL:
                    if self.review_overlay:
                        self._resolver_target = self.review_overlay.resolution_target
                    elif self.saved and self.saved.resolution_started:
                        self._resolver_target = self.saved.resolution_target
                    elif self._run.derived_base or product.ACTIVE_PROMPTS.version != "v1.0.0":
                        self._resolver_target = min(RESOLUTION_LIMIT, len(frozen))
            prior_segment = self.review_overlay or self.saved
            started_issues = tuple(key for key in (prior_segment.resolution_started_issues if prior_segment else ())
                                   if key in frozen and self._issues[key].outcome == "still_open")
            if self._public_file_tools or not frozen:
                selection = {} if self._resolver_target is None else {
                    "target": self._resolver_target,
                    "started_issue_ids": started_issues,
                }
                record("解疑冻结清单", issue_ids=sorted(self._resolver_frozen), **selection)
            self._update_views(sharing, organized=False)
            self._update_resolution_selection(self._resolution_groups())
            if not frozen:
                await self._emit(Progress("解疑", EMPTY_RESOLUTION_COMPLETE, "resolver"))
                self._checkpoint(stop)
                self._resolver_finished = True
                await self._emit_resolution_progress()
                return
            if self._public_file_tools:
                sharing.resolving = True
                if self._run.resume_complete:
                    groups = self._resolution_groups()
                    target = len(self._resolver_frozen) if self._resolver_target is None else self._resolver_target
                    if checked_count(groups) < target or started_issues or not (self.review_overlay or (
                            self._run.resume_receipt and self.resume_committed)):
                        raise RuntimeFailure("INVALID_RESULT")
                    if self.review_overlay:
                        record("解疑完成实核", groups=groups, source=self._run.resume_segment)
                    else:
                        sharing.finish_resolution(groups)
                    self._update_resolution_selection(groups)
                    self._resolved_counts = (len(groups["resolved"]), len(groups["unresolvable"]), len(groups["still_open"]))
                    self._resolver_finished = True
                    await self._emit(Progress("解疑", "已复核全部逐题提交，本地补齐收尾。", "resolver"))
                    await self._emit_resolution_progress()
                    return
                await self._emit_resolution_progress()
        handoff = self._organizer_handoff if stage.agent == "organizer" else None
        if stage.agent == "organizer":
            self._organizer_handoff = None
            self._organizer_started = True
            self._before_organizing = handoff.baseline if handoff and handoff.baseline else self._pages.copy()
            edits = self.review_overlay.organized if self.review_overlay else None
            if edits:
                if handoff or edits.issues.keys() != self._issues.keys():
                    raise RuntimeFailure("INVALID_RESULT")
                if edits.sealed:
                    retired = {key: None for key in self._pages.keys() - edits.pages.keys()}
                    self._commit({**edits.pages, **retired}, edits.issues, "复原整理封存稿")
                    self._seal_organizer(stop)
                    await self._emit(Progress("整理", "已在本机复验封存稿，无需重复请求。", "organizer"))
                    return
                if self._pages.keys() - edits.pages.keys():
                    raise RuntimeFailure("INVALID_RESULT")
                self._commit(edits.pages, edits.issues, "复原整理独占编辑")
                if edits.moves is not None:
                    record("整理交付", moves=edits.moves)
                    self._finish_organizer(sharing, edits.moves)
                    self._seal_organizer(stop)
                    await self._emit(Progress("整理", "已在本机复核整理交付和迁移两端，无需重复请求。", "organizer"))
                    return
                handoff = OrganizerHandoff(0, edits.writes, {}, None, baseline=self._before_organizing)
                if edits.interrupted_move:
                    record("恢复未完成迁移前态", agent="organizer")
            elif handoff is None:
                self._update_views(sharing, organized=False)

        pages = self._authorized_pages()
        editor = KnowledgeEditor(tuple(page.info for page in pages), self._source_names, self._evidence_text)

        async def on_tool(name: str, result: str, elapsed_ms: int) -> None:
            meter = current_meter()
            usage = meter.snapshot_after_request() if meter is not None else None
            title = BUILD_TOOL_TITLES.get(name)
            display = {"glob": "list_pages", "grep": "search", "read": "read_lines",
                       "write": "write_page", "edit": "edit_page"}.get(name, name)
            await self._emit(Progress(_STAGE_TITLE[stage.agent], f"{title or '工具请求'} · {result}",
                                      stage.agent, stage.batch, elapsed_ms=elapsed_ms, tool=display if title else None,
                                      usage=usage, attempt=stage.attempt if stage.batch is not None else None))
            if stage.agent == "resolver" and name == "edit":
                await self._emit_resolution_progress()

        source_parts = None
        if stage.agent == "organizer":
            source_parts = {doc.id: frozenset(part.segment if part.segment_count > 1 else None for part in doc.fragments)
                            for doc in self._documents}
        mount_raw = stage.agent != "organizer" or self._public_file_tools and not BANK_EVAL
        files = FileTools(RuntimeContext(stage.agent, self._run.run_id, True, stage.batch),
                          raw_root=self._raw_root if mount_raw else None, wiki_root=self._files.root,
                          documents=self._documents if mount_raw else (), pages=pages, editor=editor,
                          issues=tuple(self._issues.values()), selected_issues=frozenset(frozen), shared=sharing,
                          source_parts=source_parts,
                          public_build=self._public_file_tools,
                          issue_sources=self._issue_sources,
                          withdrawal_inherited=self._withdrawal_inherited(),
                          resume_migrations=handoff.migrations if handoff is not None else (),
                          prior_pages=self.saved.touched[stage.batch] if (
                              self.saved and stage.agent == "extractor" and stage.batch) else ())
        if stage.agent == "organizer":
            files.organizer_baseline = self._before_organizing
        if sharing.resolving:
            files.resolution_target = self._resolver_target
            files.resolution_started_issues = started_issues
            files.resolver_pages = sharing.resolver_pages
            files.submit_resolution = sharing.submit_resolution
        try:
            if self._public_file_tools and not BANK_EVAL:
                if (stage.agent == "resolver" and self._resolver_target is None
                        and product.ACTIVE_PROMPTS.version != "v1.0.0"):
                    system = product._role(product.PROMPT_ROOT / "v1.0.0" / "03-集中解疑.md", ("系统指令",)).sections["系统指令"]
                else:
                    system = product.SYSTEM[stage.agent]
            else:
                system = SYSTEM[stage.agent]
                if self._loop.general_materials:
                    system = general_prompt(system)
            task = self._task_text(stage, handoff)
            if stage.agent == "resolver" and (meter := current_meter()) is not None:
                await meter.before_attempt()
            attempt = await self._loop.run_tools(
                files, system=system, task=task, stop=stop, on_tool=on_tool,
            )
        finally:
            if stage.agent == "resolver" and not self._public_file_tools:
                # 旧工具上下文失败时会清空，实际处置以冻结前后已提交的疑问为据。
                self._selected = frozenset(key for key, prior in frozen.items() if self._issues[key] != prior)
        self._checkpoint(stop)
        reasons: dict[tuple[Stage, str], str] = {}
        if stage.agent in ("extractor", "analyzer"):
            schema_lines = len(self._pages["_schema"].lines)
            read_schema: set[int] = set()
            for read in attempt.changes.reads:
                if read.scope == "raw" and not self._public_file_tools:
                    break
                if read.target == "_schema":
                    read_schema.update(range(read.span.start, read.span.end + 1))
            if not self._public_file_tools and read_schema != set(range(1, schema_lines + 1)):
                raise RuntimeFailure("INVALID_RESULT")
            result = RESULTS[stage.agent].model_validate(attempt.result)
            if not isinstance(result, (ExtractorResult, AnalyzerResult)) or set(result.fragments) != expected:
                raise RuntimeFailure("INVALID_RESULT")
            reasons = {(stage.agent, gap.fragment_id): gap.reason for gap in result.no_facts}
        if stage.agent == "organizer":
            self._organizer_read.update(read.target for read in attempt.changes.reads if read.scope == "wiki")
            self._organizer_read.update(key for key, _, _ in sharing._observed_pages)
            removed = attempt.changes.deleted_pages
            moves = {k: editor.merged_into[k] for k in removed}
            if self._public_file_tools and not BANK_EVAL:
                record("整理交付", moves=moves)
            self._finish_organizer(sharing, moves)
        await self._emit(Progress(_STAGE_TITLE[stage.agent], "已核对工具轨迹、实际查读和提交结果。", stage.agent, stage.batch,
                                  elapsed_ms=sum(reply.elapsed_ms for reply in attempt.requests),
                                  attempt=stage.attempt if stage.batch is not None else None))
        self._checkpoint(stop)
        if self._unsafe:
            raise RuntimeFailure("FORBIDDEN")
        self._check_raw()
        self._files.check(_candidate_file_bytes(self._serialized_pages))
        if self._public_file_tools and stage.agent in ("extractor", "analyzer"):
            from .build_files import commit_question_drafts

            self._new_discoveries.update(commit_question_drafts(files))
        self._no_facts.update(reasons)
        if stage.agent == "resolver":
            groups = self._resolution_groups()
            if sharing.resolving:
                target = len(self._resolver_frozen) if self._resolver_target is None else self._resolver_target
                if checked_count(groups) < target and not BANK_EVAL:
                    raise RuntimeFailure("INVALID_RESULT")
                sharing.finish_resolution(groups)
            self._update_resolution_selection(groups)
            self._resolved_counts = (len(groups["resolved"]), len(groups["unresolvable"]), len(groups["still_open"]))
            self._resolver_finished = True
            await self._emit_resolution_progress()
        if stage.agent == "extractor":
            self._extracted.update(expected)
        if stage.agent == "analyzer":
            if stage.batch and self._public_file_tools and not BANK_EVAL:
                proof = ReviewProof(AnalyzerResult.model_validate(attempt.result), tuple(sharing.review_reads))
                record("核查提交依据", proof=proof.payload())
            self._checked.update(expected)
        if stage.agent == "organizer":
            self._seal_organizer(stop)

    def _seal_organizer(self, stop: asyncio.Event) -> None:
        self._checkpoint(stop)
        files = _candidate_file_bytes(self._serialized_pages)
        self._files.check(files)
        manifest(self._pages, self._run.run_id, {cid: source for cid, (source, _) in self._evidence_text.items()},
                 model_catalog=self._public_file_tools, stable_link_ids=self._run.derived_base is not None,
                 inherited_links=dict(self._run.derived_base.page_links) if self._run.derived_base else None)
        if self._public_file_tools and not BANK_EVAL:
            record("整理封存", snapshot={f"wiki/{path.as_posix()}": digest(content) for path, content in files.items()})
        self._organized = True

    def _withdrawal_inherited(self) -> frozenset[str]:
        base = self._run.derived_base
        if base is None or self._run.withdrawal is None:
            return frozenset()
        prior = {item.id: item for item in base.issues if item.outcome == "resolved"}
        return frozenset(key for key, item in prior.items() if item == self._issues.get(key)
                         or replace(item, version_id=self._run.run_id) == self._issues.get(key))

    def _finish_organizer(self, sharing: _SharedAttempt, moves: dict[str, str]) -> None:
        removed = tuple(moves)
        issues = redirect_issue_resolutions(self._issues, moves, removed)
        sharing.commit((), removed, tuple(issue for key, issue in issues.items()
                       if issue != self._issues[key]), "移除已合并入口", None)
        for source, related in observed_splits(self._before_organizing, self._pages).items():
            if source in self._before_organizing:
                record("模型拆分知识页", source=source, targets=sorted(related))
        if self._public_file_tools:
            lost = unlocatable_resolutions(self._pages, self._issues, self._before_organizing)
            review = []
            for key in lost:
                item = self._issues[key]
                historical = key in self._withdrawal_inherited()
                if not (item.resolution_citations and set(item.resolution_citations) <= self._evidence_text.keys()
                        and (historical or item.resolution_trace
                             and (item.resolution_calls or key in self._inherited_resolved))):
                    raise RuntimeFailure("INVALID_RESULT")
                if not item.review_required:
                    review.append(replace(item, review_required=True))
            if review:
                sharing.commit((), (), tuple(review), "终稿复核解疑回链", None)
                record("解疑回链复核", review={item.id: True for item in review})
        self._update_views(sharing, organized=True)

    def _update_views(self, sharing: _SharedAttempt, *, organized: bool) -> None:
        if self._public_file_tools:
            output = render_pages(self._pages, self._issues, self._selected, self._source_names,
                                  organized=organized, baseline=self._before_organizing,
                                  inherited=self._withdrawal_inherited())
        else:
            output = legacy_render_pages(self._pages, self._issues, self._selected, self._source_names, organized=organized)
        changes = tuple(page for key, page in output.items() if page != self._pages.get(key))
        removed = tuple(k for k, page in self._pages.items() if page.info.category == "open_questions" and k not in output)
        sharing.commit(changes, removed, (), "更新疑问视图" if self._public_file_tools else "更新目录与疑问视图", None)

    @staticmethod
    def _redirect_issues(issues: dict[str, Issue], editor: KnowledgeEditor, removed: tuple[str, ...]) -> dict[str, Issue]:
        return redirect_issue_resolutions(issues, editor.merged_into, removed)

    def reconcile_coverage(self, completed: Mapping[str, list[str]]) -> None:
        """执行者返回后，图仍可能收到取消或全局停止。覆盖只保留图确认的完成项。"""
        for agent, covered in (("extractor", self._extracted), ("analyzer", self._checked)):
            covered.intersection_update(part for batch in completed.get(agent, ()) for part in self._batches[batch])
        self._no_facts = {key: reason for key, reason in self._no_facts.items()
                          if key[1] in (self._extracted if key[0] == "extractor" else self._checked)}
        # 图在角色返回后仍可收到停止。与片段覆盖使用同一完成口径，保留草稿和原始调用供追溯。
        unconfirmed = sorted(key for key in self._new_discoveries
                             if self._issues[key].batch_id not in completed.get(self._issues[key].stage, ()))
        if unconfirmed:
            record("排除未确认批次的新增疑问", issue_ids=unconfirmed)
            for key in unconfirmed:
                self._issues.pop(key)
                self._new_discoveries.discard(key)

    def audit(self) -> CandidateAudit:
        checks = [f"提取已完整处理 {len(self._extracted)} / {len(self._expected)} 个正文片段",
                  f"核查已完整处理 {len(self._checked)} / {len(self._expected)} 个正文片段"]
        for (role, part), reason in self._no_facts.items():
            outcome = "未匹配有据事实，待核查" if "未匹配现有引证" in reason else "无可用事实"
            checks.append(f"{_STAGE_TITLE[role]}片段 {part} {outcome}：{reason}")
        resolved, insufficient, open_issues = self._resolved_counts
        if self._resolver_finished:
            checks.append(f"集中解疑完成时已解决 {resolved} 项、材料不足 {insufficient} 项、未处理 {open_issues} 项")
        elif self._resolver_started:
            reason = self._resolver_interruption or "任务中断"
            actual = self._resolution_groups()
            checks.append(f"集中解疑未完成。{reason}。按实际有效处置核对，已解决 {len(actual['resolved'])} 项，"
                          f"材料不足 {len(actual['unresolvable'])} 项，未处理 {len(actual['still_open'])} 项。")
        if self._run.resumed_checks:
            checks.append("已复用并核对的核查批次为 " + "、".join(self._run.resumed_checks) + "。")
        analyzer_issues = sum(issue.stage == "analyzer" and issue.id not in self._inherited_issues
                              for issue in self._issues.values())
        checks.append(f"核查新增有效疑问 {analyzer_issues} 项")
        failures: list[str] = []
        if self._unsafe:
            failures.append("候选提交的文件或变更档案无法核验，已隔离")
        verified = {part for parts in self._batches.values() if parts <= self._checked for part in parts}
        if self._extracted != self._expected or not verified or self._checked != verified:
            failures.append("成功覆盖的正文片段与本次输入片段不一致")
        if not self._organized:
            failures.append("全局整理尚未通过候选校验")
        pages = b""
        digests: dict[str, str] = {}
        try:
            self._check_raw()
            checks.append("中文标准文本的字节与本版已确认资料一致")
        except (OSError, UnicodeError, RuntimeFailure):
            failures.append("本版中文标准文本不能完整回读或与已确认资料不符")
        if self._pages:
            try:
                files = _candidate_file_bytes(self._serialized_pages)
                self._files.check(files)
                splits = observed_splits(self._before_organizing, self._pages)
                if base := self._run.derived_base:
                    for source, targets in base.page_splits:
                        if source in self._pages:
                            splits.setdefault(source, set()).update(set(targets) & self._pages.keys())
                pages = manifest(self._pages, self._run.run_id,
                                 {key: value[0] for key, value in self._evidence_text.items()},
                                 splits, model_catalog=self._public_file_tools,
                                 stable_link_ids=self._run.derived_base is not None,
                                 inherited_links=dict(self._run.derived_base.page_links) if self._run.derived_base else None)
                digests = {f"wiki/{path.as_posix()}": digest(content) for path, content in files.items()}
                from ..domain.wiki_layout import catalog_entries
                entries = catalog_entries(self._pages["_index"].lines, notes=checks)
                valid_entries = len((entries & self._pages.keys()) - {"_index"})
                checks.append(f"索引链接核对完成，实际列入 {valid_entries} 个不同有效入口")
                checks.append("候选知识文件已逐字节回读，证据行段已核对")
                if self._organized and not any(page.evidence for page in self._pages.values()
                                               if page.info.category in ("entities", "metrics", "relations", "risks")):
                    checks.append("本次未形成可查证的业务事实")
                owners: dict[str, set[str]] = {}
                for key, page in self._pages.items():
                    if page.info.category in ("entities", "metrics", "relations"):
                        for name in (page.info.title, *page.info.aliases):
                            owners.setdefault(name.strip().casefold(), set()).add(key)
                for name, keys in sorted(owners.items()):
                    if len(keys) > 1:
                        checks.append(f"名称或别名待核对：{name}（{'、'.join(sorted(keys))}）")
                if pending := pending_links(self._pages, stable_link_ids=self._run.derived_base is not None):
                    checks.append(f"尚有 {len(pending)} 处链接待补知识页，已按文字展示。")
                if self._organized:
                    checks.append("整理已完成跨页链接、疑问回链及阅读入口核验")
            except (OSError, UnicodeError, RuntimeFailure):
                failures.append("候选目录、索引、证据行段或文件内容核验失败")
        else:
            failures.append("候选知识尚无可回读文件")
        summaries = issue_summaries(self._issues, self._selected,
                                    pending_selection=self._resolver_target is not None and not self._resolver_finished)
        append = None
        if (base := self._run.derived_base) is not None and self._run.withdrawal is None:
            append = AppendEvidence(
                base.run_id, tuple(doc.doc_id for doc in base.documents),
                tuple(doc.doc_id for doc in self._run.documents[len(base.documents):]), base.unchecked,
                tuple(sorted(self._before_organizing)), tuple(sorted(self._organizer_read)),
                tuple(sorted(self._organizer_written)),
            )
        return CandidateAudit(frozenset(self._extracted), frozenset(self._checked),
                              summaries, tuple(checks), tuple(failures), pages, digests, append)
