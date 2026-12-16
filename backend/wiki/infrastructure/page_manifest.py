"""复核待发布包与当前任务同源，供发布事务和已发布目录查询共用。"""

import json
import re
from pathlib import Path
from typing import Annotated
from urllib.parse import quote

from pydantic import BaseModel, ConfigDict, Field

from ..application.build_ports import ReleaseEvidence
from ..domain.materials import UncheckedRange
from ..domain.page_names import is_deferred_link_name
from ..domain.plan import validate_plan
from .material_files import SourceManifest, read_verified

_SYSTEM = frozenset({"wiki/_schema.md", "wiki/_index.md", "wiki/SKILL.md", "wiki/escalations.md"})
_CONTENT = re.compile(r"wiki/(entities|metrics|relations|open_questions)/[a-zA-Z0-9_-]+\.md")
_CITATION = re.compile(r"\[(d[0-9]+-c[0-9]+)\]")
_LINK = re.compile(r"\[\[([^\[\]\n]+)\]\]")
Identifier = Annotated[str, Field(pattern=r"^[a-zA-Z0-9_-]{1,128}$")]


class _Entry(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")


class PageEvidence(_Entry):
    cid: Identifier  # 本版本原文证据编号。
    start: int  # 页内事实起行，含首行，从一开始。
    end: int  # 页内事实末行，含尾行。


class PageEntry(_Entry):
    page_id: Identifier  # 稳定节点编号。
    title: str  # 展示标题，不能为空。
    category: str  # 中文分类。
    aliases: tuple[str, ...]  # 核验过的别名。
    path: str  # 相对版本目录的本地知识文件名。
    source_doc_id: Identifier | None  # 按来源记录的资料编号，共享实体为空。
    links: tuple[Identifier, ...]  # 页内可访问的其他节点。
    evidence: tuple[PageEvidence, ...]  # 实际写入页内的各处证据定位。


class PageManifest(_Entry):
    run_id: Identifier  # 清单绑定的唯一版本。
    pages: tuple[PageEntry, ...]  # 本版知识文件白名单。


class _Report(_Entry):
    expected: int  # 全部正文片段数。
    covered: int  # 已完整提取与核查的不同片段数。
    failures: list[str]  # 尚未解决的执行错误。
    issues: list[str]  # 业务疑问及处置摘要。
    checks: list[str]  # 实际执行的检查。
    unchecked: list[UncheckedRange] = Field(default_factory=list)  # 旧报告无此字段，表示无部分核查发布。


def delivery_text(body: str, page: PageEntry, manifest: PageManifest, *, strict: bool = False) -> str:
    """仅解析本页登记的同版链接，裸名有歧义时按本行分类及来源缩小范围。"""
    allowed = {item.page_id: item for item in manifest.pages if item.page_id in page.links}
    existing = {name for item in manifest.pages for name in (item.page_id, Path(item.path).stem)}
    resolved: set[str] = set()

    def resolve(match: re.Match[str]) -> str:
        name = match.group(1)
        candidates = [item for item in allowed.values() if Path(item.path).stem == name]
        if not candidates and name in allowed:
            candidates = [allowed[name]]  # 兼容旧版按页编号存储的正文。
        if len(candidates) > 1:
            prefix = body[body.rfind("\n", 0, match.start()) + 1:match.start()]
            by_category = [item for item in candidates if item.category in prefix]
            if by_category:
                candidates = by_category
            if len(candidates) > 1 and page.source_doc_id:
                candidates = [item for item in candidates if item.source_doc_id == page.source_doc_id]
        if not candidates and name not in existing and is_deferred_link_name(name):
            return f"{name}（待补知识页）"
        if len(candidates) != 1:
            if strict:
                raise ValueError("知识页裸名链接缺失、越界或不能唯一解析。")
            return name  # 不向旧版客户端交付可误跳转的链接。
        destination = candidates[0].page_id
        resolved.add(destination)
        return "[[" + quote(destination, safe="") + "]]"

    delivered = _LINK.sub(resolve, body)
    if strict and (resolved != set(page.links) or len(page.links) != len(resolved)):
        raise ValueError("实际知识链接与同版页面清单不符。")
    return delivered


def validate_pages(
    root: Path, sources: SourceManifest, content: bytes, digests: dict[str, str], *, publishing: bool = False,
) -> PageManifest:
    manifest = PageManifest.model_validate_json(content)
    ids = {page.page_id for page in manifest.pages}
    paths = {page.path for page in manifest.pages}
    if (manifest.run_id != sources.run_id or len(ids) != len(manifest.pages)
            or len({path.casefold() for path in paths}) != len(manifest.pages)
            or not _SYSTEM <= paths or paths != set(digests)):
        raise ValueError("知识页清单存在错版、重复、缺失或未审核的文件。")
    docs = {doc.doc_id for doc in sources.documents}
    citations = {item.cid for doc in sources.documents for item in doc.citations}
    directory = next(page for page in manifest.pages if page.path == "wiki/_index.md")
    content_pages = [page for page in manifest.pages if page.path not in _SYSTEM]
    if not {page.page_id for page in content_pages}.issubset(directory.links):
        raise ValueError("索引中缺少实际知识节点。")
    if not any(page.evidence for page in content_pages if not page.path.startswith("wiki/open_questions/")):
        raise ValueError("本次候选知识未形成任何可查证的业务事实。")
    for page in manifest.pages:
        if page.path not in _SYSTEM and not _CONTENT.fullmatch(page.path):
            raise ValueError("知识页位置未获授权。")
        if not page.title.strip() or not page.category.strip() or (
            page.source_doc_id is not None and page.source_doc_id not in docs
        ):
            raise ValueError("页面标题、分类或资料归属无效。")
        if page.path.startswith(("wiki/metrics/", "wiki/relations/", "wiki/open_questions/")) and not page.source_doc_id:
            raise ValueError("来源页没有登记资料。")
        body = read_verified(root, page.path, digests[page.path]).decode("utf-8")
        lines = body.splitlines()
        if not body.strip() or not set(page.links) <= ids or len(set(page.links)) != len(page.links):
            raise ValueError("知识页为空或存在无效链接。")
        delivery_text(body, page, manifest, strict=publishing)
        marks = {(index, cid) for index, line in enumerate(lines, 1) for cid in _CITATION.findall(line)}
        for evidence in page.evidence:
            if evidence.cid not in citations or not 1 <= evidence.start <= evidence.end <= len(lines):
                raise ValueError("页面引用不属于本次资料或超出页面行段。")
            if not any(f"[{evidence.cid}]" in line for line in lines[evidence.start - 1:evidence.end]):
                raise ValueError("指定行段中缺少对应证据编号。")
        if any(not any(e.cid == cid and e.start <= index <= e.end for e in page.evidence)
               for index, cid in marks):
            raise ValueError("知识正文中存在未登记的引用。")
    return manifest


def verify_release(
    root: Path, sources: SourceManifest, batches: bytes, proof: ReleaseEvidence,
) -> tuple[UncheckedRange, ...]:
    """用登记过的批次清单复算范围，校验内容与审核时的摘要是否一致。"""
    value = json.loads(batches)
    if value["run_id"] != sources.run_id or proof.run_id != sources.run_id:
        raise ValueError("构建审核与资料编号不符。")
    batch_ids = tuple(item["batch_id"] for item in value["batches"])
    fragments = [part["fragment_id"] for item in value["batches"] for part in item["fragments"]]
    expected = set(fragments)
    reviewed = set(proof.analyzed)
    checked = {part["fragment_id"] for batch in value["batches"] if batch["batch_id"] in reviewed
               for part in batch["fragments"]}
    if (not expected or len(expected) != len(fragments) or expected != proof.extracted
            or not checked or checked != proof.checked or len(reviewed) != len(proof.analyzed)
            or not reviewed <= set(batch_ids)):
        raise ValueError("实际提取或核查范围与批次记录不一致。")
    names = {doc.doc_id: doc.name for doc in sources.documents}
    unchecked = tuple(
        UncheckedRange(part["doc_id"], names[part["doc_id"]], batch["batch_id"],
                       part["fragment_id"], part["start"], part["end"])
        for batch in value["batches"] if batch["batch_id"] not in reviewed for part in batch["fragments"]
    )
    paths = proof.digests.copy()
    plan = read_verified(root, "plan.json", paths.pop("plan.json"))
    validate_plan(plan.decode("utf-8"), batch_ids)
    report = _Report.model_validate_json(read_verified(root, "report.json", paths.pop("report.json")))
    if (report.failures or not report.checks or report.expected != len(expected)
            or report.covered != len(checked) or tuple(report.unchecked) != unchecked):
        raise ValueError("构建报告未通过发布核验。")
    pages = read_verified(root, "pages.json", paths.pop("pages.json"))
    validate_pages(root, sources, pages, paths, publishing=True)
    return unchecked
