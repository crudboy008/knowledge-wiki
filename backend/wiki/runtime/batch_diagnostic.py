"""整批工具的定位和补跑指引只使用固定标签与原数组序号。"""

from dataclasses import dataclass
from enum import Enum

from pydantic import ValidationError

from .protocol import ErrorCode, RuntimeFailure
from .schema import NAVIGATION_GUIDANCE

_GROUPS = {
    "entities": "实体事实", "metrics": "指标", "relations": "关系",
    "issues": "疑问", "no_facts": "无事实片段",
}
_FIELDS = {
    "": {"invalid_existing": "既有事实失实标记"},
    "entities": {"title": "实体标题", "text": "事实正文", "citations": "证据编号", "new": "新建标记",
                 "identity": "稳定身份编号"},
    "metrics": {"name": "指标名称", "value": "金额或数值", "currency": "币种", "unit": "单位", "period": "期间",
                "definition": "指标口径", "nature": "指标性质", "links": "指标主体标题",
                "source": "资料编号", "citations": "证据编号"},
    "relations": {"subject": "起点实体标题", "object": "终点实体标题", "relation": "业务关系", "effective": "生效时间",
                  "source": "资料编号", "citations": "证据编号"},
    "issues": {"fragment_id": "片段编号", "question": "疑问正文", "needed": "待核事项", "citations": "证据编号"},
    "no_facts": {"fragment_id": "片段编号", "reason": "无事实理由"},
}


class BatchPhase(Enum):
    STRUCTURE = "参数结构校验"
    PREFLIGHT = "转译预检"
    TRANSLATION = "草稿转译"
    EDIT = "实际编辑"
    ISSUE = "实际登记"
    FINISH = "完成校验"


class BatchProblem(Enum):
    JSON_OBJECT = ("须提交合法的 JSON 对象且字段不可重复", "按工具定义提交唯一的 JSON 对象。")
    UNKNOWN_FIELD = ("存在未知字段", "核对对应分组的工具字段，仅保留已定义字段。")
    MISSING_FIELD = ("缺少必填字段", "根据原文和工具定义补齐该字段。")
    TYPE = ("类型不符", "按工具定义修正类型，金额和其他数值须用字符串。")
    CONSTRAINT = ("未满足字段格式、长度或内容要求", "核对工具定义和原文，修正该字段。")
    EXISTING = ("与候选中已存在的实体标题或登记别名冲突", "用候选目录中的精确规范标题追加，省略新建标记。")
    DUPLICATE_NEW = ("与本批较早条目的新建声明重复", "同一实体只声明新建一次，其余条目按规范标题追加。")
    UNKNOWN_ENTITY = ("引用未登记的实体", "核对候选规范标题或先在本批用证据声明新实体。")
    NONCANONICAL = ("引用未使用候选规范标题", "逐字使用目录或本批新建条目中的规范标题。")
    AMBIGUOUS_ENTITY = ("引用匹配多个候选实体", "按证据消除身份歧义，仍不明确时登记疑问。")
    AMBIGUOUS_SOURCE = ("资料归属匹配多个候选页", "核对本批资料编号和候选目录中的资料归属。")
    TEXT = ("文本不符合受限编辑要求", "按原文修正该文本，去掉方括号引用、链接和非法字符。")
    PAGE_KIND = ("新建页面类型无效", "使用实体、指标、关系、合同或修订合同。来源登记由程序维护，不能新建来源页。")
    APPEND_FACT = ("已有页的写入位置不正确", "在本页新增同类内容请使用“追加事实”。新建其他类别页面时页号和修订号均留空。")
    APPEND_CLAUSE = ("已有合同页的写入位置不正确", "在本合同页追加条文请使用“追加条款”。")
    NAVIGATION = ("导航内容不符合要求", NAVIGATION_GUIDANCE)
    CONTRACT_TEXT = ("明示引文未在所引原文中找到", "明示引文须可在引用的原文中逐字定位。")
    SOURCE = ("资料编号无法用于本条编辑", "使用证据实际所属的本批资料编号。")
    DUPLICATE_CITATION = ("证据编号有重复", "每条提交中相同证据编号只填写一次。")
    UNKNOWN_PAGE_LINK = (
        "关联页编号在当前候选目录中不存在",
        "按目标名称搜索候选知识或列出候选页，核对目标后填写工具返回的原始页编号。",
    )
    NON_ENTITY_PAGE_LINK = (
        "关联页不属于实体分类",
        "按目标名称搜索候选知识，或在列出页面时指定 entities（实体分类），再填写对应的实体页编号。",
    )
    EDIT = ("编辑参数或回读结果未通过检查", "核对该条对应的业务字段和已读证据，重新完整提交本批。")
    ISSUE = ("疑问参数未通过检查", "核对本批片段编号、疑问正文及待核事项。")
    COVERAGE = ("本批的可回查事实或无事实说明未通过覆盖检查", "逐片复核事实与无事实说明，确保每片有据可查或有中文理由。")


