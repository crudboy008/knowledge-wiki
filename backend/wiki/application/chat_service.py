"""按会话串行受理两种只读问答，提交终态后通知订阅者。"""

import asyncio
import logging
import re
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field, replace
from hashlib import sha256
from time import monotonic
from typing import Literal, NotRequired, TypedDict, cast
from uuid import uuid4

from ..domain.materials import BuildError
from ..infrastructure.chat_repository import (
    Answer, Chat, ChatRepository, ChatTransaction, Problem, Sources, Turn,
)
from ..infrastructure.knowledge_store import KnowledgeStore
from ..runtime.protocol import RuntimeFailure
from .inquiry_observation import InquiryCapture, observe_inquiry
from .inquiry_port import (
    InquiryIdentity, InquiryObserver, InquiryPort, InquiryProgress, InquiryRequest, InquiryResult, Mode, ObserverFactory,
    RetrievalEvent,
)
from .reader import Evidence

_LOG = logging.getLogger(__name__)
_HISTORY_TURNS = 6  # 同一会话供补全指代的最近轮次上限。
_HISTORY_CHARS = 1600  # 补全所用的历史用户提问字符预算，不含当前问题。
_HEARTBEAT_SECONDS = 15  # 空闲 SSE 的注释心跳，不增加事件序号。
_REFERENCE_MARK = re.compile(r"\[([1-9][0-9]*)\]")


AnswerProgressKind = Literal["preview", "retrieval", "retrieval_done", "delta"]
AnswerEventKind = Literal[AnswerProgressKind, "done", "failed", "stopped"]


class AnswerEvent(TypedDict):
    chat_id: str  # 所属会话编号。
    turn_no: int  # 所属轮次，从一开始。
    mode: Mode  # 本次只读执行所属查询侧。
    stream_id: str  # 本次执行流编号。
    seq: int  # 流内事件序号，从一开始。
    kind: AnswerEventKind  # 临时预览、查读进度、已核验正文增量或最终业务状态。
    delta: str | None  # 保留空格和换行，临时预览中的空值表示清除。
    result: Answer | None  # 权威终态快照，仅终态事件携带。
    retrieval: NotRequired[RetrievalEvent]  # 单项已脱敏的纯文本记录，仅实时查读事件携带。


@dataclass
class _Flow:
    chat_id: str  # 所属会话编号。
    turn_no: int  # 所属轮次。
    mode: Mode  # 所属查询侧。
    stream_id: str  # 本次唯一执行流编号。
    stop: asyncio.Event = field(default_factory=asyncio.Event)  # 通知执行引擎结束在途调用。
    changed: asyncio.Event = field(default_factory=asyncio.Event)  # 唤醒订阅者读取新事件。
    events: list[AnswerEvent] = field(default_factory=list)  # 终态提交前保留过程事件，支持同流重连。
    final: AnswerEvent | None = None  # 当前订阅者使用的唯一终态。
    started: float | None = None  # 单调时钟的启动点，尚在排队时为空。
    progress: InquiryProgress = field(default_factory=InquiryProgress)  # 仅本流的追踪号和首读补全问题。
    capture: InquiryCapture = field(default_factory=InquiryCapture)  # 全部已脱敏查读事件随本流提交。
    archive_observer: InquiryObserver | None = None  # 独立评测可选归档出口。
    live_retrieval: bool = False  # 仅普通应用在活动流中发布已脱敏查读记录。
    interrupted: bool = False  # 当前无法确认提交状态时关闭订阅，客户端读取快照。

    def event(
        self, seq: int, *, kind: AnswerEventKind = "delta", delta: str | None = None, result: Answer | None = None,
        retrieval: RetrievalEvent | None = None,
    ) -> AnswerEvent:
        if result is not None:
            status = result["status"]
            if status not in ("done", "failed", "stopped"):
                raise ValueError("只能发送已提交的执行终态。")
            kind = status
        event: AnswerEvent = {"chat_id": self.chat_id, "turn_no": self.turn_no, "mode": self.mode,
                             "stream_id": self.stream_id, "seq": seq, "kind": kind, "delta": delta, "result": result}
        if retrieval is not None:
            event["retrieval"] = retrieval
        return event

    def append(
        self, kind: AnswerProgressKind, delta: str | None = None, *, retrieval: RetrievalEvent | None = None,
    ) -> None:
        if self.stop.is_set() or self.final is not None:
            return
        self.events.append(self.event(len(self.events) + 1, kind=kind, delta=delta, retrieval=retrieval))
        self.changed.set()

    def elapsed(self) -> int | None:
        return None if self.started is None else int((monotonic() - self.started) * 1000)

    def observe(self, kind: str, data: dict[str, object]) -> None:
        if self.stop.is_set() or self.final is not None:
            return
        # 每个观察方独立，即使一个处理异常或修改副本，也不影响另一个和答题。
        previous_count = len(self.capture.events)
        if not observe_inquiry(self.capture.record, kind, data):
            self.capture.incomplete = True
        elif self.live_retrieval and len(self.capture.events) > previous_count:
            self.append("retrieval", retrieval=self.capture.events[-1])
        if self.archive_observer is not None:
            observe_inquiry(self.archive_observer, kind, data)


