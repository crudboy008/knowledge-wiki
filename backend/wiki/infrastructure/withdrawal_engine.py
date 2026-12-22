"""本机调用撤回判定，补查按原页号精确匹配。不传正文、标题、路径或凭据。"""
import json
import subprocess
from collections.abc import Collection, Mapping
from pathlib import Path
from typing import cast

from ..domain.materials import BuildError


def dependencies(sources: Mapping[str, Collection[str]], removed: str, *,
                 extracted: Collection[str] = (), fresh: Mapping[str, Collection[str]] | None = None,
                 ) -> dict[str, list[str]]:
    data = json.dumps({
        "sources": {key: list(pages) for key, pages in sources.items()}, "removed": removed,
        "extracted": list(extracted), "fresh": {k: list(v) for k, v in (fresh or {}).items()},
    }).encode()
    try:
        result = subprocess.run(
            ["node", str(Path(__file__).with_suffix(".mjs"))], input=data, capture_output=True, check=True,
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
        return cast(dict[str, list[str]], json.loads(result.stdout))
    except (OSError, subprocess.CalledProcessError, ValueError) as exc:
        raise BuildError(500, "STORAGE_ERROR", "本机无法执行撤回范围计算，当前知识库未变。") from exc
