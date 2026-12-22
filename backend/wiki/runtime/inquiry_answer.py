"""核验最后一轮无工具回复，只交付本侧真实查读的引证。"""

from __future__ import annotations

import re
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Literal

from ..application.inquiry_port import Judgment
from ..application.reader import Evidence
from .protocol import JsonObject, RuntimeFailure

_CITATION_ID = r"d[0-9]+-c[0-9]+"
_REFERENCE = re.compile(
    rf"\[\[(?P<double>{_CITATION_ID})\]\]|\[(?P<square>{_CITATION_ID})\]|［(?P<wide>{_CITATION_ID})］|【(?P<cjk>{_CITATION_ID})】"
    r"|\[(?P<number>\d+)\]"
    r"|(?P<unverified>(?<![a-zA-Z0-9_-])[dDｄＤ][0-9０-９]+[ \t]*[-－][ \t]*[cCｃＣ][0-9０-９]+"
    r"(?![a-zA-Z0-9_-]))"
)
_UNKNOWN_REFERENCE = "（引用未核验）"  # 保留模型写出的编号，将它与可跳转的真实证据区分。


class InquiryAnswerFailure(RuntimeFailure):
    """向日志和调用方提供固定的终答失败原因。"""

    def __init__(self, cause: Literal["empty", "mismatch"]) -> None:
        super().__init__("INVALID_RESULT")
        self.args = (
            "模型最后一轮未返回可交付的正文。"
            if cause == "empty" else "模型最后一轮的文本增量与完整回执不一致。",
        )


@dataclass(frozen=True)
class ParsedAnswer:
    answer: str  # 原有正文，仅区分真实引证、未核验引证和普通数字括号。
    evidence: Judgment  # 按真实引证情况生成的技术状态。
    citations: tuple[Evidence, ...]  # 已核对的真实引证，按首次出现排序。


class InquiryText:
    def __init__(
        self, emit: Callable[[str], Awaitable[None]], checkpoint: Callable[[], None],
        verify_citations: Callable[[tuple[str, ...]], Awaitable[tuple[Evidence, ...]]],
        *, preview: Callable[[str | None], Awaitable[None]] | None = None,
    ) -> None:
        self._emit = emit  # 最后一轮和引证都核实后交付正文。
        self._checkpoint = checkpoint  # 检查本侧停止和总时限。
        self._verify_citations = verify_citations  # 检查本侧查读回执及当前发布版本。
        self._preview = preview  # 暂时显示普通正文，带工具回执时清除。
        self._frames: list[str] = []  # 只暂存本轮普通文本，用于核对完整回执。
        self.result: ParsedAnswer | None = None  # 仅最终回执交付完成时设置。

    @property
    def preview_enabled(self) -> bool:
        return self._preview is not None

    def open_round(self) -> None:
        self._frames.clear()

    async def feed(self, delta: str) -> None:
        self._checkpoint()
        self._frames.append(delta)
        if delta and self._preview is not None:
            await self._preview(delta)

    async def discard_round(self) -> None:
        if self._preview is not None and any(self._frames):
            self._checkpoint()
            await self._preview(None)
            self._checkpoint()
        self._frames.clear()

    async def close_round(self, content: str | None) -> JsonObject:
        self._checkpoint()
        if content is None or not content.strip():
            raise InquiryAnswerFailure("empty")
        if self._frames and content != "".join(self._frames):
            raise InquiryAnswerFailure("mismatch")

        ids = tuple(dict.fromkeys(cid for match in _REFERENCE.finditer(content) if (cid := _reference_id(match))))
        citations = await self._verify_citations(ids) if ids else ()
        references = {citation["cid"]: position for position, citation in enumerate(citations, start=1)}
        unverified = False

        def render(match: re.Match[str]) -> str:
            nonlocal unverified
            if (number := match["number"]) is not None:
                # ASCII 数字括号保留给程序生成的引证序号。
                return f"［{number}］"
            if (cid := _reference_id(match)) is not None and cid in references:
                return f"[{references[cid]}]"
            unverified = True
            return f"{match[0]}{_UNKNOWN_REFERENCE}"

        answer = _REFERENCE.sub(render, content)
        evidence: Judgment = "cited" if citations and not unverified else "unverified"
        self._checkpoint()
        await self._emit(answer)
        self._checkpoint()
        self.result = ParsedAnswer(answer, evidence, citations)
        return {"answer": answer, "evidence": evidence, "citations": list(references), "gap": None}


def _reference_id(match: re.Match[str]) -> str | None:
    return match["double"] or match["square"] or match["wide"] or match["cjk"]