@dataclass(frozen=True)
class _Receipt:
    fingerprint: str  # 请求规范化内容的摘要，用于识别动作键冲突。
    chat_id: str  # 受理结果所属会话，用于删除时清理。
    snapshot: Chat | Turn | None  # 首次受理快照，删除会话后只保留去重记录。


def _invalid_result() -> BuildError:
    return BuildError(502, "INVALID_RESULT", "本次回答或引用未通过核对，请重新发起。")


def _failure_locations(error: BaseException) -> list[str]:
    """沿真实异常链保留项目内位置。绝不读取源行、局部变量、请求、正文和上游异常文本。"""
    locations: list[str] = []
    seen: set[int] = set()
    current: BaseException | None = error
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        frame = current.__traceback__
        while frame is not None:
            code = frame.tb_frame.f_code
            module = frame.tb_frame.f_globals.get("__name__", "")
            if isinstance(module, str) and module.startswith("backend.wiki."):
                location = f"{module.rsplit('.', 1)[-1]}.py {code.co_name} {frame.tb_lineno}"
                if location not in locations:
                    locations.append(location)
            frame = frame.tb_next
        current = current.__cause__ or current.__context__
    return locations


def _record_failure(flow: _Flow, error: Exception, problem: Problem) -> None:
    """以界面追踪号关联本机错误日志。不给浏览器暴露服务器路径。"""
    locations = _failure_locations(error)
    _LOG.warning(
        "问答失败 追踪号=%s 侧=%s 轮次=%d 错误码=%s 位置=%s",
        problem["request_id"], flow.mode, flow.turn_no, problem["code"], " → ".join(locations) or "未捕获项目栈",
        extra={"inquiry_failure": {"追踪号": problem["request_id"], "侧": flow.mode, "轮次": flow.turn_no,
                                   "错误码": problem["code"], "校验位置": locations}},
    )


def _problem(error: Exception, request_id: str) -> Problem:
    if isinstance(error, RuntimeFailure):
        if error.code in ("UPSTREAM_ERROR", "UPSTREAM_TIMEOUT"):
            code, message = "MODEL_UNAVAILABLE", str(error)
        elif error.code in ("FORBIDDEN", "NOT_FOUND"):
            code, message = "ACCESS_DENIED", "检索目标超出本轮授权范围。"
        else:
            code, message = error.code, str(error)
    elif isinstance(error, BuildError) and error.code == "INVALID_RESULT":
        code, message = error.code, str(error)
    elif isinstance(error, BuildError) and error.code == "STORAGE_ERROR":
        code, message = error.code, "本地会话或版本存储暂不可用。"
    else:
        code, message = "MODEL_UNAVAILABLE", "本次问答执行中断，请重新发起。"
    return {"code": code, "message": message, "request_id": request_id,
            "retryable": code in ("MODEL_UNAVAILABLE", "STORAGE_ERROR"), "items": []}


