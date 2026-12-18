"""按评测包运行独立知识侧问答。离线检查不开服务、不创建答卷、不调用模型。"""

import argparse
import asyncio
import json
import logging
import os
import shutil
import socket
import sqlite3
import sys
from collections import Counter
from contextlib import closing
from pathlib import Path
from tempfile import TemporaryDirectory

import uvicorn

from backend.wiki.infrastructure.build_repository import BuildRepository
from backend.wiki.infrastructure.knowledge_store import KnowledgeStore
from backend.wiki.main import create_app
from backend.wiki.model_route import BANK_EVAL, ROOT
from scripts.bank_channel import Channel, append, quota, verify
from scripts.bank_evidence import require_evidence
from scripts.bank_pack import EvaluationPack, load_pack
from scripts.bank_run import _document_rows, _identifier, _inputs, _lock, _read, _run_locked
from scripts.bank_trace import bank_observers

TARGET = 6000  # 新建时的批次软目标，单位为解码后的字符数。
OUTPUT = ROOT / "artifacts/evaluations"


def summary(suite: EvaluationPack) -> dict[str, object]:
    return {
        "评测包指纹": suite.fingerprint, "正文篇数": len(suite.documents), "盲题数": len(suite.questions),
        "评分包数": len(suite.scores), "逐题正文定位数": sum(len(s["正文核对"]) for s in suite.scores.values()),
        "有必要证据组": sum(bool(s.get("必要证据组")) for s in suite.scores.values()),
        "待复核": {key: s["待复核原因"] for key, s in suite.scores.items() if s.get("待复核原因")},
        "未登记依据": sum("必要证据组" not in s for s in suite.scores.values()),
        "判卷分组": dict(Counter(s["建议组别"] for s in suite.scores.values())),
    }


def copy_published(source: Path, target: Path, suite: EvaluationPack) -> str:
    """只复制独立发布库及知识文件。排除运行档案、会话和业务库，验证副本后才可答题。"""
    source = source.resolve(strict=True)
    db = source / "knowledge.sqlite"
    if (source == (ROOT / "data").resolve() or not db.is_file() or db.resolve() != db
            or target.resolve().is_relative_to(source)):
        raise ValueError("请选择独立发布库，副本目录必须与原库分离")
    target.mkdir(exist_ok=False)
    with closing(sqlite3.connect(db.as_uri() + "?mode=ro", uri=True)) as original, closing(
        sqlite3.connect(target / db.name)
    ) as clone:
        original.backup(clone)
        rows = clone.execute("SELECT run_id, status FROM runs").fetchall()
        if len(rows) != 1 or rows[0][1] != "ready":
            raise ValueError("评测只接受单一已发布版本的独立库")
        version = _identifier(rows[0][0])
    folder = source / "runs" / version
    if folder.resolve() != folder:
        raise ValueError("发布版本目录存在重定向")
    for item in folder.iterdir():
        if item.name == "records":
            continue
        if item.resolve() != item:
            raise ValueError("发布文件存在重定向")
        files = item.rglob("*") if item.is_dir() else (item,)
        for file in files:
            if file.resolve() != file:
                raise ValueError("发布文件存在重定向")
            if file.is_file():
                dest = target / file.relative_to(source)
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copyfile(file, dest)
    with closing(KnowledgeStore(target)) as store:
        detail = BuildRepository(store).detail(version)
        _document_rows(detail, _inputs(suite)[0])
    return version


def check_inputs(suite: EvaluationPack, published_data: Path | None = None) -> dict[str, object]:
    result = summary(suite)
    if published_data is not None:
        with TemporaryDirectory(prefix="wiki-check-") as tmp:
            result["已核对版本"] = copy_published(published_data, Path(tmp) / "data", suite)
    return result


def _validate_root(root: Path, suite: EvaluationPack, published: Path | None) -> None:
    if (not BANK_EVAL or root.resolve() != root or root == OUTPUT or not root.is_relative_to(OUTPUT)
            or root.is_relative_to(suite.root) or suite.root.is_relative_to(root)):
        raise ValueError("需独立评测进程，并在评测输出目录下指定独立批次目录")
    if published and root.is_relative_to(published.resolve().parent):
        raise ValueError("评测批次必须独立于发布档案")
    for path in (root / "data", root / "空样例", root / "逐题", root / "评测包锁定.json", root / "执行.lock"):
        if path.resolve() != path or (path.exists() and path.samefile(ROOT / "data")):
            raise ValueError("数据路径存在重定向")
    for database in (root / "data").glob("*.sqlite*"):
        if database.resolve() != database or not database.is_file() or database.stat().st_nlink != 1:
            raise ValueError("评测库及其附属文件必须是独立文件")


