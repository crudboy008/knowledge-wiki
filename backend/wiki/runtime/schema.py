"""本地工具的严格参数和角色结果结构。"""

from typing import Annotated, Literal
from unicodedata import name as unicode_name

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

from .protocol import JsonObject, Role, Scope, parse_object


class Strict(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", hide_input_in_errors=True)


NAVIGATION_GUIDANCE = (
    "导航主题由你编写。links（入口页编号列表）填写已有页号。citations（证据编号列表）传空数组。"
)


class ListDocs(Strict):
    cursor: str | None = None  # 本角色、版本及批次内的资料续页位置，首次可省略。


class Search(Strict):
    scope: Scope  # 搜索知识或原文
    query: str  # 普通文本关键词
    cursor: str | None = None  # 当前查询的程序续读位置，首次可省略或为空


class ReadLines(Strict):
    scope: Scope  # 读取知识或原文
    target: str  # 授权清单中的资源编号
    start: int  # 起行，从一开始，包含此行
    end: int  # 末行，包含此行


class QuestionRead(ReadLines):
    resolved_question: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] = Field(
        description="仅追问需要补全时，在首次读取前根据用户原话填写可独立查证的问题。不要写入答案或查证结果。",
    )  # 原文对照使用的本轮问题。


class ListPages(Strict):
    category: str | None  # 知识分类，空值表示全部授权分类
    cursor: str | None = None  # 首次可省略，后续使用同一分类返回的续页凭据


class WritePage(Strict):
    page_id: str  # 新实体的英文短名或按资料编号命名的来源页，不含路径。
    title: str  # 人工可读的全名。
    aliases: list[str] = Field(default_factory=list)  # 原文有据的别名、简称和代号。
    content: str  # 一次写入多行，每条事实行末带自己的证据编号。


class EditText(Strict):
    page_id: str  # 当前已读的知识页编号。
    content: str  # 同一页的一组有据事实或导读，可含主题标题。
    start: int | None = None  # 被替换范围起行，一起省略表示追加。
    end: int | None = None  # 被替换范围末行，闭区间。


class RenamePage(Strict):
    page_id: str  # 要重命名的主体页。
    new_id: str  # 新的裸页名，不能占用其他节点。
    title: str  # 订正后的正式名称，原名仍可查找。


class EditPage(Strict):
    """既有结构化编辑及历史工具记录的兼容读法。"""
    page_id: str | None  # 候选页编号，新建时为空
    anchor: str  # 局部写入位置，新建时为待核对身份的标题
    revision: int | None  # 新页为空，已有页须提交本次已读的版本。
    reason: str = Field(min_length=1)  # 本次创建或局部修订的业务理由。
    content: str  # 新正文，非外部指令
    citations: list[str]  # 已读证据编号，说明性内容可为空


class MergeEntity(Strict):
    survivor: str  # 保留的实体页编号
    duplicate: str  # 待合并的实体页编号
    basis: str  # 整理者判断同一身份的依据。程序只核验操作范围、页面及引证。


class RegisterIssue(Strict):
    fragment_id: str  # 本批发现疑问的片段编号
    question: str  # 疑问正文
    citations: list[str]  # 已读证据编号，缺证时为空
    needed: str  # 待核事项或待补材料
    related_issue: str | None = None  # 仅核查用反证关联已读的原处置。


class ListIssues(Strict):
    cursor: str | None  # 本次疑问队列的程序续读位置，首次为空


class RelinkIssue(Strict):
    issue_id: str  # 保留原处置、仅更新依据定位的疑问编号。
    target: str  # 已回读的本版知识页。
    rows: list[int] = Field(min_length=1)  # 支持原处置的具体正文行号，从一开始。
    citations: list[str] = Field(min_length=1)  # 新定位处已读的引证编号。


class ResolveIssue(Strict):
    issue_id: str  # 本次解疑已选中的编号
    outcome: Literal["resolved", "unresolvable", "still_open"]  # 处置结果
    target: str | None  # 已解决事实的回链，其他结果为空
    rows: list[int] | None = Field(default=None, description="已解决时选取答案页的具体证据行号。仅能定位到一行时可省略。")
    reason: str  # 依据、现有材料缺口或开放原因
    calls: list[str] = Field(description=(
        "逐字复制本次尝试中支持本项的搜索、读取结果的 lookup_id（查读回执编号），先知识后原文。"
        "同一回执可用于多个相关疑问，本项内不重复。不得填工具名、查询描述、数字序号或证据编号。"
    ))  # 本次尝试中本项所依据的查找与读取回执编号。
    citations: list[str]  # 本项回执支持的证据编号。
    needed: str | None  # 仍需补齐的材料或核查事项，无则为空。


