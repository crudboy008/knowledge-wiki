"""版本内资料、证据行段与待处理批次。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from dataclasses import dataclass
from hashlib import sha256

LineRange = tuple[int, int]  # 物理行的闭区间，从一开始。
DEFAULT_LIBRARY_ID = "default"  # 既有构建登记和缺省目标共用的知识库编号。


class BuildError(Exception):
    """可映射为接口错误的脱敏业务错误。"""

    def __init__(self, status: int, code: str, message: str, items: tuple[str, ...] = ()) -> None:
        super().__init__(message)
        self.status = status  # HTTP 状态码。
        self.code = code  # 接口稳定错误码。
        self.items = items  # 字段或资料的问题说明，可为空。


if TYPE_CHECKING:
    from ..application.withdrawal_plan import WithdrawalPlan
    from ..infrastructure.append_base import DerivedBase


@dataclass(frozen=True)
class UncheckedRange:
    """一次核查未成功的原文片段，以已登记的批次和资料为准。"""

    doc_id: str  # 同版本资料编号。
    name: str  # 原始展示文件名，不作为路径。
    batch_id: str  # 核查未完成的批次编号。
    fragment_id: str  # 该批的正文片段编号。
    start: int  # 中文标准文本起行，从一开始，含本行。
    end: int  # 中文标准文本末行，含本行。


@dataclass(frozen=True)
class RunRecord:
    run_id: str  # 构建及版本编号。
    status: str  # 构建状态，发布后为 ready（已发布）。
    version_name: str | None  # 版本显示名，未命名时为空。
    phase: str | None  # 当前执行阶段，终态时为空。
    created_at: str  # 创建时间，协调世界时。
    finished_at: str | None  # 完成时间，未完成时为空。
    cancel_requested: bool  # 是否已经受理取消请求。
    unchecked: tuple[UncheckedRange, ...] = ()  # 已发布版本未核查的片段，旧版及无缺口时为空。


@dataclass(frozen=True)
class LineMapping:
    zh: LineRange  # 统一换行后的中文母文档行段，基于可逆分行前的物理行。
    en: LineRange  # 离线校译确认的独立英文行段。


@dataclass(frozen=True)
class BilingualMap:
    zh_sha256: str  # 统一换行、可逆分行前的中文摘要，按 UTF-8 字节计算。
    en_sha256: str  # 英文定位文本原始字节摘要。
    mappings: tuple[LineMapping, ...]  # 有英文定位的中文证据，允许部分中文范围无映射。
    original_sha256: str | None = None  # 已归档原文件独立摘要，否则为空。


@dataclass(frozen=True)
class SourceInput:
    display_name: str  # 供演示者辨认的文件名称，不作为路径。
    zh_bytes: bytes  # 中文输入快照的原始字节。
    source_date: str | None = None  # 披露日期，格式为年-月-日，未知为空。
    source_url: str | None = None  # 仅来自样例登记的公开原件地址，可空。
    simulated: bool = False  # 是否为合成材料。
    en_bytes: bytes | None = None  # 校译使用的英文定位文本字节，未提供为空。
    original_bytes: bytes | None = None  # 未修改的原文件字节，未归档为空。
    bilingual: BilingualMap | None = None  # 随离线校译登记的双语摘要及行段。


@dataclass(frozen=True)
class BuiltinSample:
    title: str  # 内置案例名称。
    documents: tuple[SourceInput, ...]  # 按登记顺序排列的资料。


@dataclass(frozen=True)
class BuildSelection:
    confirmed: bool  # 本批资料允许发往选定模型渠道的确认。
    sample_id: str | None = None  # 内置样例编号，其他选材方式为空。
    base_run_id: str | None = None  # 复用的已发布版本编号，其他方式为空。
    keep_ids: tuple[str, ...] | None = None  # 保留旧资料的有序编号，非重建为空值。
    files: tuple[SourceInput, ...] = ()  # 新增上传的中文资料，可为空。
    version_name: str | None = None  # 发布显示名，缺省为空。
    library_id: str = DEFAULT_LIBRARY_ID  # 新构建目标库编号，旧客户端默认使用原登记库。
    resume_run_id: str | None = None  # 明确选择的同库提取任务，不接收目录。
    resume_stage: str | None = None  # 专用网页显式请求的续接阶段，缺省沿用提取续接。
    preview_digest: str | None = None  # 用户本次确认的预览摘要，不能作为授权。
    operation: str | None = None  # 同库追加的显式操作。
    allow_same_name: bool = False  # 确认同名原件分别登记。
    extra_rounds: tuple[str, ...] = ()  # 明确同意新增一次发送的逻辑轮次摘要。
    withdraw_doc_id: str | None = None  # 单件撤回选定的原件编号。


@dataclass(frozen=True)
class Citation:
    cid: str  # 本版本内唯一的证据编号。
    doc_id: str  # 对应本版资料编号。
    zh: LineRange  # 中文标准文本行段。
    en: LineRange | None  # 对应英文定位文本行段，无映射时为空。


@dataclass(frozen=True)
class PreparedDocument:
    doc_id: str  # 本次构建内的资料编号。
    source: SourceInput  # 原始字节、语言及资料登记信息。
    text: str  # 标准中文文本，保留物理行序。
    citations: tuple[Citation, ...]  # 按中文位置排序的证据。
    header: LineRange | None = None  # 表格首个完整记录的行段，其他格式为空。
    line_origins: tuple[tuple[int, int, int], ...] = ()  # 可逆分页时每标准行对应原行及从零开始的半开列区间。
    batch_chars: int | None = None  # 标准化采用的正文字符软目标，未显式指定时为空。


@dataclass(frozen=True)
class Fragment:
    fragment_id: str  # 版本内片段编号。
    doc_id: str  # 本版资料编号。
    start: int  # 正文起始物理行，包含本行，从一开始。
    end: int  # 正文结束物理行，包含本行。
    citation_ids: tuple[str, ...]  # 该片段可核验的证据编号。
    context: tuple[LineRange, ...] = ()  # 表头等辅助行段，不计入片段覆盖。
    char_start: int = 0  # 统一换行、可逆分行前的中文起始字符，从零开始，包含。
    char_end: int = 0  # 统一换行、可逆分行前的中文结束字符，从零开始，不包含。
    source_header: str = ""  # 本段有效来源首行或登记文件名，不重复计入正文大小。
    segment: int = 1  # 该资料的分批段序，从一开始。
    segment_count: int = 1  # 该资料的分批段总数。


@dataclass(frozen=True)
class Batch:
    batch_id: str  # 构建内批次编号。
    fragments: tuple[Fragment, ...]  # 当前批次按位置排列的正文片段。


@dataclass(frozen=True)
class PreparedRun:
    run_id: str  # 构建及版本编号。
    documents: tuple[PreparedDocument, ...]  # 确认过且标准化的中文资料。
    batches: tuple[Batch, ...]  # 稳定打包的顺序批次。

    resume_run_id: str | None = None  # 由受理事务核实的提取来源，普通构建为空。
    resume_stage: str | None = None  # 规划及提取、解疑及后续分别使用不同的预览确认路径。
    interruption: str = ""  # 服务启动时复核的进程中断终态，不能由客户指定。
    planning_required: bool = False  # 已证实上次尚未产出有效计划，明确确认后补做规划。
    validated_plan: str | None = None  # 已确认的完整规划，提取首发前中断时直接复用。
    resume_baseline: str | None = None  # 受理时已核实的提取汇合及后续隔离证据摘要。
    resume_ancestors: tuple[str, ...] = ()  # 按近至远排列的同库提取前驱，由登记库核实。

    held_charge: str | None = None  # 仅独立试跑，原解疑中断且仍占名额的计量号。
    resume_receipt: str = ""  # 本轮冻结后的最近有效提交凭据，旧档或无处置为空。
    resume_complete: bool = False  # 末题已证实提交，解疑只补本地收尾。
    review_origin: bool = False  # 原任务提取汇合后已经进入核查，按独立提交凭据恢复。
    resume_segment: str = ""  # 已核实的最近执行段，空值表示只复用原任务。
    segment_stamp: str = ""  # 执行段候选、冻结清单和核查覆盖的联合摘要。
    resumed_checks: tuple[str, ...] = ()  # 原计划中可按批本地复核的核查批次。

    derived_base: DerivedBase | None = None  # 已验证的在用基版。
    inherited_batches: tuple[Batch, ...] = ()  # 只供查证，排除在执行批次之外。

    operation: str | None = None
    withdrawal: "WithdrawalPlan | None" = None
    withdrawal_sources: tuple[tuple[str, tuple[str, ...]], ...] = ()

    def planning_batches(self) -> list[dict[str, str | int]]:
        """为规划角色提供清单摘要，无资料正文。"""
        return [
            {"batch_id": batch.batch_id, "fragment_count": len(batch.fragments)}
            for batch in self.batches
        ]


def digest(content: bytes) -> str:
    return sha256(content).hexdigest()


def doc_summary(doc_id: str, source: SourceInput) -> dict[str, object]:
    return {
        "doc_id": doc_id,
        "name": source.display_name,
        "date": source.source_date,
        "synthetic": source.simulated,
        "has_original": source.en_bytes is not None,
        "sha256": digest(source.zh_bytes),
    }
