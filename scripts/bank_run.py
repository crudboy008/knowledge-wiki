"""从评测包读取正文和题目，通过独立服务执行逐题知识问答。"""

from __future__ import annotations

import json
import os
import re
import sys
import tempfile
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from time import sleep
from typing import TYPE_CHECKING, Any, cast
from urllib.parse import urlsplit
from uuid import uuid4

import httpx

from scripts.bank_evidence import require_evidence, source_version

from backend.wiki.domain.materials import digest
from backend.wiki.domain.preparation import normalize, text_lines
from backend.wiki.infrastructure.material_files import SourceManifest, read_source, run_directory

if TYPE_CHECKING:
    from scripts.bank_pack import EvaluationPack

if sys.platform == "win32":
    import msvcrt
else:
    import fcntl


_BUILD_ACTIVE = {"queued", "running"}  # 排队、执行中。
_BUILD_TERMINAL = {"ready", "failed", "incomplete", "cancelled"}  # 已发布、失败、未完成、已取消。
_ANSWER_ACTIVE = {"queued", "running"}  # 排队、执行中。
_ANSWER_TERMINAL = {"done", "failed", "stopped"}  # 完成、失败、停止。
_QUESTION_TERMINAL = {"已回答", "系统失败", "已停止", "记录丢失"}
_BUILD_POLL_SECONDS = 5
_ANSWER_POLL_SECONDS = 2


class EvaluationPaused(RuntimeError):
    """本次评测在已存档的边界停止，具体原因可复核。"""


class _ApiProblem(EvaluationPaused):
    def __init__(self, status: int | None, problem: dict[str, Any] | None) -> None:
        self.status = status  # HTTP 状态码，未收到可辨识的响应时为空。
        self.problem = problem  # 应用明确定义的脱敏错误，缺失时为空。
        if problem is not None:
            message = f"评测服务应答 HTTP {status}，{problem['code']}：{problem['message']}"
        elif status is None:
            message = "未能确认评测服务响应。"
        else:
            message = f"评测服务应答 HTTP {status}，缺少有效业务回执。"
        super().__init__(message)

    def record(self) -> dict[str, Any]:
        return {"HTTP状态": self.status, "接口错误": self.problem, "说明": str(self)}

    @property
    def rejected(self) -> bool:
        """仅将应用明确返回的客户端错误判断为已拒绝。"""
        return self.status is not None and 400 <= self.status < 500 and self.problem is not None


@dataclass(frozen=True)
class _InputDocument:
    source_code: str  # 评测原始制度号。
    name: str  # 正文文件名。
    content: bytes  # 上传的完整原始字节。

    def summary(self) -> dict[str, str]:
        return {"制度编号": self.source_code, "文件名": self.name, "SHA256": digest(self.content)}


@dataclass(frozen=True)
class _Question:
    case_id: str  # 只在本机记录中用于关联裁判评分。
    text: str  # 发给应用的盲题正文。


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _elapsed_ms(started: str) -> int:
    return max(0, round((datetime.now(UTC) - datetime.fromisoformat(started)).total_seconds() * 1000))


def _reported_build_time(run: dict[str, Any]) -> int | None:
    created, finished = run.get("created_at"), run.get("finished_at")
    if not isinstance(created, str) or not isinstance(finished, str):
        return None
    return max(0, round((datetime.fromisoformat(finished) - datetime.fromisoformat(created)).total_seconds() * 1000))


def _write_bytes(path: Path, content: bytes) -> None:
    """先写同目录临时文件，再原子替换，供中断恢复和计量侧读取。"""
    with tempfile.NamedTemporaryFile(dir=path.parent, prefix=f".{path.name}.", delete=False) as stream:
        temporary = Path(stream.name)
        try:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        except BaseException:
            stream.close()
            temporary.unlink(missing_ok=True)
            raise
    try:
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def _write(path: Path, value: object) -> None:
    _write_bytes(path, (json.dumps(value, ensure_ascii=False, indent=2) + "\n").encode("utf-8"))


def _object(value: Any) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise EvaluationPaused("评测记录或服务回执不是有效的对象。")
    return cast(dict[str, Any], value)


def _array(value: Any) -> list[Any]:
    if not isinstance(value, list):
        raise EvaluationPaused("评测记录或服务回执不是有效的列表。")
    return value


