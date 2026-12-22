"""候选页和疑问的同组前后快照。只供本机恢复，不能作为普通执行记录展示。"""

import json
from collections.abc import Callable, Iterator, Mapping
from contextlib import ExitStack, contextmanager
from contextvars import ContextVar
from dataclasses import asdict
from hashlib import sha256
from typing import Any
from uuid import uuid4

from ..application.build_records import record
from .files import Evidence, Issue, PageInfo, PageSnapshot, Span
from .archive import ArchiveFailure, current_selected, restricted_value
from .protocol import JsonObject, RuntimeFailure, parse_object



def _encode(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), allow_nan=False)


def _digest(value: object) -> str:
    return sha256(_encode(value).encode()).hexdigest()


def arguments_digest(arguments: str) -> str:
    # 拒绝的参数也获得稳定凭据。有效对象按规范顺序编码，供应商工具编号不进入摘要。
    try:
        normalized: object = parse_object(arguments)
    except (ValueError, RecursionError, RuntimeFailure):
        normalized = arguments
    return _digest(normalized)


class ToolAction:
    """一次已获选响应中的同步工具执行。暂存状态不得跨异步等待。"""

    def __init__(self, identity: dict[str, object] | None = None) -> None:
        self.identity = identity
        self.result: JsonObject | None = None
        self.reused_result: JsonObject | None = None
        self.has_writes = False
        self.read_proof: dict[str, Any] | None = None
        self.replay_verified_read = False
        self.effects: list[dict[str, Any]] = []
        self.groups: list[dict[str, Any]] = []
        self.pages: dict[tuple[str, str], PageSnapshot] = {}
        self._keys: dict[str, tuple[str, int]] = {}
        self._prepare: list[Callable[[ExitStack], Callable[[], None]]] = []
        self._rollback: dict[object, Callable[[], None]] = {}
        self._after: list[Callable[[], None]] = []
        self.capture: Callable[[], dict[str, object]] | None = None
        self.state: dict[str, Any] = {}
        self.committed = False

    def _load(self, *, historical_read: bool = False) -> dict[str, Any]:
        reply: dict[str, Any] = {}
        if self.identity is not None:
            record("读取选定工具", **self.identity, historical_read=historical_read, reply=reply)
            if not reply.pop("checked", False):
                raise ArchiveFailure()
        return reply

    def load(self) -> None:
        persisted = self._load()
        self.result = persisted.get("result")
        self.has_writes = persisted.get("has_writes", False)
        self.read_proof = persisted.get("read_proof")
        self.effects = persisted.get("effects", [])
        self.state = persisted.get("state", {})

    def historical_page(self) -> tuple[PageSnapshot, int]:
        if self.read_proof is None:
            raise ArchiveFailure()
        key = self.read_proof["key"]
        packed = self._load(historical_read=True)["historical"]
        pages, _, revisions, _ = unpack({"page:" + key: packed})
        return pages[key], revisions[key]

    def note_read(self, page: PageSnapshot, revision: int, content_digest: str | None,
                  span: Span) -> None:
        if self.identity is not None and self.identity["tool"] in ("read", "read_lines"):
            packed = _pack(page, revision)
            self.read_proof = {"key": page.info.id, "snapshot": sha256(packed.encode()).hexdigest(),
                               "revision": revision, "content": content_digest, "start": span.start, "end": span.end}

    def enlist(
        self, owner: object, rollback: Callable[[], None],
        prepare: Callable[[ExitStack], Callable[[], None]] | None = None,
    ) -> None:
        if self.result is not None:
            raise ArchiveFailure()
        if owner not in self._rollback:
            self._rollback[owner] = rollback
            if prepare is not None:
                self._prepare.append(prepare)

    def is_enlisted(self, owner: object) -> bool:
        return owner in self._rollback

    def after_commit(self, callback: Callable[[], None]) -> None:
        self._after.append(callback)

    def note_effect(self, kind: str, *, recovery: object = None, **data: object) -> None:
        self.effects.append({"kind": kind, "data": data, "recovery": recovery})
        self.after_commit(lambda: record(kind, **data))

    def lookup_key(self, identity: object) -> dict[str, Any]:
        reply: dict[str, Any] = {}
        if self.identity is not None:
            record("读取业务动作", **self.identity, identity=_digest(identity), reply=reply)
            if not reply.pop("checked", False):
                raise ArchiveFailure()
        return reply

    def compare_key(
        self, key: object, value: object, *, current: object = None, present: bool = True,
    ) -> tuple[int, JsonObject | None]:
        """检查业务凭据，不改变当前动作，以便合并校验同一工具的多处写入。"""
        prior = self.lookup_key(key)
        if not prior:
            return 0, None
        if prior["value"] == _digest(value) and present:
            return prior["revision"], prior["result"]
        if current is None or prior["value"] != _digest(current):
            from .markdown_edit import PageTextError

            raise PageTextError("已提交的业务动作与现行证据或参数不一致，须按当前版本明确修订。")
        return prior["revision"], None

    def remember(self, key: object, value: object, *, current: object = None, present: bool = True) -> bool:
        """已授权且内容同值才复用。明确修订须带可核对的旧业务值。"""
        revision, result = self.compare_key(key, value, current=current, present=present)
        if result is not None:
            self.reused_result = result
            return False
        self.bind_key(key, value, expected=revision)
        return True

    def bind_key(self, key: object, value: object, *, expected: int = 0) -> None:
        identity = _digest(key)
        entry = (_digest(value), expected)
        if identity in self._keys and self._keys[identity] != entry:
            raise ArchiveFailure()
        self._keys[identity] = entry

    def complete(self, result: JsonObject) -> None:
        if self.identity is None:
            return
        if self.result is not None:
            if result != self.result:
                raise ArchiveFailure()
            return
        envelope = result.get("data")
        rejected = isinstance(envelope, dict) and envelope.get("ok") is False
        if self.committed or (rejected and (self.groups or self.effects or self._keys)):
            raise ArchiveFailure()
        # 受限数据只存构建所需的字段。出现无法原样恢复的内容时隔离本动作。
        finished = result.get("finished") is not None and not rejected
        if self.capture is not None and (self.groups or self.effects or finished):
            self.state = self.capture()
        proof = self.read_proof if not rejected else None
        actual = {"result": result, "effects": self.effects, "state": self.state, "read_proof": proof}
        if restricted_value(actual, (), []) != json.loads(_encode(actual)):
            raise ArchiveFailure()
        with ExitStack() as stack:
            install = [prepare(stack) for prepare in self._prepare]
            reply: dict[str, Any] = {}
            try:
                record("提交选定工具", **self.identity, result=result, effects=self.effects, groups=self.groups, state=self.state,
                       read_proof=proof, keys=[(key, value, expected) for key, (value, expected) in self._keys.items()], reply=reply)
                if not reply.get("receipt"):
                    raise ArchiveFailure()
            except (OSError, RuntimeFailure):
                # 事务回包未知时先确认原凭据。只对同一提案的回包丢失完成本地投影。
                observed = self._load()
                if (observed.get("result") != result or observed.get("effects") != json.loads(_encode(self.effects))
                        or observed.get("state") != json.loads(_encode(self.state))
                        or [group[0] for group in observed.get("groups", [])]
                        != [group["group_id"] for group in self.groups]):
                    raise
            self.committed = True
            for project in install:
                project()
            for notify in self._after:
                notify()

    def rollback(self) -> None:
        if not self.committed:
            for restore in reversed(tuple(self._rollback.values())):
                restore()