@dataclass(frozen=True)
class BatchLocation:
    group: str = ""  # 工具数组名，显示前通过固定表映射成中文分组。
    item: int | None = None  # 工具原始数组的一基序号，整组时为空。
    field: str = ""  # 候选业务字段名，显示前仅取当前分组内的白名单字段。
    entry: int | None = None  # 字段内列表的一基序号，未知时为空。

    def label(self) -> str:
        label = _GROUPS.get(self.group, "整批对象")
        if self.group in _GROUPS and self.item is not None:
            label += f"第 {self.item} 条"
        field_label = _FIELDS.get(self.group, {}).get(self.field)
        if field_label:
            label += f"，{self.field}（{field_label}）"
            if self.field in ("citations", "links") and self.entry is not None:
                label += f"第 {self.entry} 项"
        return label


@dataclass(frozen=True)
class BatchDiagnostic:
    phase: BatchPhase  # 失败的实际处理环节。
    problem: BatchProblem  # 固定类别，附带只针对业务规则的纠正动作。
    location: BatchLocation = BatchLocation()  # 只描述分组、序号和已知字段。

    def __str__(self) -> str:
        return f"整批工具{self.phase.value}失败，{self.location.label()}：{self.problem.value[0]}"

    @property
    def correction(self) -> str:
        return str(self.problem.value[1])

    @property
    def needs_entity_directory(self) -> bool:
        return self.problem in (BatchProblem.EXISTING, BatchProblem.UNKNOWN_ENTITY, BatchProblem.NONCANONICAL,
                                BatchProblem.AMBIGUOUS_ENTITY)


class BatchDraftFailure(RuntimeFailure):
    """调用方可发送诊断文本，业务错误码保留原有阶段收尾语义。"""

    def __init__(self, diagnostic: BatchDiagnostic, code: ErrorCode = "INVALID_ARGUMENT") -> None:
        self.diagnostic = diagnostic  # 不包含原始报文或原始异常。
        super().__init__(code)

    def __str__(self) -> str:
        return str(self.diagnostic)


class EditFieldFailure(RuntimeFailure):
    """沿用通用错误码，提供固定原因和字段定位。"""

    def __init__(self, field: str, problem: BatchProblem) -> None:
        self.field = field  # 由编辑器指定的固定业务字段。
        self.problem = problem  # 现有编辑校验触发的固定原因。
        super().__init__("INVALID_ARGUMENT")


def schema_diagnostic(error: ValidationError, phase: BatchPhase) -> BatchDiagnostic:
    """从首个错误提取受控类别与位置，未知键名和任意嵌套路径不进入诊断。"""
    first = error.errors(include_url=False, include_context=False, include_input=False)[0]
    kind = first["type"]
    if kind == "extra_forbidden":
        problem = BatchProblem.UNKNOWN_FIELD
        path = first["loc"][:-1]  # 末尾为未知键，不能作为输出字段。
    else:
        problem = {
            "missing": BatchProblem.MISSING_FIELD,
            "list_type": BatchProblem.TYPE, "string_type": BatchProblem.TYPE, "bool_type": BatchProblem.TYPE,
            "model_type": BatchProblem.TYPE, "model_attributes_type": BatchProblem.TYPE, "dict_type": BatchProblem.TYPE,
        }.get(kind, BatchProblem.CONSTRAINT)
        path = first["loc"]
    location = BatchLocation()
    if path and path[0] in _GROUPS:
        group = str(path[0])
        item = path[1] + 1 if len(path) >= 2 and isinstance(path[1], int) else None
        field = str(path[2]) if item is not None and len(path) >= 3 and path[2] in _FIELDS[group] else ""
        entry = path[3] + 1 if field in ("citations", "links") and len(path) == 4 and isinstance(path[3], int) else None
        location = BatchLocation(group, item, field, entry)
    elif path and path[0] == "invalid_existing":
        location = BatchLocation(field="invalid_existing")
    return BatchDiagnostic(phase, problem, location)
