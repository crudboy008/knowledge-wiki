"""按版本、角色、批次和真实读取范围约束工具会话与候选知识共享。"""

from __future__ import annotations

import os
import re
import stat
from collections import defaultdict
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, replace
from difflib import SequenceMatcher
from hashlib import sha256
from itertools import chain, islice
from pathlib import Path
from typing import TYPE_CHECKING, Any, Literal, Protocol, cast
from uuid import uuid4

from pydantic_core import SchemaError, SchemaValidator, core_schema

from ..model_route import BANK_EVAL
from . import schema
from .protocol import ROLES, Json, JsonObject, LineRangeFailure, Role, RuntimeFailure, Scope, tool_content

if TYPE_CHECKING:
    from .operation_journal import ToolAction
    from .question_drafts import DraftEntry

_RAW: frozenset[Role] = frozenset(("extractor", "resolver", "analyzer", "baseline"))
_WIKI: frozenset[Role] = frozenset(("extractor", "resolver", "analyzer", "organizer", "analyst"))
_BATCH: frozenset[Role] = frozenset(("extractor", "analyzer"))
_BUILD: frozenset[Role] = _BATCH | {"resolver", "organizer"}
_INQUIRY: frozenset[Role] = frozenset(("analyst", "baseline"))
_ID = re.compile(r"[\w-]{1,128}\Z", re.ASCII)
_PAGE_SIZE = 20
_CATALOG_ITEMS_BYTES = 24 * 1024  # 目录条目字节预算，给响应包装、凭据和同轮其他工具留出余量
_DRAFT_ITEMS = 32  # 合批工具预读候选页和事实的各自条数上限，超出仍需逐页补读。
_DRAFT_FACT_BYTES = 16 * 1024  # 合批预读事实的字节上限，模型整体报文与时限另行校验。
_BATCH_PAGE_LIMIT = 12  # 初始任务中的相关候选页条数上限
_BATCH_PAGE_BYTES = 8 * 1024  # 候选摘要的外层序列化字节预算
_BATCH_FACT_LIMIT = 12  # 初始任务中可一并回查的既有事实区间数
_BATCH_FACT_BYTES = 8 * 1024  # 既有事实行的外层序列化字节预算
_BATCH_READ_GAP_LIMIT = 12  # 核查任务附带的待补读定位条数上限
_RESOLUTION_PRELOAD_ISSUES = 10  # 一次尝试最多为十条已获选疑问预读正文
_RESOLUTION_PRELOAD_BYTES = 24 * 1024  # 疑问页和原文正文合计的外层序列化字节上限
_MAX_LINES = 240
_MAX_READ_BYTES = 128 * 1024
_MAX_FILE_BYTES = 16 * 1024 * 1024


class LookupDenied(RuntimeFailure):
    """使用固定原因标记拒绝位置，不携带请求参数。"""

    def __init__(self, reason: Literal[
        "page", "cursor", "cursor_unknown", "cursor_query", "scope", "raw_document", "raw_batch", "raw_span",
        "edit_target", "edit_missing", "edit_evidence", "create_scope", "source_scope",
        "organizer_edit", "fragment", "issue", "file",
    ]) -> None:
        self.reason = reason  # 拒绝发生的查询种类，不携带请求参数。
        super().__init__("FORBIDDEN")


class ReadWindowFull(RuntimeFailure):
    """本次读取需缩小窗口或分轮提交，尚未产生已读凭据。"""

    def __init__(self, detail: str | None = None, retry: JsonObject | None = None) -> None:
        self.detail = detail
        self.retry = retry  # 已核对的可重读位置及授权行段。
        super().__init__("INVALID_ARGUMENT")


class InvalidInquiryPath(RuntimeFailure):
    """相对目录或通配式不合法，拒绝将其解释为系统路径。"""

    def __init__(self) -> None:
        super().__init__("INVALID_ARGUMENT")


class InvalidSearchPattern(RuntimeFailure):
    """正则无效或超出引擎限制，不携带原始表达式。"""

    def __init__(self) -> None:
        super().__init__("INVALID_ARGUMENT")


class SearchQueryTooLarge(RuntimeFailure):
    """搜索词超过当前工具可查读的内容容量。"""

    def __init__(self) -> None:
        super().__init__("INVALID_ARGUMENT")


class _ReadResultTooLarge(RuntimeFailure):
    """读取结果超过本次输出预算，可以留给原工具按较小区间补读。"""

    def __init__(self) -> None:
        super().__init__("BUDGET_EXHAUSTED")


class ResolutionFailure(RuntimeFailure):
    """为可纠正的疑问处置错误提供固定提示，不携带提交的参数。"""

    def __init__(self, reason: Literal[
        "receipts", "citations", "wiki_first", "resolved_fields", "target_category",
        "unread_fact", "missing_needed", "open_fields", "choose_rows", "prior_verdict", "empty_lookup",
    ]) -> None:
        self.detail = {
            "receipts": "查读回执无效或在本项重复。请从本次尝试已收到的搜索或按行读取结果中，逐字复制与本项有关的 "
                        "lookup_id（查读回执编号）。每个编号在本项只填一次。工具名、说明文字和自编编号均无效。",
            "citations": "引用须来自所填回执。请按行读取本项证据，并从对应回执复制证据编号。",
            "wiki_first": "请先搜索或按行读取候选知识，将首条知识查读回执放在回执列表首位，知识证据不足再查授权原文。",
            "resolved_fields": "已解决须填写已读答案页和支持结论的证据。若刚写入答案，请先回读。",
            "target_category": "请使用实际读到答案的主体页、指标页或关系页作为答案页。",
            "unread_fact": "所填回执未覆盖目标页中含此引证的行。请按行读取并复制对应回执和证据编号。",
            "choose_rows": "请在依据行中指定目标页上确实支持结论的已读行号，每行须有对应引证。",
            "missing_needed": ("材料不足时请填写需要补齐的具体文件、条款或披露信息。" if BANK_EVAL else
                               "材料不足时请写明具体缺少的文件、记录或其他依据。"),
            "prior_verdict": "该项已有查证结论。请依据查读回执更正结论，未处理不能覆盖已有查证。",
            "empty_lookup": "请核齐实际相关的知识和授权原文搜索范围及结果分页。有相关命中时读正文，无相关命中时保存完整搜索回执并说明缺件。",
            "open_fields": "未处理的疑问请将查读回执和证据编号均传空列表。",
        }[reason]  # 可回填给模型的固定中文纠正提示。
        super().__init__("INVALID_ARGUMENT")


class PendingReadback(RuntimeFailure):
    """上次写入还未按行核对，返回已授权页面的实际待查范围。"""

    def __init__(self, start: int, end: int, *, recheck: bool = False) -> None:
        self.start = start  # 当前修订的待回读起行。
        self.end = end  # 待回读末行，包含本行。
        self.recheck = recheck  # 并发改变了待回读正文，须重新核对现行内容。
        super().__init__("INVALID_RESULT")

    def __str__(self) -> str:
        if self.recheck:
            return (f"并行编辑改变了待回读内容。请在可读上限内分段重读本页第 {self.start} 至 {self.end} 行，"
                    "核对现行正文后局部合并。")
        return (f"本页上次写入还未回读。请先按行读取本页第 {self.start} 至 {self.end} 行，"
                "确认无误后再提交下一次编辑。")


class StaleRevision(RuntimeFailure):
    """候选局部编辑目标版本已更新，要求模型重新读取。"""

    def __init__(self) -> None:
        super().__init__("INVALID_ARGUMENT")

    def __str__(self) -> str:
        return "候选页已更新或该修订尚未读取，请重新读取目标章节并按新修订局部合并。"


@dataclass(frozen=True)
class EditRangeFeedback:
    """已获授权的候选页中，原编辑器已拒绝的行号边界。"""

    header_end: int  # 不可编辑的页首末行。
    page_end: int  # 当前修订的实际末行。


class FinishFailure(RuntimeFailure):
    """结束校验的固定纠正提示及当前尝试有权查看的编号。"""

    def __init__(self, detail: str, missing: JsonObject | None = None) -> None:
        self.detail = detail  # 可在构建进度显示的固定纠正说明。
        self.missing = missing or {}  # 仅随当前工具回执交付，不写入进度文本。
        super().__init__("INVALID_RESULT")


@dataclass(frozen=True)
class Span:
    start: int  # 包含起行，从一开始
    end: int  # 包含末行

    def covers(self, other: Span) -> bool:
        return 1 <= self.start <= other.start <= other.end <= self.end


@dataclass(frozen=True)
class Evidence:
    id: str  # 当前版本的证据编号
    span: Span  # 证据在当前文件中的有效行范围


@dataclass(frozen=True)
class Fragment:
    id: str  # 标准文本的片段编号
    batch_id: str  # 所属构建批次编号
    span: Span  # 在中文标准文本中的完整行范围
    context: tuple[Span, ...] = ()  # 本片附加的表头等辅助行，单独授权且不计作正文
    source_header: str = ""  # 本段来源首行或登记名称，不属于正文。
    segment: int = 1  # 本资料分段序号，从一开始。
    segment_count: int = 1  # 本资料分段总数。

    def source_key(self, document_id: str) -> str:
        """未拆分时使用资料编号，拆分时附原文分段序号。"""
        return document_id if self.segment_count == 1 else f"{document_id}-part-{self.segment}"


@dataclass(frozen=True)
class Document:
    id: str  # 当前版本资料编号
    version_id: str  # 资料快照版本
    path: Path = field(repr=False)  # 相对于受信原文目录的中文标准文本路径
    fragments: tuple[Fragment, ...]  # 文档已确认的正文片段，按输入顺序
    evidence: tuple[Evidence, ...] = ()  # 每条证据的本文件定位
    source_digest: str | None = None  # 绑定标准文本字节摘要，独立工具夹具可省略。


@dataclass(frozen=True)
class PageInfo:
    id: str  # 稳定知识页编号
    category: str  # 应用登记的知识分类
    title: str  # 页面规范名称
    aliases: tuple[str, ...] = ()  # 页面已确认别名
    source_segment: int | None = None  # 原文分段序号，非分段资料为空。拆知识续页不改变原文归属。
    entity_type: str | None = None  # 知识规范页首的实体类型，未登记时省略。
    description: str | None = None  # 模型编写的页面用途，旧档缺省时为空。
    file_name: str | None = None  # 人工改名后的文件裸名，页面编号保持不变。


@dataclass(frozen=True)
class Page:
    info: PageInfo  # 授权知识页元数据
    version_id: str  # 页面所属知识版本
    state: Literal["candidate", "published"]  # 候选或已发布，决定读写权限
    path: Path = field(repr=False)  # 相对于受信知识目录的 Markdown 路径
    evidence: tuple[Evidence, ...] = ()  # 证据编号在当前页面中的定位
    writers: frozenset[Role] = frozenset()  # 应用明确授权的候选页写入角色
    source_doc_id: str | None = None  # 来源页所属原文，空值表示共享页
    content_digest: str | None = None  # 绑定本次允许读取的知识快照，独立夹具可省略。
    revision: int = 1  # 当前候选修订号，从一开始，每次变更独立递增。


@dataclass(frozen=True)
class Issue:
    id: str  # 本版本唯一疑问编号
    version_id: str  # 归属版本，由服务端登记
    fragment_id: str  # 发现片段编号
    doc_id: str  # 发现来源编号
    batch_id: str  # 发现时所属批次
    stage: Literal["extractor", "analyzer"]  # 发现阶段
    question: str = field(repr=False)  # 疑问内容
    citations: tuple[str, ...]  # 登记时实际可见的证据
    needed: str = field(repr=False)  # 待补材料或待核事项
    outcome: Literal["resolved", "unresolvable", "still_open"] = "still_open"  # 当前处置
    target: str | None = None  # 已解决事实的定位，未解决时为空
    reason: str | None = field(default=None, repr=False)  # 处置依据或缺口，尚未处置时为空
    related_issue: str | None = None  # 本核查疑问关联的历史解疑条目，普通发现为空。
    resolution_citations: tuple[str, ...] = ()  # 处置所使用的已读证据，独立于发现依据。
    resolution_needed: str | None = None  # 处置后仍待补材料，已解决时为空。
    resolution_facts: tuple[str, ...] = field(default=(), repr=False)  # 模型选定的当前正文行快照，改写需重新确认。
    resolution_trace: str | None = field(default=None, repr=False)  # 处置时查读的资源与行段，和模型原话分开。

    linked_citations: tuple[str, ...] = ()  # 改写后由模型重新选择的证据，保留原处置引证。
    resolution_calls: tuple[str, ...] = ()  # 支持原处置的上游工具调用编号。
    question_part: str | None = None  # 整理模型指定的同资料疑问分册。
    review_required: bool = False  # 回链无法定位且原处置仍可追溯时标记为待复核。
    has_original_resolution: bool = False  # 已登记历史处置的保留标记。

    def payload(self) -> JsonObject:
        return {
            "issue_id": self.id, "fragment_id": self.fragment_id, "doc_id": self.doc_id,
            "batch_id": self.batch_id, "stage": self.stage, "question": self.question,
            "citations": list(self.citations), "needed": self.needed, "outcome": self.outcome,
            "target": self.target, "reason": self.reason,
            "related_issue": self.related_issue, "resolution_citations": list(self.resolution_citations),
            "resolution_needed": self.resolution_needed,
            **({"linked_citations": list(self.linked_citations)} if self.linked_citations else {}),
            **({"resolution_calls": list(self.resolution_calls)} if self.resolution_calls else {}),
            **({"question_part": self.question_part} if self.question_part else {}),
            **({"review_required": True} if self.review_required else {}),
        }


def merge_issue_discovery(prior: Issue, args: schema.RegisterIssue) -> Issue:
    """同片段的重复问句保留编号，合并新证据和待核事项，可由档案回执重放。"""
    needed = "；".join(dict.fromkeys(filter(None, (*prior.needed.split("；"), *args.needed.strip().split("；")))))
    return replace(prior, citations=tuple(dict.fromkeys((*prior.citations, *args.citations))), needed=needed)


@dataclass(frozen=True)
class RuntimeContext:
    role: Role  # 后端分配的角色，不读取模型自报角色
    version_id: str  # 构建候选或查询绑定的原版本
    confirmed: bool  # 应用已准入本次执行。构建须确认资料可外发，问答和原文对照由用户直接发起。
    batch_id: str | None = None  # 提取和核查必须绑定到当前批次，其余角色为空

    def check(self) -> None:
        if (self.role not in ROLES or not self.confirmed or not _ID.fullmatch(self.version_id)
                or (self.role in _BATCH) != (self.batch_id is not None)
                or (self.batch_id is not None and not _ID.fullmatch(self.batch_id))):
            raise RuntimeFailure("FORBIDDEN")


@dataclass(frozen=True)
class PageSnapshot:
    info: PageInfo  # 待合并或校验的知识页身份
    lines: tuple[str, ...] = field(repr=False)  # 只读、完整的当前快照行
    evidence: tuple[Evidence, ...]  # 快照中的证据及有效范围
    source_doc_id: str | None = None  # 来源页所属原文，空值表示共享页
    inherited_bytes: bytes | None = field(default=None, repr=False)  # 已发布正文精确字节。
    renamed_from: str | None = None  # 模型显式改名的来源编号。


@dataclass(frozen=True)
class MigrationProof:
    origin: PageSnapshot  # 写入迁移标记前已经完整读取的旧页。
    destination: PageSnapshot  # 写入迁移标记时已经完整回读的目标页。


@dataclass(frozen=True)
class QuestionDraft:
    """本次构建的来源疑问原稿。删除保留版本，防止旧会话覆盖同名新稿。"""

    revision: int = 0  # 首次创建前为零，每次实质修改或删除递增。
    content: str | None = field(default=None, repr=False)  # 未创建或已删除时为空值。


class SharedCandidate(Protocol):
    """在同一事件循环中同步落盘，提交期间无模型等待。"""

    def pages(self) -> tuple[Page, ...]: ...

    def issues(self) -> tuple[Issue, ...]: ...

    def review_gaps(self) -> tuple[tuple[str, Span], ...]: ...

    def question_draft(self, path: str) -> QuestionDraft: ...

    def save_question_draft(
        self, path: str, expected: int, content: str | None, call_id: str | None,
    ) -> QuestionDraft: ...

    def observe(self, page: Page, span: Span, lines: tuple[str, ...], call_id: str | None) -> None: ...

    def observe_issue(self, issue: Issue, call_id: str | None) -> None: ...

    def commit(
        self, pages: tuple[PageSnapshot, ...], removed: tuple[str, ...], issues: tuple[Issue, ...],
        operation: str, call_id: str | None,
    ) -> None: ...


@dataclass(frozen=True)
class PageChange:
    page_id: str  # 被写候选页编号，由程序分配或取自授权清单
    start: int  # 现有文本的替换起行，从一开始
    stop: int  # 替换区间的右开边界，插入时等于起行
    lines: tuple[str, ...] = field(repr=False)  # 替换后的完整文本行，不含换行符
    evidence: tuple[Evidence, ...] = ()  # 新证据在替换文本中的相对行位置
    fact_target: str | None = None  # 可供疑问回链的经业务校验的稳定事实定位


