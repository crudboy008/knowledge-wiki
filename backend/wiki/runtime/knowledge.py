"""执行真实工具角色并管理一套待发布的候选知识。"""

from __future__ import annotations

import asyncio
import json
from collections import defaultdict
from collections.abc import Mapping
from dataclasses import replace
from pathlib import Path

from ..application.build_ports import CandidateAudit, EventSink, Progress, Stage, StageTask
from ..application.build_records import record
from ..domain.materials import PreparedRun, digest
from ..domain.preparation import text_lines
from .extraction_reuse import SavedExtraction, load_extraction
from .files import Document, Evidence, FileTools, Fragment, Issue, Page, PageSnapshot, RuntimeContext, Span
from .knowledge_editor import IDENTIFIER, KnowledgeEditor, path_for
from .knowledge_files import CandidateFiles, read_bytes
from .knowledge_pages import (
    candidate_bytes, initial_pages, issue_summaries, manifest, redirect_issue_resolutions, render_pages, snapshot_bytes,
    pending_links, observed_splits, legacy_render_pages, unlocatable_resolutions,
)
from .loop import BUILD_TOOL_TITLES, BuildToolFailure, ToolLoop, ToolStallFailure
from .batch_diagnostic import BatchDiagnostic, BatchDraftFailure
from .limits import current_meter
from .prompts.knowledge import SYSTEM
from .protocol import RejectedModelReply, Role, RuntimeFailure
from .restore_resolved import OrganizerHandoff, load_resolved
from .schema import AnalyzerResult, ExtractorResult, RESULTS

_STAGE_TITLE = {"extractor": "提取", "resolver": "解疑", "analyzer": "核查", "organizer": "整理"}
_KNOWLEDGE_WRITERS: frozenset[Role] = frozenset(("extractor", "resolver", "analyzer", "organizer"))
_GUIDE_WRITERS: frozenset[Role] = frozenset(("analyzer", "organizer"))


class _SharedAttempt:
    def __init__(self, worker: KnowledgeWorker) -> None:
        self.worker = worker  # 所属构建唯一候选区。
        self._observed_pages: set[tuple[str, int, Span]] = set()  # 已归档的模型候选页查读位置和修订号。
        self._observed_issues: set[tuple[str, int]] = set()  # 已归档的疑问编号和修订号。
        self.active = True  # 失败或完成后立刻关闭写权限。

    def pages(self) -> tuple[Page, ...]:
        return self.worker._authorized_pages()

    def issues(self) -> tuple[Issue, ...]:
        return tuple(self.worker._issues.values())

    def observe(self, page: Page, span: Span, lines: tuple[str, ...], call_id: str | None) -> None:
        key = (page.info.id, page.revision, span)
        if key not in self._observed_pages:
            record("读入候选页修订", page_id=page.info.id, revision=page.revision, start=span.start, end=span.end,
                   call_id=call_id)
            self._observed_pages.add(key)

    def observe_issue(self, issue: Issue, call_id: str | None) -> None:
        revision = self.worker._issue_revisions.get(issue.id, 1)
        key = (issue.id, revision)
        if key not in self._observed_issues:
            record("读入构建疑问修订", issue_id=issue.id, revision=revision, call_id=call_id)
            self._observed_issues.add(key)

    def commit(
        self, pages: tuple[PageSnapshot, ...], removed: tuple[str, ...], issues: tuple[Issue, ...],
        operation: str, call_id: str | None,
    ) -> None:
        if not self.active or self.worker._unsafe:
            raise RuntimeFailure("FORBIDDEN")
        following: dict[str, PageSnapshot | None] = {key: None for key in removed}
        following.update((item.info.id, item) for item in pages)
        self.worker._commit(following, {item.id: item for item in issues}, operation, call_id)


