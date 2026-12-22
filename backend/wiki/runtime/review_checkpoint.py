"""记录核查实际读过的候选区间，在当前尝试提交前核对发生变化的依据。"""

import json
from collections.abc import Iterator, Mapping
from dataclasses import asdict, dataclass

from ..domain.materials import digest
from .files import Evidence, PageSnapshot, Span, _covered
from .schema import AnalyzerResult


@dataclass(frozen=True)
class ReviewRead:
    key: str  # 实际读取的页号。
    revision: int  # 查读时的候选修订，重建副本后另行计数。
    start: int  # 首行，从一开始。
    end: int  # 末行，包含该行。
    stamp: str  # 所读正文、原件归属与重叠证据的联合摘要。

    @classmethod
    def capture(cls, key: str, revision: int, span: Span, lines: tuple[str, ...],
                evidence: tuple[Evidence, ...], source: str | None) -> "ReviewRead":
        references = sorted((e.id, e.span.start, e.span.end) for e in evidence
                            if e.span.start <= span.end and span.start <= e.span.end)
        value = json.dumps([key, source, span.start, span.end, lines, references], ensure_ascii=False)
        return cls(key, revision, span.start, span.end, digest(value.encode()))


def valid_reads(reads: tuple[ReviewRead, ...], pages: Mapping[str, PageSnapshot]) -> bool:
    return next(stale_reads(reads, pages), None) is None


def stale_reads(reads: tuple[ReviewRead, ...], pages: Mapping[str, PageSnapshot]) -> Iterator[ReviewRead]:
    """当前尝试交卷前检查较旧查读是否已被同次更新的有效回读替代。"""
    # 从最后回执倒查，按页和修订分组。只有实际读到且仍与现稿一致的行段可参与覆盖。
    verified: dict[str, dict[int, list[Span]]] = {}
    for item in reversed(reads):
        page = pages.get(item.key)
        if (page is None or page.info.id != item.key or type(item.revision) is not int or item.revision < 1
                or type(item.start) is not int or type(item.end) is not int
                or not 1 <= item.start <= item.end):
            yield item
            continue
        if item.end > len(page.lines):
            # 纯导航可因合并条目而缩短。只有本批在此后完整读过同一版新目录才替代原查读。
            if (item.key == "_index" and page.info.category == "index" and page.lines
                    and not page.evidence and page.source_doc_id is None
                    and any(revision > item.revision and _covered(ranges, Span(1, len(page.lines)))
                            for revision, ranges in verified.get(item.key, {}).items())):
                continue
            yield item
            continue
        current = ReviewRead.capture(item.key, item.revision, Span(item.start, item.end),
                                     page.lines[item.start - 1:item.end], page.evidence, page.source_doc_id)
        versions = verified.setdefault(item.key, {})
        span = Span(item.start, item.end)
        if current == item:
            versions.setdefault(item.revision, []).append(span)
        elif not any(revision > item.revision and _covered(ranges, span)
                     for revision, ranges in versions.items()):
            yield item


@dataclass(frozen=True)
class ReviewProof:
    result: AnalyzerResult  # 已通过正式提交校验的核查结果。
    reads: tuple[ReviewRead, ...]  # 逐个实际读过的页内区间。

    def payload(self) -> dict[str, object]:
        return {"result": self.result.model_dump(mode="json"), "reads": [asdict(item) for item in self.reads]}

    @classmethod
    def parse(cls, data: dict[str, object]) -> "ReviewProof":
        ranges = data["reads"]
        if not isinstance(ranges, list):
            raise ValueError("缺少核查依赖。")
        proof = cls(AnalyzerResult.model_validate(data["result"]), tuple(ReviewRead(**item) for item in ranges))
        if proof.payload() != data:
            raise ValueError("核查依赖格式不符。")
        return proof
