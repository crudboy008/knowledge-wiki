"""将当前版本的角色提示词导出为单文件导览。"""

import argparse
import json
from pathlib import Path
from tempfile import NamedTemporaryFile

from backend.wiki.runtime.prompts.product import PROMPT_ROOT, PromptVersion, load_prompt_version

_TEMPLATE = Path(__file__).with_name("prompt_guide_template.html")
_MARKER = "__PROMPT_DATA__"
_SCRIPT_ESCAPE = str.maketrans({
    "<": r"\u003c", ">": r"\u003e", "&": r"\u0026", "\u2028": r"\u2028", "\u2029": r"\u2029",
})


def guide_html(template: str, prompts: PromptVersion) -> str:
    if template.count(_MARKER) != 1:
        raise ValueError("导览模板必须恰好包含一个提示词数据占位符。")
    data = {
        "version": prompts.version,
        "roles": [
            {
                "title": role.title,
                "summary": role.summary,
                "file": f"{prompts.version}/{role.filename}",
                "sections": [{"title": title, "text": text} for title, text in role.sections.items()],
            }
            for role in prompts.roles.values()
        ],
    }
    # 防止正文闭合承载 JSON 的脚本元素。解析后的内容仍与 Markdown 正文相同。
    payload = json.dumps(data, ensure_ascii=False, separators=(",", ":")).translate(_SCRIPT_ESCAPE)
    return template.replace(_MARKER, payload, 1)


def export_guide(prompt_root: Path, template_path: Path, *, check: bool) -> Path:
    target = prompt_root / "00-角色导览.html"
    html = guide_html(template_path.read_text(encoding="utf-8-sig"), load_prompt_version(prompt_root))
    if check:
        if not target.is_file() or target.read_text(encoding="utf-8") != html:
            raise ValueError(f"角色导览缺失或尚未同步：{target}。请执行导出命令。")
        return target

    # 成功写完再替换，避免打开只有部分正文的导览。
    temporary = None
    try:
        with NamedTemporaryFile(mode="w", encoding="utf-8", newline="\n", dir=target.parent, delete=False) as stream:
            temporary = Path(stream.name)
            stream.write(html)
        temporary.replace(target)
    except BaseException as error:
        if temporary is not None:
            try:
                temporary.unlink(missing_ok=True)
            except OSError as cleanup_error:
                error.add_note(f"无法清理导览临时文件：{cleanup_error}")
        raise
    return target


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--check", action="store_true", help="核对已生成的导览。")
    args = parser.parse_args()
    try:
        target = export_guide(PROMPT_ROOT, _TEMPLATE, check=args.check)
    except (OSError, ValueError) as exc:
        parser.exit(1, f"{exc}\n")
    print(f"{'已核对' if args.check else '已导出'} {target}")


if __name__ == "__main__":
    main()