@dataclass(frozen=True)
class NewPage:
    info: PageInfo  # 应用已核验的分类、身份、规范名称及别名
    change: PageChange  # 写入新页的局部计划，以空文件为基础
    source_doc_id: str | None = None  # 新来源页归属，空值表示共享页面


@dataclass(frozen=True)
class MergePlan:
    changes: tuple[PageChange, ...]  # 保留页及已授权入链的局部替换
    redirects: tuple[str, ...]  # 应用确认需重定向的页面编号
    alias_conflicts: tuple[str, ...]  # 应用识别的别名冲突


class PageEditor(Protocol):
    """由构建应用绑定知识格式、事实定位与身份规则。只能返回写计划。"""

    def create(
        self, page_id: str, args: schema.EditPage, existing: tuple[PageInfo, ...],
    ) -> NewPage | PageInfo:
        """匹配同一身份时返回既有页面，避免重复创建。"""
        ...

    def edit(self, page: PageSnapshot, args: schema.EditPage, role: Role) -> PageChange:
        """定位角色可写的章节或事实，返回部分替换范围。"""
        ...

    def merge(
        self, survivor: PageSnapshot, duplicate: PageSnapshot, basis: str, allowed: tuple[PageInfo, ...],
        read_page: Callable[[str], PageSnapshot],
    ) -> MergePlan:
        """校验身份依据后计划事实、证据、别名和入链迁移。"""
        ...


@dataclass(frozen=True)
class ReadRecord:
    scope: Scope  # 本次读取知识或原文
    target: str  # 实际读取的资源编号
    span: Span  # 实际返回的完整区间


@dataclass(frozen=True)
class LookupReceipt:
    scope: Scope  # 该回执使用的知识或原文权限。
    query: str | None = None  # 搜索词，读取回执为空。
    target: str | None = None  # 读取目标，搜索回执为空。
    span: Span | None = None  # 本次实际返回的行号闭区间。
    citations: frozenset[str] = frozenset()  # 本次操作实际交付的证据。
    lines: tuple[str, ...] = field(default=(), repr=False)  # 查读响应实际交付的上下文，用于逐项验收。
    revision: int | None = None  # 知识页在实际返回时的修订，原件与搜索没有候选修订。
    contexts: tuple[tuple[str, ...], ...] = field(default=(), repr=False)  # 已读行适用的标题、条件及父级条文。
    line_evidence: tuple[frozenset[str], ...] = ()  # 每个已读行的引证定位。
    offset: int = 0  # 本页首个搜索命中的起始索引。
    next_offset: int | None = None  # 尚有搜索结果时的下页起点。
    results: tuple[tuple[str, int], ...] = ()  # 真实返回的原件或知识页及原始行号。
    coverage: tuple[str, ...] | None = None  # 实际已查的授权文件。旧档无此字段。
    literal: bool = False  # 否则使用工具接收的搜索表达式。
    versions: tuple[tuple[str, str], ...] = ()  # 保证本查询各页基于仍有效的授权正文。
    search_signatures: tuple[tuple[str, str], ...] = ()  # 原检索命中正文及其必要上下文的摘要，供修订后重验。
    moved_spans: tuple[Span, ...] = ()  # 行段中插入无关文字时，保留各个真正已读的位置。


@dataclass(frozen=True)
class _PendingWrite:
    span: Span  # 新写入的完整行区间
    lines: tuple[str, ...] = field(repr=False)  # 编辑计划给出的预期正文，用于独立比对真实回读
    recheck: bool = False  # 并发改动覆盖原行时，要求本角色重读当前修订。


@dataclass(frozen=True)
class ChangeSet:
    pages: tuple[PageSnapshot, ...] = field(repr=False)  # 已写入待应用校验的候选页快照
    deleted_pages: tuple[str, ...]  # 合并后待撤除的授权候选页编号
    issues: tuple[Issue, ...] = field(repr=False)  # 已登记或处置的疑问，仅供应用合入
    reads: tuple[ReadRecord, ...]  # 任务实际读取的证据区间
    evidence_ids: frozenset[str]  # 本次实际可见的证据编号


@dataclass(frozen=True)
class ToolOutcome:
    data: JsonObject = field(repr=False)  # 仅回填当前模型请求的结果
    progress: bool = False  # 是否新增真实读证或改变候选状态
    new_query: bool = False  # 首次合法关键词只影响问答整体停滞判断。


def _restricted_read(root: Path, relative: Path, expected: str | None) -> tuple[str, ...]:
    if (relative.is_absolute() or relative.drive or not relative.parts
            or any(part in (".", "..") or ":" in part or part.endswith((" ", ".")) for part in relative.parts)):
        raise RuntimeFailure("FORBIDDEN")
    base = root.absolute()
    target = base.joinpath(relative)
    # 拒绝白名单路径中的符号链接、Windows 目录联接等重解析点及硬链接。
    for component in (*reversed(target.parents), target):
        info = component.lstat()
        if stat.S_ISLNK(info.st_mode) or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT:
            raise RuntimeFailure("FORBIDDEN")
    if not target.resolve(strict=True).is_relative_to(base) or not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
        raise RuntimeFailure("FORBIDDEN")
    with target.open("rb") as source:
        opened = os.fstat(source.fileno())
        if not os.path.samestat(info, opened) or opened.st_nlink != 1:
            raise RuntimeFailure("FORBIDDEN")
        data = source.read(_MAX_FILE_BYTES + 1)
    if len(data) > _MAX_FILE_BYTES:
        raise RuntimeFailure("BUDGET_EXHAUSTED")
    if expected is not None and sha256(data).hexdigest() != expected:
        raise RuntimeFailure("FORBIDDEN")
    return tuple(data.decode("utf-8").splitlines())


def _checked_id(value: str) -> None:
    if not _ID.fullmatch(value):
        raise RuntimeFailure("FORBIDDEN")


def _normal(value: str) -> str:
    return " ".join(value.split()).casefold()


def _search_matcher(query: str) -> Callable[[str], bool]:
    # 复用已有的非回溯正则引擎，每次工具请求只编译一次。保留原式的转义、空白和大小写。
    try:
        validator = SchemaValidator(core_schema.str_schema(pattern="(?i)" + query, regex_engine="rust-regex"))
    except SchemaError:
        raise InvalidSearchPattern() from None
    return validator.isinstance_python


def _inquiry_path(value: str, *, directory: bool = False) -> str:
    # 仅筛选授权快照的相对名称。绝不将参数交给文件系统，也不自动去掉越界路径。
    path = value.removesuffix("/") if directory else value
    if (not path.strip() or len(path) > 1024 or any(ch in path for ch in "\\:\x00\r\n")
            or any(part in ("", ".", "..") for part in path.split("/"))
            or (directory and any(ch in path for ch in "*?[]")) or path.count("**") > 2):
        raise InvalidInquiryPath()
    return path


def _pattern_attempt(query: str) -> str:
    # 防空转仍忽略普通字母大小写和空白变体，但 \d 与 \D 等转义含义相反。
    parts = re.split(r"(\\.)", " ".join(query.split()))
    return "".join(part if i % 2 else part.casefold() for i, part in enumerate(parts))


def _covered(spans: Sequence[Span], target: Span) -> bool:
    start = target.start
    for span in sorted(spans, key=lambda value: value.start):
        if span.start > start:
            break
        start = max(start, span.end + 1)
        if start > target.end:
            return True
    return False


def _retained(spans: Sequence[Span], change: PageChange) -> list[Span]:
    """删除被替换区间，严格按实际编辑平移其余行。相同文字不代表相同位置。"""
    difference = change.start + len(change.lines) - change.stop
    result: list[Span] = []
    for span in spans:
        if span.start < change.start:
            result.append(Span(span.start, min(span.end, change.start - 1)))
        if span.end >= change.stop:
            result.append(Span(max(span.start, change.stop) + difference, span.end + difference))
    return result


def _read_gaps(required: set[Span], reads: Sequence[Span]) -> Iterator[Span]:
    """按页面行号返回尚未读取且未重复列举的区间。"""
    ordered_reads = sorted(reads, key=lambda span: span.start)
    next_unlisted = 1
    for target in sorted(required, key=lambda span: (span.start, span.end)):
        start = max(next_unlisted, target.start)
        for read in ordered_reads:
            if read.start > target.end or start > target.end:
                break
            if read.end < start:
                continue
            if start < read.start:
                yield Span(start, read.start - 1)
            start = read.end + 1
        if start <= target.end:
            yield Span(start, target.end)
        next_unlisted = max(next_unlisted, target.end + 1)


def _read_chunks(start: int, lines: tuple[str, ...]) -> Iterator[tuple[Span, tuple[str, ...]]]:
    first = 0
    used = 0
    for index, line in enumerate(lines):
        size = len(line.encode("utf-8"))
        if size > _MAX_READ_BYTES:
            raise RuntimeFailure("BUDGET_EXHAUSTED")
        if index - first >= _MAX_LINES or used + size > _MAX_READ_BYTES:
            yield Span(start + first, start + index - 1), lines[first:index]
            first, used = index, 0
        used += size
    if lines:
        yield Span(start + first, start + len(lines) - 1), lines[first:]


def _serialized_item_bytes(item: JsonObject) -> int:
    return len(tool_content(tool_content(item)).encode("utf-8")) - 1  # 含一个数组分隔逗号


def _page_summary(page: PageSnapshot) -> JsonObject:
    info = page.info
    return {
        "page_id": info.id, "title": info.title, "aliases": list(info.aliases),
        "category": info.category, "line_count": len(page.lines),
    }


