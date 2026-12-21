"""候选页和疑问的同组前后快照。只供本机恢复，不能作为普通执行记录展示。"""

import json
from collections.abc import Mapping
from dataclasses import asdict
from typing import Any
from uuid import uuid4

from ..application.build_records import record
from .files import Evidence, Issue, PageInfo, PageSnapshot, Span
from .protocol import RuntimeFailure


def _pack(value: Issue | PageSnapshot, revision: int) -> str:
    return json.dumps([revision, asdict(value)], ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def stage(
    pages: Mapping[str, PageSnapshot], issues: Mapping[str, Issue], next_pages: Mapping[str, PageSnapshot],
    next_issues: Mapping[str, Issue], revisions: Mapping[str, int], issue_revisions: Mapping[str, int],
    operation: str, call_id: str | None, reads: object = (), evidence: object = (),
) -> str | None:
    before: dict[str, str] = {}
    after: dict[str, str] = {}
    for prefix, old, new, numbers in (("page:", pages, next_pages, revisions),
                                      ("issue:", issues, next_issues, issue_revisions)):
        for key in sorted(old.keys() | new.keys()):
            if old.get(key) == new.get(key):
                continue
            revision = numbers.get(key, 0)
            if key in old:
                before[prefix + key] = _pack(old[key], revision)
            if key in new:
                after[prefix + key] = _pack(new[key], revision + 1)
    if not before and not after:
        return None
    group = uuid4().hex
    record("暂存候选操作", group_id=group, operation=operation, call_id=call_id, before=before, after=after,
           reads=reads, evidence=evidence)
    return group


def unpack(entries: Mapping[str, str]) -> tuple[dict[str, PageSnapshot], dict[str, Issue], dict[str, int], dict[str, int]]:
    """只从复核过的提交链重建内存值，不信任原候选目录中的中间文件。"""
    pages: dict[str, PageSnapshot] = {}
    issues: dict[str, Issue] = {}
    revisions: dict[str, int] = {}
    issue_revisions: dict[str, int] = {}
    try:
        for key, payload in entries.items():
            revision, data = json.loads(payload)
            if type(revision) is not int or revision <= 0:
                raise ValueError
            if key.startswith("page:"):
                info = data["info"]
                info["aliases"] = tuple(info["aliases"])
                evidence = tuple(Evidence(item["id"], Span(**item["span"])) for item in data["evidence"])
                page = PageSnapshot(PageInfo(**info), tuple(data["lines"]), evidence, data["source_doc_id"])
                if key != "page:" + page.info.id or _pack(page, revision) != payload:
                    raise ValueError
                pages[page.info.id] = page
                revisions[page.info.id] = revision
            else:
                values: dict[str, Any] = {k: tuple(v) if isinstance(v, list) else v for k, v in data.items()}
                issue = Issue(**values)
                if key != "issue:" + issue.id or _pack(issue, revision) != payload:
                    raise ValueError
                issues[issue.id] = issue
                issue_revisions[issue.id] = revision
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise RuntimeFailure("INVALID_RESULT") from None
    return pages, issues, revisions, issue_revisions
