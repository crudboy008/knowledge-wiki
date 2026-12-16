"""逐条将提取草稿转为现有工具参数，读写和阶段证明由运行时负责。"""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, replace
from typing import Annotated, Literal

from pydantic import Field, StringConstraints

from .batch_diagnostic import BatchDiagnostic, BatchDraftFailure, BatchLocation, BatchPhase, BatchProblem
from .files import PageInfo
from .knowledge_editor import CATEGORIES, EntityFact, MetricFact, RelationFact, plain
from .protocol import JsonObject, RuntimeFailure
from .schema import EditPage, Finish, NoFact, RegisterIssue, Strict

_Title = Annotated[str, StringConstraints(min_length=1, max_length=180)]
_Ref = Annotated[str, StringConstraints(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]
_Citations = Annotated[list[_Ref], Field(min_length=1)]
_SourceCategory = Literal["metrics", "relations"]


class Fact(Strict):
    title: _Title = Field(description="已有实体仅逐字使用候选页的规范标题追加，勿使用简称或别名。新建时用原文支持的可消歧名称。")
    text: str = Field(description="一条有据的中文事实，按原文保留主体、时间和口径。")
    citations: _Citations = Field(description="支持该事实的已读证据编号。")
    new: bool = Field(default=False, description="确认候选中没有该主体后，同一新实体仅一条有据事实填真。已有实体和其他追加事实省略。")
    identity: str | None = Field(default=None, description="仅填写所引原文明确标注且可逐字定位的注册、登记等稳定身份编号，缺失时省略。")


class Metric(MetricFact):
    value: str = Field(description="原文金额或数值，必须是 JSON 字符串，保留原文精度。")
    unit: str = Field(description="原文计量单位与基础，必须是 JSON 字符串，例如每股。")
    source: _Ref = Field(description="这条指标的唯一资料编号。")
    citations: _Citations = Field(description="该资料中支持该指标的已读证据编号。")
    links: Annotated[list[_Title], Field(min_length=1, description="逐字使用候选目录中的规范标题或本批有据声明的新实体标题。")]


class Relation(RelationFact):
    source: _Ref = Field(description="这条关系的唯一资料编号。")
    citations: _Citations = Field(description="该资料中支持该关系的已读证据编号。")
    subject: _Title = Field(description="起点实体的精确规范标题。目录中不存在时须先在本批以证据声明新实体。")
    object: _Title = Field(description="终点实体的精确规范标题。目录中不存在时须先在本批以证据声明新实体。")


class Draft(Strict):
    invalid_existing: bool = Field(default=False, description="发现原有知识确有错误且仅追加不能安全纠正时填真，停止发布。")
    entities: list[Fact] = Field(default_factory=list, description="各实体的有据事实，可按同一标题分多条追加。")
    metrics: list[Metric] = Field(default_factory=list, description="指标金额、单位、期间、口径及来源。")
    relations: list[Relation] = Field(default_factory=list, description="有据的关系方向、生效时间及来源。")
    issues: list[RegisterIssue] = Field(default_factory=list, description="本批发现的疑问，缺证时证据数组可为空。")
    no_facts: list[NoFact] = Field(default_factory=list, description="已读且没有可用事实的正文片段及具体中文理由。")


RECORD_BATCH_HINT = (
    "各数组无内容时填空数组或省略。每条事实绑定已读证据，指标和关系的证据必须来自其唯一资料。"
    "先查候选目录。已有实体仅逐字使用其规范标题追加，省略 new（新建标记），不使用简称、别名或页编号。"
    "仅对不存在的实体，在一条有据事实中将 new（新建标记）填为真。指标主体和关系两端须是已有实体或本批先声明的新实体。"
    "value（金额或数值）等文本字段须填 JSON 字符串。identity（稳定身份编号）只填所引原文明示且可逐字定位的编号，否则省略。"
    "身份不明时登记疑问。无事实理由只用于确实没有可用事实的片段。"
)


def record_batch_definition() -> JsonObject:
    return {
        "type": "function",  # 模型工具协议的函数类型。
        "function": {
            "name": "record_batch",  # 本批提取提交工具。
            "description": "一次提交本批有据事实、指标、关系、疑问和无事实理由。按候选规范标题追加，关系两端须已登记或在本批有据声明。程序逐项回读核验。",
            "parameters": Draft.model_json_schema(),
        },
    }


def _title_key(title: str) -> str:
    return " ".join(title.split()).casefold()


def _entity_page(
    title: str, pages: tuple[PageInfo, ...], location: BatchLocation, phase: BatchPhase,
    *, new: bool = False, planned: set[str] | None = None,
) -> PageInfo | None:
    try:
        valid_title = plain(title, 180) == title
    except RuntimeFailure:
        valid_title = False
    if not valid_title:
        raise BatchDraftFailure(BatchDiagnostic(phase, BatchProblem.TEXT, location))
    key = _title_key(title)
    matches = [page for page in pages if page.category == "entities"
               and any(_title_key(name) == key for name in (page.title, *page.aliases))]
    if new:
        if not matches:
            return None
        problem = BatchProblem.DUPLICATE_NEW if planned is not None and key in planned else BatchProblem.EXISTING
        raise BatchDraftFailure(BatchDiagnostic(phase, problem, replace(location, field="new")))
    if len(matches) == 1 and matches[0].title == title:
        return matches[0]
    problem = {0: BatchProblem.UNKNOWN_ENTITY, 1: BatchProblem.NONCANONICAL}.get(len(matches), BatchProblem.AMBIGUOUS_ENTITY)
    raise BatchDraftFailure(BatchDiagnostic(phase, problem, location))


def _entity_id(title: str, pages: tuple[PageInfo, ...], location: BatchLocation, phase: BatchPhase) -> str:
    page = _entity_page(title, pages, location, phase)
    assert page is not None  # 普通引用必须解析到一个实体页。
    return page.id


def _source_edit(
    category: _SourceCategory, source: str, fact: MetricFact | RelationFact, citations: list[str],
    pages: tuple[PageInfo, ...], location: BatchLocation,
) -> EditPage:
    # 现有编辑器按固定标题后缀标记资料归属，也会复核页面与证据实际归属。
    label = CATEGORIES[category]
    matches = [page for page in pages if page.category == category and page.title.startswith(f"{label} · ")
               and page.title.endswith(f"（{source}）")]
    if len(matches) > 1:
        raise BatchDraftFailure(BatchDiagnostic(BatchPhase.TRANSLATION, BatchProblem.AMBIGUOUS_SOURCE,
                                                replace(location, field="source")))
    page_id = matches[0].id if matches else None
    return EditPage(page_id=page_id, anchor=f"{label}:{source}", revision=None if page_id is None else 1,
                    reason="按草稿中的明确证据逐条登记", content=fact.model_dump_json(), citations=citations)


class ExistingFactError(RuntimeFailure):
    """核查已确认原候选失实，禁止把另一项追加当成原事实已修正。"""

    def __init__(self) -> None:
        super().__init__("INVALID_RESULT")

    def __str__(self) -> str:
        return "已有事实与依据不符，停止发布并保留失败记录"


@dataclass(frozen=True)
class DraftOperation:
    location: BatchLocation  # 本动作来自工具数组中的原始位置。
    command: EditPage | RegisterIssue | Finish  # 仍交由现有受限工具执行的命令。


def translate_draft(
    draft: Draft, page_infos: Callable[[], tuple[PageInfo, ...]],
) -> Iterator[EditPage | RegisterIssue | Finish]:
    for operation in translate_operations(draft, page_infos):
        yield operation.command


def translate_operations(
    draft: Draft, page_infos: Callable[[], tuple[PageInfo, ...]],
) -> Iterator[DraftOperation]:
    """调用方须顺序执行参数并回读，每条命令后再推进迭代器。失败时停止执行，保留此前已成功提交的改动。"""
    if draft.invalid_existing:
        raise ExistingFactError()
    # 在首次写入前检查所有名称，并以计划中的新建实体校验同批引用。
    candidates = page_infos()
    entities = list(enumerate(draft.entities, 1))
    new_facts = [(index, fact) for index, fact in entities if fact.new]
    planned: set[str] = set()
    for index, fact in new_facts:
        _entity_page(fact.title, candidates, BatchLocation("entities", index, "title"), BatchPhase.PREFLIGHT,
                     new=True, planned=planned)
        candidates += (PageInfo("", "entities", fact.title),)
        planned.add(_title_key(fact.title))
    for index, fact in entities:
        _entity_id(fact.title, candidates, BatchLocation("entities", index, "title"), BatchPhase.PREFLIGHT)
    for index, metric in enumerate(draft.metrics, 1):
        for entry, title in enumerate(metric.links, 1):
            _entity_id(title, candidates, BatchLocation("metrics", index, "links", entry), BatchPhase.PREFLIGHT)
    for index, relation in enumerate(draft.relations, 1):
        _entity_id(relation.subject, candidates, BatchLocation("relations", index, "subject"), BatchPhase.PREFLIGHT)
        _entity_id(relation.object, candidates, BatchLocation("relations", index, "object"), BatchPhase.PREFLIGHT)

    phase = BatchPhase.TRANSLATION
    write_order = new_facts + [(index, fact) for index, fact in entities if not fact.new]
    for index, fact in write_order:
        location = BatchLocation("entities", index)
        page = _entity_page(fact.title, page_infos(), replace(location, field="title"), phase, new=fact.new)
        content = EntityFact(text=fact.text, identity=fact.identity).model_dump_json()
        yield DraftOperation(location, EditPage(page_id=None if page is None else page.id,
                                               anchor=f"实体:{fact.title}" if page is None else "追加事实",
                                               revision=None if page is None else 1, reason="按草稿中的明确证据逐条登记",
                                               content=content, citations=fact.citations))
    for index, metric in enumerate(draft.metrics, 1):
        location = BatchLocation("metrics", index)
        pages = page_infos()
        metric_links = [_entity_id(title, pages, replace(location, field="links", entry=entry), phase)
                        for entry, title in enumerate(metric.links, 1)]
        content_metric = MetricFact(name=metric.name, value=metric.value, currency=metric.currency, unit=metric.unit,
                                   period=metric.period, definition=metric.definition, nature=metric.nature, links=metric_links)
        yield DraftOperation(location, _source_edit("metrics", metric.source, content_metric, metric.citations, pages, location))
    for index, relation in enumerate(draft.relations, 1):
        location = BatchLocation("relations", index)
        pages = page_infos()
        content_relation = RelationFact(subject=_entity_id(relation.subject, pages, replace(location, field="subject"), phase),
                                       relation=relation.relation,
                                       object=_entity_id(relation.object, pages, replace(location, field="object"), phase),
                                       effective=relation.effective)
        yield DraftOperation(location, _source_edit("relations", relation.source, content_relation, relation.citations, pages, location))
    for index, issue in enumerate(draft.issues, 1):
        yield DraftOperation(BatchLocation("issues", index), issue)
    yield DraftOperation(BatchLocation(), Finish(result={"no_facts": [gap.model_dump() for gap in draft.no_facts]}
                                                  if draft.no_facts else {}))
