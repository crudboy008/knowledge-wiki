"""同一数据库连接上的临时会话、轮次、资料及引用。"""

import json
import sqlite3
from collections.abc import Iterator, Sequence
from contextlib import contextmanager
from typing import Literal, NotRequired, TypedDict, cast

from ..application.inquiry_port import HistoryTurn, InquiryResult, Judgment, Mode, RetrievalEvent
from ..application.reader import Evidence
from ..domain.materials import BuildError, SourceInput, doc_summary
from .knowledge_store import KnowledgeStore, now, unavailable
from .library_repository import require_active_run
from .material_files import SourceManifest
from .version_reader import _locator

Status = Literal["queued", "running", "done", "failed", "stopped"]


class Problem(TypedDict):
    code: str  # 稳定错误编号。
    message: str  # 脱敏中文说明。
    request_id: str  # 本次失败的追踪编号。
    retryable: bool  # 是否允许恢复后重试。
    items: list[str]  # 资料或字段的问题清单。


class Chat(TypedDict):
    chat_id: str  # 当前服务进程的会话编号。
    run_id: str  # 会话绑定的已发布知识版本。
    title: str  # 显示标题，首次提问前可使用默认名称。
    updated_at: str  # 最后更新时间，协调世界时。


class PreviousRetrieval(TypedDict):
    stream_id: str  # 上次原文对照执行流编号。
    status: Literal["failed", "stopped"]  # 允许重试的上次终态。
    elapsed_ms: NotRequired[int | None]  # 该流的后端执行毫秒数，缺失表示没有记录。
    retrieval_events: list[RetrievalEvent]  # 独立展示，不能合入新流。


class Answer(TypedDict):
    mode: Mode  # 知识侧或原文侧。
    status: Status  # 本侧执行状态。
    answer: str | None  # 已校验的完整正文，仅成功时存在。
    evidence: Judgment | None  # 已完成回答的证据判定。
    citations: list[Evidence]  # 本侧的有序引用。
    elapsed_ms: int | None  # 本次执行耗时毫秒，未知为空。
    tokens: int | None  # 网关报告的实际词元数，未知为空。
    error: Problem | None  # 失败时的脱敏错误。
    trace: list[str]  # 经过脱敏的检索步骤。
    previous_retrievals: NotRequired[list[PreviousRetrieval]]  # 本轮原文重试前的历史记录。
    retrieval_events: NotRequired[list[RetrievalEvent]]  # 本流的脱敏检索明细，未采集时缺省。
    stream_id: str  # 独立执行流编号。


class Turn(TypedDict):
    chat_id: str  # 所属会话编号。
    turn_no: int  # 本会话轮次，从一开始。
    question: str  # 用户原始问题。
    resolved_question: str | None  # 补全后的完整问题，未明确为空。
    wiki: Answer  # 本轮的知识回答。
    raw: Answer | None  # 本轮的原文结果，未发起为空。
    gap: str | None  # 知识回答发现的未覆盖问题和补证要求。


class Use(TypedDict):
    turn_no: int  # 使用资料的轮次，从一开始。
    mode: Mode  # 资料使用所属查询侧。
    retrieved: bool  # 本次实际检索命中或读取原文。
    cited: bool  # 本轮本侧的答案引用了这份资料。


class Source(TypedDict):
    document: dict[str, object]  # 本版发布清单所载资料条目。
    uses: list[Use]  # 同一资料各轮两侧的使用记录。
    category: Literal["cited", "retrieved"]  # 引用优先于仅检索。


class Sources(TypedDict):
    complete: bool  # 汇总所涉及的已结束执行是否都有完整记录。
    items: list[Source]  # 按资料去重的可确认清单。


def _chat(row: sqlite3.Row) -> Chat:
    return {"chat_id": row["chat_id"], "run_id": row["run_id"],
            "title": row["title"] or "新对话", "updated_at": row["updated_at"]}


