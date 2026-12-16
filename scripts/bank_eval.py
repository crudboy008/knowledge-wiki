"""银行制度首轮独立入口。限回环地址和新库，永不提交第二次构建。"""

import argparse
import asyncio
import hashlib
import json
import logging
import os
import re
import socket
import sys
from pathlib import Path

import uvicorn

from backend.wiki.main import create_app
from backend.wiki.model_route import BANK_EVAL, ROOT
from scripts.bank_channel import RUN, Channel, append, quota, verify
from scripts.bank_run import run
from scripts.bank_trace import bank_observers

PACK = ROOT / "benchmarks/银行制度14份81题"
TARGET = 6000  # 解码后的字符软目标。通过现有配置避免完整制度被分割，不改变模型上下文。
OLD = ROOT / "artifacts/verification/串行联调1215/第十七次/实测/隔离/runs/r-3523aca1312d4f7db06d03ab11b1b471"
FROZEN = ROOT / "artifacts/verification/自然回答与独立对照1216/实测前发布库.sha256"


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def check_inputs() -> dict[str, int]:
    lines = (PACK / "评分标准-第1版/03-静态核验.md").read_text("utf-8-sig")
    files = re.findall(r"^- (.*?)　([a-f0-9]{64})$", lines, re.M)
    if len(files) != 19:
        raise ValueError("核验清单不完整")
    for name, digest in files:
        article = PACK / name.replace("\\", "/")
        if article.resolve() != article or not article.is_relative_to(PACK) or sha(article) != digest:
            raise ValueError("评测包摘要不一致")
    texts = {PACK / n.replace("\\", "/") for n, _ in files if n.startswith("仅正文-")}
    if len(texts) != 14 or texts != set((PACK / "仅正文-Markdown-14份").iterdir()):
        raise ValueError("输入目录与清单不符")
    frozen = FROZEN.read_text("utf-8-sig").splitlines()
    for line in frozen:
        expected, path = line.split("  ", 1)
        if sha(OLD / path) != expected:
            raise ValueError("历史库与冻结清单不一致")
    return {"评测包匹配": len(files), "旧库匹配": len(frozen), "正文篇数": len(texts),
            "字符数": sum(len(p.read_text("utf-8")) for p in texts), "批次软目标": TARGET}


def prepare(resume: bool) -> None:
    if not BANK_EVAL or RUN.resolve() != RUN or not RUN.is_relative_to(ROOT / "artifacts/evaluations"):
        raise ValueError("评测进程或评测目录错误")
    for path in (RUN, RUN / "data", RUN / "空样例"):
        if path.resolve() != path or (path.exists() and path.samefile(ROOT / "data")):
            raise ValueError("数据路径存在重定向")
    before = check_inputs()
    if not resume:
        RUN.mkdir(parents=True, exist_ok=False)
        (RUN / "data").mkdir()
        (RUN / "空样例").mkdir()
    elif not (RUN / "构建提交.json").is_file() or not (RUN / "data").is_dir():
        raise ValueError("没有可恢复的执行记录")
    if any((RUN / "空样例").iterdir()) or (not resume and any((RUN / "data").iterdir())):
        raise ValueError("存在未授权的历史数据")
    if (RUN / "停止.json").exists():
        raise ValueError("请先核实停机原因")
    append(RUN / "隔离核验.jsonl", {**before, "路径":str(RUN), "恢复已发布版本":resume, "空样例":True})
    os.environ["WIKI_BATCH_CHARS"] = str(TARGET)


async def execute(resume: bool) -> None:
    prepare(resume)
    logging.basicConfig(filename=RUN / "运行.log", encoding="utf-8", level=logging.INFO,
                        format="%(asctime)s %(name)s %(levelname)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    verify(RUN)
    model = Channel(RUN)
    application = create_app(data_dir=RUN / "data", sample_root=RUN / "空样例",
                             retry_from=None, bank_channel=model, bank_observer=bank_observers(RUN))
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
        config = uvicorn.Config(application, host="127.0.0.1", port=port, log_config=None, access_log=False)
        service = uvicorn.Server(config)
        task = asyncio.create_task(service.serve(sockets=[sock]))
        try:
            while not service.started:
                if task.done():
                    await task
                    raise RuntimeError("本机服务未成功启动")
                await asyncio.sleep(0.1)
            append(RUN / "隔离核验.jsonl", {"专属端口": port, "执行进程": os.getpid()})
            print("独立服务已启动", port, flush=True)
            await asyncio.to_thread(run, f"http://127.0.0.1:{port}", RUN, resume=resume)
        finally:
            service.should_exit = True
            await task
            append(RUN / "隔离核验.jsonl", {**check_inputs(), "服务已退出":True})
            quota(RUN)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--live", action="store_true", help="只在全新目录运行")
    mode.add_argument("--resume", action="store_true", help="只查存量版本、接续未发题")
    mode.add_argument("--check", action="store_true", help="只校验文件清单")
    args = parser.parse_args()
    if args.check:
        print(json.dumps(check_inputs(), ensure_ascii=False))
    elif not BANK_EVAL:
        sys.exit("未显式启用独立评测配置")
    else:
        asyncio.run(execute(args.resume))
