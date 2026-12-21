"""在普通本机端口启动专用知识库网页，使用独立资料和订阅计量。"""

import argparse
import os
from pathlib import Path


def _port(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError:
        raise argparse.ArgumentTypeError("端口必须是 1024 至 65535 的整数。") from None
    if not 1024 <= value <= 65535:
        raise argparse.ArgumentTypeError("端口必须是 1024 至 65535 的整数。")
    return value


def _arguments() -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--private-web", required=True, action="store_true", help="明确选择专用网页入口。")
    parser.add_argument("--root", required=True, type=Path, help="独立数据根的本机绝对路径。")
    parser.add_argument("--port", required=True, type=_port, metavar="1024..65535",
                        help="仅监听 127.0.0.1 上指定端口。")
    parser.add_argument("--batch-chars", default=6000, type=int, help="正文软批目标，默认 6000 字符。")
    parser.add_argument("--trace-max-gib", default=16, type=int, help="档案扫描大小上限，默认 16 GiB。")
    parser.add_argument("--five-batch-trial", type=Path, help="五批独立试跑，指定本机监控目录。")
    parser.add_argument("--trial-resume", help="仅从指定原任务的五批汇合点解疑，保留原请求名额。")
    return parser.parse_args()


def main() -> None:
    args = _arguments()
    if os.environ.get("WIKI_BANK_EVAL", "") not in ("", "0"):
        raise SystemExit("专用网页禁止启用银行评测配置。")

    # 先检查评测环境开关，再装配应用，避免导入时读取评测模型配置。
    import uvicorn

    from backend.wiki.main import create_app
    from backend.wiki.private_web import PrivateWebRoot

    try:
        runtime = PrivateWebRoot(args.root, args.batch_chars, args.trace_max_gib,
                                 trial=args.five_batch_trial, trial_resume=args.trial_resume)
    except ValueError as exc:
        raise SystemExit(str(exc)) from None
    uvicorn.run(create_app(private_web=runtime), host="127.0.0.1", port=args.port,
                workers=1, reload=False, proxy_headers=False, server_header=False)


if __name__ == "__main__":
    main()