def _validate_result(
    database: ChatTransaction, request: InquiryRequest, result: InquiryResult, checked_text: str,
) -> tuple[InquiryResult, list[Evidence]]:
    if (not result.answer.strip() or result.answer != checked_text
            or any(not step.strip() for step in result.trace)
            or (result.tokens is not None and (type(result.tokens) is not int or result.tokens < 0))):
        raise _invalid_result()
    resolved = result.resolved_question.strip() if result.resolved_question else None
    if request.mode == "raw" and resolved != request.question:
        raise _invalid_result()
    unique: dict[str, Evidence] = {}  # 同一证据编号只登记一次，保持模型提供的顺序。
    for citation in result.citations:
        cid = citation["cid"]
        if cid in unique and unique[cid] != citation:
            raise _invalid_result()
        unique[cid] = citation
    try:
        citations = database.evidence(request.run_id, tuple(unique))
    except BuildError as error:
        if error.code == "NOT_FOUND":
            raise _invalid_result() from error
        raise
    if any(citation != unique[citation["cid"]] for citation in citations):
        raise _invalid_result()
    if tuple(dict.fromkeys(_REFERENCE_MARK.findall(result.answer))) != tuple(map(str, range(1, len(citations) + 1))):
        raise _invalid_result()
    # 运行时标记未核验的引证，已核验的引用仍随正文交付。
    evidence: Literal["cited", "unverified"] = "cited" if citations and result.evidence != "unverified" else "unverified"
    return replace(result, resolved_question=resolved or None, evidence=evidence, gap=None), citations