def prepare(root: Path, suite: EvaluationPack, published: Path | None, resume: bool) -> str | None:
    if (root / "停止.json").exists():
        raise ValueError("请先核实停机原因")
    if resume:
        if published is not None or not (root / "data/knowledge.sqlite").is_file():
            raise ValueError("续接只能复用本批次已有的知识库副本")
        lock = _read(root / "评测包锁定.json")
        if lock.get("评测包指纹") != suite.fingerprint:
            raise ValueError("续接评测包指纹不匹配")
        version: str | None = lock["指定已发布版本"]
        if version is None and not (root / "构建提交.json").is_file():
            raise ValueError("缺少构建提交记录，不自动重建")
        if version is not None:
            version = _identifier(version)
    else:
        (root / "空样例").mkdir()
        version = None
        if published is None:
            (root / "data").mkdir()
        else:
            version = copy_published(published, root / "data", suite)
    if any((root / "空样例").iterdir()):
        raise ValueError("评测样例目录应为空")
    append(root / "隔离核验.jsonl", {**summary(suite), "续接": resume, "复用版本": version})
    os.environ["WIKI_BATCH_CHARS"] = str(TARGET)
    return version


async def execute(root: Path, suite: EvaluationPack, published: Path | None, resume: bool) -> None:
    _validate_root(root, suite, published)
    require_evidence(suite.scores)
    if not resume:
        root.mkdir(parents=True, exist_ok=False)
    with _lock(root):
        version = prepare(root, suite, published, resume)
        await _serve(root, suite, version, resume)


async def _serve(root: Path, suite: EvaluationPack, version: str | None, resume: bool) -> None:
    logging.basicConfig(filename=root / "运行.log", encoding="utf-8", level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    verify(root)
    model = Channel(root)
    application = create_app(data_dir=root / "data", sample_root=root / "空样例",
                             retry_from=None, bank_channel=model, bank_observer=bank_observers(root))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        config = uvicorn.Config(application, host="127.0.0.1", port=port, log_config=None, access_log=False)
        service = uvicorn.Server(config)
        task = asyncio.create_task(service.serve(sockets=[sock]))
        client: asyncio.Task[None] | None = None
        try:
            while not service.started:
                if task.done():
                    await task
                    raise RuntimeError("本机服务未成功启动")
                await asyncio.sleep(0.1)
            append(root / "隔离核验.jsonl", {"专属端口": port, "执行进程": os.getpid()})
            print("独立服务已启动", port, flush=True)
            client = asyncio.create_task(asyncio.to_thread(
                _run_locked, f"http://127.0.0.1:{port}", root, resume=resume, suite=suite, published_id=version,
            ))
            await asyncio.shield(client)
        finally:
            service.should_exit = True
            try:
                await task
            finally:
                # 取消协程不会停止工作线程，等待它完成原子写入后再释放批次锁。
                if client is not None:
                    await asyncio.gather(client, return_exceptions=True)
            append(root / "隔离核验.jsonl", {**summary(suite), "服务已退出": True})
            quota(root)


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pack", type=Path, required=True, help="含评测包清单的目录")
    parser.add_argument("--run-dir", type=Path, help="独立批次输出目录，续接时指定原批次")
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true", help="真实问答，需要明确指定复用或建库")
    mode.add_argument("--resume", action="store_true", help="续接该批次，不重新提交已发题目")
    mode.add_argument("--check", action="store_true", help="只离线校验评测包和可选的已发布库")
    source = parser.add_mutually_exclusive_group()
    source.add_argument("--published-data", type=Path, help="已有独立库的数据目录，原件只读")
    source.add_argument("--build", action="store_true", help="明确申请在新批次建库")
    args = parser.parse_args()
    if args.check and (args.build or args.run_dir):
        parser.error("检查不接受建库或运行目录")
    if args.live and not (args.published_data or args.build):
        parser.error("真实运行须明确选择复用已发布库或新建")
    if args.resume and (args.published_data or args.build):
        parser.error("续接不得更换数据或重新建库")
    suite = load_pack(args.pack)
    if args.check:
        print(json.dumps(check_inputs(suite, args.published_data), ensure_ascii=False))
    elif not args.run_dir or not BANK_EVAL:
        parser.error("需显式启用独立评测配置并指定批次目录")
    else:
        asyncio.run(execute(args.run_dir.absolute(), suite, args.published_data, args.resume))


if __name__ == "__main__":
    try:
        main()
    except (KeyError, OSError, ValueError, RuntimeError, sqlite3.Error) as error:
        sys.exit(f"评测检查失败：{error}")