current_action: ContextVar[ToolAction | None] = ContextVar("选定工具操作", default=None)


@contextmanager
def operation(position: int, name: str, arguments: str) -> Iterator[ToolAction]:
    selected = current_selected.get()
    if selected is None:
        yield ToolAction()
        return
    if current_action.get() is not None:
        raise ArchiveFailure()
    action = ToolAction({"round_id": selected.round_id, "request_key": selected.request_key,
                         "task_id": selected.task_id, "position": position, "tool": name,
                         "arguments_digest": arguments_digest(arguments)})
    action.load()
    token = current_action.set(action)
    try:
        yield action
    finally:
        current_action.reset(token)
        action.rollback()



def resolution_value(issue: Issue) -> tuple[object, ...]:
    return (issue.outcome, issue.target, issue.reason, issue.resolution_facts,
            sorted(issue.resolution_citations), issue.resolution_needed)


def _pack(value: Issue | PageSnapshot, revision: int) -> str:
    data = asdict(value)
    # 维护字段未设置时仍使用旧回执的字面格式，保持已存回读摘要一致。
    if isinstance(value, PageSnapshot):
        if value.info.file_name is None:
            del data["info"]["file_name"]
        if value.inherited_bytes is None:
            del data["inherited_bytes"]
        else:
            data["inherited_bytes"] = value.inherited_bytes.decode("utf-8")
        if value.renamed_from is None:
            del data["renamed_from"]
    elif value.has_original_resolution is False:
        del data["has_original_resolution"]
    return json.dumps([revision, data], ensure_ascii=False, sort_keys=True, separators=(",", ":"))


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
    payload = dict(group_id=group, operation=operation, call_id=call_id, before=before, after=after,
                   reads=reads, evidence=evidence)
    action = current_action.get()
    if action is None:
        record("暂存候选操作", **payload)
    else:
        action.groups.append(payload)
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
                file_name, inherited, renamed = info.get("file_name"), data.get("inherited_bytes"), data.get("renamed_from")
                if any(value is not None and not isinstance(value, str) for value in (file_name, inherited, renamed)):
                    raise ValueError
                page = PageSnapshot(PageInfo(**info), tuple(data["lines"]), evidence, data["source_doc_id"],
                                    inherited_bytes=inherited.encode("utf-8") if inherited is not None else None,
                                    renamed_from=renamed)
                if key != "page:" + page.info.id or _pack(page, revision) != payload:
                    raise ValueError
                pages[page.info.id] = page
                revisions[page.info.id] = revision
            else:
                values: dict[str, Any] = {k: tuple(v) if isinstance(v, list) else v for k, v in data.items()}
                if type(values.get("has_original_resolution", False)) is not bool:
                    raise ValueError
                issue = Issue(**values)
                if key != "issue:" + issue.id or _pack(issue, revision) != payload:
                    raise ValueError
                issues[issue.id] = issue
                issue_revisions[issue.id] = revision
    except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
        raise RuntimeFailure("INVALID_RESULT") from None
    return pages, issues, revisions, issue_revisions
