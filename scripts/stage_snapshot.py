"""离线校验交付包，或从可编辑阶段导出独立快照。禁止覆盖已有交付包。"""

import argparse
import hashlib
import json
import re
import shutil
from pathlib import Path
from urllib.parse import unquote

ROOT = Path(__file__).resolve().parents[1]
MANIFEST = "文件摘要.json"
BANK = "银行制度14份81题"
# 只同步确认过用途的相对路径。模型配置另做结构检查，禁止打包本机环境。
RESOURCES = {
    "benchmarks/银行制度50份305题/正文指纹.json": "评测基准/银行制度50份305题/正文指纹.json",
    "backend/wiki/runtime/schema.py": "智能体提示词/工具参数.py.txt",
    "backend/wiki/runtime/build_files.py": "智能体提示词/授权文件操作.py.txt",
    "backend/wiki/runtime/question_drafts.py": "智能体提示词/疑问草稿归集.py.txt",
    "backend/wiki/runtime/files.py": "智能体提示词/工具会话与查读权限.py.txt",
    "backend/wiki/runtime/knowledge_files.py": "智能体提示词/候选与草稿存储.py.txt",
    "config/应用模型配置.yaml": "模型配置/应用模型配置.yaml",
    "config/银行评测模型配置.yaml": "模型配置/银行评测模型配置.yaml",
    "contracts/接口定义.yaml": "接口契约/接口定义.yaml",
    "contracts/评测报告.schema.json": "接口契约/评测报告.schema.json",
    "contracts/examples/评测报告样例.json": "接口契约/样例/评测报告样例.json",
    "benchmarks/并购尽调/未见题基准.json": "评测基准/并购尽调/未见题基准.json",
    "backend/wiki/runtime/prompts/knowledge.py": "智能体提示词/知识组织与构建.py.txt",
    "backend/wiki/runtime/batch_input.py": "智能体提示词/批次指令.py.txt",
    "backend/wiki/runtime/build_graph.py": "智能体提示词/构建规划.py.txt",
    "backend/wiki/runtime/inquiry.py": "智能体提示词/知识与原文问答.py.txt",
    "backend/wiki/runtime/knowledge.py": "智能体提示词/构建任务组装.py.txt",
    "backend/wiki/runtime/limits.py": "模型配置/运行限制.py.txt",
    "backend/wiki/runtime/build_funds.py": "数据模型/费用表与升级.py.txt",
}
for name in ("双语来源清单样例.json", "接口契约样例.json", "修订公告契约样例.json"):
    RESOURCES["contracts/examples/" + name] = "接口契约/样例/" + name
for name in ("knowledge_schema.sql", "conversation_schema.sql"):
    RESOURCES["backend/wiki/infrastructure/" + name] = "数据模型/" + name
for name in (
    "uv.lock",
    "pyproject.toml",
    ".python-version",
    "frontend/package-lock.json",
    "frontend/package.json",
):
    RESOURCES[name] = "依赖版本/" + name
for name in (
    "评测包.json",
    "LICENSE",
    "盲测问题.jsonl",
    "评分依据-本地修订版.jsonl",
    "评分标准-第1版/00-裁判手册.md",
    "评分标准-第1版/01-逐题评分卡.md",
    "评分标准-第1版/02-逐题评分包.jsonl",
    "评分标准-第1版/03-静态核验.md",
):
    RESOURCES[f"benchmarks/{BANK}/{name}"] = f"评测基准/{BANK}/{name}"
# 题库之外的新文件需要单独审核，不能被通配符自动收入快照。
for name in (
    "A01_全国工程款专用账户操作规程_V3.0.md",
    "A02_成都分行建筑企业工程款专用账户操作规程_V1.2.md",
    "A05_成都分行工程款专用账户操作规程_2024版.md",
    "A21_全国对公账户版本与补充规则管理通告_V1.0.md",
    "A22_成都工程款专用账户补充通知_2025版.md",
    "A24_成都工程款专用账户材料核验清单及附件_V1.0.md",
    "A26_对公支付限额与工作日计算示例_V1.0.md",
    "A27_对公开户异常与强化尽调升级指引_V2.0.md",
    "A28_成都工程款账户版本替代与撤回公告_2025-03.md",
    "A30_企业对公账户开户常见问题与例外处理_FAQ_V1.0.md",
    "A41_全国并购交易资金监管账户操作规程_V2.0.md",
    "A42_苏州分行股权转让价款结算账户操作规程_V1.2.md",
    "A43_全国并购交易资金监管账户操作规程（旧版）_V1.0.md",
    "A44_并购交易分阶段放款条件补充通知_2025版.md",
):
    source_name = f"{BANK}/仅正文-Markdown-14份/{name}"
    RESOURCES[f"benchmarks/{source_name}"] = f"评测基准/{source_name}"


