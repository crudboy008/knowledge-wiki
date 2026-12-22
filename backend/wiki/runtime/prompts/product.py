"""加载当前版本的产品提示词。各角色 Markdown 是运行正文及导览的共同来源。"""

import re
from dataclasses import dataclass
from pathlib import Path
from threading import Lock
from typing import cast

from ...domain.plan import Stage

PROMPT_ROOT = Path(__file__).resolve().parents[4] / "提示词"
_VERSION = re.compile(r"v(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)\.(?:0|[1-9][0-9]*)")
_ROLE_INTRO = re.compile(r"# ([^\n]+)\n\n([^\n]+)\n\n操作简述：[^\n]+\n\n")
_PROMPT_BLOCK = re.compile(r"## ([^\n]+)\n\n~~~~text\n(.*?)\n~~~~(?:\n\n|\n\Z|\Z)", re.DOTALL)

# 每份文件包含一个角色的全部固定正文。区块名称与该正文的装配位置相对应。
_ROLE_FILES = {
    "builder": ("01-构建规划.md", ("系统指令", "固定任务说明")),
    "extractor": ("02-知识提取.md", ("系统指令",)),
    "resolver": ("03-集中解疑.md", ("系统指令",)),
    "analyzer": ("04-逐批核查.md", ("系统指令",)),
    "organizer": ("05-知识整理.md", ("系统指令",)),
    "analyst": ("06-知识库问答.md", ("系统指令", "引用要求", "有历史提问时追加", "只读挂载说明")),
    "baseline": ("07-原文问答.md", ("系统指令", "引用要求", "只读挂载说明")),
    "summary": ("08-查证摘要.md", ("系统指令",)),
    "schema": ("09-知识组织规范.md", ("挂载规范正文",)),
}


@dataclass(frozen=True)
class RolePrompt:
    title: str
    summary: str
    filename: str
    sections: dict[str, str]


@dataclass(frozen=True)
class PromptVersion:
    version: str
    roles: dict[str, RolePrompt]

    def text(self, role: str, section: str = "系统指令") -> str:
        return self.roles[role].sections[section]


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8-sig")
    except (OSError, UnicodeError) as exc:
        raise ValueError(f"无法读取提示词文件 {path}，请核对路径和 UTF-8 编码。") from exc


def _role(path: Path, required_sections: tuple[str, ...]) -> RolePrompt:
    body = _read(path)
    intro = _ROLE_INTRO.match(body)
    if intro is None:
        raise ValueError(f"提示词文件 {path} 缺少角色标题、职责或操作简述。")

    sections: dict[str, str] = {}
    offset = intro.end()
    for heading in required_sections:
        block = _PROMPT_BLOCK.match(body, offset)
        if block is None or block[1] != heading or not block[2].strip():
            raise ValueError(f"提示词文件 {path} 缺少有效的「{heading}」区块。")
        # 文件读取统一换行为 LF。围栏内部的首尾换行及空格属于实际正文。
        sections[heading] = block[2]
        offset = block.end()

    if offset != len(body):
        raise ValueError(f"提示词文件 {path} 含有未识别的正文或重复区块。")
    return RolePrompt(intro[1], intro[2], path.name, sections)


def load_prompt_version(root: Path = PROMPT_ROOT) -> PromptVersion:
    pointer = root / "当前版本.txt"
    version = _read(pointer).rstrip("\n")
    if _VERSION.fullmatch(version) is None:
        raise ValueError(f"提示词版本文件 {pointer} 必须仅包含一个 v主版本.次版本.修订版本。")
    folder = root / version
    if not folder.is_dir():
        raise ValueError(f"当前提示词版本目录不存在：{folder}。")
    return PromptVersion(version, {
        role: _role(folder / filename, sections) for role, (filename, sections) in _ROLE_FILES.items()
    })


# 这些类型声明对应惰性装配的运行常量。
ACTIVE_PROMPTS: PromptVersion
PLANNER_SYSTEM: str
PLANNING_TASK: str
SYSTEM: dict[Stage, str]
WIKI_SYSTEM: str
WIKI_FOLLOW_UP: str
WIKI_MOUNT: str
RAW: str
RAW_SYSTEM: str
RAW_MOUNT: str
SUMMARY: str
SCHEMA: str
DOMAIN: str

_active_lock = Lock()
_ActiveExport = PromptVersion | dict[Stage, str] | str


def __getattr__(name: str) -> _ActiveExport:
    if name not in __annotations__:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")

    # 首次使用运行常量时加载一次完整版本。独立加载器不依赖运行目录。
    with _active_lock:
        if "ACTIVE_PROMPTS" not in globals():
            active = load_prompt_version()
            system: dict[Stage, str] = {
                "extractor": active.text("extractor"),
                "resolver": active.text("resolver"),
                "analyzer": active.text("analyzer"),
                "organizer": active.text("organizer"),
            }
            wiki = active.text("analyst")
            raw = active.text("baseline")
            # 供现有回归检查定位核查与整理的共同指令。
            domain = re.search(r"(?m)^<instructions>\n.*?\n</instructions>", system["analyzer"], re.DOTALL)
            globals().update(
                ACTIVE_PROMPTS=active,
                PLANNER_SYSTEM=active.text("builder"),
                PLANNING_TASK=active.text("builder", "固定任务说明"),
                SYSTEM=system,
                WIKI_SYSTEM=wiki + "\n" + active.text("analyst", "引用要求"),
                WIKI_FOLLOW_UP=active.text("analyst", "有历史提问时追加"),
                WIKI_MOUNT=active.text("analyst", "只读挂载说明"),
                RAW=raw,
                RAW_SYSTEM=raw + "\n" + active.text("baseline", "引用要求"),
                RAW_MOUNT=active.text("baseline", "只读挂载说明"),
                SUMMARY=active.text("summary"),
                SCHEMA=active.text("schema", "挂载规范正文"),
                DOMAIN=domain[0] if domain is not None else "",
            )
        return cast(_ActiveExport, globals()[name])