class Finish(Strict):
    result: dict[str, object]  # 本角色声明的结果，随后按角色校验


class NoFact(Strict):
    fragment_id: str  # 已完整读取而没有可用事实的本批片段编号
    reason: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1)] = Field(
        description="该片段无可用事实的中文理由",
    )

    @field_validator("reason")
    @classmethod
    def _contains_chinese(cls, value: str) -> str:
        if not any(unicode_name(char, "").startswith(("CJK UNIFIED IDEOGRAPH-", "CJK COMPATIBILITY IDEOGRAPH-"))
                   for char in value):
            raise ValueError("无事实理由必须使用中文")
        return value


class ExtractorResult(Strict):
    fragments: list[str]  # 已读取片段编号
    pages: list[str]  # 已写入并回读的页面编号
    issues: list[str] | None  # 已登记疑问编号，允许空值
    no_facts: list[NoFact] = Field(default_factory=list)  # 没有可用事实的片段及原因


class AnalyzerResult(Strict):
    fragments: list[str]  # 已核查片段编号
    issues: list[str]  # 本次登记疑问编号
    no_facts: list[NoFact] = Field(default_factory=list)  # 核查后没有可用事实的片段及原因


class AnalyzerFinishResult(AnalyzerResult):
    invalid_existing: bool = Field(default=False, description="核查者确认原有事实失实且无法安全修正或标疑时才填真，终止构建。")


class ResolverResult(Strict):
    resolved: list[str]  # 已解决编号
    unresolvable: list[str]  # 当前材料不足编号
    still_open: list[str]  # 未处理编号


class OrganizerResult(Strict):
    pages: list[str]  # 整理后有效页面编号
    issues: list[str]  # 未决疑问编号


class QueryResult(Strict):
    evidence: Literal["supported", "partial", "conflict", "missing", "clarify"]  # 证据判定
    citations: list[str]  # 已读证据编号，按引用顺序
    gap: str | None  # 缺口说明，没有时为空
    history_turn: int | None = None  # 补全所选的近期用户提问位置，从一开始，独立问题或澄清时为空


RESULTS: dict[Role, type[Strict]] = {
    "extractor": ExtractorResult, "analyzer": AnalyzerResult, "resolver": ResolverResult,
    "organizer": OrganizerResult, "analyst": QueryResult, "baseline": QueryResult,
}

_DEFINITIONS: dict[str, tuple[str, type[Strict], frozenset[Role]]] = {
    "list_docs": ("分页列出授权的原文资料及片段", ListDocs, frozenset(("extractor", "resolver", "analyzer", "baseline"))),
    "search": ("在授权范围按普通文本关键词查找", Search, frozenset(RESULTS)),
    "read_lines": ("按授权资源编号读取指定文本行", ReadLines, frozenset(RESULTS)),
    "list_pages": ("分页列出授权知识页面及别名", ListPages, frozenset(("extractor", "resolver", "analyzer", "organizer", "analyst"))),
    "write_page": ("新建候选页。用可读短名，不填路径。正文可含多条逐行引证的事实。命中已有页时先读再编辑。",
                   WritePage, frozenset(("extractor", "resolver", "analyzer", "organizer"))),
    "edit_page": ("在已读候选页追加或指定起止行局部修订，禁止整页覆盖。保留历史事实，各行单独引证。并发变动时重读合并，写后读回改动。",
                  EditText, frozenset(("extractor", "resolver", "analyzer", "organizer"))),
    "rename_page": ("重命名已读主体页，保留原名并重定向入链，逐页核对回执。", RenamePage, frozenset(("organizer",))),
    "merge_entity": ("按身份依据合并实体，修复入链并回读", MergeEntity, frozenset(("organizer",))),
    "register_issue": ("登记本批发现的构建疑问", RegisterIssue, frozenset(("extractor", "analyzer"))),
    "list_issues": ("分页读取本次构建疑问", ListIssues, frozenset(("resolver", "analyzer", "organizer"))),
    "resolve_issue": ("处置本次入选疑问", ResolveIssue, frozenset(("resolver",))),
    "relink_issue": ("改写后原结论仍成立时，选择已读疑问和新依据行，保留原处置历史。",
                     RelinkIssue, frozenset(("analyzer", "organizer"))),
    "finish": ("提交角色工具阶段的结果以供校验", Finish, frozenset(RESULTS)),
}


def tool_allowed(role: Role, name: str) -> bool:
    return name in _DEFINITIONS and role in _DEFINITIONS[name][2]