class FileTools:
    """一次性工具会话。构建的生产入口绑定共享候选页及写入历史。"""

    def __init__(
        self, context: RuntimeContext, *, raw_root: Path | None = None, wiki_root: Path | None = None,
        documents: Sequence[Document] = (), pages: Sequence[Page] = (), editor: PageEditor | None = None,
        issues: Sequence[Issue] = (), selected_issues: frozenset[str] = frozenset(), shared: SharedCandidate | None = None,
        source_parts: Mapping[str, Collection[int | None]] | None = None,
        prior_pages: Collection[str] = (),  # 隔离复测中，本批曾经写入但未完成确认的相关页号。
        public_build: bool = False,  # 正式构建只使用通用文件接口，旧档案夹具沿用原内部工具。
        issue_sources: Mapping[str, str] | None = None,  # 疑问所在文件的来源键，不提供跨批原文权限。
        resume_migrations: Sequence[MigrationProof] = (),  # 从档案复原的真实迁移快照。
        withdrawal_inherited: frozenset[str] = frozenset(),
    ) -> None:
        context.check()
        self.context = context  # 本次角色、版本、批次和应用准入状态
        self.may_rephrase = False  # 仅知识问答收到历史提问且未取得任何查读结果时可补全问题。
        self._raw_root = raw_root  # 只读原文授权目录，未提供时禁止读取
        self._wiki_root = wiki_root  # 候选或已发布知识区授权目录，未提供时禁止读取
        self._editor = editor  # 构建页面业务校验与局部计划，缺失时禁止写页面
        self._prior_pages = frozenset(prior_pages) if context.role == "extractor" else frozenset()
        self._shared = shared  # 正式构建共享的提交端，问答和独立夹具为空。
        self.organizer_baseline: dict[str, PageSnapshot] = {}  # 整理前页面，用于核实事实拆分去向。
        self.public_build = public_build
        if public_build and (shared is None or context.role not in schema.BUILD_RESULTS):
            raise RuntimeFailure("FORBIDDEN")
        self._withdrawal_inherited = withdrawal_inherited
        self._warned_links: set[str] = set()  # 已反馈到模型的断链疑问，后续由程序核验能否待复核发布。
        self._question_pending: dict[str, set[str]] = {}  # 虚拟疑问文件写入后尚未读取的疑问编号。
        self._question_written: set[str] = set()  # 本轮实际新增或编辑过的疑问文件路径。
        self._draft_versions: dict[str, int] = {}  # 当前会话读到或写成的草稿版本，路径来自本批授权清单。
        self._draft_reads: dict[str, list[Span]] = {}  # 当前稿可编辑行段，不作为证据查读回执。
        self._draft_delivered: dict[str, tuple[int, tuple[Span, ...]]] | None = None  # 已反馈给模型的草稿版本和行段。
        self._draft_receipts: list[tuple[str, int, DraftEntry, ToolOutcome]] = []  # 终检前只暂存归集结果。
        self._final_draft_versions: dict[str, int] = {}  # 交接时所有授权路径的修订，包括未创建、已清空或删除的草稿。
        self._issue_sources = dict(issue_sources or ())
        self._migration_feedback: set[str] = set()  # 本次响应待送达的合并差异摘要。
        self._migration_seen: set[str] = set()  # 已交给整理模型核对的具体差异。
        self._migration_proofs = {proof.origin.info.id: proof for proof in resume_migrations}
        self._documents = {doc.id: doc for doc in documents if doc.version_id == context.version_id}
        # 可登记的资料编号和分段，不含原文位置或读取权限。
        self._source_parts = {
            **({key: frozenset(parts) for key, parts in source_parts.items()} if source_parts is not None else {}),
            **{doc.id: frozenset(part.segment if part.segment_count > 1 else None for part in doc.fragments)
               for doc in self._documents.values()},
        }
        self._pages = {
            page.info.id: page for page in pages
            if page.version_id == context.version_id
            and page.state == ("published" if context.role == "analyst" else "candidate")
        }
        self._base_issues = {issue.id: issue for issue in issues if issue.version_id == context.version_id}
        self._viewed_issues: dict[str, Issue] = {}  # 登记回链前核对已读处置是否仍为该版本。
        self._selected_issues = selected_issues  # 解疑阶段冻结的全部可处置编号
        self.resolution_target: int | None = None  # 本轮需完成的项数，旧流程为空。
        self.resolution_started_issues: tuple[str, ...] = ()  # 原段已有编辑凭据的待处理疑问。
        self._changed_issues: dict[str, Issue] = {}  # 当前尝试新增或已处置的疑问
        self._registered: set[str] = set()  # 本次实际执行登记得到的新编号或去重编号
        self._staged: dict[str, PageSnapshot] = {}  # 当前尝试改动的候选页覆盖层
        self._removed: set[str] = set()  # 整理阶段已合并的重复候选页
        self._read_ranges: dict[tuple[Scope, str], list[Span]] = {}  # 当前可见快照的实际读取区间
        self._exposed_ranges: dict[tuple[Scope, str], list[Span]] = {}  # 实际随任务或工具结果交付模型的正文区间
        self._reads: list[ReadRecord] = []  # 本次角色实际完成的读操作轨迹
        self._written_evidence: dict[str, set[Evidence]] = {}  # 当前快照中本次写入且仍保留的证据定位
        self._visible: set[str] = set()  # 实际读到的证据编号
        self._pending: dict[str, _PendingWrite] = {}  # 仅保留旧内部协议的强制回读，不给正式建库增加普通回读条件。
        self._loaded: dict[str, PageSnapshot] = {}  # 上次实际读取或写入的候选文件，用于重定位旧区间。
        self._read_revisions: dict[str, int] = {}  # 本尝试通过工具实际读取的最新修订号。
        self._revision_reads: dict[str, list[Span]] = {}  # 只记当前页版本按原行号交付的区间，平移后的阅读记录不能授权覆盖。
        self._authored: dict[str, tuple[int, tuple[Span, ...]]] = {}  # 本会话写成的新修订中仍掌握的行，仅供普通编辑。
        self._delivered: dict[str, tuple[int, tuple[Span, ...]]] | None = None  # 本轮模型作答前已收到的页版本和行段。
        self._sent_evidence: frozenset[str] | None = None  # 前一响应实际交付的证据，防止同轮预猜引证。
        self._sent_lookups: frozenset[str] | None = None  # 前一响应实际交付的独立查读回执。
        self._sent_issues: frozenset[str] | None = None  # 前一响应实际查读的疑问编号。
        self._question_reads: dict[tuple[str, str], Issue] = {}  # 按路径及编号绑定确实读到的冻结疑问。
        self._question_delivered: dict[tuple[str, str], Issue] | None = None  # 本次作答前已交付的完整疑问对象。
        self._question_segments: dict[tuple[str, str, str], int] = {}  # 本次按题及修订已连续交付的字符数。
        self._question_edits: dict[tuple[str, str, str], tuple[int, int, list[str]]] = {}  # 仅本角色会话可见的未提交分段。
        self._question_feedback: dict[str, list[tuple[str, Issue, Span, int]]] = {}  # 按调用保留尚待实际交付的疑问片段。
        self._question_feedback_sent: set[str] = set()  # 已经认领的成功疑问读取回填。
        self._question_received: dict[tuple[str, Issue], list[Span]] = {}  # 实际收到的逐字区间，含压缩前的回填。
        self.resolver_pages: Mapping[str, PageSnapshot] | None = None  # 解疑者独有的未交付正文，键为页编号。
        self.submit_resolution: Callable[[Issue, tuple[int, ...], list[JsonObject]], None] | None = None
        self._acknowledged_issues: set[str] = set()  # 本次分页实际取得的疑问编号。
        self._selected_now: set[str] = set()  # 逐项处置时实际获选的问题编号。
        self._read_room: int | None = None  # 工具循环为本次真实读行留下的回填字节数；独立调用无此预算。
        self.inquiry_read_capacity = _MAX_READ_BYTES  # 本侧独立一轮可查读的最大内容字节数。
        self._call_id: str | None = None  # 当前模型工具调用编号，独立工具夹具可为空。
        self._lookups: dict[str, LookupReceipt] = {}  # 本次查读调用的已交付回执。
        self._facts: dict[str, tuple[str, Span]] = {}  # 本次已验证事实回链与实际定位
        self._cursors: dict[str, tuple[str, int]] = {}  # 绑定到本次查询条件的续页凭据
        self._cursor_keys: dict[tuple[str, int], str] = {}  # 同一查询页使用相同续页凭据
        self._read_cursors: set[str] = set()  # 已读目录或疑问续页，重复读取不算进展
        self._directory_first: set[str] = set()  # 本次实际取得的目录首页，重复获取不算进展。
        self._search_hits: set[tuple[Scope, str, int]] = set()  # 已交付的命中位置，跨查询词去重。
        self._inquiry_queries: set[tuple[Scope, str | None, str | None, str]] = set()  # 已尝试的范围、资源、目录和搜索式。
        self._inquiry_directories: set[tuple[Scope, str]] = set()  # 实际交付的目录编号，跨分类和游标去重。
        self._build_catalog_paths: set[str] = set()  # 通用文件目录已经实际交付的知识文件路径。
        self._searched_wiki = False  # 本次尝试已检查候选身份
        self._catalog_seen = False  # 已读取无分类约束目录的最后一页。
        self._issues_seen = False  # 已读取本次授权疑问清单的最后一页。
        self._used = False  # 会话只允许一次运行，防止尝试之间重用
        self._active = False  # 显式构建自动化仅在已开始且未丢弃的尝试内运行
        self._finished = False  # 角色结果已经通过运行时检查

    def begin(self) -> None:
        if self._used:
            raise RuntimeFailure("FORBIDDEN")
        self.discard()
        self._used = True
        self._active = True

    def discard(self) -> None:
        self._staged.clear()
        self._changed_issues.clear()
        self._viewed_issues.clear()
        self._registered.clear()
        self._removed.clear()
        self._reads.clear()
        self._read_ranges.clear()
        self._exposed_ranges.clear()
        self._written_evidence.clear()
        self._visible.clear()
        self._pending.clear()
        self._loaded.clear()
        self._read_revisions.clear()
        self._revision_reads.clear()
        self._authored.clear()
        self._delivered = None
        self._sent_evidence = self._sent_lookups = self._sent_issues = None
        self._question_reads.clear()
        self._question_delivered = None
        self._question_segments.clear()
        self._question_edits.clear()
        self._question_feedback.clear()
        self._question_feedback_sent.clear()
        self._question_received.clear()
        self._acknowledged_issues.clear()
        self._selected_now.clear()
        self._lookups.clear()
        self._facts.clear()
        self._cursors.clear()
        self._cursor_keys.clear()
        self._read_cursors.clear()
        self._directory_first.clear()
        self._search_hits.clear()
        self._inquiry_queries.clear()
        self._inquiry_directories.clear()
        self._build_catalog_paths.clear()
        self._searched_wiki = False
        self._catalog_seen = self._issues_seen = False
        self._active = False
        self._finished = False
        self._warned_links.clear()
        self._question_pending.clear()
        self._question_written.clear()
        self._draft_versions.clear()
        self._draft_reads.clear()
        self._draft_delivered = None
        self._draft_receipts.clear()
        self._final_draft_versions.clear()

    def set_read_room(self, remaining: int | None) -> None:
        """限制这一笔读取的回填量，读取前的权限、行号与真实读证要求保持不变。"""
        self._read_room = remaining if self._shared is not None or self.context.role in _INQUIRY else None

    def begin_response(self, delivered_calls: Collection[str] | None = None) -> tuple[str, ...]:
        """同一响应内先读后写时，读取结果要到下一次模型请求才能成为局部覆盖依据。"""
        new_lookups: tuple[str, ...] = ()
        if self._shared is not None:
            if delivered_calls is not None and self.context.role == "resolver" and self.public_build:
                old = self._sent_lookups or frozenset()
                new_lookups = tuple(call for call in delivered_calls if call in self._lookups and call not in old)
                self._sent_lookups = old.union(new_lookups)
                self._sent_evidence = frozenset(cid for call in self._sent_lookups for cid in self._lookups[call].citations)
                self._note_question_delivery(delivered_calls)
            else:
                self._sent_evidence = frozenset(self._visible)
                self._sent_lookups = frozenset(self._lookups)
                self._sent_issues = frozenset(self._acknowledged_issues)
                self._question_delivered = self._question_reads.copy()
            self._migration_seen.update(self._migration_feedback)
            self._migration_feedback.clear()
            self._delivered = {
                key: (revision, tuple(self._revision_reads.get(key, ()))) for key, revision in self._read_revisions.items()
            }
            self._draft_delivered = {
                path: (revision, tuple(self._draft_reads.get(path, ()))) for path, revision in self._draft_versions.items()
            }
        return new_lookups

    def question_feedback(self, path: str, issue: Issue, start: int, end: int, length: int) -> None:
        if self._call_id is not None:
            self._question_feedback.setdefault(self._call_id, []).append((path, issue, Span(start + 1, end), length))

    def _note_question_delivery(self, calls: Collection[str]) -> None:
        confirmed = self._question_delivered or {}
        for key in calls:
            if key in self._question_feedback_sent or key not in self._question_feedback:
                continue
            for path, issue, span, length in self._question_feedback[key]:
                ranges = self._question_received.setdefault((path, issue), [])
                ranges.append(span)
                if _covered(ranges, Span(1, length)):
                    confirmed[path, issue.id] = issue
            self._question_feedback_sent.add(key)
        self._question_delivered = confirmed
        self._sent_issues = frozenset(issue_id for _, issue_id in confirmed)

    def _editable_read(self, key: str) -> tuple[Span, ...]:
        if self._delivered is not None:
            revision, spans = self._delivered.get(key, (-1, ()))
        else:
            revision, spans = self._read_revisions.get(key, -1), tuple(self._revision_reads.get(key, ()))
        return spans if revision == self._pages[key].revision else ()

    def _edit_access(self, key: str) -> tuple[Span, ...]:
        """只放宽普通编辑的权限。迁移、解疑和回链继续使用现行修订的真实阅读。"""
        read = self._editable_read(key)
        revision, known = self._authored.get(key, (-1, ()))
        return (*read, *known) if self.public_build and revision == self._pages[key].revision else read

    @property
    def tracks_delivery(self) -> bool:
        return self._shared is not None

    @contextmanager
    def operation(self, position: int, name: str, arguments: str) -> Iterator[ToolAction]:
        from .operation_journal import operation

        with operation(position, name, arguments) as action:
            if action.has_writes:
                self._restore_tool_state(action.effects, action.state)
            elif action.result is not None and action.read_proof is not None:
                self._restore_historical_read(action)
            elif action.identity is not None:
                action.capture = self._tool_state
            yield action

    def _restore_historical_read(self, action: ToolAction) -> None:
        from .archive import ArchiveFailure
        from .knowledge_editor import path_for
        from .resolution_receipts import anchor_read

        proof = action.read_proof
        if proof is None or self._shared is None or self.context.role not in _BUILD:
            return
        self._refresh()
        key = proof["key"]
        current = self._pages.get(key)
        if (current is not None and current.revision == proof["revision"]
                and current.content_digest == proof["content"]):
            return

        span = Span(proof["start"], proof["end"])
        args = schema.ReadLines(scope="wiki", target=key, start=span.start, end=span.end)
        if self._finished or not schema.authorized_arguments(self.context.role, args):
            raise ArchiveFailure()
        self._check_scope("wiki")
        _checked_id(key)
        snapshot, revision = action.historical_page()
        envelope = (action.result or {}).get("data")
        shown = envelope.get("data") if isinstance(envelope, dict) and envelope.get("ok") is True else None
        selected = snapshot.lines[span.start - 1:span.end]
        numbered = [f"{row}│{line}" for row, line in enumerate(selected, span.start)]
        if (not isinstance(shown, dict) or self._call_id is None or revision != proof["revision"]
                or not 1 <= span.start <= span.end <= len(snapshot.lines) or shown.get("lines") != numbered
                or (shown.get("start"), shown.get("end"), shown.get("revision")) != (span.start, span.end, revision)
                or shown.get("lookup_id", self._call_id) != self._call_id):
            raise ArchiveFailure()
        citations = shown.get("citations")
        available = {item.id for item in snapshot.evidence if item.span.start <= span.end and span.start <= item.span.end}
        if not isinstance(citations, list) or any(not isinstance(cid, str) or cid not in available for cid in citations):
            raise ArchiveFailure()
        receipt = LookupReceipt("wiki", target=key, span=span, citations=frozenset(cast(list[str], citations)),
                                lines=selected, revision=revision)
        if self.public_build and self.context.role in ("resolver", "analyzer", "organizer"):
            receipt = anchor_read(receipt, snapshot.lines, snapshot.evidence)
        self._lookups[self._call_id] = receipt
        self._visible.update(receipt.citations)
        self._reads.append(ReadRecord("wiki", key, span))
        previous = Page(snapshot.info, self.context.version_id, "candidate", path_for(snapshot.info, snapshot.source_doc_id),
                        snapshot.evidence, source_doc_id=snapshot.source_doc_id, revision=revision)
        self._shared.observe(previous, span, selected, self._call_id)
        # 旧读证可作为已交付上下文。现行修订的编辑权限只来自现行版本的真实读取或写入。
        action.replay_verified_read = True

    def _tool_state(self) -> dict[str, object]:
        """下个位置需要的写入会话状态。查读权限在重放原查读时核对。"""
        from .knowledge_editor import KnowledgeEditor
        from .operation_journal import _pack

        return {
            "written": {key: self._pages[key].content_digest for key in self._staged if key in self._pages},
            "authored": {key: [asdict(span) for span in spans] for key, (_, spans) in self._authored.items()},
            "registered": sorted(self._registered), "selected": sorted(self._selected_now),
            "question_written": sorted(self._question_written),
            "question_pending": {path: sorted(keys) for path, keys in self._question_pending.items()},
            "draft_versions": self._draft_versions,
            "draft_reads": {path: [asdict(span) for span in spans] for path, spans in self._draft_reads.items()},
            "draft_delivered": {path: [revision, [asdict(span) for span in spans]]
                                for path, (revision, spans) in (self._draft_delivered or {}).items()},
            "removed": sorted(self._removed), "finished": self._finished,
            "moves": self._editor.merged_into if isinstance(self._editor, KnowledgeEditor) else {},
            "migrations": [(page.info.id, _pack(page, 1)) for proof in self._migration_proofs.values()
                           for page in (proof.origin, proof.destination)],
            "final_drafts": self._final_draft_versions,
            "draft_receipts": [(path, revision, entry.line, entry.command.model_dump(mode="json"), outcome.data,
                                outcome.progress, _pack(self._changed_issues[str(outcome.data["issue_id"])], 1) if outcome.progress else None)
                               for path, revision, entry, outcome in self._draft_receipts],
        }

    def _restore_tool_state(self, effects: list[dict[str, Any]], state: dict[str, Any]) -> None:
        from .knowledge_editor import KnowledgeEditor
        from .operation_journal import unpack
        from .question_drafts import DraftEntry

        restore = getattr(self._shared, "replay_tool_effects", None)
        if effects:
            if restore is None:
                raise RuntimeFailure("FORBIDDEN")
            restore(effects)
        self._refresh()
        for key, expected in state["written"].items():
            if key in self._pages and key not in self._removed:
                page = self._page(key)
                self._staged[key] = page
                if self._pages[key].content_digest == expected and key in state["authored"]:
                    self._authored[key] = self._pages[key].revision, tuple(Span(**row) for row in state["authored"][key])
        self._registered.update(state["registered"])
        self._selected_now.update(state["selected"])
        self._question_written.update(state["question_written"])
        self._question_pending = {path: set(keys) for path, keys in state["question_pending"].items()}
        self._draft_versions.update(state["draft_versions"])
        self._draft_reads.update({path: [Span(**row) for row in spans] for path, spans in state["draft_reads"].items()})
        if self._draft_delivered is not None:
            self._draft_delivered.update({path: (revision, tuple(Span(**row) for row in spans))
                                          for path, (revision, spans) in state["draft_delivered"].items()})
        self._removed.update(state["removed"])
        self._finished = state["finished"]
        if isinstance(self._editor, KnowledgeEditor):
            self._editor.merged_into.update(state["moves"])
        pairs = iter(state["migrations"])
        for (origin_id, origin), (destination_id, destination) in zip(pairs, pairs, strict=True):
            pages, _, _, _ = unpack({"page:" + origin_id: origin, "page:" + destination_id: destination})
            self._migration_proofs[origin_id] = MigrationProof(pages[origin_id], pages[destination_id])
        self._final_draft_versions = state["final_drafts"]
        self._draft_receipts = []
        for path, revision, line, command, data, progress, packed in state["draft_receipts"]:
            key = str(data["issue_id"])
            if packed is not None:
                _, issues, _, _ = unpack({"issue:" + key: packed})
                self._changed_issues[key] = replace(issues[key], version_id=self.context.version_id)
            self._draft_receipts.append((path, revision, DraftEntry(line, schema.RegisterIssue.model_validate(command)),
                                         ToolOutcome(data, progress)))

    def set_call_id(self, call_id: str) -> None:
        self._call_id = call_id

    def _refresh(self) -> None:
        if self._shared is None:
            return
        previous = self._pages
        state = "published" if self.context.role == "analyst" else "candidate"
        self._pages = {page.info.id: page for page in self._shared.pages()
                       if page.version_id == self.context.version_id and page.state == state}
        self._base_issues = {issue.id: issue for issue in self._shared.issues()
                             if issue.version_id == self.context.version_id}
        for key, before in tuple(self._loaded.items()):
            latest = self._pages.get(key)
            if latest is None:
                self._authored.pop(key, None)
                self._read_ranges.pop(("wiki", key), None)
                self._exposed_ranges.pop(("wiki", key), None)
                self._revision_reads.pop(key, None)
                self._loaded.pop(key, None)
                self._written_evidence.pop(key, None)
                continue
            if key not in previous or latest.revision != previous[key].revision:
                self._revision_reads.pop(key, None)
                self._rebase_reads(key, before, self._page(key))

    def _rebase_reads(self, key: str, before: PageSnapshot, after: PageSnapshot) -> None:
        if before.lines == after.lines:
            return
        unchanged = SequenceMatcher(None, before.lines, after.lines, autojunk=False).get_matching_blocks()

        def mapped(span: Span) -> Iterator[Span]:
            for old, new, count in unchanged:
                start, end = max(old + 1, span.start), min(old + count, span.end)
                if start <= end:
                    yield Span(start + new - old, end + new - old)

        resource: tuple[Scope, str] = ("wiki", key)
        for all_ranges in (self._read_ranges, self._exposed_ranges):
            all_ranges[resource] = [part for span in all_ranges.get(resource, ()) for part in mapped(span)]
        self._written_evidence[key] = {
            Evidence(item.id, part) for item in self._written_evidence.get(key, ()) for part in mapped(item.span)
            if part.end - part.start == item.span.end - item.span.start
        }
        if pending := self._pending.get(key):
            locations = tuple(mapped(pending.span))
            if len(locations) == 1 and locations[0].end - locations[0].start == pending.span.end - pending.span.start:
                self._pending[key] = replace(pending, span=locations[0])
            else:
                # 用最近保留的上下文定位。原区间已被替换，须读现行正文才能决定如何合并。
                previous = max((part.end for part in mapped(Span(1, pending.span.start - 1))), default=0)
                following = next(mapped(Span(pending.span.end + 1, len(before.lines))), None)
                start = min(previous + 1, len(after.lines))
                end = max(start, following.start - 1 if following is not None else len(after.lines))
                self._pending[key] = _PendingWrite(Span(start, end), after.lines[start - 1:end], recheck=True)
        self._loaded[key] = after

    def _pending_reads(self, key: str, write: _PendingWrite) -> Sequence[Span]:
        if write.recheck:
            return self._revision_reads.get(key, ())
        return self._read_ranges.get(("wiki", key), ())

    def _check_automation(self, roles: frozenset[Role]) -> None:
        if not self._active or self._finished or self.context.role not in roles:
            raise RuntimeFailure("FORBIDDEN")

    def prepare_catalog(
        self, checkpoint: Callable[[], None], *, resolution_room: Callable[[JsonObject], int] | None = None,
    ) -> JsonObject:
        """受限读取授权清单首页，并在预算内回查获选疑问的实际正文。"""
        self._check_automation(frozenset(("resolver", "organizer")))
        checkpoint()
        pages = self.execute(schema.ListPages(category=None), checkpoint).data
        checkpoint()
        issues = self.execute(schema.ListIssues(cursor=None), checkpoint).data
        result: JsonObject = {"候选目录": pages, "疑问清单": issues}
        if self.context.role == "resolver":
            checkpoint()
            result["原文目录"] = self.execute(schema.ListDocs(), checkpoint).data
            if self._selected_issues:
                reads: list[Json] = []
                result["疑问回查"] = {"已读": reads, "补查指引": "未完整预读的获选疑问，按候选目录、疑问清单和原文目录补读。"}
                limit = _RESOLUTION_PRELOAD_BYTES
                if resolution_room is not None:
                    limit = min(limit, resolution_room(result))
                if limit < 0:
                    del result["疑问回查"]  # 保留能放入原请求的清单，继续按角色指令补读。
                elif limit:
                    self._preload_resolution(reads, limit, checkpoint)
        checkpoint()
        return result

    def _preload_resolution(self, reads: list[Json], room: int, checkpoint: Callable[[], None]) -> None:
        selected = [issue for issue in self._base_issues.values() if issue.id in self._selected_issues]
        for issue in selected[:_RESOLUTION_PRELOAD_ISSUES]:
            checkpoint()
            doc = self._documents.get(issue.doc_id)
            if doc is None:
                continue
            fragment = next((part for part in self._fragments(doc)
                             if part.id == issue.fragment_id and part.batch_id == issue.batch_id), None)
            if fragment is None:
                continue
            target = f"questions-{doc.id}"
            page = self._pages.get(target)
            if page is None or page.info.category != "open_questions" or page.source_doc_id != doc.id:
                continue
            # 只定位真实候选页中该疑问的区块，定位动作不登记为模型读证。
            lines = self._page(target).lines
            marker = next((index for index, line in enumerate(lines) if line == f"- 疑问编号：{issue.id}"), -1)
            if marker < 1 or not lines[marker - 1].startswith("## "):
                continue
            end = next((index for index in range(marker + 1, len(lines)) if not lines[index]), len(lines))
            pair: tuple[tuple[Scope, str, Span], ...] = (("wiki", target, Span(marker, end)),
                                                        ("raw", doc.id, fragment.span))
            for scope, resource, span in pair:
                checkpoint()
                metadata: JsonObject = {"issue_id": issue.id, "doc_id": doc.id, "fragment_id": fragment.id,
                                        "scope": scope, "target": resource}
                limit = room - _serialized_item_bytes(metadata)
                if limit <= 0:
                    break
                try:
                    data = self._read_lines(schema.ReadLines(scope=scope, target=resource, start=span.start, end=span.end),
                                            max_result_bytes=limit).data
                except _ReadResultTooLarge:
                    break  # 溢出的读操作尚未登记，原来的受限工具仍可补读。
                item = {**metadata, **data}
                reads.append(item)
                room -= _serialized_item_bytes(item)

    def prepare_batch(
        self, checkpoint: Callable[[], None], *, draft: bool = False, include_entity_directory: bool = False,
    ) -> JsonObject:
        """经受限读取生成本批任务数据，失败时不保留任何未交付的读取凭据。"""
        checkpoint()
        self._check_automation(_BATCH)
        try:
            specification = self._page("_schema")
            if specification.info.category != "schema" or not specification.lines:
                raise RuntimeFailure("INVALID_RESULT")
            for span, expected in _read_chunks(1, specification.lines):
                checkpoint()
                self._read_lines(schema.ReadLines(scope="wiki", target="_schema", start=span.start, end=span.end),
                                 expected_lines=expected)

            sources: set[str] = set()
            citations: set[str] = set()
            fragments: list[Json] = []
            for doc in self._documents.values():
                for part in self._fragments(doc):
                    checkpoint()
                    data = self._read_lines(schema.ReadLines(scope="raw", target=doc.id, start=part.span.start,
                                                             end=part.span.end)).data
                    sources.add(doc.id)
                    citations.update(cast(list[str], data["citations"]))
                    context: list[Json] = []
                    for auxiliary in part.context:
                        checkpoint()
                        start, end = auxiliary.start, auxiliary.end
                        extra = self._read_lines(schema.ReadLines(scope="raw", target=doc.id, start=start, end=end),
                                                 expose_evidence=False).data
                        context.append({"start": start, "end": end, "lines": extra["lines"]})
                    fragments.append({**data, "doc_id": doc.id, "fragment_id": part.id, "context": context})

            summaries, candidates, pages_omitted = self._batch_pages(
                sources, citations, checkpoint, draft,
                include_entity_directory=include_entity_directory and draft)
            facts, facts_omitted = self._batch_facts(candidates, citations, checkpoint, draft)
            task: JsonObject = {
                "规范": list(specification.lines), "片段": fragments, "候选页": summaries,
                "候选页截断": pages_omitted, "已读取候选事实": facts, "候选事实截断": facts_omitted,
            }
            if self.context.role == "analyzer":
                task.update(self._batch_read_gaps(citations, checkpoint))
            checkpoint()
            self._searched_wiki |= not pages_omitted
            return task
        except Exception:
            self.discard()
            checkpoint()
            raise

    def _batch_pages(
        self, sources: set[str], citations: set[str], checkpoint: Callable[[], None], draft: bool,
        *, include_entity_directory: bool,
    ) -> tuple[list[Json], list[PageSnapshot], bool]:
        summaries: list[Json] = []
        candidates: list[PageSnapshot] = []
        used = 0
        omitted = False
        # 优先保留原来与本批相关的页面，再用同一预算提供用于消歧的实体目录摘要。
        other_entities: list[str] = []
        for page_id in chain(self._related_batch_pages(sources, citations, checkpoint,
                                                        other_entities if include_entity_directory else None),
                             other_entities):
            checkpoint()
            if len(summaries) == (_DRAFT_ITEMS if draft else _BATCH_PAGE_LIMIT):
                omitted = True
                break
            snapshot = self._page(page_id)
            item = _page_summary(snapshot)
            size = _serialized_item_bytes(item)
            if used + size > _BATCH_PAGE_BYTES:
                omitted = True
                continue
            candidates.append(snapshot)
            summaries.append(item)
            used += size
        return summaries, candidates, omitted

    def _related_batch_pages(
        self, sources: set[str], citations: set[str], checkpoint: Callable[[], None],
        other_entities: list[str] | None,
    ) -> Iterator[str]:
        for info in self._page_infos():
            checkpoint()
            if info.id == "_schema":
                continue
            page = self._staged[info.id] if info.id in self._staged else self._pages[info.id]
            if page.source_doc_id in sources or any(item.id in citations for item in page.evidence):
                yield info.id
            elif other_entities is not None and info.category == "entities":
                other_entities.append(info.id)

    def _batch_facts(
        self, candidates: list[PageSnapshot], citations: set[str], checkpoint: Callable[[], None], draft: bool,
    ) -> tuple[list[Json], bool]:
        facts: list[Json] = []
        used = 0
        omitted = False
        for page in candidates:
            spans = dict.fromkeys(item.span for item in page.evidence if item.id in citations)
            for span in spans:
                checkpoint()
                if len(facts) == (_DRAFT_ITEMS if draft else _BATCH_FACT_LIMIT):
                    return facts, True
                target = page.info.id
                head: JsonObject = {"page_id": target}
                # 在真正登记读证前为定位字段预留空间，读不完就交由角色按需读取。
                remaining = (_DRAFT_FACT_BYTES if draft else _BATCH_FACT_BYTES) - used - _serialized_item_bytes(head)
                try:
                    data = self._read_lines(schema.ReadLines(scope="wiki", target=target, start=span.start,
                                                             end=span.end), max_result_bytes=remaining).data
                except RuntimeFailure as exc:
                    if exc.code != "BUDGET_EXHAUSTED":
                        raise
                    omitted = True
                    continue
                fact = {**head, **data}
                facts.append(fact)
                used += _serialized_item_bytes(fact)
        return facts, omitted

    def _page_evidence(self) -> dict[str, tuple[Evidence, ...]]:
        evidence = {key: page.evidence for key, page in self._pages.items() if key not in self._removed}
        if self._shared is None:
            evidence.update({key: page.evidence for key, page in self._staged.items()})
        return evidence

    def _prior_facts(self, page_id: str, evidence: Sequence[Evidence], citations: set[str]) -> set[Span]:
        """核查原有事实必须读证。本次刚写成的事实不作为另一次阅读任务。"""
        own = self._written_evidence.get(page_id, set()) if self.public_build else set()
        return {item.span for item in evidence if item.id in citations and item not in own}

    def _unread_facts(self, page_id: str, evidence: Sequence[Evidence], citations: set[str]) -> Iterator[Span]:
        return _read_gaps(self._prior_facts(page_id, evidence, citations), self._read_ranges.get(("wiki", page_id), []))

    def _batch_read_gaps(self, citations: set[str], checkpoint: Callable[[], None]) -> JsonObject:
        locations: list[Json] = []
        for page_id, evidence in self._page_evidence().items():
            checkpoint()
            for span in self._unread_facts(page_id, evidence, citations):
                if len(locations) == _BATCH_READ_GAP_LIMIT:
                    return {"待补读位置": locations, "待补读位置截断": True}
                locations.append({"page_id": page_id, "start": span.start, "end": span.end})
        return {"待补读位置": locations, "待补读位置截断": False}

    def read_back(self, checkpoint: Callable[[], None]) -> int:
        """通过受限读取核对本次尝试尚待回读的改动，并返回完整区间数。"""
        checkpoint()
        self._check_automation(_BUILD)
        self._refresh()
        # 自动读盘验证本次实际提交，不能替角色核对并发改动后的内容。
        pending = tuple((target, write) for target, write in self._pending.items() if not write.recheck)
        for target, write in pending:
            self._check_write(target)
            for span, lines in _read_chunks(write.span.start, write.lines):
                checkpoint()
                self._read_lines(schema.ReadLines(scope="wiki", target=target, start=span.start, end=span.end),
                                 expected_lines=lines, expose_evidence=False)
            if target in self._pending:
                raise RuntimeFailure("INVALID_RESULT")
        checkpoint()
        return len(pending)

    def batch_directory(self) -> tuple[PageInfo, ...]:
        """供受限的批次工具在每次写入后按精确中文名称解析当前候选页。"""
        self._check_automation(_BATCH)
        return self._page_infos()

    @property
    def requires_catalog_review(self) -> bool:
        """共享构建的整理者须实际收到最后的工具回执，再确认完整清单。"""
        return self.context.role == "organizer" and self._shared is not None and not self.public_build

    def catalog_receipt(self) -> JsonObject:
        """只有整理角色明确认可完整目录后，程序才按合并后的实际编号生成回执。"""
        self._check_automation(frozenset(("organizer",)))
        if self._pending or not self._catalog_seen or not self._issues_seen:
            raise RuntimeFailure("INVALID_RESULT")
        unresolved = self._unresolved()
        return {
            "pages": [page.id for page in self._page_infos()],
            "issues": [key for key in self._all_issues() if key in unresolved],
        }

    def batch_receipt(self) -> JsonObject:
        """汇总本批实际读取、登记和写入的编号，由终态校验继续核对。"""
        self._check_automation(_BATCH)
        if self._pending:
            raise FinishFailure("本次仍有变更未回读。请按行回读并核对现行正文后再提交。")
        receipt: JsonObject = {
            "fragments": [part.id for document in self._documents.values() for part in self._fragments(document)
                          if _covered(self._read_ranges.get(("raw", document.id), []), part.span)],
            "issues": [issue for issue in sorted(self._registered)],
        }
        if self.context.role == "extractor":
            receipt["pages"] = list(self._staged)
        return receipt

    def _check_scope(self, scope: Scope) -> None:
        roles = _RAW if scope == "raw" else _WIKI
        organizer_raw = (scope == "raw" and self.context.role == "organizer"
                         and self.public_build and self._raw_root is not None)
        if self.context.role not in roles and not organizer_raw:
            raise LookupDenied("scope")

    def _fragments(self, doc: Document) -> tuple[Fragment, ...]:
        """本角色负责交付的片段。跨批查阅不改变这份清单。"""
        if self.context.role not in _BATCH:
            return doc.fragments
        return tuple(part for part in doc.fragments if part.batch_id == self.context.batch_id)

    def _document(self, target: str) -> Document:
        self._check_scope("raw")
        if self.context.role == "baseline" and not _ID.fullmatch(target):
            raise LookupDenied("raw_document")
        _checked_id(target)
        doc = self._documents.get(target)
        if doc is None:
            raise LookupDenied("raw_document")
        if not doc.fragments:
            raise LookupDenied("raw_batch")
        return doc

    def _read(self, root: Path | None, relative: Path, expected: str | None) -> tuple[str, ...]:
        if root is None:
            raise RuntimeFailure("FORBIDDEN")
        return _restricted_read(root, relative, expected)

    def _page(self, target: str) -> PageSnapshot:
        self._check_scope("wiki")
        if self.context.role == "analyst" and not _ID.fullmatch(target):
            raise LookupDenied("page")
        _checked_id(target)
        if target in self._removed:
            raise LookupDenied("page")
        if self._shared is None and target in self._staged:
            return self._staged[target]
        page = self._pages.get(target)
        if page is None:
            raise LookupDenied("page")
        if self.resolver_pages is not None and target in self.resolver_pages:
            return self.resolver_pages[target]
        from .operation_journal import current_action

        action = current_action.get()
        tentative = action.pages.get((page.version_id, target)) if action is not None else None
        if tentative is not None:
            return replace(tentative, evidence=page.evidence)
        return PageSnapshot(page.info, self._read(self._wiki_root, page.path, page.content_digest),
                            page.evidence, page.source_doc_id)

    def _page_infos(self, *, keep_positions: bool = False) -> tuple[PageInfo, ...]:
        infos = {key: page.info for key, page in self._pages.items()}
        if self._shared is None:
            infos.update({key: page.info for key, page in self._staged.items()})
        return tuple(info for key, info in infos.items() if keep_positions or key not in self._removed)

    def _check_write(self, target: str) -> None:
        if self._editor is None:
            raise LookupDenied("edit_target")
        if target in self._removed:
            raise LookupDenied("edit_missing")
        page = self._pages.get(target)
        if page is None:
            if self._shared is None and target in self._staged:
                return
            raise LookupDenied("edit_missing")
        if page.state != "candidate" or self.context.role not in page.writers:
            raise LookupDenied("edit_target")
        if page.source_doc_id is not None:
            self._check_source_page(page.source_doc_id, page.info.source_segment, page.info.category)

    def _check_source_page(self, source: str, segment: int | None, category: str) -> None:
        if segment not in self._source_parts.get(source, ()):
            raise LookupDenied("source_scope")
        # 实体页仍由多批共享。只限制按来源分工的专属页，避免并行覆盖。
        if self.context.role in _BATCH and category in ("metrics", "relations", "open_questions"):
            doc = self._documents.get(source)
            if doc is None or not any(
                (part.segment if part.segment_count > 1 else None) == segment for part in self._fragments(doc)
            ):
                raise LookupDenied("source_scope")

    def _edit_guidance(self, target: str, data: JsonObject) -> None:
        """只为正式构建的工具回执补充操作提示，不执行读取、不变更授权或进度。"""
        if self._shared is None:
            return
        if pending := self._pending.get(target):
            span = pending.span
            # 局部回读和整页合并都只指向下一个缺口，遵守实际行数与字节限制。
            gap = next(_read_gaps({span}, self._pending_reads(target, pending)), None)
            if gap is None:
                return
            lines = pending.lines[gap.start - span.start:gap.end - span.start + 1]
            try:
                segment, _ = next(_read_chunks(gap.start, lines))
            except RuntimeFailure:
                data["next_action"] = "待核对内容有单行超出读取上限，不能按已回读提交。"
                return
            # 下一步操作提示只引用本次工具已知的页号与实际变更区间。
            prefix = "并行编辑改变了待回读内容。" if pending.recheck else ""
            if self.public_build:
                path = f"wiki/{self._pages[target].path.as_posix()}"
                data["next_read"] = {"file_path": path, "view_range": [segment.start, segment.end]}
                data["next_action"] = f"{prefix}请用 read（读取）按 next_read（下一段回读位置）核对改动。"
            else:
                data["next_action"] = (
                    f"{prefix}请用 read_lines（按行读取）核对知识页 {target} 第 {segment.start} 至 {segment.end} 行。"
                    "核对全部改动后可继续编辑或结束。修订号由已读记录核对。"
                )
            return
        page = self._pages[target]
        if page.info.category not in ("entities", "metrics", "relations"):
            return
        try:
            self._check_write(target)
        except LookupDenied:
            # 可读页面仍可能受角色或文件状态保护。
            return
        anchor = "补充事实"
        if BANK_EVAL:
            anchor = "追加条款" if page.info.category == "entities" and page.source_doc_id else "追加事实"
        elif page.info.category == "entities" and page.source_doc_id:
            anchor = "补充事实或在适用时追加条款"
        if page.source_doc_id:
            part = "" if page.info.source_segment is None else f" 第 {page.info.source_segment} 段"
            data["next_action"] = (f"如需{anchor}，可在一次局部编辑中逐行引证。"
                                   f"此页归档于资料 {page.source_doc_id}{part}。优先按实际来源分写，"
                                   "需要在此页补充或核对时引用本次实际读到的依据。")

    def _inquiry_name(self, scope: Scope, target: str) -> str:
        resource = self._pages[target] if scope == "wiki" else self._documents[target]
        return resource.path.as_posix()

    def _catalog_filter(self, pattern: str | None) -> Callable[[str], bool] | None:
        if pattern is None:
            return None
        if self.context.role not in _INQUIRY:
            raise RuntimeFailure("FORBIDDEN")
        from .build_files import _glob_name

        checked = _inquiry_path(pattern)
        return lambda name: _glob_name(name, checked)

    def _list_documents(self, cursor: str | None = None, pattern: str | None = None) -> ToolOutcome:
        matches = self._catalog_filter(pattern)
        key = "docs" if pattern is None else f"docs:{pattern}"
        start = self._cursor_start(key, cursor)
        items: list[Json] = []
        listed: set[str] = set()
        used = 0
        next_cursor = None
        documents = [doc for doc in self._documents.values() if doc.fragments]
        for index, doc in enumerate(documents[start:], start):
            if matches and not matches(self._inquiry_name("raw", doc.id)):
                continue
            fragments: list[Json] = [
                {"fragment_id": part.id, "start": part.span.start, "end": part.span.end,
                 "context": [{"start": auxiliary.start, "end": auxiliary.end} for auxiliary in part.context],
                 **({"source_key": part.source_key(doc.id)} if self._shared is not None else {}),
                 "source_header": part.source_header, "segment": part.segment, "segment_count": part.segment_count}
                for part in doc.fragments
            ]
            item: JsonObject = {"doc_id": doc.id, "fragments": fragments}
            if self.context.role == "baseline":
                item["line_count"] = len(self._read(self._raw_root, doc.path, doc.source_digest))
            size = _serialized_item_bytes(item)
            if len(items) == _PAGE_SIZE or used + size > _CATALOG_ITEMS_BYTES:
                if not items:
                    raise _ReadResultTooLarge()
                next_cursor = self._next_cursor(key, index)
                break
            used += size
            items.append(item)
            listed.add(doc.id)
        progress = (self._inquiry_directory_progress("raw", listed) if self.context.role in _INQUIRY
                    else self._directory_progress("docs", cursor, bool(items)))
        return ToolOutcome({"docs": items, "cursor": next_cursor}, progress)

    def _cursor_start(self, key: str, cursor: str | None) -> int:
        if cursor is None or cursor == "":
            return 0  # 模型首次传空字符串也只能获得第一页，不把它作为有效续页凭据。
        position = self._cursors.get(cursor)
        if position is None:
            raise LookupDenied("cursor_unknown" if self.context.role in _INQUIRY else "cursor")
        if position[0] != key:
            raise LookupDenied("cursor_query" if self.context.role in _INQUIRY else "cursor")
        return position[1]

    def _next_cursor(self, key: str, end: int) -> str:
        boundary = (key, end)
        if boundary not in self._cursor_keys:
            token = uuid4().hex
            self._cursor_keys[boundary] = token
            self._cursors[token] = boundary
        return self._cursor_keys[boundary]

    def _new_continuation(self, cursor: str | None) -> bool:
        if not cursor or cursor in self._read_cursors:
            return False
        self._read_cursors.add(cursor)
        return True

    def _directory_progress(self, key: str, cursor: str | None, nonempty: bool) -> bool:
        if self._shared is not None and not cursor and key not in self._directory_first:
            self._directory_first.add(key)
            return True
        return nonempty and self._new_continuation(cursor)

    def _inquiry_directory_progress(self, scope: Scope, listed: set[str]) -> bool:
        entries = {(scope, target) for target in listed}
        progress = not entries.issubset(self._inquiry_directories)
        self._inquiry_directories.update(entries)
        return progress

    def _search(self, args: schema.Search, checkpoint: Callable[[], None]) -> ToolOutcome:
        self._check_scope(args.scope)
        inquiry = self.context.role in _INQUIRY
        if inquiry and len(args.query.encode("utf-8")) > self.inquiry_read_capacity:
            raise SearchQueryTooLarge()
        query = args.query if inquiry else _normal(args.query)
        if not query.strip() or (not inquiry and len(query) > 256):
            raise RuntimeFailure("INVALID_ARGUMENT")
        if not inquiry and (args.target is not None or args.view != "lines" or args.directory is not None):
            raise RuntimeFailure("FORBIDDEN")
        if args.directory is not None and args.target is not None:
            raise InvalidInquiryPath()
        directory = _inquiry_path(args.directory, directory=True) if args.directory is not None else None
        # 粒度、全版和单文件分别分页。更改粒度不产生一次新的关键词尝试。
        key = f"search:{args.scope}:{args.target or ''}:{args.view}:{directory or ''}:{query}"
        start = self._cursor_start(key, args.cursor)
        matches = _search_matcher(query) if inquiry else lambda line: query in _normal(line)
        positions = self._search_positions(args, matches, checkpoint, directory)
        page_hits = list(islice(positions, start, start + _PAGE_SIZE + 1))
        end = start + _PAGE_SIZE
        cursor = self._next_cursor(key, end) if len(page_hits) > _PAGE_SIZE else None
        page_hits = page_hits[:_PAGE_SIZE]
        self._searched_wiki |= args.scope == "wiki" and args.target is None and directory is None
        locations = {(args.scope, target, number) for target, number, _, _ in page_hits}
        progress = not locations.issubset(self._search_hits)
        self._search_hits.update(locations)
        items: list[Json] = []
        for target, number, line_count, readable in page_hits:
            item: JsonObject = {"target": target, "start": number, "end": number}
            if inquiry or self._shared is not None:
                # 定位元数据只帮助下一次按行读取，不登记为已读或可引用。
                item.update(line_count=line_count, readable_start=readable.start, readable_end=readable.end)
            items.append(item)
        if self._call_id is not None:
            self._lookups[self._call_id] = LookupReceipt(args.scope, query=args.query)
        data: JsonObject = {"hits": items, "cursor": cursor}
        query_key = (args.scope, args.target, directory, _pattern_attempt(query) if inquiry else query)
        new_query = inquiry and not args.cursor and query_key not in self._inquiry_queries
        if new_query:
            self._inquiry_queries.add(query_key)
        if args.view == "files":
            data["view"] = args.view
        return ToolOutcome(data, progress, new_query)

    def _search_positions(
        self, args: schema.Search, matches: Callable[[str], bool], checkpoint: Callable[[], None], directory: str | None,
    ) -> Iterator[tuple[str, int, int, Span]]:
        if args.scope == "raw":
            documents = self._documents.values() if args.target is None else (self._document(args.target),)
            for doc in documents:
                checkpoint()
                if directory is not None and not self._inquiry_name("raw", doc.id).startswith(directory + "/"):
                    continue
                parts = doc.fragments
                if not parts:
                    continue
                lines = self._read(self._raw_root, doc.path, doc.source_digest)
                physical = Span(1, len(lines))
                visible: dict[int, Span] = {}
                for part in parts:
                    if not physical.covers(part.span):
                        raise RuntimeFailure("TOOL_ERROR")
                    for number in range(part.span.start, part.span.end + 1):
                        visible.setdefault(number, part.span)
                for number in sorted(visible):
                    if number % 256 == 0:
                        checkpoint()
                    if matches(lines[number - 1]):
                        yield doc.id, number, physical.end, visible[number]
                        if args.view == "files":
                            break
        else:
            pages = ((self._page(args.target),) if args.target is not None
                     else (self._page(info.id) for info in self._page_infos()
                           if directory is None or self._inquiry_name("wiki", info.id).startswith(directory + "/")))
            for page in pages:
                checkpoint()
                physical = Span(1, len(page.lines))
                for number, line in enumerate(page.lines, 1):
                    if number % 256 == 0:
                        checkpoint()
                    if matches(line):
                        yield page.info.id, number, physical.end, physical
                        if args.view == "files":
                            break

    def _read_lines(
        self, args: schema.ReadLines, *, expected_lines: tuple[str, ...] | None = None,
        max_result_bytes: int | None = None, expose_evidence: bool = True,
    ) -> ToolOutcome:
        self._check_scope(args.scope)
        span = Span(args.start, args.end)
        if args.start < 1 or args.end < args.start:
            raise RuntimeFailure("INVALID_ARGUMENT")
        inquiry = self.context.role in _INQUIRY
        next_start: int | None = None  # 仅当下一行属于已验证的相邻授权时给出。
        if args.scope == "raw":
            doc = self._document(args.target)
            fragments = doc.fragments
            body = [part.span for part in fragments]
            auxiliary = [location for part in fragments for location in part.context]
            if inquiry:
                authorized = [region for region in body + auxiliary if region.start <= span.start <= region.end]
                if not authorized:
                    raise LookupDenied("raw_span")
            elif not _covered(body + auxiliary, span):
                raise LookupDenied("raw_span")
            lines = self._read(self._raw_root, doc.path, doc.source_digest)
            if inquiry:
                if span.start > len(lines):
                    raise RuntimeFailure("TOOL_ERROR")
                span = Span(span.start, min(span.end, len(lines)))
                readable = max(authorized, key=lambda region: (region.end, -region.start))
                if not readable.covers(span):
                    if not _covered(body + auxiliary, span):
                        raise ReadWindowFull("请求行段跨出连续授权范围，尚未读取。请先读取当前授权行段。", {
                            "readable_start": readable.start, "readable_end": readable.end,
                            "start": span.start, "suggested_end": readable.end,
                        })
                    # 整段连续覆盖后，每次仍只交付当前授权片段，下一次重新检查起止行。
                    span = Span(span.start, readable.end)
                    next_start = span.end + 1
            else:
                # 构建的正式读取从单个分片发起，兼容工具仍逐段校验覆盖。
                readable = next((region for region in body + auxiliary if region.covers(span)), span)
            evidence = tuple(item for item in doc.evidence if any(region.covers(item.span) for region in body))
        else:
            page = self._page(args.target)
            lines, evidence = page.lines, page.evidence
            if inquiry and span.start <= len(lines):
                span = Span(span.start, min(span.end, len(lines)))
            body = [span]
            readable = Span(1, len(lines))
        if span.end > len(lines):
            if args.scope == "raw":
                raise RuntimeFailure("TOOL_ERROR")
            raise LineRangeFailure(len(lines))
        limited_end = min(span.end, span.start + _MAX_LINES - 1)
        used = 0
        for number in range(span.start, limited_end + 1):
            used += len(lines[number - 1].encode("utf-8"))
            if used > _MAX_READ_BYTES:
                limited_end = number - 1
                break
        if limited_end < span.end:
            if max_result_bytes is not None:
                raise _ReadResultTooLarge()
            message = ("单行正文超过读取容量，无法按行拆读。" if limited_end < span.start
                       else "本次读取的行数或正文过大，尚未读取。请缩小起止行后重读。")
            retry: JsonObject = {"readable_start": readable.start, "readable_end": readable.end,
                                 "start": span.start, "suggested_end": limited_end if limited_end >= span.start else None}
            raise ReadWindowFull(message, retry)
        selected = lines[span.start - 1:span.end]
        if expected_lines is not None and selected != expected_lines:
            raise RuntimeFailure("INVALID_RESULT")
        resource = (args.scope, args.target)
        previous = self._read_ranges.get(resource, [])
        newly_read = not _covered(previous, span)
        current = [*previous, span] if newly_read else previous
        exposed = self._exposed_ranges.get(resource, [])
        newly_exposed = expose_evidence and not _covered(exposed, span)
        visible: list[Evidence] = []
        if expose_evidence:
            if newly_exposed:
                exposed = [*exposed, span]
            visible = [item for item in evidence if item.span.start <= span.end and span.start <= item.span.end
                       and _covered(exposed, item.span)]
        data: JsonObject = {
            "lines": list(selected), "start": span.start, "end": span.end,
            "citations": [item.id for item in visible],
            "evidence": [{"citation_id": item.id, "start": item.span.start, "end": item.span.end} for item in visible],
        }
        if self._shared is not None:
            # 显示行号和对应引证，减少逐行计数和跨数组错配。原文与知识快照保持原样。
            data.pop("evidence")
            data["citations"] = list(dict.fromkeys(item.id for item in visible))
            numbered: list[Json] = []
            for row, line in enumerate(selected, span.start):
                proof = ""
                if args.scope == "raw":
                    proof = "".join(f"[{item.id}]" for item in visible if item.span.start <= row <= item.span.end)
                numbered.append(f"{row}{proof}│{line}")
            data["lines"] = numbered
            if args.scope == "wiki":
                data["revision"] = self._pages[args.target].revision
        if inquiry:
            data["line_count"] = len(lines)
            if next_start is not None:
                data.update(requested_end=args.end, truncation_reason="fragment_end", next_start=next_start)
            elif span.end < args.end:
                data.update(requested_end=args.end, truncation_reason="file_end")
        # 先核实消息能完整交付，再登记读取、解疑回执和可用证据。给回读提示、来源和回执号留出空间。
        size = _serialized_item_bytes(data) if self._read_room is not None or max_result_bytes is not None else 0
        if self._read_room is not None and size > self._read_room:
            single_large_line = inquiry and span.start == span.end and size > self.inquiry_read_capacity
            detail = "单行回填超过一轮可读容量，无法按行拆读。" if single_large_line else None
            suggested = None if single_large_line else span.start + (span.end - span.start) // 2
            raise ReadWindowFull(detail, {"readable_start": readable.start, "readable_end": readable.end,
                                          "start": span.start, "suggested_end": suggested})
        if max_result_bytes is not None and size > max_result_bytes:
            raise _ReadResultTooLarge()

        if newly_read:
            self._read_ranges[resource] = current
            self._reads.extend(ReadRecord(args.scope, args.target, Span(max(region.start, span.start), min(region.end, span.end)))
                               for region in body if region.start <= span.end and span.start <= region.end)
        if expose_evidence:
            self._exposed_ranges[resource] = exposed
            self._visible.update(item.id for item in visible)
            if self._call_id is not None:
                receipt = LookupReceipt(
                    args.scope, target=args.target, span=span, citations=frozenset(item.id for item in visible), lines=selected,
                    revision=self._pages[args.target].revision if args.scope == "wiki" else None,
                )
                if self.public_build and self.context.role in ("resolver", "analyzer", "organizer"):
                    from .resolution_receipts import anchor_read

                    receipt = anchor_read(receipt, lines, evidence)
                self._lookups[self._call_id] = receipt
            if args.scope == "wiki" and self._shared is not None:
                self._loaded[args.target] = page
                authorized_page = self._pages[args.target]
                self._read_revisions[args.target] = authorized_page.revision
                at_revision = self._revision_reads.setdefault(args.target, [])
                if not _covered(at_revision, span):
                    at_revision.append(span)
                    newly_read = True
                self._shared.observe(authorized_page, span, selected, self._call_id)
                from .operation_journal import current_action

                action = current_action.get()
                if action is not None and authorized_page.content_digest is not None:
                    action.note_read(page, authorized_page.revision, authorized_page.content_digest, span)
        pending = self._pending.get(args.target) if args.scope == "wiki" else None
        if pending is not None and _covered(self._pending_reads(args.target, pending), pending.span):
            if lines[pending.span.start - 1:pending.span.end] != pending.lines:
                raise RuntimeFailure("INVALID_RESULT")
            del self._pending[args.target]
        return ToolOutcome(data, newly_read or newly_exposed)

    def _list_pages(self, args: schema.ListPages) -> ToolOutcome:
        self._check_scope("wiki")
        if args.category is not None and not re.fullmatch(r"[\w-]{1,128}", args.category):
            raise RuntimeFailure("INVALID_ARGUMENT")
        # 合并时保留原目录下标，只跳过已删除项。统计长度不授予正文引用权限。
        matches = self._catalog_filter(args.pattern)
        key = f"pages:{args.category or ''}" + (f":{args.pattern}" if args.pattern is not None else "")
        start = self._cursor_start(key, args.cursor)
        items: list[Json] = []
        listed: set[str] = set()
        used = 0
        cursor = None
        for index, info in enumerate(self._page_infos(keep_positions=True)):
            if index < start or info.id in self._removed or (args.category is not None and args.category != info.category):
                continue
            if matches and not matches(self._inquiry_name("wiki", info.id)):
                continue
            if len(items) == _PAGE_SIZE:
                cursor = self._next_cursor(key, index)
                break
            item = _page_summary(self._page(info.id))
            if self.context.role in _INQUIRY and info.description:
                with_description = {**item, "description": info.description}
                if _serialized_item_bytes(with_description) <= _CATALOG_ITEMS_BYTES:
                    item = with_description
            size = _serialized_item_bytes(item)
            if items and used + size > _CATALOG_ITEMS_BYTES:
                cursor = self._next_cursor(key, index)
                break
            used += size
            items.append(item)
            listed.add(info.id)
        self._searched_wiki |= args.category is None and matches is None and cursor is None
        self._catalog_seen |= args.category is None and matches is None and cursor is None
        if self.context.role in _INQUIRY:
            return ToolOutcome({"pages": items, "cursor": cursor}, self._inquiry_directory_progress("wiki", listed))
        catalog: JsonObject = {"pages": items, "cursor": cursor}
        if self._shared is not None:
            catalog["next_action"] = (
                "请逐字复制 page_id（候选页编号）读取。末行不得超过该页的 line_count（实际总行数）。"
                if items else
                "本次筛选没有页面。请用 category（分类）为 null（不带引号的空值）列完整目录，"
                "按目录中实际返回的分类筛选。目录和搜索均找不到的页面不要猜测编号。"
            )
        return ToolOutcome(catalog, self._directory_progress(key, args.cursor, bool(items)))

    def _exposed_evidence(self) -> set[str]:
        """只取当前版本、当前角色实际见过且阅读区间仍有效的引证。"""
        raw = {item.id for doc in self._documents.values() for item in doc.evidence
               if _covered(self._exposed_ranges.get(("raw", doc.id), ()), item.span)}
        wiki = {item.id for key, page in self._pages.items() for item in page.evidence
                if key not in self._removed and _covered(self._exposed_ranges.get(("wiki", key), ()), item.span)}
        return raw | wiki

    def _draft_evidence(self, editing: str | None = None) -> set[str]:
        """来自已交付的证据。普通修订可沿用自己已查读、仍保留在本页的引证。"""
        delivered = self._visible if self._sent_evidence is None else self._sent_evidence
        allowed = self._exposed_evidence()
        if self.public_build and editing is not None and editing in self._pages:
            revision, known = self._authored.get(editing, (-1, ()))
            if revision == self._pages[editing].revision:
                allowed.update(item.id for item in self._written_evidence.get(editing, ()) if _covered(known, item.span))
        return allowed.intersection(delivered, self._visible)

    def _known_evidence(self, citations: Sequence[str], *, editing: str | None = None) -> None:
        if len(set(citations)) != len(citations):
            raise RuntimeFailure("INVALID_ARGUMENT")
        if self._sent_evidence is not None and (set(citations) & self._visible) - self._sent_evidence:
            from .markdown_edit import PageTextError
            raise PageTextError("本次响应还未收到对应证据的查读结果。请先核对回执，再依据已读正文提交。")
        if self._shared is not None and citations and set(citations) - self._draft_evidence(editing):
            raise LookupDenied("edit_evidence")
        if not set(citations).issubset(self._visible):
            raise LookupDenied("edit_evidence")

    def _compose(self, page: PageSnapshot, change: PageChange, allowed: set[str]) -> tuple[PageSnapshot, Span]:
        if (page.info.id != change.page_id or not 1 <= change.start <= change.stop <= len(page.lines) + 1
                or any("\n" in line or "\r" in line for line in change.lines)):
            raise RuntimeFailure("INVALID_RESULT")
        changed = Span(change.start, change.start + len(change.lines) - 1)
        lines = (*page.lines[:change.start - 1], *change.lines, *page.lines[change.stop - 1:])
        if not any(line.strip() for line in lines):
            raise RuntimeFailure("INVALID_RESULT")
        if sum(len(line.encode("utf-8")) + 1 for line in lines) > _MAX_FILE_BYTES:
            raise RuntimeFailure("BUDGET_EXHAUSTED")
        if any(item.id not in allowed or not Span(1, len(change.lines)).covers(item.span) for item in change.evidence):
            raise RuntimeFailure("INVALID_RESULT")
        difference = len(change.lines) - (change.stop - change.start)
        evidence: list[Evidence] = []
        for item in page.evidence:
            if item.span.end < change.start:
                evidence.append(item)
            elif item.span.start >= change.stop:
                evidence.append(Evidence(item.id, Span(item.span.start + difference, item.span.end + difference)))
            elif not (change.start <= item.span.start and item.span.end < change.stop):
                raise RuntimeFailure("INVALID_RESULT")
        evidence.extend(Evidence(item.id, Span(item.span.start + change.start - 1, item.span.end + change.start - 1))
                        for item in change.evidence)
        # 局部更新较早的行时仍按正文顺序回查，同一行保持实际引用先后。
        evidence.sort(key=lambda item: (item.span.start, item.span.end))
        return replace(page, lines=lines, evidence=tuple(evidence), inherited_bytes=None), changed

    def _stage(
        self, page: PageSnapshot, span: Span, change: PageChange, *, edits: tuple[PageChange, ...] = (),
    ) -> None:
        page_id = page.info.id
        self._staged[page_id] = page
        self._loaded[page_id] = page
        if not self.public_build:
            self._pending[page_id] = _PendingWrite(span, page.lines[span.start - 1:span.end], recheck=not change.lines)
            self._shift_evidence(change, span)
            return
        # 同一提交可能只改动互不相邻的几行，中间未读的文字不能一并授权或登记为自写。
        previous = self._pages.get(page_id)
        known = list(self._edit_access(page_id)) if previous else []
        for edit in edits or (change,):
            known = _retained(known, edit)
            if edit.lines:
                known.append(Span(edit.start, edit.start + len(edit.lines) - 1))
            self._shift_evidence(edit, span)
        # 提交和刷新之间没有异步切换，绑定实际提交的版本，后续其他会话改动会使此权限失效。
        self._refresh()
        self._authored[page_id] = (self._pages[page_id].revision, tuple(dict.fromkeys(known)))

    def _shift_evidence(self, change: PageChange, span: Span) -> None:
        page_id = change.page_id
        difference = change.start + len(change.lines) - change.stop
        resource: tuple[Scope, str] = ("wiki", page_id)
        for ranges in (self._read_ranges, self._exposed_ranges):
            ranges[resource] = _retained(ranges.get(resource, ()), change)
        retained_evidence: set[Evidence] = set()
        for item in self._written_evidence.get(page_id, set()):
            if item.span.end < change.start:
                retained_evidence.add(item)
            elif item.span.start >= change.stop:
                retained_evidence.add(Evidence(item.id, Span(item.span.start + difference, item.span.end + difference)))
        retained_evidence.update(
            Evidence(item.id, Span(item.span.start + change.start - 1, item.span.end + change.start - 1))
            for item in change.evidence
        )
        self._written_evidence[page_id] = retained_evidence
        for key, (owner, fact) in tuple(self._facts.items()):
            if owner != page_id or fact.end < change.start:
                continue
            if fact.start >= change.stop:
                self._facts[key] = (owner, Span(fact.start + difference, fact.end + difference))
            else:
                del self._facts[key]
        if change.fact_target is not None:
            self._facts[change.fact_target] = (page_id, span)

    def _write_text(
        self, args: schema.WritePage | schema.EditText, checkpoint: Callable[[], None],
        *, entity_type: str | None = None,
    ) -> ToolOutcome:
        """将一组逐行引证的知识作为一次局部改动，只修改当前授权行段。"""
        from .knowledge_editor import KnowledgeEditor, frontmatter_end
        from .markdown_edit import PageTextError, append_identity, new_info, source_of
        from .operation_journal import current_action

        if not isinstance(self._editor, KnowledgeEditor) or self._shared is None:
            raise RuntimeFailure("FORBIDDEN")
        editor = self._editor
        catalog = self._page_infos()
        editor.set_pages(catalog)
        if isinstance(args, schema.WritePage):
            if not self.public_build and not self._searched_wiki:
                raise PageTextError("先查候选目录或搜索已有名称与别名，再决定新建还是追加。")
            category, source, segment = source_of(args.page_id)
            if args.page_id in self._removed:
                raise PageTextError("该入口已重定向，需复查保留的页面。")
            if source is not None:
                self._check_source_page(source, segment, category)
            info, fresh = new_info(args, catalog, category, segment)
            if not fresh:
                # 并行批次先建好页面时返回已有入口，不吞掉原提案，也不将它视为已写。
                other = self._page(info.id)
                return ToolOutcome({"page_id": info.id, "existing": True, "line_count": len(other.lines),
                                    "next_action": "已有候选页，本次未写入。先读候选再核对身份。同一主体局部编辑；同名异主体用独立页名新建，保留消歧依据。"})
            if entity_type is not None:
                info = replace(info, entity_type=entity_type)
            page = PageSnapshot(info, (), (), source)
            change = editor.write_text(info, source, args, self._draft_evidence())
        else:
            key = args.page_id
            self._check_write(key)
            if pending := self._pending.get(key):
                raise PendingReadback(pending.span.start, pending.span.end, recheck=pending.recheck)
            page = self._page(key)
            header_end = frontmatter_end(page.lines)
            read_here = self._edit_access(key)
            if not read_here:
                raise StaleRevision()
            try:
                change = editor.edit_text(page, args, self.context.role, self._draft_evidence(key), read_here)
            except PageTextError as failure:
                # 只细化原编辑器已拒绝的边界原因。内部维护区、证据和正文错误仍由原编辑器反馈。
                start, end = args.start, args.end
                if start is None and end is None:
                    raise
                if start is None or end is None:
                    detail = "只提供了一个行号。追加时省略两个行号；替换时同时填写起行和末行。"
                elif start > end:
                    detail = "替换范围的起行晚于末行。请按正文顺序填写起止行；替换单行时填写同一行号。"
                elif start <= header_end:
                    detail = "替换范围触及页首。请使用正式文件编辑工具修订页首，或选取已读正文。"
                elif end > len(page.lines):
                    detail = "替换范围超出当前页末行。请重新核对真实正文行号；若需追加，省略两个行号。"
                else:
                    raise
                failure.detail = detail
                setattr(failure, "edit_range_feedback", EditRangeFeedback(header_end, len(page.lines)))
                raise
            # 完整重发已存在的内容时，追加也可能定位到当前页的旧行。
            if change.start < change.stop and not _covered(
                read_here, Span(change.start, change.stop - 1),
            ):
                raise PageTextError("局部替换必须先实际读到要修改的全部旧行，确认行号后再编辑。")
        citations = {item.id for item in change.evidence}
        if not citations.issubset(self._visible):
            # 对拼写错误与从未读到的编号给相同提示，不回显、不透露它是否存在。
            raise PageTextError("正文含本次未读到的证据编号。请核对实际读取回执，逐行更正引证。")
        self._known_evidence(tuple(citations), editing=change.page_id)
        action = current_action.get()
        if (action is not None and isinstance(args, schema.EditText) and args.start is None and args.end is None
                and change.lines and page.lines):
            business_key, value, present = append_identity(page, change)
            if not action.remember(business_key, value, present=present):
                return ToolOutcome({"page_id": page.info.id, "revision": self._pages[page.info.id].revision})
        return self._save_change(page, change, citations, checkpoint)

    def _rename(self, args: schema.RenamePage, checkpoint: Callable[[], None]) -> ToolOutcome:
        """只在整理独占期重命名主体，并同时重定向各页入链。旧入口在整理完成后统一收回。"""
        from .knowledge_editor import KnowledgeEditor, redirect_name, references
        from .markdown_edit import PageTextError, rename_text

        if self.context.role != "organizer" or self._shared is None or not isinstance(self._editor, KnowledgeEditor):
            raise RuntimeFailure("FORBIDDEN")
        old, new = args.page_id, args.new_id
        self._check_write(old)
        original = self._page(old)
        if not _covered(self._editable_read(old), Span(1, len(original.lines))):
            raise PageTextError("请先完整读取要重命名的主体页。")
        if new != old and (new in self._pages or new in self._removed):
            raise PageTextError("新名称已被占用。请核对身份，同一主体用合并工具。")
        renamed = rename_text(original, new, args.title)
        if new != old and renamed.info.file_name is not None:
            renamed = replace(renamed, info=replace(renamed.info, file_name=None))
        changes: list[tuple[PageSnapshot, PageChange]] = []
        for info in self._page_infos():
            if info.category in ("schema", "open_questions"):
                continue
            before = self._page(info.id)
            target = renamed if info.id == old else before
            lines = tuple(redirect_name(line, old, new) for line in target.lines)
            if info.id != old and lines == before.lines:
                continue
            self._check_write(info.id)
            if pending := self._pending.get(info.id):
                raise PendingReadback(pending.span.start, pending.span.end, recheck=pending.recheck)
            after = replace(target, lines=lines, evidence=references(lines), inherited_bytes=None,
                            renamed_from=old if info.id == old and old != new else target.renamed_from)
            if after == before:
                continue
            stop = 1 if info.id == old and new != old else len(before.lines) + 1
            changes.append((after, PageChange(after.info.id, 1, stop, lines, after.evidence)))
        if not changes:
            return ToolOutcome({"page_id": old, "changes": []})
        checkpoint()
        self._shared.commit(tuple(item for item, _ in changes), (), (), "重命名与重定向", self._call_id)
        if old != new:
            self._editor.merged_into[old] = new
            self._removed.add(old)
            self._staged.pop(old, None)
        for item, change in changes:
            self._stage(item, Span(1, len(item.lines)), change)
        self._refresh()
        return ToolOutcome({
            "page_id": new, "changes": [{"page_id": item.info.id, "start": 1, "end": len(item.lines)}
                                        for item, _ in changes],
        }, True)

    def _edit(self, args: schema.EditPage, checkpoint: Callable[[], None]) -> ToolOutcome:
        if self._editor is None:
            raise RuntimeFailure("FORBIDDEN")
        if not args.anchor.strip() or not args.content.strip() or not args.reason.strip():
            raise RuntimeFailure("INVALID_ARGUMENT")
        self._known_evidence(args.citations)
        source: str | None = None
        if args.page_id is None:
            if args.revision is not None:
                raise RuntimeFailure("INVALID_ARGUMENT")
            if not self._searched_wiki or self.context.role == "organizer":
                raise LookupDenied("create_scope")
            # 仅缩短共享构建中新建实体的候选编号。仍须完整匹配，创建时检查本版冲突。
            page_id = "p" + uuid4().hex[:12] if self._shared is not None else uuid4().hex
            plan = self._editor.create(page_id, args, self._page_infos())
            if isinstance(plan, PageInfo):
                if plan.id not in {info.id for info in self._page_infos()}:
                    raise RuntimeFailure("INVALID_RESULT")
                return ToolOutcome({"page_id": plan.id, "existing": True})
            page_id = plan.info.id
            if not _ID.fullmatch(page_id) or page_id in {info.id for info in self._page_infos()}:
                raise RuntimeFailure("INVALID_RESULT")
            if plan.source_doc_id is not None:
                self._check_source_page(plan.source_doc_id, plan.info.source_segment, plan.info.category)
            source = plan.source_doc_id
            page, change = PageSnapshot(plan.info, (), (), source), plan.change
        else:
            page_id = args.page_id
            self._check_write(page_id)
            if pending := self._pending.get(page_id):
                raise PendingReadback(pending.span.start, pending.span.end, recheck=pending.recheck)
            page = self._page(page_id)
            if self._shared is not None:
                revision = self._pages[page_id].revision
                if args.revision != revision or self._read_revisions.get(page_id) != revision:
                    raise StaleRevision()
                refresh = getattr(self._editor, "set_pages", None)
                if refresh is not None:
                    refresh(self._page_infos())
            change = self._editor.edit(page, args, self.context.role)
            if self._shared is not None and change.stop > change.start and not _covered(
                self._read_ranges.get(("wiki", page_id), []), Span(change.start, change.stop - 1),
            ):
                raise RuntimeFailure("INVALID_ARGUMENT")
        if (set(args.citations) != {item.id for item in change.evidence}
                or (change.fact_target is not None and (not change.evidence or not change.fact_target.strip()))):
            raise RuntimeFailure("INVALID_RESULT")
        return self._save_change(page, change, set(args.citations), checkpoint)

    def _save_change(self, page: PageSnapshot, change: PageChange, citations: set[str],
                     checkpoint: Callable[[], None]) -> ToolOutcome:
        page_id = page.info.id
        updated, affected = self._compose(page, change, citations)
        if self.public_build and page.lines:
            from .knowledge_editor import frontmatter_end
            from .markdown_edit import page_title

            old_title = page_title(page.lines[frontmatter_end(page.lines):], page_id)
            new_title = page_title(updated.lines[frontmatter_end(updated.lines):], page_id)
            if old_title != new_title:
                updated = replace(updated, info=replace(updated.info, title=new_title))
        if affected.start > affected.end:
            row = min(affected.start, len(updated.lines))
            affected = Span(row, row)
        progress = page != updated
        data: JsonObject = {"page_id": page_id, "start": affected.start, "end": affected.end}
        if progress:
            checkpoint()
            if self._shared is not None:
                self._shared.commit((updated,), (), (), "局部编辑", self._call_id)
            self._stage(updated, affected, change)
            if change.fact_target is not None:
                data["fact_target"] = change.fact_target  # 已校验的本次写入事实定位，供解疑回链
        if self._shared is not None:
            if not self.public_build or not progress:
                self._refresh()
            data["revision"] = self._pages[page_id].revision
            if progress:
                self._edit_guidance(page_id, data)
        return ToolOutcome(data, progress)

    def _merge(self, args: schema.MergeEntity, checkpoint: Callable[[], None]) -> ToolOutcome:
        if self._editor is None or args.survivor == args.duplicate or not args.basis.strip():
            raise RuntimeFailure("INVALID_ARGUMENT")
        for key in (args.survivor, args.duplicate):
            self._check_write(key)
            if key in self._pending:
                raise RuntimeFailure("INVALID_RESULT")
        survivor, duplicate = self._page(args.survivor), self._page(args.duplicate)
        if self._shared is not None and any(not _covered(self._editable_read(page.info.id), Span(1, len(page.lines)))
                                            for page in (survivor, duplicate)):
            raise RuntimeFailure("INVALID_ARGUMENT")
        plan = self._editor.merge(survivor, duplicate, args.basis, self._page_infos(), self._page)
        changes: dict[str, tuple[PageSnapshot, Span, PageChange]] = {}
        existing_evidence = {item.id for page in (survivor, duplicate) for item in page.evidence}
        for change in plan.changes:
            key = change.page_id
            self._check_write(key)
            if key == args.duplicate or key in self._pending or key in changes:
                raise RuntimeFailure("INVALID_RESULT")
            before = self._page(key)
            after, affected = self._compose(before, change, self._visible | existing_evidence | {item.id for item in before.evidence})
            required = existing_evidence if key == args.survivor else {item.id for item in before.evidence}
            if not required.issubset({item.id for item in after.evidence}):
                raise RuntimeFailure("INVALID_RESULT")
            changes[key] = (after, affected, change)
        if args.survivor not in changes or set(plan.redirects) != set(changes) - {args.survivor}:
            raise RuntimeFailure("INVALID_RESULT")
        page, span, target = changes[args.survivor]
        aliases = tuple(dict.fromkeys((*page.info.aliases, duplicate.info.title, *duplicate.info.aliases)))
        info = replace(page.info, aliases=aliases)
        if self._shared is not None:
            # 读回的页首要与合并后的目录、最终导出的别名一致。
            from .knowledge_editor import header
            lines = (*header(info), *page.lines[len(header(page.info)):])
            page, target = replace(page, lines=lines), replace(target, lines=lines)
        changes[args.survivor] = (replace(page, info=info), span, target)
        checkpoint()
        if self._shared is not None:
            self._shared.commit(tuple(page for page, _, _ in changes.values()), (), (),
                                "合并身份", self._call_id)
        for page, span, change in changes.values():
            self._stage(page, span, change)
        self._removed.add(args.duplicate)
        self._staged.pop(args.duplicate, None)
        self._facts = {key: item for key, item in self._facts.items() if item[0] != args.duplicate}
        return ToolOutcome({
            "redirects": list(plan.redirects), "alias_conflicts": list(plan.alias_conflicts),
            "changes": [{"page_id": key, "start": affected.start, "end": affected.end}
                        for key, (_, affected, _) in changes.items()],
        }, True)

    def _all_issues(self) -> dict[str, Issue]:
        return {**self._base_issues, **self._changed_issues}

    def _unresolved(self) -> set[str]:
        issues = self._all_issues()
        challenged = {issue.related_issue for issue in issues.values() if issue.related_issue is not None}
        return {issue.id for issue in issues.values() if issue.outcome != "resolved" or issue.id in challenged}

    def _list_issues(self, args: schema.ListIssues) -> ToolOutcome:
        start = self._cursor_start("issues", args.cursor)
        items: list[Json] = []
        used = 0
        cursor = None
        established = self._all_issues()
        relations = {issue.related_issue for issue in established.values() if issue.related_issue is not None}
        for index, issue in enumerate(established.values()):
            if index < start:
                continue
            item = issue.payload()
            if issue.id in relations:
                item.update(outcome="still_open", historical_outcome=issue.outcome,
                            historical_reason=issue.reason, reason="原结论已被质疑")
            size = _serialized_item_bytes(item)
            complete = size <= _CATALOG_ITEMS_BYTES
            if not complete:
                from .build_files import _questions

                path, row = next((path, row) for path, entries in _questions(self).items()
                                 for row, entry in enumerate(entries, 1) if issue.id == entry.id)
                item = {"issue_id": issue.id, "outcome": issue.outcome, "file_path": path,
                        "view_range": [row, row], "question_offset": 0}
                size = _serialized_item_bytes(item)
            if len(items) == _PAGE_SIZE or used + size > _CATALOG_ITEMS_BYTES:
                if not items:
                    raise RuntimeFailure("BUDGET_EXHAUSTED")
                cursor = self._next_cursor("issues", index)
                break
            used += size
            items.append(item)
            if not complete:
                continue
            self._acknowledged_issues.add(issue.id)
            self._viewed_issues[issue.id] = issue
            if self._shared is not None:
                self._shared.observe_issue(issue, self._call_id)
                for related in established.values():
                    if related.related_issue == issue.id:
                        self._shared.observe_issue(related, self._call_id)
        self._issues_seen |= cursor is None
        return ToolOutcome({"issues": items, "cursor": cursor}, self._directory_progress("issues", args.cursor, bool(items)))

    def _register(self, args: schema.RegisterIssue, checkpoint: Callable[[], None]) -> ToolOutcome:
        return self._register_batch((args,), checkpoint)[0]

    def _register_batch(
        self, commands: Sequence[schema.RegisterIssue], checkpoint: Callable[[], None], *, from_draft: bool = False,
    ) -> list[ToolOutcome]:
        role = self.context.role
        if role not in ("extractor", "analyzer"):
            raise RuntimeFailure("FORBIDDEN")
        fragments = {part.id: (doc, part) for doc in self._documents.values() for part in self._fragments(doc)}
        all_issues = self._all_issues()
        updates: dict[str, Issue] = {}
        outcomes = []
        for args in commands:
            _checked_id(args.fragment_id)
            if not from_draft:
                self._known_evidence(args.citations)
            if not args.question.strip():
                raise RuntimeFailure("INVALID_ARGUMENT")
            if args.fragment_id not in fragments:
                raise LookupDenied("fragment")
            doc, part = fragments[args.fragment_id]
            if from_draft:
                # 草稿只登记原题，正式证据和处置必须由查证流程产生。
                if args.citations or args.needed or args.related_issue is not None:
                    raise RuntimeFailure("INVALID_ARGUMENT")
            elif self.public_build:
                local = {item.id for item in doc.evidence if part.span.covers(item.span)}
                if set(args.citations) - local:
                    raise LookupDenied("edit_evidence")
            issue, outcome = self._issue_registration(args, doc, part, role, all_issues, from_draft=from_draft)
            if outcome.progress:
                all_issues[issue.id] = updates[issue.id] = issue
            outcomes.append(outcome)
        if updates:
            checkpoint()
            if self._shared is not None and not from_draft:
                self._shared.commit((), (), tuple(updates.values()), "登记疑问", self._call_id)
            self._changed_issues.update(updates)
        self._registered.update(str(item.data["issue_id"]) for item in outcomes)
        return outcomes

    def _issue_registration(
        self, args: schema.RegisterIssue, doc: Document, part: Fragment, role: Literal["extractor", "analyzer"],
        all_issues: dict[str, Issue], *, from_draft: bool,
    ) -> tuple[Issue, ToolOutcome]:
        question_key = " ".join(args.question.split())
        related = args.related_issue
        if related is not None:
            prior = all_issues.get(related)
            target = prior.target.partition("#")[0] if prior is not None and prior.target is not None else None
            if (role != "analyzer" or prior is None or prior.outcome != "resolved" or not prior.target
                    or related not in self._acknowledged_issues or not args.citations
                    or (self._sent_issues is not None and related not in self._sent_issues)
                    or target is None or target in self._pending or not self._editable_read(target)):
                raise RuntimeFailure("INVALID_ARGUMENT")
            local_evidence = {item.id for item in doc.evidence if part.span.covers(item.span)}
            if not local_evidence.intersection(args.citations):
                raise RuntimeFailure("INVALID_ARGUMENT")
        prior = next((issue for issue in all_issues.values() if issue.fragment_id == part.id
                      and " ".join(issue.question.split()) == question_key and issue.related_issue == related), None)
        if prior is None:
            issue = Issue(uuid4().hex, self.context.version_id, part.id, doc.id, part.batch_id, role,
                          args.question if from_draft else question_key, tuple(args.citations), args.needed.strip(),
                          related_issue=related)
        elif self.public_build and prior.stage != role:
            # 核查重复发现沿用原编号。新增依据保留在本次草稿和登记档案，不覆盖冻结处置。
            issue = prior
        else:
            issue = merge_issue_discovery(prior, args)
        return issue, ToolOutcome({"issue_id": issue.id, "registered": prior is None,
                                   "updated": prior is not None and issue != prior}, issue != prior)

    def _relink(self, args: schema.RelinkIssue, checkpoint: Callable[[], None]) -> ToolOutcome:
        """模型重选原结论的当前依据。不能重开已受质疑项或替换原处置。"""
        prior = self._base_issues.get(args.issue_id)
        if prior is not None and self.context.role == "analyzer" and prior.batch_id != self.context.batch_id:
            raise LookupDenied("issue")
        if (self._shared is None or prior is None or self._viewed_issues.get(args.issue_id) != prior
                or (self._sent_issues is not None and prior.id not in self._sent_issues)
                or prior.id in self._unresolved() or args.target in self._removed or args.target in self._pending):
            raise RuntimeFailure("INVALID_ARGUMENT")
        page = self._page(args.target)
        if page.info.category not in ("entities", "metrics", "relations"):
            raise ResolutionFailure("target_category")
        self._known_evidence(args.citations)
        rows, cited = set(args.rows), set(args.citations)
        recent = self._sent_lookups
        lookups = tuple(receipt for call_id, receipt in self._lookups.items()
                        if receipt.scope == "wiki" and receipt.target == args.target and receipt.span is not None
                        and (recent is None or call_id in recent))
        if self.public_build and lookups:
            from .resolution_receipts import answer_rows

            located = answer_rows(lookups, page.lines, page.evidence, self._pages[args.target].revision, cited, args.rows)
        else:
            located = tuple(args.rows)
        selected = [item for item in page.evidence if item.span.start in rows and item.id in cited
                    and _covered(self._editable_read(args.target), item.span)]
        if not (self.public_build and lookups) and (rows != {item.span.start for item in selected}
                or cited != {item.id for item in selected} or len(rows) != len(args.rows) or not selected):
            raise ResolutionFailure("choose_rows")
        updated = replace(prior, target=args.target, resolution_facts=tuple(page.lines[i - 1] for i in located),
                          linked_citations=tuple(args.citations))
        from .operation_journal import current_action

        if (action := current_action.get()) is not None:
            current = (prior.target, prior.resolution_facts, sorted(prior.linked_citations))
            following = (updated.target, updated.resolution_facts, sorted(updated.linked_citations))
            if not action.remember(("疑问回链", prior.id), following, current=current, present=current == following):
                return ToolOutcome(updated.payload())
        if updated != prior:
            checkpoint()
            self._shared.commit((), (), (updated,), "更新疑问回链", self._call_id)
            self._refresh()
            self._viewed_issues[prior.id] = updated
        data = updated.payload()
        if tuple(args.rows) != located:
            data["定位行"] = list(located)
        return ToolOutcome(data, updated != prior)

    def _resolve(self, args: schema.ResolveIssue, checkpoint: Callable[[], None], *, file_edit: bool = False) -> ToolOutcome:
        prior = self._all_issues().get(args.issue_id)
        if args.issue_id not in self._selected_issues or prior is None:
            raise LookupDenied("issue")
        if self.public_build and prior.outcome != "still_open" and args.outcome == "still_open":
            raise ResolutionFailure("prior_verdict")
        if not args.reason.strip() or (args.outcome == "resolved") != (args.target is not None):
            raise RuntimeFailure("INVALID_ARGUMENT")
        facts: tuple[str, ...] = ()
        rows: tuple[int, ...] = ()
        positions: str | None = None
        if self._shared is not None:
            read_scope_ok = (args.issue_id in self._acknowledged_issues
                             and (self._sent_issues is None or args.issue_id in self._sent_issues)
                             if self.public_build else self._issues_seen and self._acknowledged_issues == self._selected_issues
                             and (self._sent_issues is None or self._sent_issues == self._selected_issues))
            if not read_scope_ok:
                raise RuntimeFailure("INVALID_ARGUMENT")
            positions, facts, rows = self._resolution_locations(args, current_revision=file_edit)
        elif args.target is not None:
            fact = self._facts.get(args.target)
            if fact is None or not _covered(self._read_ranges.get(("wiki", fact[0]), []), fact[1]):
                raise RuntimeFailure("INVALID_RESULT")
        update = replace(prior, outcome=args.outcome, target=args.target, reason=args.reason, resolution_trace=positions,
                         resolution_citations=tuple(args.citations), resolution_needed=args.needed, resolution_facts=facts,
                         resolution_calls=tuple(args.calls) if self.public_build else ())
        from .operation_journal import current_action, resolution_value

        if (action := current_action.get()) is not None:
            current, following = resolution_value(prior), resolution_value(update)
            if not action.remember(("解疑处置", prior.id), following, current=current, present=current == following):
                self._selected_now.add(args.issue_id)
                return ToolOutcome(prior.payload())
        if update != prior:
            checkpoint()
            if file_edit:
                if self.submit_resolution is None:
                    raise RuntimeFailure("FORBIDDEN")
                from .archive import current_request

                request = current_request.get()
                proofs: list[JsonObject] = []
                for call_id in args.calls:
                    receipt = self._lookups[call_id]
                    proof: JsonObject = {"call_id": call_id, "scope": receipt.scope, "target": receipt.target,
                                         "revision": receipt.revision, "start": receipt.span.start if receipt.span else None,
                                         "end": receipt.span.end if receipt.span else None,
                                         "citations": [*sorted(receipt.citations.intersection(args.citations))], "format": 2,
                                         "used_round": request.round if request is not None else None}
                    if receipt.query is not None:
                        proof.update(query=receipt.query, offset=receipt.offset, next_offset=receipt.next_offset,
                                     hits=[[target, row] for target, row in receipt.results],
                                     coverage=list(receipt.coverage or ()), literal=receipt.literal,
                                     versions=[[path, version] for path, version in receipt.versions])
                    proofs.append(proof)
                self.submit_resolution(update, rows, proofs)
            elif self._shared is not None:
                self._shared.commit((), (), (update,), "处置疑问", self._call_id)
            self._changed_issues[args.issue_id] = update
        self._selected_now.add(args.issue_id)
        return ToolOutcome(update.payload(), update != prior)

    def _current_lookup(
        self, receipt: LookupReceipt, *, focus: Span | None = None, verify_search_contents: bool = True,
    ) -> LookupReceipt:
        from .build_files import _inputs, _pages
        from .resolution_receipts import recheck_search, relocate_read

        self._check_scope(receipt.scope)
        if receipt.span is None:
            if receipt.coverage is not None:
                sources = _inputs(self, for_read=True) if receipt.scope == "raw" else {}
                pages = _pages(self) if receipt.scope == "wiki" else {}

                def read_searched(path: str) -> tuple[str, ...]:
                    if receipt.scope == "wiki":
                        return self._page(pages[path]).lines
                    source = sources[path]
                    doc, part = self._document(source.document.id), source.fragment
                    return self._read(self._raw_root, doc.path, doc.source_digest)[part.span.start - 1:part.span.end]

                recheck_search(receipt, sources or pages, read_searched, verify_contents=verify_search_contents)
            return receipt
        assert receipt.target is not None
        if receipt.scope == "wiki":
            page = self._page(receipt.target)
            return relocate_read(receipt, page.lines, page.evidence, self._pages[receipt.target].revision, focus=focus)
        doc = self._document(receipt.target)
        allowed = [region for part in self._fragments(doc) for region in (part.span, *part.context)]
        if not _covered(allowed, receipt.span):
            raise LookupDenied("raw_span")
        return relocate_read(receipt, self._read(self._raw_root, doc.path, doc.source_digest), doc.evidence, None, focus=focus)

    def _outdated_lookup(self, receipt: LookupReceipt) -> bool:
        try:
            self._current_lookup(receipt)
        except (ResolutionFailure, LookupDenied):
            if receipt.scope == "wiki" and receipt.span is not None:
                for offset, citations in enumerate(receipt.line_evidence):
                    if not citations.intersection(receipt.citations):
                        continue
                    row = receipt.span.start + offset
                    try:
                        self._current_lookup(receipt, focus=Span(row, row))
                    except (ResolutionFailure, LookupDenied):
                        continue
                    return False
            return True
        return False

    def _resolution_locations(
        self, args: schema.ResolveIssue, *, current_revision: bool = False,
    ) -> tuple[str | None, tuple[str, ...], tuple[int, ...]]:
        if self._sent_lookups is not None and not set(args.calls).issubset(self._sent_lookups):
            raise ResolutionFailure("receipts")
        if len(args.calls) != len(set(args.calls)) or any(call not in self._lookups for call in args.calls):
            raise ResolutionFailure("receipts")
        receipts = tuple(self._lookups[call] for call in args.calls)
        if current_revision:
            return self._public_resolution_locations(args, receipts)
        cited = set(args.citations)
        self._known_evidence(args.citations)
        if cited - {cid for receipt in receipts for cid in receipt.citations}:
            raise ResolutionFailure("citations")
        if args.outcome != "still_open" and (not receipts or receipts[0].scope != "wiki"):
            raise ResolutionFailure("wiki_first")
        facts: tuple[str, ...] = ()
        rows: list[int] = []
        if args.outcome == "resolved":
            if args.target is None or not cited or args.needed is not None or args.target in self._pending:
                raise ResolutionFailure("resolved_fields")
            page = self._page(args.target)
            if page.info.category not in ("entities", "metrics", "relations"):
                raise ResolutionFailure("target_category")
            target_reads = [receipt for receipt in receipts if receipt.scope == "wiki" and receipt.target == args.target]
            available: dict[int, set[str]] = defaultdict(set)
            for item in page.evidence:
                if (
                    item.id in cited and _covered(self._read_ranges.get(("wiki", args.target), ()), item.span)
                    and any(receipt.span is not None and receipt.span.covers(item.span) and item.id in receipt.citations
                            and receipt.lines[item.span.start - receipt.span.start] == page.lines[item.span.start - 1]
                            for receipt in target_reads)
                ):
                    available[item.span.start].add(item.id)
            if not available:
                raise ResolutionFailure("unread_fact")
            rows = args.rows if args.rows is not None else (list(available) if len(available) == 1 else [])
            if not rows or len(rows) != len(set(rows)) or set(rows) - available.keys():
                raise ResolutionFailure("choose_rows")
            if current_revision and not cited <= {cid for row in rows for cid in available[row]}:
                raise ResolutionFailure("citations")
            facts = tuple(page.lines[i - 1] for i in rows)
        elif args.rows:
            raise ResolutionFailure("open_fields")
        if args.outcome == "unresolvable" and self.public_build and not any(
                receipt.span is not None or (not current_revision and receipt.scope == "raw") for receipt in receipts):
            raise ResolutionFailure("empty_lookup")
        if args.outcome == "unresolvable" and not (args.needed or "").strip():
            raise ResolutionFailure("missing_needed")
        if args.outcome == "still_open" and (args.calls or args.citations):
            raise ResolutionFailure("open_fields")
        if not receipts:
            return None, facts, tuple(rows)
        positions = "、".join(
            f"{'知识' if receipt.scope == 'wiki' else '原文'} {receipt.target} 第 {receipt.span.start} 至 {receipt.span.end} 行"
            if receipt.span is not None else f"{'知识' if receipt.scope == 'wiki' else '原文'}查找“{receipt.query}”"
            for receipt in receipts
        )
        if facts:
            positions += f"。所选依据行：{args.target} 第{'、'.join(map(str, rows))}行"
        return positions, facts, tuple(rows)

    def _public_resolution_locations(
        self, args: schema.ResolveIssue, receipts: tuple[LookupReceipt, ...],
    ) -> tuple[str, tuple[str, ...], tuple[int, ...]]:
        from .resolution_receipts import answer_rows, describe_reads, verify_missing

        if not receipts or receipts[0].scope != "wiki":
            raise ResolutionFailure("wiki_first")
        self._known_evidence(args.citations)
        cited = set(args.citations)
        if cited - {key for receipt in receipts for key in receipt.citations}:
            raise ResolutionFailure("citations")
        if args.outcome == "unresolvable":
            if args.rows or args.target is not None:
                raise ResolutionFailure("open_fields")
            if not (args.needed or "").strip():
                raise ResolutionFailure("missing_needed")
            current = tuple(self._current_lookup(receipt) for receipt in receipts)
            verify_missing(current)
            return describe_reads(current, None, ()), (), ()
        if args.target is None or not cited or args.needed is not None or args.target in self._pending:
            raise ResolutionFailure("resolved_fields")
        page = self._page(args.target)
        if page.info.category not in ("entities", "metrics", "relations"):
            raise ResolutionFailure("target_category")
        target_reads = tuple(receipt for receipt in receipts if receipt.span is not None
                             and receipt.scope == "wiki" and receipt.target == args.target)
        for receipt in receipts:
            if receipt not in target_reads:
                self._current_lookup(receipt, verify_search_contents=False)
        rows = answer_rows(target_reads, page.lines, page.evidence, self._pages[args.target].revision, cited, args.rows)
        return describe_reads(receipts, args.target, rows), tuple(page.lines[row - 1] for row in rows), rows

    def execute(self, args: schema.Strict, checkpoint: Callable[[], None]) -> ToolOutcome:
        if self._finished or not schema.authorized_arguments(self.context.role, args):
            raise RuntimeFailure("FORBIDDEN")
        self._refresh()
        if isinstance(args, (schema.Search, schema.ReadLines)):
            if isinstance(args, schema.Search):
                outcome = self._search(args, checkpoint)
            else:
                outcome = self._read_lines(args)
                if args.scope == "wiki":
                    self._edit_guidance(args.target, outcome.data)
                elif self._shared is not None:
                    # 原文与资料归属同步回填。不得把同批可读误当成同一来源。
                    outcome.data["source_doc_id"] = args.target  # 当前已读行段所属资料编号。
                    if self.context.role in _BATCH:
                        keys = tuple(dict.fromkeys(
                            part.source_key(args.target) for part in self._fragments(self._documents[args.target])
                            if part.span.start <= args.end and part.span.end >= args.start
                        ))
                        if len(keys) == 1:
                            outcome.data["source_key"] = keys[0]
                            metric = f"metrics-{keys[0]}"
                            relation = f"relations-{keys[0]}"
                            if self.public_build:
                                metric, relation = f"wiki/metrics/{metric}.md", f"wiki/relations/{relation}.md"
                            outcome.data["source_rule"] = (
                                f"本段的指标页和关系页分别用 {metric}、{relation}。"
                                "按来源组织知识页。每条事实引用本次已读的实际依据。"
                            )
            if (self.context.role == "resolver" and self._call_id is not None
                    and self._call_id in self._lookups):
                # 查读回执编号与本次工具调用编号相同，模型须自行逐项选择，不代填处置依据。
                outcome.data["lookup_id"] = self._call_id
            return outcome
        if isinstance(args, schema.ListPages):
            return self._list_pages(args)
        if isinstance(args, (schema.WritePage, schema.EditText)):
            return self._write_text(args, checkpoint)
        if isinstance(args, schema.RenamePage):
            return self._rename(args, checkpoint)
        if isinstance(args, schema.EditPage):
            return self._edit(args, checkpoint)
        if isinstance(args, schema.MergeEntity):
            return self._merge(args, checkpoint)
        if isinstance(args, schema.RegisterIssue):
            return self._register(args, checkpoint)
        if isinstance(args, schema.ListIssues):
            return self._list_issues(args)
        if isinstance(args, schema.RelinkIssue):
            return self._relink(args, checkpoint)
        if isinstance(args, schema.ResolveIssue):
            return self._resolve(args, checkpoint)
        if isinstance(args, schema.ListDocs):
            return self._list_documents(args.cursor, args.pattern)
        raise RuntimeFailure("FORBIDDEN")

    def validate_question_citations(self, result: schema.QueryResult) -> None:
        """校验问答所引编号均有真实已读证据，保持本次工具会话可继续运行。"""
        self._known_evidence(result.citations)

    def complete_inquiry(self) -> ChangeSet:
        if self.context.role not in _INQUIRY or self._pending or self._finished:
            raise RuntimeFailure("FORBIDDEN")
        self._finished = True
        return self.changes()

    def _lost_resolutions(self) -> list[Json]:
        """核验目标和引证能否回查。核查只看本次编辑的页，整理检查全部重定向。"""
        if self._shared is None or self.context.role not in ("analyzer", "organizer"):
            return []
        from .knowledge_editor import KnowledgeEditor
        from .knowledge_pages import redirect_issue_resolutions, unlocatable_resolutions

        issues = self._all_issues()
        if not any(item.outcome == "resolved" for item in issues.values()):
            return []
        if self.context.role == "analyzer":
            affected = {
                key for key, item in issues.items() if item.target is not None
                and item.target.partition("#")[0] in self._staged
            }
            if not affected:
                return []
            issues = {key: item for key, item in issues.items() if key in affected or item.related_issue in affected}
        elif isinstance(self._editor, KnowledgeEditor):
            issues = redirect_issue_resolutions(issues, self._editor.merged_into, tuple(self._removed))
        snapshots = {info.id: self._page(info.id) for info in self._page_infos()}
        return [{"issue_id": key, "target": issues[key].target}
                for key in unlocatable_resolutions(snapshots, issues)]

    def missing_reads(self) -> JsonObject:
        """交付尚未满足的阅读区间。只计算已有任务约束的差集，不代读或推荐事实。"""
        if self._shared is None:
            return {}
        self._refresh()
        role = self.context.role
        pending: list[Json] = []

        def needed(scope: Scope, key: str, spans: set[Span], reads: Sequence[Span] | None = None) -> None:
            if len(pending) >= _BATCH_READ_GAP_LIMIT:
                return
            if reads is None:
                reads = self._read_ranges.get((scope, key), ())
            missing = tuple(_read_gaps(spans, reads))
            if not missing:
                return
            start, end = missing[0].start, missing[-1].end
            pending.append({"scope": scope, "target": key, "start": start, "end": min(end, start + _MAX_LINES - 1)})

        for key, write in self._pending.items():
            needed("wiki", key, {write.span}, self._pending_reads(key, write))
        if role in _BATCH:
            batch_citations: set[str] = set()
            for doc in self._documents.values():
                for part in self._fragments(doc):
                    needed("raw", doc.id, {part.span})
                    batch_citations.update(item.id for item in doc.evidence if part.span.covers(item.span))
            if role == "analyzer" or self._prior_pages:
                for key, evidence in self._page_evidence().items():
                    if key in self._pending or (role == "extractor" and key not in self._prior_pages):
                        continue
                    needed("wiki", key, self._prior_facts(key, evidence, batch_citations))
        if role == "organizer" and not self.public_build:
            for info in self._page_infos():
                if info.id not in self._pending:
                    needed("wiki", info.id, {Span(1, len(self._page(info.id).lines))})
        gaps: JsonObject = {}
        if pending:
            gaps["待补读区间"] = pending
        if not self.public_build and not pending and (lost := self._lost_resolutions()):
            gaps["需复核的解疑回链"] = lost
            gaps["处理"] = (
                "请读疑问及目标页。原结论仍成立时用 relink_issue（更新疑问回链）指定已回读的新行和引证。"
                + ("有反证时登记关联疑问，必要时改正文并回读。" if role == "analyzer" else "请保留原处置及其依据。")
            )
        if role == "organizer" and not self.public_build and not self._catalog_seen:
            gaps["候选目录"] = "尚未读至末页"
        if role in ("organizer", "resolver") and not self.public_build and not self._issues_seen:
            gaps["疑问清单"] = "尚未读至末页"
        return gaps

    def finish(self, result: dict[str, object]) -> JsonObject:
        self._refresh()
        if self._pending:
            raise FinishFailure("本次仍有变更未回读。请按行回读并核对现行正文后再提交。")
        if self._finished:
            raise FinishFailure("本次尝试已经结束，无需再次提交。")
        role = self.context.role
        if role in _BATCH:
            inferred = self.batch_receipt()
            if role == "extractor":
                inferred.pop("fragments")
            result = {**inferred, **result}
        validated = schema.RESULTS[self.context.role].model_validate(result)
        if isinstance(validated, schema.QueryResult):
            self.validate_question_citations(validated)
            minimum = {"supported": 1, "partial": 1, "conflict": 1, "missing": 0, "clarify": 0}[validated.evidence]
            if ((len(validated.citations) < minimum) or (minimum == 0 and validated.citations)
                    or (validated.evidence in ("missing", "partial") and not (validated.gap or "").strip())):
                raise RuntimeFailure("INVALID_RESULT")
        elif isinstance(validated, (schema.ExtractorResult, schema.AnalyzerResult)):
            self._check_batch_result(validated)
        elif isinstance(validated, schema.ResolverResult):
            if self._shared is not None and (not self._issues_seen or self._acknowledged_issues != self._selected_issues):
                raise RuntimeFailure("INVALID_RESULT")
            outcomes = self._all_issues()
            for outcome, reported in (("resolved", validated.resolved), ("unresolvable", validated.unresolvable),
                                      ("still_open", validated.still_open)):
                if not _same_ids(reported, {issue.id for issue in outcomes.values() if issue.outcome == outcome}):
                    raise RuntimeFailure("INVALID_RESULT")
            for issue in self._changed_issues.values():
                if self._shared is None and issue.target is not None and issue.target not in self._facts:
                    raise RuntimeFailure("INVALID_RESULT")
        elif isinstance(validated, schema.OrganizerResult):
            if (not _same_ids(validated.pages, {page.id for page in self._page_infos()})
                    or not _same_ids(validated.issues, self._unresolved())):
                raise RuntimeFailure("INVALID_RESULT")
            if self._shared is not None and (not self._catalog_seen or not self._issues_seen or any(
                not _covered(self._read_ranges.get(("wiki", key), ()), Span(1, len(self._page(key).lines)))
                for key in self._pages if key not in self._removed
            )):
                raise RuntimeFailure("INVALID_RESULT")
        if self._lost_resolutions():
            raise RuntimeFailure("INVALID_RESULT")
        self._finished = True
        return cast(JsonObject, validated.model_dump())

    def _check_batch_result(self, result: schema.ExtractorResult | schema.AnalyzerResult) -> None:
        expected = {part.id: (doc, part) for doc in self._documents.values() for part in self._fragments(doc)}
        no_facts = {item.fragment_id for item in result.no_facts}
        extractor = isinstance(result, schema.ExtractorResult)
        if not _same_ids(result.fragments, set(expected)):
            raise FinishFailure(
                "提交的片段编号须与本批清单逐项一致，各列一次。请核对本批正文和片段编号。",
                {"本批片段": [*sorted(expected)]},
            )
        if not _same_ids(result.issues or [], self._registered):
            raise FinishFailure(
                "疑问清单须与本次登记成功返回的编号逐项一致。仅查读、处置或更新回链的疑问不计入本次登记。",
                {"本次登记疑问": [*sorted(self._registered)]},
            )
        if len(no_facts) != len(result.no_facts) or not no_facts.issubset(expected):
            raise FinishFailure(
                "无事实说明只接受本批片段编号，同一片段只能说明一次。请核对列出的本批片段。",
                {"本批片段": [*sorted(expected)]},
            )
        if isinstance(result, schema.ExtractorResult) and not _same_ids(result.pages, set(self._staged)):
            raise FinishFailure(
                "页面清单须与本次实际写入的页面逐项一致，各列一次。",
                {"本次写入页面": [*sorted(self._staged)]},
            )
        page_evidence = self._page_evidence()
        if not extractor or self._prior_pages:
            # 复测沿用的内容要重新读证，不能用未读过的历史记录证明完成或声称本批无记录。
            batch_citations = {item.id for doc, part in expected.values() for item in doc.evidence
                               if part.span.covers(item.span)}
            if any(next(self._unread_facts(key, evidence, batch_citations), None) is not None
                   for key, evidence in page_evidence.items() if not extractor or key in self._prior_pages):
                raise FinishFailure("现行知识页仍有引用本批证据的事实行未读。请按行读取并核对这些事实。")
        verified_evidence = {
            item.id for key, evidence in page_evidence.items() for item in evidence
            if _covered(self._exposed_ranges.get(("wiki", key), ()), item.span)
            or (item in self._written_evidence.get(key, set())
                and (self.public_build or _covered(self._read_ranges.get(("wiki", key), ()), item.span)))
        }
        facts_missing: list[Json] = []
        conflicting: list[Json] = []
        for doc, part in expected.values():
            if not _covered(self._read_ranges.get(("raw", doc.id), []), part.span):
                raise FinishFailure("本批仍有正文片段未完整读取。请按本批入口补读全部正文。")
            has_fact = any(item.id in verified_evidence and part.span.covers(item.span) for item in doc.evidence)
            if has_fact and part.id in no_facts:
                conflicting.append(part.id)
            elif not self.public_build and not has_fact and part.id not in no_facts:
                facts_missing.append(part.id)
        incomplete: JsonObject = {}
        if facts_missing:
            incomplete["需读证、补写事实或说明无事实的片段"] = facts_missing
        if conflicting:
            incomplete["已有事实但被报为无事实的片段"] = conflicting
        if incomplete:
            raise FinishFailure(
                "请按列出的片段核对事实和无事实说明。先补读或补写并回读有据事实，确无可用事实时提交中文理由；已有事实的片段应移除无事实说明。",
                incomplete,
            )

    def observed_fact_gaps(self) -> tuple[schema.NoFact, ...]:
        """记录已完整读取但当前候选没有对应有据事实的片段，保留核查线索。"""
        indexed = self._page_evidence()
        evidence = {item.id for items in indexed.values() for item in items}
        return tuple(
            schema.NoFact(fragment_id=part.id, reason=f"已完整读取原文第 {part.span.start} 至 {part.span.end} 行，未匹配现有引证。")
            for doc in self._documents.values() for part in self._fragments(doc)
            if not any(item.id in evidence and part.span.covers(item.span) for item in doc.evidence)
        )

    def changes(self) -> ChangeSet:
        if self._pending or not self._finished:
            raise RuntimeFailure("INVALID_RESULT")
        return ChangeSet(tuple(self._staged.values()), tuple(sorted(self._removed)), tuple(self._changed_issues.values()),
                         tuple(self._reads), frozenset(self._visible))

    def selected_issues(self) -> frozenset[str]:
        return frozenset(self._selected_now)


def _same_ids(actual: Sequence[str], expected: set[str]) -> bool:
    return len(actual) == len(expected) and set(actual) == expected