# 本期评测包只同步已审核的通用文件和建库前冻结的正文文件名。
CURRENT_BANK = "银行制度50份305题"
for name in ("标准知识点.jsonl", "逐题查阅.md", "冻结清单.json"):
    source_name = f"{CURRENT_BANK}/黄金数据集/v1/{name}"
    RESOURCES[f"benchmarks/{source_name}"] = f"评测基准/{source_name}"
for name in ("标准知识点.jsonl", "逐题查阅.md", "冻结清单.json",
             "业务规则.jsonl", "逐题映射.jsonl", "规则与变更说明.md"):
    source_name = f"{CURRENT_BANK}/黄金数据集/v2/{name}"
    RESOURCES[f"benchmarks/{source_name}"] = f"评测基准/{source_name}"
for name in ("逐题核心结论.jsonl", "逐题查阅.md", "冻结清单.json"):
    source_name = f"{CURRENT_BANK}/核心结论/v1/{name}"
    RESOURCES[f"benchmarks/{source_name}"] = f"评测基准/{source_name}"
for name in ("评测包.json", "必要证据裁定.tsv", "盲测问题.jsonl", "逐题评分包.jsonl", "裁判手册.md", "来源说明.md", "LICENSE"):
    RESOURCES[f"benchmarks/{CURRENT_BANK}/{name}"] = f"评测基准/{CURRENT_BANK}/{name}"
for name in json.loads((ROOT / "benchmarks" / CURRENT_BANK / "正文指纹.json").read_text("utf-8")):
    if not re.fullmatch(r"A[0-9]+_[^/\\:]+[.]md", name):
        raise ValueError("评测正文文件名无效")
    source_name = f"{CURRENT_BANK}/正文/{name}"
    RESOURCES[f"benchmarks/{source_name}"] = f"评测基准/{source_name}"


