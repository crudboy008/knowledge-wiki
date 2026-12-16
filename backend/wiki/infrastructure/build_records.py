"""按本机任务隔离构建记录，不接受模型提供的文件名或存储位置。"""

import json
from datetime import datetime, timezone
from pathlib import Path
from threading import Lock

from ..domain.record_privacy import public_value
from .material_files import _safe_path


class LocalRecords:
    """每个新构建只打开一次，文件逐行完整写入，终止后不依赖内存恢复。"""

    def __init__(self, root: Path) -> None:
        self._run = root.name  # 构建编号由受理服务生成。
        directory = _safe_path(root, "records")
        directory.mkdir()
        self._path = _safe_path(root, "records/trace.jsonl")  # 本地专用，禁止由网页提供。
        self._seq = 0  # 同一构建内所有阶段的递增事件号。
        self._lock = Lock()  # 只保护序号和本次追加，不在模型等待期间持有。

    def __call__(self, kind: str, details: dict[str, object]) -> None:
        payload = public_value(details)
        with self._lock:
            item = {"run_id": self._run, "seq": self._seq + 1, "at": datetime.now(timezone.utc).isoformat(),
                    "kind": kind, "data": payload}
            line = (json.dumps(item, ensure_ascii=False, allow_nan=False, separators=(",", ":")) + "\n").encode()
            with self._path.open("ab" if self._seq else "xb") as output:
                output.write(line)
            self._seq += 1