class KnowledgeWorker:
    """各批独立工具上下文，同步共享已核验的局部编辑。"""

    _public_file_tools = True

    def __init__(self, loop: ToolLoop, run: PreparedRun, raw_root: Path, wiki_root: Path, emit: EventSink) -> None:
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
        self._issues: dict[str, Issue] = {}  # 成功合入的疑问，按发现次序保存。
        self._selected: frozenset[str] = frozenset()  # 集中解疑实际选中的疑问编号。
        self._resolved_counts: tuple[int, int, int] = (0, 0, 0)  # 集中解疑结束时三类处置数量。
        self._resolver_interruption: str | None = None  # 只保存可公开的中断原因。
        self._resolver_finished = False  # 只有解疑成功完成才按完成口径汇总。
        self._resolver_started = False  # 集中解疑只进入一次，失败也不重新打开。
        self._organizer_started = False  # 整理不重复进入。
        self._before_organizing: dict[str, PageSnapshot] = {}  # 整理开始时的不可变快照，供拆分查证。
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
        self._expected = frozenset(part.id for doc in self._documents for part in doc.fragments)
        self.saved: SavedExtraction | None = None  # 仅显式指定复测来源时使用。

    def restore_extraction(self, source: Path) -> SavedExtraction:
        """只给新任务装入一份候选。批次覆盖由图节点逐批核对后再登记。"""
        if self.saved is not None or self._pages or self._active:
            raise RuntimeFailure("FORBIDDEN")
        self._check_raw()
        saved, pages, issues = load_extraction(source, self._files.root.parent, self._run)
        self._files.initialize()
        self._commit(pages, issues, "复用已提交候选")
        record("复用候选", source=saved.source, touched=saved.touched, issues=[
            {"id": issue.id, "batch": issue.batch_id, "arguments": {
                "fragment_id": issue.fragment_id, "question": issue.question,
                "citations": list(issue.citations), "needed": issue.needed,
            }} for issue in issues.values()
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
        files = candidate_bytes(checkpoint.pages)
        self._files.initialize()
        self._files.commit({}, files)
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
        for batch in self._run.batches:
            if not IDENTIFIER.fullmatch(batch.batch_id) or batch.batch_id in self._batches or not batch.fragments:
                raise RuntimeFailure("INVALID_RESULT")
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
            if role == "analyzer" and (not self._resolver_started or self._organizer_started):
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

    def _authorized_pages(self) -> tuple[Page, ...]:
        pages: list[Page] = []
        for item in self._pages.values():
            category = item.info.category
            writers = (_GUIDE_WRITERS if category in ("index", "guide") else
                       frozenset() if category in ("schema", "open_questions") else _KNOWLEDGE_WRITERS)
            evidence = () if category == "open_questions" else item.evidence
            pages.append(Page(item.info, self._run.run_id, "candidate", path_for(item.info, item.source_doc_id),
                              evidence, writers, item.source_doc_id, content_digest=digest(snapshot_bytes(item)),
                              revision=self._revisions.get(item.info.id, 1)))
        return tuple(pages)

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
        if stage.batch is not None or stage.agent == "resolver":
            task["原文目录"] = directory
        if stage.agent == "resolver":
            task["实际冻结疑问数"] = len(self._issues)
        if stage.agent == "analyzer":
            task["解疑状态"] = resolution
        if stage.agent == "organizer":
            task["核查总数"] = len(self._batches)
            task["实际完成数"] = len(verified)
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
            guidance = ("前次尝试已关闭，已经提交的页面、事实和疑问仍在当前候选中。"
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
        operation: str, call_id: str | None = None,
    ) -> None:
        from .archive import record_change

        next_pages = self._pages.copy()
        for key, page in changes.items():
            if page is None:
                next_pages.pop(key, None)
            else:
                next_pages[key] = page
        next_issues = self._issues.copy()
        for key, issue in issues.items():
            if issue is None:
                next_issues.pop(key, None)
            else:
                next_issues[key] = issue
        previous, following = candidate_bytes(self._pages), candidate_bytes(next_pages)
        if len(following) != len(next_pages):
            raise RuntimeFailure("INVALID_RESULT")
        if previous != following:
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
        for key in changes:
            if self._pages.get(key) != next_pages.get(key):
                self._revisions[key] = self._revisions.get(key, 0) + 1
        for key in issues:
            if self._issues.get(key) != next_issues.get(key):
                self._issue_revisions[key] = self._issue_revisions.get(key, 0) + 1
        self._pages, self._issues = next_pages, next_issues
        try:
            for path in sorted(previous.keys() | following.keys()):
                before, after = previous.get(path), following.get(path)
                if before != after:
                    record_change(f"wiki/{path.as_posix()}", before.decode() if before is not None else None,
                                  after.decode() if after is not None else None, operation, call_id)
        except (OSError, UnicodeError):
            self._unsafe = True
            raise RuntimeFailure("FORBIDDEN") from None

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
        from .build_files import fragment_file_key

        self._checkpoint(stop)
        expected = self._authorize(stage)
        self._check_raw()
        if not self._pages:
            starting = (render_pages if self._public_file_tools else legacy_render_pages)(initial_pages(), {}, frozenset(), self._source_names)
            self._files.initialize()
            self._commit(starting, {}, "初始化候选")
        self._files.check(candidate_bytes(self._pages))
        if stage.agent == "extractor" and stage.batch and self.saved is not None:
            prior = self.saved.completed.get(stage.batch)
            if prior is not None:
                if set(prior.fragments) != expected or stage.attempt != 1:
                    raise RuntimeFailure("INVALID_RESULT")
                self._no_facts.update({(stage.agent, gap.fragment_id): gap.reason for gap in prior.no_facts})
                self._extracted.update(expected)
                return
        frozen: dict[str, Issue] = {}
        if stage.agent == "resolver":
            self._resolver_started = True
            frozen = self._issues.copy()
            if self._public_file_tools:
                self._selected = frozenset(frozen)
            self._update_views(sharing, organized=False)
            if not frozen:
                await self._emit(Progress("解疑", "冻结的疑问队列为空，已在本地完成，无需请求模型。", "resolver"))
                self._checkpoint(stop)
                self._resolver_finished = True
                return
        handoff = self._organizer_handoff if stage.agent == "organizer" else None
        if stage.agent == "organizer":
            self._organizer_handoff = None
            self._organizer_started = True
            self._before_organizing = handoff.baseline if handoff and handoff.baseline else self._pages.copy()
            if handoff is None:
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

        source_parts = None
        if stage.agent == "organizer":
            source_parts = {doc.id: frozenset(part.segment if part.segment_count > 1 else None for part in doc.fragments)
                            for doc in self._documents}
        files = FileTools(RuntimeContext(stage.agent, self._run.run_id, True, stage.batch),
                          raw_root=self._raw_root if stage.agent != "organizer" else None, wiki_root=self._files.root,
                          documents=self._documents if stage.agent != "organizer" else (), pages=pages, editor=editor,
                          issues=tuple(self._issues.values()), selected_issues=frozenset(frozen), shared=sharing,
                          source_parts=source_parts,
                          public_build=self._public_file_tools,
                          issue_sources={part.id: fragment_file_key(doc, part)
                                         for doc in self._documents for part in doc.fragments},
                          resume_writes=handoff.writes if handoff is not None else (),
                          resume_migrations=handoff.migrations if handoff is not None else (),
                          prior_pages=self.saved.touched[stage.batch] if (
                              self.saved and stage.agent == "extractor" and stage.batch) else ())
        if stage.agent == "organizer":
            files.organizer_baseline = self._before_organizing
        try:
            attempt = await self._loop.run_tools(
                files, system=SYSTEM[stage.agent], task=self._task_text(stage, handoff), stop=stop, on_tool=on_tool,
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
            issues = self._redirect_issues(self._issues.copy(), editor, attempt.changes.deleted_pages)
            sharing.commit((), attempt.changes.deleted_pages, tuple(issue for key, issue in issues.items()
                           if issue != self._issues[key]), "移除已合并入口", None)
            for source, related in observed_splits(self._before_organizing, self._pages).items():
                if source in self._before_organizing:
                    record("模型拆分知识页", source=source, targets=sorted(related))
            if self._public_file_tools:
                lost = unlocatable_resolutions(self._pages, self._issues, self._before_organizing)
                review = []
                for key in lost:
                    item = self._issues[key]
                    if not (item.resolution_trace and item.resolution_calls and item.resolution_citations
                            and set(item.resolution_citations) <= self._evidence_text.keys()):
                        raise RuntimeFailure("INVALID_RESULT")
                    if not item.review_required:
                        review.append(replace(item, review_required=True))
                if review:
                    sharing.commit((), (), tuple(review), "终稿复核解疑回链", None)
                    record("解疑回链复核", review={item.id: True for item in review})
            self._update_views(sharing, organized=True)
            manifest(self._pages, self._run.run_id, {cid: source for cid, (source, _) in self._evidence_text.items()})
        await self._emit(Progress(_STAGE_TITLE[stage.agent], "已核对工具轨迹、正文覆盖和回读结果。", stage.agent, stage.batch,
                                  elapsed_ms=sum(reply.elapsed_ms for reply in attempt.requests),
                                  attempt=stage.attempt if stage.batch is not None else None))
        self._checkpoint(stop)
        if self._unsafe:
            raise RuntimeFailure("FORBIDDEN")
        self._check_raw()
        self._files.check(candidate_bytes(self._pages))
        self._no_facts.update(reasons)
        if stage.agent == "resolver":
            outcomes = [self._issues[key].outcome for key in frozen]
            self._resolved_counts = (outcomes.count("resolved"), outcomes.count("unresolvable"), outcomes.count("still_open"))
            self._resolver_finished = True
        if stage.agent == "extractor":
            self._extracted.update(expected)
        if stage.agent == "analyzer":
            self._checked.update(expected)
        if stage.agent == "organizer":
            self._organized = True

    def _update_views(self, sharing: _SharedAttempt, *, organized: bool) -> None:
        if self._public_file_tools:
            output = render_pages(self._pages, self._issues, self._selected, self._source_names,
                                  organized=organized, baseline=self._before_organizing)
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
            pending_count = sum(i.stage == "extractor" and i.outcome == "still_open" for i in self._issues.values())
            reason = self._resolver_interruption or "任务中断"
            checks.append(f"集中解疑未完成，尚有 {pending_count} 项未处理。{reason}。已提交的处置保留在构建记录中。")
        analyzer_issues = sum(issue.stage == "analyzer" for issue in self._issues.values())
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
                files = candidate_bytes(self._pages)
                self._files.check(files)
                pages = manifest(self._pages, self._run.run_id,
                                 {key: value[0] for key, value in self._evidence_text.items()},
                                 observed_splits(self._before_organizing, self._pages), model_catalog=self._public_file_tools)
                digests = {f"wiki/{path.as_posix()}": digest(content) for path, content in files.items()}
                from ..domain.wiki_layout import catalog_entries
                entries = catalog_entries(self._pages["_index"].lines, notes=checks)
                valid_entries = len((entries & self._pages.keys()) - {"_index"})
                checks.append(f"索引链接核对完成，实际列入 {valid_entries} 个不同有效入口")
                checks.append("候选知识文件已逐字节回读，证据行段已核对")
                owners: dict[str, set[str]] = {}
                for key, page in self._pages.items():
                    if page.info.category in ("entities", "metrics", "relations"):
                        for name in (page.info.title, *page.info.aliases):
                            owners.setdefault(name.strip().casefold(), set()).add(key)
                for name, keys in sorted(owners.items()):
                    if len(keys) > 1:
                        checks.append(f"名称或别名待核对：{name}（{'、'.join(sorted(keys))}）")
                if pending := pending_links(self._pages):
                    checks.append(f"尚有 {len(pending)} 处链接待补知识页，已按文字展示。")
                if self._organized:
                    checks.append("整理已完成跨页链接、疑问回链及阅读入口核验")
            except (OSError, UnicodeError, RuntimeFailure):
                failures.append("候选目录、索引、证据行段或文件内容核验失败")
        else:
            failures.append("候选知识尚无可回读文件")
        return CandidateAudit(frozenset(self._extracted), frozenset(self._checked),
                              issue_summaries(self._issues, self._selected), tuple(checks), tuple(failures), pages, digests)