def digest(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def resources() -> dict[str, bytes]:
    """收集程序实际读取的资源。模型配置只保留公开模型标识及获准的历史档位结构。"""
    import yaml

    result = {}
    for source, target in RESOURCES.items():
        path = ROOT / source
        if path.resolve() != path or not path.is_file():
            raise ValueError(f"资源缺失或重定向：{source}")
        data = path.read_bytes()
        if source.startswith("config/"):
            obj = yaml.safe_load(data)
            allowed_roles = {
                "builder",
                "extractor",
                "resolver",
                "analyzer",
                "organizer",
                "analyst",
                "baseline",
            }
            if (
                not isinstance(obj, dict)
                or not isinstance(obj.get("model"), str)
                or not re.fullmatch(r"[\w./-]+", obj["model"])
            ):
                raise ValueError(f"模型配置超出快照允许字段：{source}")
            model_only = source == "config/应用模型配置.yaml" and set(obj) == {"model"}
            if not model_only:
                roles = obj.get("roles")
                if (
                    set(obj) != {"model", "roles"}
                    or not isinstance(roles, dict)
                    or set(roles) != allowed_roles
                    or any(
                        not isinstance(settings, dict)
                        or set(settings) != {"reasoning_effort"}
                        or settings["reasoning_effort"] not in ("low", "medium", "high", "xhigh")
                        for settings in roles.values()
                    )
                ):
                    raise ValueError(f"模型配置超出快照允许字段：{source}")
            # 忽略本机注释，避免其携带私人说明。
            data = yaml.safe_dump(obj, allow_unicode=True, sort_keys=False).encode()
        result[target] = data
    return result


def files(folder: Path) -> list[Path]:
    result = []
    for p in sorted(folder.rglob("*")):
        if p.is_symlink() or p.resolve() != p:
            raise ValueError(f"阶段内不得使用外部链接：{p}")
        if p.is_file() and p != folder / MANIFEST:
            if p.name.lower().startswith(".env") or p.suffix.lower() in {
                ".db",
                ".sqlite",
                ".pem",
                ".key",
                ".log",
                ".pfx",
                ".exe",
                ".zip",
            }:
                raise ValueError(f"不允许打包：{p}")
            result.append(p)
    return result


def inspect(folder: Path) -> dict[str, str]:
    """检查可移植性，拒绝越界相对链接与常见凭据形式。"""
    hashes = {}
    headings: dict[Path, set[str]] = {}
    line_counts: dict[Path, int] = {}
    for key in (
        "阶段基线清单.md",
        "设计文档",
        "交互原型",
        "模型配置",
        "接口契约",
        "数据模型",
        "智能体提示词",
        "验收记录",
        "依赖版本",
        "评测基准",
    ):
        if not (folder / key).exists():
            raise ValueError(f"缺少阶段必备内容：{key}")
    for p in files(folder):
        name = p.relative_to(folder).as_posix()
        hashes[name] = digest(p)
        if p.suffix.lower() in {".png", ".jpg", ".webp"}:
            continue
        s = p.read_text(encoding="utf-8-sig")
        if re.search(
            r"sk-[\w-]{24,}|-----BEGIN [A-Z ]*PRIVATE KEY-----|https?://[^/ \s]+:[^/ \s]+@"
            r"|[?&](?:access_token|api_key|signature)=[\w.-]{12,}",
            s,
            re.I,
        ):
            raise ValueError(f"请先排查疑似凭据：{name}")
        if p.suffix == ".md":
            links = re.findall(r"\]\(<?([^\s)>]+)", s)
        elif p.suffix == ".html":
            pairs = re.findall(
                r"""(?:href|src)=["']([^"']+)["']|url\(["']?([^"')]+)""", s
            )
            links = [url or css for url, css in pairs]
        else:
            continue
        for href in links:
            if href.startswith(("https://", "http://", "mailto:", "data:")):
                continue
            resource, _, anchor = href.partition("#")
            target = (
                (p.parent / unquote(resource.split("?")[0])).resolve()
                if resource
                else p
            )
            if not target.is_relative_to(folder) or not target.exists():
                raise ValueError(f"阶段内链接失效或越界：{name} → {href[:140]}")
            if p.suffix != ".md" or not anchor:
                continue
            anchor = unquote(anchor)
            lines = re.fullmatch(r"L(\d+)(?:-L(\d+))?", anchor)
            if lines:
                if target not in line_counts:
                    line_counts[target] = len(target.read_bytes().splitlines())
                start, end = lines.groups()
                if not 1 <= int(start) <= int(end or start) <= line_counts[target]:
                    raise ValueError(f"引用行号超出范围：{name} → {href}")
            elif target.suffix == ".md":
                if target not in headings:
                    text = target.read_text(encoding="utf-8-sig")
                    headings[target] = {
                        re.sub(r"[^\w\s-]", "", title.strip())
                        .replace(" ", "-")
                        .lower()
                        for title in re.findall(r"^#+ (.*)", text, re.M)
                    }
                    headings[target].update(re.findall(r'(?:id|name)="([^"]+)"', text))
                if anchor.lower() not in headings[target]:
                    raise ValueError(f"未找到章节：{name} → {href}")
    return hashes


def check(folder: Path, live: bool = False) -> None:
    hashes = inspect(folder)
    expected = json.loads((folder / MANIFEST).read_text(encoding="utf-8"))
    errors = [
        k for k in hashes.keys() | expected.keys() if hashes.get(k) != expected.get(k)
    ]
    if live:
        errors += [
            k
            for k, data in resources().items()
            if hashes.get(k) != hashlib.sha256(data).hexdigest()
        ]
    if errors:
        raise ValueError(f"摘要或资源不一致：{sorted(set(errors))[:10]}")
    print(f"{folder.name}：{len(hashes)} 份文件的相对链接和摘要检查通过")


def export(source: Path, target: Path) -> None:
    """生成新目录，失败保留现场，不替换既有阶段。"""
    if target.exists() or target.is_relative_to(source) or target.is_relative_to(ROOT):
        raise ValueError("导出位置必须是仓库及源目录之外尚不存在的目录")
    if not (source / "阶段基线清单.md").is_file() or not (source / "设计文档").is_dir():
        raise ValueError("缺少阶段基线清单或设计文档")
    if (source / "冻结说明.md").exists():
        check(source)
        shutil.copytree(source, target)
    else:
        inspect(source)
        data = resources()
        # 先在临时区核验，禁止将不完整的候选包直接交付。
        import tempfile

        with tempfile.TemporaryDirectory() as temp:
            draft = Path(temp).resolve() / "候选"
            shutil.copytree(source, draft)
            for name, content in data.items():
                out = draft / name
                out.parent.mkdir(parents=True, exist_ok=True)
                out.write_bytes(content)
            (draft / MANIFEST).write_text(
                json.dumps(inspect(draft), ensure_ascii=False, indent=2) + "\n",
                encoding="utf-8",
                newline="\n",
            )
            shutil.copytree(draft, target)
    check(target)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("directory", type=Path, help="阶段目录")
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--live", action="store_true", help="同时核对当前程序资源")
    group.add_argument("--export", type=Path, help="导出到仓库外新目录")
    args = parser.parse_args()
    folder = args.directory.resolve()
    if args.export:
        export(folder, args.export.resolve())
    else:
        check(folder, args.live)


if __name__ == "__main__":
    main()