class ChatService:
    def __init__(
        self, store: KnowledgeStore, engine: InquiryPort, *, observer_factory: ObserverFactory | None = None,
        live_retrieval: bool = False,
    ) -> None:
        self._database = ChatRepository(store)  # 会话事务和已发布版本共用业务连接。
        self._engine = engine  # 仅接收当前侧授权输入的问答执行端口。
        self._observer_factory = observer_factory  # 普通聊天不绑定持久化诊断。
        self._live_retrieval = live_retrieval  # 独立评测的回答流沿用原有事件序列。
        self._receipts: dict[tuple[str, str, int, str], _Receipt] = {}  # 进程内按动作、资源和去重键保存受理回执。
        self._active: dict[str, _Flow] = {}  # 执行流编号到未结束的事件缓存。
        self._terminal_sequences: dict[tuple[str, str], int] = {}  # 已提交终态的序号，正文读权威快照。
        self._workers: set[asyncio.Task[None]] = set()  # 供应用退出时等待上游收尾。
        self._closed = False  # 进入应用关闭后停止受理执行。

    def _receipt(
        self, action: str, chat_id: str, turn_no: int, key: str, body: str,
    ) -> tuple[tuple[str, str, int, str], str, Chat | Turn | None]:
        if not key.strip():
            raise BuildError(422, "INVALID_INPUT", "请提供动作去重键。", ("Idempotency-Key",))
        scope = (action, chat_id, turn_no, key)
        fingerprint = sha256(body.encode("utf-8")).hexdigest()
        receipt = self._receipts.get(scope)
        if receipt is None:
            return scope, fingerprint, None
        if receipt.fingerprint != fingerprint:
            raise BuildError(409, "KEY_CONFLICT", "同一动作去重键已用于不同内容。")
        if receipt.snapshot is None:
            raise BuildError(404, "CHAT_NOT_FOUND", "会话已失效，请新建会话。")
        return scope, fingerprint, receipt.snapshot

    def chats(self, run_id: str) -> list[Chat]:
        with self._database.transaction() as database:
            return database.chats(run_id)

    def create(self, run_id: str, key: str) -> Chat:
        scope, fingerprint, previous = self._receipt("create", "", 0, key, run_id)
        if previous is not None and "run_id" in previous:
            self._require_access(previous["chat_id"])
            return cast(Chat, previous)
        with self._database.transaction() as database:
            chat = database.create(uuid4().hex, run_id)
        self._receipts[scope] = _Receipt(fingerprint, chat["chat_id"], chat)
        return chat

    def chat(self, chat_id: str) -> Chat:
        with self._database.transaction() as database:
            return database.chat(chat_id)

    def _require_access(self, chat_id: str) -> None:
        with self._database.transaction() as database:
            database.require_access(chat_id)

    def rename(self, chat_id: str, title: str) -> Chat:
        with self._database.transaction() as database:
            return database.rename(chat_id, title)

    def delete(self, chat_id: str) -> None:
        with self._database.transaction() as database:
            database.delete(chat_id)
        for scope, receipt in self._receipts.items():
            if receipt.chat_id == chat_id:
                self._receipts[scope] = replace(receipt, snapshot=None)
        for key in list(self._terminal_sequences):
            if key[0] == chat_id:
                del self._terminal_sequences[key]

    def turn(self, chat_id: str, turn_no: int) -> Turn:
        with self._database.transaction() as database:
            return database.turn(chat_id, turn_no)

    def turns(self, chat_id: str) -> list[Turn]:
        with self._database.transaction() as database:
            return database.turns(chat_id)

    def sources(self, chat_id: str) -> Sources:
        with self._database.transaction() as database:
            return database.sources(chat_id)

    def ask(self, chat_id: str, question: str, key: str) -> Turn:
        scope, fingerprint, previous = self._receipt("ask", chat_id, 0, key, question)
        if previous is not None and "turn_no" in previous:
            self._require_access(chat_id)
            return cast(Turn, previous)
        self._require_open()
        with self._database.transaction() as database:
            chat = database.chat(chat_id)
            database.require_idle(chat_id)
            history = database.history(chat_id, _HISTORY_TURNS, _HISTORY_CHARS)
            turn_no = database.add_question(chat_id, question)
            flow = _Flow(chat_id, turn_no, "wiki", uuid4().hex)
            database.queue(chat_id, turn_no, flow.mode, flow.stream_id)
            snapshot = database.turn(chat_id, turn_no)
        self._receipts[scope] = _Receipt(fingerprint, chat_id, snapshot)
        self._launch(flow, InquiryRequest(chat["run_id"], "wiki", question, history))
        return snapshot

    def compare(self, chat_id: str, turn_no: int, key: str) -> Turn:
        scope, fingerprint, previous = self._receipt("compare", chat_id, turn_no, key, "")
        if previous is not None and "turn_no" in previous:
            self._require_access(chat_id)
            return cast(Turn, previous)
        self._require_open()
        with self._database.transaction() as database:
            chat = database.chat(chat_id)
            current = database.turn(chat_id, turn_no)
            raw = current["raw"]
            if current["wiki"]["status"] not in ("done", "failed", "stopped") or (
                raw is not None and raw["status"] == "done"
            ):
                raise BuildError(409, "STATE_CHANGED", "当前轮次不满足发起原文对照的条件。")
            database.require_idle(chat_id)
            question = (current["resolved_question"] or "").strip() or current["question"]
            flow = _Flow(chat_id, turn_no, "raw", uuid4().hex)
            database.queue(chat_id, turn_no, flow.mode, flow.stream_id)
            snapshot = database.turn(chat_id, turn_no)
        if raw is not None:
            self._terminal_sequences.pop((chat_id, raw["stream_id"]), None)
        self._receipts[scope] = _Receipt(fingerprint, chat_id, snapshot)
        self._launch(flow, InquiryRequest(chat["run_id"], "raw", question))
        return snapshot

    def stop(self, chat_id: str, turn_no: int, stream_id: str, key: str) -> Turn:
        scope, fingerprint, previous = self._receipt("stop", chat_id, turn_no, key, stream_id)
        if previous is not None and "turn_no" in previous:
            self._require_access(chat_id)
            return cast(Turn, previous)
        flow = self._active.get(stream_id)
        with self._database.transaction() as database:
            database.require_access(chat_id)
            row = database.stream(chat_id, turn_no, stream_id)
            if not database.terminate(
                chat_id, stream_id, "stopped", flow.elapsed() if flow else None,
                resolved=flow.progress.resolved_question if flow else None,
                retrieval_events=flow.capture.terminal("stopped", None) if flow else None,
                tokens=flow.capture.tokens if flow else None,
            ):
                raise BuildError(409, "STATE_CHANGED", "目标流已结束，请读取当前轮次。")
            snapshot = database.turn(chat_id, turn_no, verify=False)
        self._receipts[scope] = _Receipt(fingerprint, chat_id, snapshot)
        answer = snapshot["wiki"] if row["mode"] == "wiki" else snapshot["raw"]
        if flow is not None and answer is not None:
            flow.stop.set()
            self._publish_terminal(flow, answer)
        return snapshot

    def _require_open(self) -> None:
        if self._closed:
            raise BuildError(409, "STATE_CHANGED", "会话执行服务正在关闭。")

    def _launch(self, flow: _Flow, request: InquiryRequest) -> None:
        flow.progress = request.progress
        flow.live_retrieval = self._live_retrieval
        flow.progress.observer = flow.observe
        if self._observer_factory is not None:
            try:
                flow.archive_observer = self._observer_factory(InquiryIdentity(
                    request.run_id, flow.chat_id, flow.turn_no, flow.mode, flow.stream_id, flow.progress.request_id,
                ))
            except (Exception, asyncio.CancelledError):
                _LOG.warning("问答诊断初始化失败，记录缺失 追踪号=%s", flow.progress.request_id)
        self._active[flow.stream_id] = flow
        task = asyncio.create_task(self._execute(flow, request))
        self._workers.add(task)
        task.add_done_callback(self._workers.discard)

    async def _execute(self, flow: _Flow, request: InquiryRequest) -> None:
        verified_chunks: list[str] = []  # 实时查读模式等终态提交后按原分段顺序发布。

        async def emit(text: str) -> None:
            if not text:
                return
            if flow.live_retrieval:
                verified_chunks.append(text)
            else:
                flow.append("delta", text)

        async def preview(text: str | None) -> None:
            if text != "":
                flow.append("preview", text)

        try:
            with self._database.transaction() as database:
                if not database.start(flow.stream_id):
                    return
            flow.started = monotonic()
            flow.progress.preview = preview
            result = await self._engine.answer(request, emit, flow.stop)
            if flow.stop.is_set():
                return
            checked_text = "".join(verified_chunks) if flow.live_retrieval else "".join(
                event["delta"] or "" for event in flow.events if event["kind"] == "delta"
            )
            with self._database.transaction() as database:
                validated, citations = _validate_result(database, request, result, checked_text)
                if not database.complete(flow.chat_id, flow.turn_no, flow.mode, flow.stream_id, request.run_id,
                                         validated, citations, flow.elapsed() or 0,
                                         retrieval_events=flow.capture.terminal("done", None, len(citations))):
                    return
                answer = database.answer(database.stream(flow.chat_id, flow.turn_no, flow.stream_id), request.run_id)
            if flow.live_retrieval:
                # 整轮已经停止调用工具且提交成功。成功信号与原分段一起交付，避免校验或落库失败后误闪。
                flow.append("retrieval_done")
                for chunk in verified_chunks:
                    flow.append("delta", chunk)
            self._publish_terminal(flow, answer)
        except asyncio.CancelledError:
            if not flow.stop.is_set():
                self._fail(flow, request.run_id, RuntimeError("执行已中断。"))
            raise
        except Exception as error:
            if not flow.stop.is_set():
                self._fail(flow, request.run_id, error)
        finally:
            flow.progress.preview = None
            flow.progress.observer = None

    def _fail(self, flow: _Flow, run_id: str, error: Exception) -> None:
        problem = _problem(error, flow.progress.request_id)
        _record_failure(flow, error, problem)
        try:
            with self._database.transaction() as database:
                if not database.terminate(
                    flow.chat_id, flow.stream_id, "failed", flow.elapsed(), problem,
                    resolved=flow.progress.resolved_question,
                    retrieval_events=flow.capture.terminal("failed", problem["message"]),
                    tokens=flow.capture.tokens,
                ):
                    return
                answer = database.answer(database.stream(flow.chat_id, flow.turn_no, flow.stream_id), run_id)
        except BuildError:
            flow.interrupted = True
            flow.changed.set()
            return
        self._publish_terminal(flow, answer)

    def _publish_terminal(self, flow: _Flow, answer: Answer) -> None:
        # 只写已提交的实际终态。终止、引用校验失败时不能把模型草稿当成已交付引文。
        if flow.archive_observer is not None:
            observe_inquiry(flow.archive_observer, "终态", {
                "状态": answer["status"],
                "错误码": answer["error"]["code"] if answer["error"] else None,
                "错误说明": answer["error"]["message"] if answer["error"] else None,
                "最终引用编号": [entry["cid"] for entry in answer["citations"]],
                "回答": answer["answer"], "引文": answer["citations"],
                "耗时毫秒": answer["elapsed_ms"], "词元": answer["tokens"],
            })
        sequence = len(flow.events) + 1
        flow.final = flow.event(sequence, result=answer)
        self._terminal_sequences[flow.chat_id, flow.stream_id] = sequence
        self._active.pop(flow.stream_id, None)
        flow.events = []  # 释放服务缓存，已有订阅者可先送完自己持有的原列表。
        flow.changed.set()

    def events(self, chat_id: str, turn_no: int, stream_id: str, after: int) -> AsyncGenerator[AnswerEvent | None, None]:
        with self._database.transaction() as database:
            database.require_access(chat_id)
            row = database.stream(chat_id, turn_no, stream_id)
            flow = self._active.get(stream_id)
            if row["status"] in ("done", "failed", "stopped"):
                chat = database.chat(chat_id, verify=False)
                answer = database.answer(row, chat["run_id"])
                terminal = self._terminal_sequences.get((chat_id, stream_id), 1)
                if after > terminal:
                    raise BuildError(409, "STATE_CHANGED", "事件游标超出目标流，请读取当前轮次。")
                completed = _Flow(chat_id, turn_no, answer["mode"], stream_id)
                completed.final = completed.event(terminal, result=answer)
                return self._follow(completed, completed.events, after)
            if flow is None or flow.interrupted or after > len(flow.events):
                raise BuildError(409, "STATE_CHANGED", "目标流或事件游标不可用，请读取当前轮次。")
            return self._follow(flow, flow.events, after)

    async def _follow(self, flow: _Flow, events: list[AnswerEvent], after: int) -> AsyncGenerator[AnswerEvent | None, None]:
        while True:
            try:
                self._require_access(flow.chat_id)
            except BuildError:
                return  # 下架后停止向已订阅的连接交付，保留服务内的会话记录。
            final = flow.final
            # 停止或失败后，较慢的订阅也直接收到终态，跳过剩余的未完成正文。
            if final is not None and (final["kind"] in ("failed", "stopped") or after >= len(events)):
                if final["seq"] > after:
                    yield final
                return
            if after < len(events):
                event = events[after]
                after = event["seq"]
                yield event
                continue
            if flow.interrupted:
                return
            flow.changed.clear()
            try:
                await asyncio.wait_for(flow.changed.wait(), _HEARTBEAT_SECONDS)
            except TimeoutError:
                yield None

    async def close(self) -> None:
        self._closed = True
        for flow in list(self._active.values()):
            flow.stop.set()
            flow.interrupted = True
            flow.changed.set()
        workers = tuple(self._workers)
        for task in workers:
            task.cancel()
        await asyncio.gather(*workers, return_exceptions=True)
        self._active.clear()
