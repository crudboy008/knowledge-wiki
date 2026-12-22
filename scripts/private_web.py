"""启动桌面知识库网页，使用独立资料和通用模型连接。"""

import argparse
import json
import os
from pathlib import Path

from backend.wiki.private_web import (
    DEFAULT_BATCH_CHARS, DEFAULT_CONCURRENCY, DEFAULT_TRACE_MAX_GIB, PrivateWebRoot,
)


def _port(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("端口必须是 1024 至 65535 的整数。") from None
    if not 1024 <= value <= 65535:
        raise argparse.ArgumentTypeError("端口必须是 1024 至 65535 的整数。")
    return value


def _concurrency(raw: str) -> int:
    try:
        value = int(raw) if raw.isascii() and raw.isdecimal() else 0
    except ValueError:
        value = 0
    if value < 1:
        raise argparse.ArgumentTypeError("并发上限必须为正整数。")
    return value


def _desktop_settings(app_data: Path) -> tuple[Path, int, int]:
    path = app_data / "KnowledgeWiki" / "desktop.json"
    try:
        settings = json.loads(path.read_text(encoding="utf-8-sig"))
    except FileNotFoundError:
        return app_data / "KnowledgeWiki-Desktop", 8000, DEFAULT_CONCURRENCY
    except (OSError, ValueError):
        raise ValueError("无法读取本机 KnowledgeWiki/desktop.json。") from None
    if (
        not isinstance(settings, dict) or settings.keys() != {"root", "port", "concurrency"}
        or not isinstance(settings["root"], str) or not Path(settings["root"]).is_absolute()
        or type(settings["port"]) is not int or not 1024 <= settings["port"] <= 65535
        or type(settings["concurrency"]) is not int or settings["concurrency"] < 1
    ):
        raise ValueError("本机 KnowledgeWiki/desktop.json 须提供绝对路径 root、有效端口 port 和正整数 concurrency。")
    return Path(settings["root"]), settings["port"], settings["concurrency"]


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private-web", required=True, action="store_true", help="明确启动桌面产品。")
    parser.add_argument("--desktop-defaults", action="store_true", help="缺省项使用本机桌面启动设置。")
    parser.add_argument("--root", type=Path, help="独立数据根的本机绝对路径。")
    parser.add_argument("--port", type=_port, metavar="1024..65535",
                        help="仅监听 127.0.0.1 上指定端口。")
    parser.add_argument("--batch-chars", default=DEFAULT_BATCH_CHARS, type=int, help="正文软批目标，默认 %(default)s 字符。")
    parser.add_argument("--concurrency", type=_concurrency, help="批调度和模型发送并发上限。")
    parser.add_argument("--trace-max-gib", default=DEFAULT_TRACE_MAX_GIB, type=int, help="档案扫描大小上限，默认 %(default)s GiB。")
    parser.add_argument("--five-batch-trial", type=Path, help="历史五批试跑参数，仅供识别旧启动命令。")
    parser.add_argument("--trial-resume", help="历史五批续接参数，仅供识别旧启动命令。")
    args = parser.parse_args()
    if args.desktop_defaults and None in (args.root, args.port, args.concurrency):
        app_data = os.environ.get("LOCALAPPDATA")
        if app_data:
            try:
                root, port, concurrency = _desktop_settings(Path(app_data))
            except ValueError as exc:
                parser.error(str(exc))
            args.root = root if args.root is None else args.root
            args.port = port if args.port is None else args.port
            args.concurrency = concurrency if args.concurrency is None else args.concurrency
    if args.root is None or args.port is None:
        parser.error("请显式指定 --root 和 --port，或使用本机桌面启动设置。")
    if args.concurrency is None:
        args.concurrency = DEFAULT_CONCURRENCY
    return args


def main() -> None:
    args = _arguments()
    if os.environ.get("WIKI_BANK_EVAL", "") not in ("", "0"):
        raise SystemExit("专用网页禁止启用银行评测配置。")

    # 先检查评测环境开关，再装配应用，避免导入时读取评测模型配置。
    import uvicorn

    from backend.wiki.main import create_app

    try:
        runtime = PrivateWebRoot(args.root, args.batch_chars, args.trace_max_gib,
                                 trial=args.five_batch_trial, trial_resume=args.trial_resume,
                                 concurrency=args.concurrency)
        app = create_app(private_web=runtime)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    uvicorn.run(app, host="127.0.0.1", port=args.port,
                workers=1, reload=False, proxy_headers=False, server_header=False)


if __name__ == "__main__":
    main()