def _read(path: Path) -> dict[str, Any]:
    return _object(json.loads(path.read_bytes()))


def _identifier(value: Any) -> str:
    if not isinstance(value, str) or re.fullmatch(r"[a-z0-9][a-z0-9-]*", value) is None:
        raise EvaluationPaused("服务回执的资源编号无效。")
    return value


def _inputs(suite: EvaluationPack) -> tuple[list[_InputDocument], list[_Question]]:
    """只取被测应用允许接收的正文和原题。"""
    documents = [
        _InputDocument(name.split("_", 1)[0], name, content)
        for name, content in sorted(suite.documents.items())
    ]
    return documents, [_Question(case_id, question) for case_id, question in suite.questions.items()]


@contextmanager
def _lock(root: Path) -> Iterator[None]:
    """同一运行目录同时只允许一个客户端执行。异常退出会释放系统文件锁。"""
    with (root / "执行.lock").open("a+b") as stream:
        stream.seek(0)
        try:
            if sys.platform == "win32":
                msvcrt.locking(stream.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                fcntl.flock(stream.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            raise EvaluationPaused("本轮目录已被其他评测客户端占用，或无法锁定。") from None
        yield


def _check_can_submit(root: Path) -> None:
    if os.path.lexists(root / "停止.json"):
        raise EvaluationPaused("发现停止.json，停止提交后续请求。")


def _api(client: httpx.Client, method: str, path: str, *, expected: int = 200, **kwargs: Any) -> Any:
    try:
        response = client.request(method, f"/api/v1{path}", **kwargs)
    except httpx.RequestError:
        raise _ApiProblem(None, None) from None
    try:
        body = response.json()
    except (ValueError, UnicodeError):
        raise _ApiProblem(response.status_code, None) from None
    if response.status_code != expected:
        problem = None
        if (isinstance(body, dict) and all(isinstance(body.get(name), str)
                                           for name in ("code", "message", "request_id"))
                and isinstance(body.get("retryable"), bool) and isinstance(body.get("items"), list)):
            problem = {key: body[key] for key in ("code", "message", "request_id", "retryable", "items")}
        raise _ApiProblem(response.status_code, problem)
    return body


def _document_rows(detail: dict[str, Any], documents: list[_InputDocument]) -> dict[str, _InputDocument]:
    submitted = {(item.name, digest(item.content)): item for item in documents}
    rows = [_object(row) for row in _array(detail.get("documents"))]
    mapping = {}
    identified = set()
    for row in rows:
        doc_id = _identifier(row.get("doc_id"))
        name = row.get("name")
        checksum = row.get("sha256")
        if not isinstance(name, str) or not isinstance(checksum, str):
            raise EvaluationPaused("发布版本的资料文件名或摘要无效。")
        key = (name, checksum)
        if key not in submitted or key in identified or doc_id in mapping:
            raise EvaluationPaused("服务登记的资料集合与本轮评测正文不一致。")
        identified.add(key)
        mapping[doc_id] = submitted[key]
    if identified != submitted.keys():
        raise EvaluationPaused("服务登记缺少本轮评测正文。")
    return mapping


def _build(
    client: httpx.Client, root: Path, documents: list[_InputDocument], *, resume: bool,
    version_label: str = "银行制度评测首轮",
) -> tuple[str, dict[str, _InputDocument]]:
    journal = root / "构建提交.json"
    listed = [_object(row) for row in _array(_api(client, "GET", "/runs"))]
    fingerprint = [doc.summary() for doc in documents]
    if journal.exists():
        if not resume:
            raise EvaluationPaused("已存在构建提交记录，续接必须明确指定 resume（续接）。")
        record = _read(journal)
        if record.get("正文清单") != fingerprint:
            raise EvaluationPaused("本次启动的正文与原始构建提交记录不一致。")
    else:
        if listed:
            raise EvaluationPaused("服务中已有构建记录，服务并非本轮空库。")
        _check_can_submit(root)
        action_key = uuid4().hex
        record = {
            "记录状态": "提交前已留痕",
            "尝试时间": _now(),
            "动作去重键": action_key,
            "版本名": f"{version_label} {action_key[:12]}",
            "正文清单": fingerprint,
        }
        _write(journal, record)
        _check_can_submit(root)
        try:
            receipt = _object(_api(
                client, "POST", "/runs", expected=202,
                data={"confirmed": "true", "version_name": record["版本名"]},
                files=[("files", (doc.name, doc.content, "text/markdown")) for doc in documents],
                headers={"Idempotency-Key": action_key},
            ))
            record["版本编号"] = _identifier(receipt.get("run_id"))
            record["受理回执"] = receipt
            record["记录状态"] = "已受理"
        except EvaluationPaused as error:
            record["记录状态"] = "明确拒绝" if isinstance(error, _ApiProblem) and error.rejected else "回执未确认"
            record["提交诊断"] = error.record() if isinstance(error, _ApiProblem) else str(error)
            _write(journal, record)
            raise
        _write(journal, record)
        listed = [_object(row) for row in _array(_api(client, "GET", "/runs"))]

    if record.get("记录状态") == "明确拒绝":
        raise EvaluationPaused("唯一构建提交已被明确拒绝，详见构建提交.json。")
    if len(listed) != 1 or listed[0].get("version_name") != record.get("版本名"):
        raise EvaluationPaused("无法在独立服务中确认唯一构建的回执，保留原记录。")
    run_id = _identifier(listed[0].get("run_id"))
    if record.get("版本编号", run_id) != run_id:
        raise EvaluationPaused("服务版本与构建回执不一致。")
    if "版本编号" not in record:
        recovered = _object(_api(client, "GET", f"/runs/{run_id}"))
        _document_rows(recovered, documents)
        record.update({"版本编号": run_id, "记录状态": "经只读查询恢复", "受理回执": listed[0]})
        _write(journal, record)

    status = listed[0]
    while status.get("status") in _BUILD_ACTIVE:
        # 余额守门由独立进程负责，这里只读轮询以保留应用的真实终态。
        _write(root / "构建状态.json", status)
        sleep(_BUILD_POLL_SECONDS)
        listed = [_object(row) for row in _array(_api(client, "GET", "/runs"))]
        if len(listed) != 1 or listed[0].get("run_id") != run_id:
            raise EvaluationPaused("构建轮询期间，独立服务的版本登记发生变化。")
        status = listed[0]
    _write(root / "构建状态.json", status)
    if status.get("status") not in _BUILD_TERMINAL:
        raise EvaluationPaused("应用返回未知构建状态。")
    detail = _object(_api(client, "GET", f"/runs/{run_id}"))
    _write(root / "构建详情.json", detail)
    final = _object(detail.get("run"))
    record.update({"构建终态": final.get("status"), "应用耗时毫秒": _reported_build_time(final)})
    if "观测耗时毫秒" not in record:
        record["观测耗时毫秒"] = _elapsed_ms(record["尝试时间"])
    _write(journal, record)
    if final.get("run_id") != run_id or final.get("status") != "ready":
        raise EvaluationPaused("本轮唯一构建未确认发布，详见构建详情.json。")
    return run_id, _document_rows(detail, documents)


def _published(
    client: httpx.Client, root: Path, run_id: str, documents: list[_InputDocument],
) -> dict[str, _InputDocument]:
    """读取已发布的评测库，并留下与新建库路径同格式的资料核对记录。"""
    journal = root / "构建提交.json"
    fingerprint = [doc.summary() for doc in documents]
    if journal.exists():
        record = _read(journal)
        if (record.get("记录状态") != "复用已发布版本" or record.get("版本编号") != run_id
                or record.get("正文清单") != fingerprint):
            raise EvaluationPaused("指定已发布版本或评测正文与已有构建记录不一致。")

    detail = _object(_api(client, "GET", f"/runs/{run_id}"))
    status = _object(detail.get("run"))
    if status.get("run_id") != run_id:
        raise EvaluationPaused("服务返回的版本与指定已发布版本不一致。")
    _write(root / "构建状态.json", status)
    _write(root / "构建详情.json", detail)
    if status.get("status") != "ready":
        raise EvaluationPaused("指定版本未确认发布，详见构建详情.json。")
    mapping = _document_rows(detail, documents)
    _write(journal, {
        "记录状态": "复用已发布版本",
        "版本编号": run_id,
        "版本名": status.get("version_name"),
        "正文清单": fingerprint,
        "构建终态": status["status"],
        "应用耗时毫秒": _reported_build_time(status),
        "观测耗时毫秒": None,  # 本轮没有观测原构建过程。
    })
    return mapping


def _source_map(
    root: Path, run_id: str, documents: dict[str, _InputDocument],
) -> dict[str, dict[str, Any]]:
    directory = run_directory(root / "data", run_id)
    manifest = SourceManifest.model_validate_json((directory / "sources.json").read_bytes())
    if (manifest.run_id != run_id or not manifest.confirmed or len(manifest.documents) != len(documents)
            or {entry.doc_id for entry in manifest.documents} != documents.keys()):
        raise EvaluationPaused("本地版本的来源清单与服务登记不一致。")
    sources = {}
    for entry in manifest.documents:
        doc = documents[entry.doc_id]
        snapshot = read_source(directory, entry)
        if snapshot.display_name != doc.name or snapshot.zh_bytes != doc.content:
            raise EvaluationPaused("独立评测库的来源字节与本轮评测正文不一致。")
        # 制度正文的版本可能不同于文件名后缀，按正文表头核对编号后保留原值。
        version = source_version(doc.source_code, doc.content.decode("utf-8-sig"))
        sources[entry.doc_id] = {
            **doc.summary(),
            "版本": version,
            "库内资料编号": entry.doc_id,
            "快照路径": (directory / entry.snapshot.path).relative_to(root).as_posix(),
            "原文行数": len(text_lines(normalize(snapshot.zh_bytes))),
            "标准行到原文的行列映射": entry.line_origins,
        }
    _write(root / "来源映射.json", {
        "版本编号": run_id,
        "行号说明": "行号自一开始且含空行。映射每项为原文行号、从零开始的起列、排除末列。空数组表示同行号。",
        "资料": sources,
    })
    return sources


def _turn(value: Any, chat_id: str, question: _Question) -> dict[str, Any]:
    turn = _object(value)
    wiki = _object(turn.get("wiki"))
    if (turn.get("chat_id") != chat_id or type(turn.get("turn_no")) is not int or turn["turn_no"] != 1
            or turn.get("question") != question.text.strip() or "raw" not in turn or turn["raw"] is not None
            or wiki.get("mode") != "wiki" or wiki.get("status") not in _ANSWER_ACTIVE | _ANSWER_TERMINAL):
        raise EvaluationPaused("轮次回执与本题唯一的知识侧请求不一致。")
    _identifier(wiki.get("stream_id"))
    return turn


def _citation_locations(citations: list[Any], sources: dict[str, dict[str, Any]]) -> list[dict[str, Any]]:
    locations = []
    for value in citations:
        citation = _object(value)
        doc_id = citation.get("doc_id")
        location = {"引用编号": citation.get("cid"), "库内资料编号": doc_id}
        locations.append(location)
        if not isinstance(doc_id, str) or doc_id not in sources:
            location["定位问题"] = "引用资料编号在来源清单中缺失。"
            continue
        source = sources[doc_id]
        location.update({"制度编号": source["制度编号"], "文件名": source["文件名"]})
        span = citation.get("zh")
        if not isinstance(span, dict):
            location["定位问题"] = "引用未提供中文定位。"
            continue
        first, last = span.get("start"), span.get("end")
        mapping = source["标准行到原文的行列映射"]
        line_count = len(mapping) if mapping else source["原文行数"]
        if type(first) is not int or type(last) is not int or not 1 <= first <= last <= line_count:
            location["定位问题"] = "引用标准行段无效。"
            continue
        location["标准行号"] = [first, last]
        location["原文行号"] = [mapping[first - 1][0], mapping[last - 1][0]] if mapping else [first, last]
        if mapping:
            location["原文起列与末列"] = [mapping[first - 1][1], mapping[last - 1][2]]
    return locations


def _finish_question(
    root: Path, journal: Path, record: dict[str, Any], status: str, **fields: Any,
) -> None:
    record.update({"状态": status, **fields, "记录时间": _now()})
    if "提问尝试时间" in record:
        record["客户端观测耗时毫秒"] = _elapsed_ms(record["提问尝试时间"])
    _write(journal, record)
    (root / "当前题.txt").unlink(missing_ok=True)


def _get_existing_turn(
    client: httpx.Client, chat_path: str, chat_id: str, question: _Question,
) -> dict[str, Any] | None:
    try:
        turns = _array(_api(client, "GET", f"{chat_path}/turns"))
    except _ApiProblem as problem:
        if problem.status == 404 and (problem.problem or {}).get("code") == "CHAT_NOT_FOUND":
            return None
        raise
    if not turns:
        return None
    if len(turns) != 1:
        raise EvaluationPaused("评测会话出现多条轮次，无法确认单次评测。")
    return _turn(turns[0], chat_id, question)


def _ask(
    client: httpx.Client,
    root: Path,
    run_id: str,
    question: _Question,
    sources: dict[str, dict[str, Any]],
) -> None:
    journal = root / "逐题" / f"{question.case_id}.json"
    record: dict[str, Any] = _read(journal) if journal.exists() else {
        "案例编号": question.case_id, "测试问题": question.text, "版本编号": run_id, "状态": "未执行",
    }
    if (record.get("版本编号") != run_id or record.get("案例编号") != question.case_id
            or record.get("测试问题") != question.text):
        raise EvaluationPaused(f"{question.case_id} 的本地记录与题目或发布版本不一致。")
    if record.get("状态") in _QUESTION_TERMINAL:
        return

    if "提问尝试时间" in record:
        # 只读恢复有写前标记的请求，绝不再次向此题提交 POST。
        chat_id = _identifier(record.get("会话编号"))
        chat_path = f"/chats/{chat_id}"
        turn = _get_existing_turn(client, chat_path, chat_id, question)
        if turn is None:
            _finish_question(root, journal, record, "记录丢失", 错误="已有发送前留痕，服务未返回对应轮次。")
            return
    else:
        _check_can_submit(root)
        key = uuid4().hex
        chat = _object(_api(
            client, "POST", "/chats", expected=201, json={"run_id": run_id}, headers={"Idempotency-Key": key},
        ))
        if chat.get("run_id") != run_id:
            raise EvaluationPaused("新会话与本次发布版本不一致。")
        chat_id = _identifier(chat.get("chat_id"))
        chat_path = f"/chats/{chat_id}"
        _check_can_submit(root)
        _write_bytes(root / "当前题.txt", f"{question.case_id}\n".encode("utf-8"))
        key = uuid4().hex
        record.update({
            "状态": "已留痕待核对", "会话编号": chat_id, "动作去重键": key, "提问尝试时间": _now(),
        })
        _write(journal, record)
        try:
            _check_can_submit(root)
        except EvaluationPaused:
            record.pop("提问尝试时间")
            _finish_question(root, journal, record, "未执行", 错误="提问提交前检测到停止记录。")
            raise
        try:
            turn = _turn(_api(
                client, "POST", f"{chat_path}/turns", expected=202,
                json={"question": question.text}, headers={"Idempotency-Key": key},
            ), chat_id, question)
        except EvaluationPaused as error:
            problem = error.record() if isinstance(error, _ApiProblem) else str(error)
            if isinstance(error, _ApiProblem) and error.rejected:
                _finish_question(root, journal, record, "系统失败", 错误=problem)
                return
            record.update({"状态": "回执未确认", "提交诊断": problem})
            _write(journal, record)
            raise

    wiki = _object(turn["wiki"])
    stream_id = wiki["stream_id"]
    if record.get("执行流编号", stream_id) != stream_id:
        raise EvaluationPaused("重读的问答执行流与本地回执不一致。")
    record.update({"状态": "已受理", "执行流编号": stream_id, "轮次": 1})
    _write(journal, record)
    while wiki["status"] in _ANSWER_ACTIVE:
        sleep(_ANSWER_POLL_SECONDS)
        try:
            turn = _turn(_api(client, "GET", f"{chat_path}/turns/1"), chat_id, question)
        except _ApiProblem as problem:
            if problem.status == 404 and (problem.problem or {}).get("code") == "CHAT_NOT_FOUND":
                _finish_question(root, journal, record, "记录丢失", 错误=problem.record())
                return
            raise
        wiki = _object(turn["wiki"])
        if wiki.get("stream_id") != stream_id:
            raise EvaluationPaused("轮次正在执行时，应用返回了其他执行流。")

    status = {"done": "已回答", "failed": "系统失败", "stopped": "已停止"}[wiki["status"]]
    answer = wiki.get("answer")
    if status == "已回答" and not (isinstance(answer, str) and answer.strip()):
        raise EvaluationPaused("完成的知识侧轮次未返回有效答案。")
    citations = _array(wiki.get("citations"))
    _finish_question(
        root, journal, record, status, 应用终态=wiki["status"], 回答=answer, 引用=citations,
        引用原文定位=_citation_locations(citations, sources), 证据状态=wiki.get("evidence"),
        应用耗时毫秒=wiki.get("elapsed_ms"), 应用报告词元=wiki.get("tokens"), 错误=wiki.get("error"),
        补全问题=turn.get("resolved_question"), 资料缺口=turn.get("gap"),
    )


def _summarize(
    root: Path, questions: list[_Question], state: str, run_id: str | None, reason: str | None = None,
) -> None:
    build_journal = root / "构建提交.json"
    if run_id is None and build_journal.exists():
        run_id = _read(build_journal).get("版本编号")
    rows = []
    for question in questions:
        path = root / "逐题" / f"{question.case_id}.json"
        record = _read(path) if path.exists() else {
            "案例编号": question.case_id, "测试问题": question.text, "版本编号": run_id, "状态": "未执行",
        }
        # 裁判入口保留用户可见结果和可核验出处。动作去重键留在单题执行记录。
        rows.append({name: value for name, value in record.items() if name != "动作去重键"})
    _write_bytes(root / "问答结果.jsonl", "".join(
        json.dumps(record, ensure_ascii=False, separators=(",", ":")) + "\n" for record in rows
    ).encode("utf-8"))
    _write(root / "执行摘要.json", {
        "状态": state,
        "版本编号": run_id,
        "说明": reason,
        "按状态计数": dict(Counter(row.get("状态") for row in rows)),
        "更新时间": _now(),
    })


def run(
    base_url: str, root: Path, *, resume: bool = False, suite: EvaluationPack | None = None,
    published_id: str | None = None,
) -> None:
    """按指定评测包执行问答，支持新建或复用已发布版本，以及安全续接。"""
    if suite is None:
        raise ValueError("必须显式指定评测包。")
    require_evidence(suite.scores)
    root = root.resolve()
    root.mkdir(parents=True, exist_ok=True)
    with _lock(root):
        _run_locked(base_url, root, suite, resume=resume, published_id=published_id)


def _run_locked(
    base_url: str, root: Path, suite: EvaluationPack, *, resume: bool, published_id: str | None,
) -> None:
    """调用方已持有本批次执行锁。服务模式必须从开库前持锁到关库后。"""
    if published_id is not None:
        _identifier(published_id)
    url = urlsplit(base_url)
    if (url.scheme != "http" or url.hostname not in {"127.0.0.1", "localhost", "::1"} or url.port is None
            or url.username is not None or url.password is not None or url.path not in {"", "/"}
            or url.query or url.fragment):
        raise ValueError("评测服务地址必须是包含端口的本机 HTTP 根地址。")
    lockfile = root / "评测包锁定.json"
    identity = {"评测包指纹": suite.fingerprint, "指定已发布版本": published_id}
    if resume:
        if not lockfile.is_file() or _read(lockfile) != identity:
            raise EvaluationPaused("评测包指纹或指定版本与续接记录不一致，或缺少评测包锁定记录。")
    else:
        if any((root / name).exists() for name in (lockfile.name, "构建提交.json", "逐题")):
            raise EvaluationPaused("已存在本轮执行记录，需明确使用续接。")
        _write(lockfile, identity)
    documents, questions = _inputs(suite)
    (root / "逐题").mkdir(exist_ok=True)
    run_id = None
    try:
        with httpx.Client(base_url=base_url, timeout=30.0, trust_env=False, follow_redirects=False) as client:
            if published_id is None:
                run_id, mapping = _build(client, root, documents, resume=resume, version_label="知识库评测")
            else:
                run_id = published_id
                mapping = _published(client, root, run_id, documents)
            sources = _source_map(root, run_id, mapping)
            for question in questions:
                _ask(client, root, run_id, question, sources)
    except KeyboardInterrupt:
        _summarize(root, questions, "中断", run_id, "执行人员中断客户端。")
        raise
    except (EvaluationPaused, OSError, ValueError) as error:
        _summarize(root, questions, "停止", run_id, str(error))
        raise
    else:
        _summarize(root, questions, "遍历完成", run_id)