class ChatTransaction:
    def __init__(self, database: sqlite3.Connection, store: KnowledgeStore) -> None:
        self._db = database  # 当前线程持锁期间使用的业务连接。
        self._store = store  # 同一连接的已发布版本校验入口。
        self._versions: dict[str, tuple[SourceManifest, tuple[SourceInput, ...]]] = {}  # 单次事务内复用验证结果。

    def version(self, run_id: str) -> tuple[SourceManifest, tuple[SourceInput, ...]]:
        if run_id not in self._versions:
            self._versions[run_id] = self._store.published_sources(self._db, run_id)
        return self._versions[run_id]

    def chats(self, run_id: str) -> list[Chat]:
        require_active_run(self._db, run_id)
        self.version(run_id)
        return [_chat(row) for row in self._db.execute(
            "SELECT * FROM temp.chats WHERE run_id=? ORDER BY updated_at DESC, chat_id DESC", (run_id,),
        )]

    def create(self, chat_id: str, run_id: str) -> Chat:
        require_active_run(self._db, run_id)
        self.version(run_id)
        self._db.execute("INSERT INTO temp.chats VALUES (?, ?, NULL, ?)", (chat_id, run_id, now()))
        return self.chat(chat_id, verify=False)

    def chat(self, chat_id: str, *, verify: bool = True) -> Chat:
        row = self._db.execute("SELECT * FROM temp.chats WHERE chat_id=?", (chat_id,)).fetchone()
        if row is None:
            raise BuildError(404, "CHAT_NOT_FOUND", "会话已失效，请新建会话。")
        if verify:
            require_active_run(self._db, row["run_id"])
            self.version(row["run_id"])
        return _chat(row)

    def require_access(self, chat_id: str) -> None:
        require_active_run(self._db, self.chat(chat_id, verify=False)["run_id"])

    def rename(self, chat_id: str, title: str) -> Chat:
        self.chat(chat_id)
        self._db.execute("UPDATE temp.chats SET title=?,updated_at=? WHERE chat_id=? AND title IS NOT ?",
                         (title, now(), chat_id, title))
        return self.chat(chat_id, verify=False)

    def delete(self, chat_id: str) -> None:
        self.require_access(chat_id)
        self.require_idle(chat_id)
        self._db.execute("DELETE FROM temp.chats WHERE chat_id=?", (chat_id,))

    def require_idle(self, chat_id: str) -> None:
        if self._db.execute(
            "SELECT 1 FROM temp.answers WHERE chat_id=? AND status IN ('queued','running')", (chat_id,),
        ).fetchone() is not None:
            raise BuildError(409, "BUSY", "请等待本会话的活动执行结束。")

    def history(self, chat_id: str, max_turns: int, max_chars: int) -> tuple[HistoryTurn, ...]:
        rows = self._db.execute(
            "SELECT t.question FROM temp.turns t JOIN temp.answers a USING(chat_id,turn_no) "
            "WHERE t.chat_id=? AND a.mode='wiki' AND a.status='done' AND a.evidence<>'clarify' "
            "AND length(trim(t.resolved_question))>0 "
            "ORDER BY t.turn_no DESC LIMIT ?", (chat_id, max_turns),
        )
        history: list[HistoryTurn] = []  # 从最近一轮开始装入完整的用户提问，不读取历史答案。
        for row in rows:
            size = len(row[0])
            if size > max_chars:
                break
            max_chars -= size
            history.append(HistoryTurn(row[0]))
        return tuple(reversed(history))

    def add_question(self, chat_id: str, question: str) -> int:
        row = self._db.execute(
            "SELECT coalesce(max(turn_no),0)+1 FROM temp.turns WHERE chat_id=?", (chat_id,),
        ).fetchone()
        turn_no = cast(int, row[0])
        self._db.execute("INSERT INTO temp.turns(chat_id,turn_no,question) VALUES (?,?,?)",
                         (chat_id, turn_no, question))
        self._db.execute("UPDATE temp.chats SET title=coalesce(title,?),updated_at=? WHERE chat_id=?",
                         (question, now(), chat_id))
        return turn_no

    def queue(self, chat_id: str, turn_no: int, mode: Mode, stream_id: str) -> None:
        previous: list[PreviousRetrieval] = []
        if mode == "raw":
            # 仅带走本轮已结束流的脱敏查读过程，不复制模型输入、失败正文或引文。
            prior = self._db.execute(
                "SELECT stream_id,status,elapsed_ms,retrieval_events_json,previous_retrievals_json FROM temp.answers "
                "WHERE chat_id=? AND turn_no=? AND mode='raw' AND status IN ('failed','stopped')",
                (chat_id, turn_no),
            ).fetchone()
            if prior is not None:
                previous = json.loads(prior["previous_retrievals_json"])
                previous.append({"stream_id": prior["stream_id"], "status": prior["status"],
                                 "elapsed_ms": prior["elapsed_ms"],
                                 "retrieval_events": json.loads(prior["retrieval_events_json"] or "[]")})
            self._db.execute(
                "DELETE FROM temp.answers WHERE chat_id=? AND turn_no=? AND mode='raw' "
                "AND status IN ('failed','stopped')", (chat_id, turn_no),
            )
        self._db.execute(
            "INSERT INTO temp.answers(chat_id,turn_no,mode,status,stream_id,previous_retrievals_json) "
            "VALUES (?,?,?,'queued',?,?)",
            (chat_id, turn_no, mode, stream_id, json.dumps(previous, ensure_ascii=False)),
        )
        self._touch(chat_id)

    def _touch(self, chat_id: str) -> None:
        self._db.execute("UPDATE temp.chats SET updated_at=? WHERE chat_id=?", (now(), chat_id))

    def stream(self, chat_id: str, turn_no: int, stream_id: str) -> sqlite3.Row:
        self.chat(chat_id, verify=False)
        self._turn_row(chat_id, turn_no)
        row = self._db.execute("SELECT * FROM temp.answers WHERE chat_id=? AND turn_no=? AND stream_id=?",
                               (chat_id, turn_no, stream_id)).fetchone()
        if row is None:
            raise BuildError(409, "STATE_CHANGED", "目标流已变更，请读取当前轮次。")
        return cast(sqlite3.Row, row)

    def start(self, stream_id: str) -> bool:
        return self._db.execute(
            "UPDATE temp.answers SET status='running' WHERE stream_id=? AND status='queued'", (stream_id,),
        ).rowcount == 1

    def terminate(
        self, chat_id: str, stream_id: str, status: Literal["stopped", "failed"],
        elapsed_ms: int | None, error: Problem | None = None, *, resolved: str | None = None,
        retrieval_events: list[RetrievalEvent] | None = None, tokens: int | None = None,
    ) -> bool:
        cursor = self._db.execute(
            "UPDATE temp.answers SET status=?,elapsed_ms=?,error_json=?,retrieval_events_json=?,tokens=? "
            "WHERE stream_id=? AND status IN ('queued','running')",
            (status, elapsed_ms, json.dumps(error, ensure_ascii=False) if error else None,
             json.dumps(retrieval_events, ensure_ascii=False) if retrieval_events is not None else None,
             tokens, stream_id),
        )
        if cursor.rowcount == 1:
            if resolved:
                # 在胜出的终态事务内保留已有补全。迟到回调、原文执行均不能改写问题。
                self._db.execute(
                    "UPDATE temp.turns SET resolved_question=? WHERE chat_id=? AND turn_no=("
                    "SELECT turn_no FROM temp.answers WHERE chat_id=? AND stream_id=? AND mode='wiki')",
                    (resolved, chat_id, chat_id, stream_id),
                )
            self._touch(chat_id)
            return True
        return False

    def evidence(self, run_id: str, cids: Sequence[str]) -> list[Evidence]:
        if not cids:
            return []
        manifest, sources = self.version(run_id)
        documents = {document.doc_id: (document, source)
                     for document, source in zip(manifest.documents, sources, strict=True)}
        citations: list[Evidence] = []
        for cid in cids:
            row = self._db.execute("SELECT doc_id,as_of FROM main.citations WHERE run_id=? AND cid=?",
                                   (run_id, cid)).fetchone()
            if row is None:
                raise BuildError(404, "NOT_FOUND", "此版本没有该引用。")
            document, source = documents[row["doc_id"]]
            citation = next((entry for entry in document.citations if entry.cid == cid), None)
            if citation is None:
                raise unavailable()
            original = None
            if citation.en is not None:
                if source.en_bytes is None:
                    raise unavailable()
                original = _locator(source.en_bytes, citation.en)
            citations.append({"cid": cid, "doc_id": document.doc_id, "zh": _locator(source.zh_bytes, citation.zh),
                              "original": original, "as_of": row["as_of"] or None, "basis": None})
        return citations

    def complete(
        self, chat_id: str, turn_no: int, mode: Mode, stream_id: str, run_id: str, result: InquiryResult,
        citations: list[Evidence], elapsed_ms: int, *, retrieval_events: list[RetrievalEvent] | None = None,
    ) -> bool:
        cursor = self._db.execute(
            "UPDATE temp.answers SET status='done',answer=?,evidence=?,elapsed_ms=?,tokens=?,trace_json=?,"
            "trace_complete=?,retrieval_events_json=? WHERE stream_id=? AND status='running'",
            (result.answer, result.evidence, elapsed_ms, result.tokens, json.dumps(result.trace, ensure_ascii=False),
             int(result.retrieval_complete),
             json.dumps(retrieval_events, ensure_ascii=False) if retrieval_events is not None else None, stream_id),
        )
        if cursor.rowcount != 1:
            return False
        retrieved = set(result.retrieved_doc_ids)
        for doc_id in sorted(retrieved | {citation["doc_id"] for citation in citations}):
            self._db.execute("INSERT INTO temp.turn_sources VALUES (?,?,?,?,?,?)",
                             (chat_id, turn_no, mode, run_id, doc_id, int(doc_id in retrieved)))
        for position, citation in enumerate(citations, 1):
            self._db.execute("INSERT INTO temp.answer_citations VALUES (?,?,?,?,?,?,?)",
                             (chat_id, turn_no, mode, run_id, citation["doc_id"], citation["cid"], position))
        if mode == "wiki":
            self._db.execute("UPDATE temp.turns SET resolved_question=?,gap=? WHERE chat_id=? AND turn_no=?",
                             (result.resolved_question, result.gap, chat_id, turn_no))
        self._touch(chat_id)
        return True

    def _turn_row(self, chat_id: str, turn_no: int) -> sqlite3.Row:
        row = self._db.execute("SELECT * FROM temp.turns WHERE chat_id=? AND turn_no=?", (chat_id, turn_no)).fetchone()
        if row is None:
            raise BuildError(404, "NOT_FOUND", "本会话没有该轮次。")
        return cast(sqlite3.Row, row)

    def turn(self, chat_id: str, turn_no: int, *, verify: bool = True) -> Turn:
        chat = self.chat(chat_id, verify=verify)
        return self._turn(self._turn_row(chat_id, turn_no), chat["run_id"])

    def turns(self, chat_id: str) -> list[Turn]:
        chat = self.chat(chat_id)
        return [self._turn(row, chat["run_id"]) for row in self._db.execute(
            "SELECT * FROM temp.turns WHERE chat_id=? ORDER BY turn_no", (chat_id,),
        )]

    def _turn(self, row: sqlite3.Row, run_id: str) -> Turn:
        answers = {answer["mode"]: self.answer(answer, run_id) for answer in self._db.execute(
            "SELECT * FROM temp.answers WHERE chat_id=? AND turn_no=?", (row["chat_id"], row["turn_no"]),
        )}
        return {"chat_id": row["chat_id"], "turn_no": row["turn_no"], "question": row["question"],
                "resolved_question": row["resolved_question"], "wiki": answers["wiki"],
                "raw": answers.get("raw"), "gap": row["gap"]}

    def answer(self, row: sqlite3.Row, run_id: str) -> Answer:
        cids = [citation[0] for citation in self._db.execute(
            "SELECT cid FROM temp.answer_citations WHERE chat_id=? AND turn_no=? AND mode=? ORDER BY position",
            (row["chat_id"], row["turn_no"], row["mode"]),
        )]
        answer: Answer = {"mode": row["mode"], "status": row["status"], "answer": row["answer"],
                "evidence": row["evidence"], "citations": self.evidence(run_id, cids),
                "elapsed_ms": row["elapsed_ms"], "tokens": row["tokens"],
                "trace": json.loads(row["trace_json"]), "stream_id": row["stream_id"],
                "error": json.loads(row["error_json"]) if row["error_json"] else None}
        if row["previous_retrievals_json"] != "[]":
            answer["previous_retrievals"] = json.loads(row["previous_retrievals_json"])
        if row["retrieval_events_json"] is not None:
            answer["retrieval_events"] = json.loads(row["retrieval_events_json"])
        return answer

    def sources(self, chat_id: str) -> Sources:
        chat = self.chat(chat_id)
        manifest, sources = self.version(chat["run_id"])
        documents = {document.doc_id: doc_summary(document.doc_id, source)
                     for document, source in zip(manifest.documents, sources, strict=True)}
        complete = self._db.execute(
            "SELECT NOT EXISTS (SELECT 1 FROM temp.answers WHERE chat_id=? AND trace_complete=0)", (chat_id,),
        ).fetchone()[0]
        known: dict[str, Source] = {}  # 只收录实际引用或命中的资料。
        for row in self._db.execute(
            "SELECT s.doc_id,s.turn_no,s.mode,s.retrieved,EXISTS(SELECT 1 FROM temp.answer_citations c "
            "WHERE c.chat_id=s.chat_id AND c.turn_no=s.turn_no AND c.mode=s.mode AND c.doc_id=s.doc_id) AS cited "
            "FROM temp.turn_sources s WHERE s.chat_id=? ORDER BY s.turn_no,s.mode DESC,s.doc_id", (chat_id,),
        ):
            doc_id = row["doc_id"]
            if doc_id not in known:
                known[doc_id] = {"document": documents[doc_id], "uses": [], "category": "retrieved"}
            item = known[doc_id]
            item["uses"].append({"turn_no": row["turn_no"], "mode": row["mode"],
                                 "retrieved": bool(row["retrieved"]), "cited": bool(row["cited"])})
            if row["cited"]:
                item["category"] = "cited"
        return {"complete": bool(complete), "items": list(known.values())}


class ChatRepository:
    def __init__(self, store: KnowledgeStore) -> None:
        self._store = store  # 会话数据只使用知识库当前连接的临时表。

    @contextmanager
    def transaction(self) -> Iterator[ChatTransaction]:
        try:
            with self._store.transaction() as database:
                yield ChatTransaction(database, self._store)
        except (sqlite3.Error, OSError) as error:
            raise BuildError(500, "STORAGE_ERROR", "会话或版本数据暂不可读取或写入。") from error
