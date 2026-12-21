"""按本机任务隔离构建记录，不接受模型提供的文件名或存储位置。"""

import json
import os
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from hashlib import sha256
from pathlib import Path
from threading import Lock
from typing import Literal

from ..domain.record_privacy import public_value
from ..runtime.archive import ArchiveFailure, RESTRICTED_EVENT, restricted_value
from .material_files import _safe_path


RESTRICTED_VERSION = 2
RESTRICTED_MANIFEST = "records/restricted-manifest.json"
RESTRICTED_INDEX = "records/restricted.jsonl"
RESTRICTED_CONTENT = "records/restricted-content"
_LOCATORS = ("agent", "batch", "attempt", "round", "physical_attempt", "request_key", "charge_id", "position")


def _encoded(value: object) -> bytes:
    return json.dumps(value, ensure_ascii=False, allow_nan=False, separators=(",", ":")).encode(
        "utf-8", errors="backslashreplace",
    )


def _commit(path: Path, data: bytes, mode: str = "xb", *, durable: bool = False) -> None:
    with path.open(mode) as output:
        output.write(data)
        if durable:
            output.flush()
            os.fsync(output.fileno())


class LocalRecords:
    """每个新构建只打开一次，文件逐行完整写入，终止后不依赖内存恢复。"""

    def __init__(self, root: Path) -> None:
        self._run = root.name  # 构建编号由受理服务生成。
        directory = _safe_path(root, "records")
        directory.mkdir()
        self._path = _safe_path(root, "records/trace.jsonl")  # 本地专用，禁止由网页提供。
        self._restricted_index = _safe_path(root, RESTRICTED_INDEX)
        self._restricted_content = _safe_path(root, RESTRICTED_CONTENT)
        self._restricted_content.mkdir()
        self._restricted_seq = 0  # 与普通事件序号独立。
        self._restricted_index_failed = False  # 残行后不得继续追加，避免污染原有可证前缀。
        self._recorded: set[str] = set()  # 不可变正文只在首次出现时落盘。
        _commit(_safe_path(root, RESTRICTED_MANIFEST),
                _encoded({"version": RESTRICTED_VERSION, "run_id": self._run}), durable=True)
        _commit(self._restricted_index, b"")
        self._seq = 0  # 同一构建内所有阶段的递增事件号。
        self._lock = Lock()  # 只保护序号和本次追加，不在模型等待期间持有。

    def __call__(self, kind: str, details: dict[str, object]) -> None:
        if kind == RESTRICTED_EVENT:
            try:
                self._write_restricted(details)
            except (OSError, ValueError, TypeError, RecursionError):
                try:
                    self("受限记录缺口", {**{key: details[key] for key in _LOCATORS if key in details},
                                           "action": details["action"], "last_committed": self._restricted_seq})
                except (OSError, ValueError, TypeError):
                    pass  # 同一磁盘也可能无法写入缺口提示，构建仍由运行时终止。
                raise
            return
        try:
            self._write_ordinary(kind, details)
        except (OSError, TypeError, ValueError, RecursionError):
            # 已有工具效果或请求时，不能把落盘错误误判成可重试的普通工具失败。
            raise ArchiveFailure() from None

    def _write_ordinary(self, kind: str, details: dict[str, object]) -> None:
        payload = public_value(details)
        with self._lock:
            item = {"run_id": self._run, "seq": self._seq + 1, "at": datetime.now(timezone.utc).isoformat(),
                    "kind": kind, "data": payload}
            line = (json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode()
            with self._path.open("ab" if self._seq else "xb") as output:
                output.write(line)
            self._seq += 1

    def _write_restricted(self, details: dict[str, object]) -> None:
        content = {key: value for key, value in details.items() if key not in (*_LOCATORS, "action", "task", "_exclusions")}
        exclusion: list[dict[str, object]] = []
        supplied = details.get("_exclusions")
        if isinstance(supplied, list):
            exclusion = supplied
            cleaned: object = content
        else:
            cleaned = restricted_value(content, (), exclusion)
        blob = _encoded(cleaned)
        digest = sha256(blob).hexdigest()
        durable = details["action"] in ("拟交传输报文", "网关传输终态")
        with self._lock:
            if self._restricted_index_failed:
                raise OSError("受限记录索引无法继续追加。")
            if not durable and digest not in self._recorded:
                _commit(self._restricted_content / f"{digest}.json", blob)
                self._recorded.add(digest)
            location = {key: details[key] for key in _LOCATORS if key in details}
            ref: dict[str, object] = {"sha256": digest, "bytes": len(blob)}
            item: dict[str, object] = {
                "run_id": self._run, "seq": self._restricted_seq + 1,
                "at": datetime.now(timezone.utc).isoformat(), "kind": details["action"],
                "data": public_value(location), "excluded": exclusion,
                "content": ref,
            }
            if durable:
                # 传输边界用一条完整记录同步落盘，正文和定位共享一次刷盘。只读索引不持有正文。
                ref["offset"] = self._restricted_index.stat().st_size
                item["inline"] = cleaned
            try:
                _commit(self._restricted_index, _encoded(item) + b"\n", "ab", durable=durable)
            except OSError:
                self._restricted_index_failed = True
                raise
            self._restricted_seq += 1


@dataclass(frozen=True)
class RestrictedArchiveCheck:
    version: int | None  # 原档未采集时为空，格式未知时保留声明版本。
    status: Literal["legacy", "ready", "incomplete", "unsupported"]  # 独立于构建任务状态。
    items: tuple[dict[str, object], ...] = ()  # 仅含验证通过的前缀索引，不含受限正文。
    reason: str = ""  # 固定本机核验说明，不回显业务内容。


def _json_object(data: bytes) -> dict[str, object]:
    def unique(fields: list[tuple[str, object]]) -> dict[str, object]:
        result = dict(fields)
        if len(fields) != len(result):
            raise ValueError("受限构建档案含重复字段。")
        return result

    parsed: object = json.loads(data, object_pairs_hook=unique)
    if not isinstance(parsed, dict):
        raise ValueError("受限构建档案对象无效。")
    return parsed


def read_restricted_content(root: Path, reference: object) -> dict[str, object]:
    """只读解析已提交索引行指向的本机正文，并核对长度和摘要。"""
    if not isinstance(reference, dict):
        raise ValueError("受限档案正文引用无效。")
    digest, size = reference.get("sha256"), reference.get("bytes")
    if not isinstance(digest, str) or re.fullmatch(r"[a-f0-9]{64}", digest) is None or type(size) is not int:
        raise ValueError("受限档案正文引用无效。")
    if "offset" in reference:
        offset = reference["offset"]
        if type(offset) is not int or offset < 0:
            raise ValueError("受限索引偏移无效。")
        with _safe_path(root, RESTRICTED_INDEX).open("rb") as stream:
            stream.seek(offset)
            row = _json_object(stream.readline())
        if row.get("content") != reference or row.get("run_id") != root.name:
            raise ValueError("传输记录与引用不一致。")
        blob = _encoded(row.get("inline"))
    else:
        path = _safe_path(root, f"{RESTRICTED_CONTENT}/{digest}.json")
        blob = path.read_bytes()
    if len(blob) != size or sha256(blob).hexdigest() != digest:
        raise ValueError("受限档案正文摘要或长度不符。")
    return _json_object(blob)


def read_restricted_archive(root: Path, *, expected_version: int | None = None,
                            interrupted: bool = False) -> RestrictedArchiveCheck:
    """独立核对任务和格式，发现缺口保留已核实前缀；旧档不写入或补造。"""
    version = expected_version
    items: list[dict[str, object]] = []
    referenced: set[str] = set()
    pending: set[str] = set()
    try:
        manifest = _safe_path(root, RESTRICTED_MANIFEST)
        index = _safe_path(root, RESTRICTED_INDEX)
        contents = _safe_path(root, RESTRICTED_CONTENT)
        if version is None and not (manifest.exists() or index.exists() or contents.exists()):
            return RestrictedArchiveCheck(None, "legacy", reason="旧格式未采集受限正文。")
        declared = _json_object(manifest.read_bytes())
        declared_version = declared.get("version")
        version = declared_version if isinstance(declared_version, int) and not isinstance(declared_version, bool) else None
        if version is None or declared.get("run_id") != root.name or (
            expected_version is not None and expected_version != version
        ):
            return RestrictedArchiveCheck(version, "incomplete", reason="受限档案格式声明或任务归属不符。")
        if version != RESTRICTED_VERSION:
            return RestrictedArchiveCheck(version, "unsupported", reason="暂不支持此受限档案格式。")
        with index.open("rb") as source:
            for physical_seq, line in enumerate(source, 1):
                item = _json_object(line)
                if (not line.endswith(b"\n") or type(item.get("seq")) is not int
                        or item["seq"] != physical_seq or item.get("run_id") != root.name):
                    raise ValueError("受限档案索引顺序或归属不符。")
                if item.get("kind") in ("拟交传输报文", "网关传输终态"):
                    locator = item.get("data")
                    key = locator.get("request_key") if isinstance(locator, dict) else None
                    if not isinstance(key, str) or not key:
                        raise ValueError("传输归属缺失。")
                    if item["kind"] == "拟交传输报文":
                        if key in pending:
                            raise ValueError("传输编号重复。")
                        pending.add(key)
                    elif key in pending:
                        pending.remove(key)
                    else:
                        raise ValueError("传输缺少拟发送记录。")
                reference = item.get("content")
                if not isinstance(reference, dict):
                    raise ValueError("受限档案正文引用无效。")
                digest = reference.get("sha256")
                if not isinstance(digest, str):
                    raise ValueError("受限档案正文摘要无效。")
                if "offset" in reference:
                    payload = item.pop("inline", None)
                    body = _encoded(payload)
                    if (not isinstance(payload, dict) or type(reference["offset"]) is not int
                            or reference["offset"] != source.tell() - len(line)
                            or len(body) != reference.get("bytes") or sha256(body).hexdigest() != digest):
                        raise ValueError("传输记录内容损坏。")
                else:
                    if "inline" in item:
                        raise ValueError("受限记录正文归属不明。")
                    read_restricted_content(root, reference)
                    referenced.add(digest + ".json")
                items.append(item)
        trace = _safe_path(root, "records/trace.jsonl")
        if pending:
            raise ValueError("已拟发但传输终态缺失。")
        if trace.exists():
            opened = ended = False
            with trace.open("rb") as source:
                for line in source:
                    kind = _json_object(line).get("kind")
                    if kind == "受限记录缺口":
                        raise ValueError("构建过程记录存在缺口。")
                    opened |= kind == "构建请求"
                    ended |= kind == "构建终态"
            if interrupted and (not opened or ended):
                raise ValueError("进程中断凭据与任务起止记录矛盾。")
            if opened and not ended and not interrupted:
                raise ValueError("构建终态未落盘。")
        if referenced != {file.name for file in contents.iterdir()}:
            raise ValueError("构建过程记录存在尚未提交的正文。")
    except (OSError, ValueError, RecursionError):
        return RestrictedArchiveCheck(version, "incomplete", tuple(items), "受限档案缺失、残缺或未通过完整性核验。")
    return RestrictedArchiveCheck(version, "ready", tuple(items))