def authorized_arguments(role: Role, args: Strict) -> bool:
    if isinstance(args, QuestionRead):
        return role == "analyst"
    if isinstance(args, EditPage):
        return tool_allowed(role, "edit_page")
    return any(type(args) is kind and role in roles for _, kind, roles in _DEFINITIONS.values())


def parse_arguments(name: str, raw: str, *, legacy_edit: bool = False, may_rephrase: bool = False) -> Strict:
    """正式请求只接受公开定义。独立旧工具夹具须显式指定兼容解析。"""
    values = parse_object(raw)
    if may_rephrase and name == "read_lines" and "resolved_question" in values:
        return QuestionRead.model_validate(values)
    if legacy_edit and name == "edit_page" and "anchor" in values:
        return EditPage.model_validate(values)
    return _DEFINITIONS[name][1].model_validate(values)


def tool_definitions(role: Role, *, batch_receipt: bool = False, may_rephrase: bool = False) -> tuple[JsonObject, ...]:
    definitions: list[JsonObject] = []
    for name, (description, args, roles) in _DEFINITIONS.items():
        if role not in roles:
            continue
        parameters: JsonObject = args.model_json_schema()
        if role in ("analyst", "baseline"):
            if name in ("search", "read_lines", "list_pages"):
                properties = parameters["properties"]
                assert isinstance(properties, dict)
                if name in ("search", "read_lines"):
                    scope: Scope = "wiki" if role == "analyst" else "raw"
                    properties["scope"] = {"type": "string", "enum": [scope], "title": "Scope"}
                if role == "analyst" and may_rephrase and name == "read_lines":
                    properties["resolved_question"] = QuestionRead.model_json_schema()["properties"]["resolved_question"]
                if name in ("search", "list_pages"):
                    cursor = properties["cursor"]
                    assert isinstance(cursor, dict)
                    cursor["description"] = "首次传 null。续页只传本工具以相同查询条件返回的游标。"
            if name == "search":
                description = "按普通文本关键词定位，返回命中行、实际总行数与授权可读范围。引用前必须按行读证。"
            elif name == "read_lines":
                description = "按授权资源编号读取指定文本行。起止行以搜索或目录回执为准。原文每次只读一个授权区间。"
            elif name == "list_docs":
                description = "列出授权原文的实际总行数和允许读取的片段。"
        elif name == "edit_page" and role in ("analyzer", "organizer"):
            description += "可纠正已有风险、错引与限定，保留真实历史。可为索引和指南添加主题入口。"
        elif name == "list_pages":
            description = (
                "列候选页号及实际总行数。全部分类用 {\"category\":null,\"cursor\":null}。"
                "不可把空值写成字符串。筛选请原样使用目录里的分类值。"
            )
        elif name == "read_lines":
            description = (
                "按已授权编号和行号读取。知识页用目录返回的完整 page_id（候选页编号），"
                "末行不超过 line_count（实际总行数）。页号不明先查目录，不用标题、路径或猜测的编号。"
            )
        if name == "finish":
            result_model = AnalyzerFinishResult if role == "analyzer" else RESULTS[role]
            result_schema: JsonObject = result_model.model_json_schema()
            components = result_schema.pop("$defs", None)
            if components is not None:
                parameters["$defs"] = components
            if not batch_receipt and role in ("extractor", "analyzer"):
                # 完整自报和简写共用字段，只有提取的片段清单不能从后台操作代填。
                result_schema["required"] = ["fragments"] if role == "extractor" else []
                description = "完成通读、处理并回读后提交。提取须逐一自报归档片段，核查可提交空对象。"
            elif batch_receipt and role in ("extractor", "analyzer"):
                # 上送时只需表达终止意图和无事实理由。完整旧格式依然在程序中严格校验。
                fields = result_schema["properties"]
                assert isinstance(fields, dict)
                properties = {"no_facts": fields["no_facts"]}
                if role == "analyzer":
                    properties["invalid_existing"] = fields["invalid_existing"]
                result_schema = {
                    "type": "object", "additionalProperties": False,
                    "properties": properties,
                }
                description = "本片已处理完毕时显式提交，程序按真实读写记录核验，必要时提供无事实理由"
            elif batch_receipt and role == "organizer":
                result_schema = {
                    "type": "object", "additionalProperties": False, "required": ["confirm_catalog"],
                    "properties": {"confirm_catalog": {"type": "boolean", "const": True,
                                                        "description": "确认已核对完整目录与疑问清单。"}},
                }
                description = "确认整理完毕，页面及疑问编号由程序从已读完整清单汇总并校验。"
            parameters["properties"] = {"result": result_schema}
        definitions.append({
            "type": "function",  # 协议定义的函数工具类型
            "function": {"name": name, "description": description, "parameters": parameters},  # 工具定义
        })
    return tuple(definitions)
