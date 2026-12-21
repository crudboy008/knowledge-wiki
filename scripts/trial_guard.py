"""仅对明确指定的五批试跑生效，只管理监控信号、试跑登记及缓存异常。"""
import json
import re
import time
from collections import deque
from pathlib import Path


class TrialStop(ValueError):
    """只传固定的停机原因，不携带订阅数据或请求原文。"""


class TrialGuard:
    def __init__(self, folder: Path, audit: Path, *, resume: str | None = None) -> None:
        self.folder = folder  # 本机独立监控目录。
        self.windows: dict[str, deque[tuple[int, int]]] = {}  # 会话对应后续轮总输入、缓存读取数。
        self.check()
        # 兼容旧登记文件名，仅检查是否已用，绝不读取历史额度。
        if any((audit / name).exists() for name in ("模型请求.jsonl", "试跑起点.json", "试跑登记.json")):
            raise TrialStop("试跑须使用全新目录，禁止重复启动")
        self.resume = resume  # 只绑定明确指定的原提取任务，首次试跑为空。
        prior = audit / "前段"
        if resume is None and prior.exists():
            raise TrialStop("已有试跑历史，不允许重新建立起点")
        if resume is not None and (not re.fullmatch("r-[a-f0-9]{32}", resume) or not prior.is_dir()):
            raise TrialStop("续接来源编号无效或缺少前段记录")
        # 具体中断记录及提取汇合摘要由续接预览和正式受理分别核实。
        with (audit / "试跑登记.json").open("x", encoding="utf8") as fp:
            json.dump({"续接来源": resume}, fp, ensure_ascii=False)

    def check(self) -> None:
        if (self.folder / "紧急停止.txt").exists() or (self.folder / "结束.txt").exists():
            raise TrialStop("监控已停止试跑")
        beat = self.folder / "监控心跳.txt"
        if not beat.is_file() or not -1 <= time.time() - beat.stat().st_mtime <= 15:
            raise TrialStop("监控未就绪或心跳已过期")

    def receipt(self, session: str, turn: int, tokens: int, hits: object) -> None:
        if turn <= 1:
            return
        if type(hits) is not int or not 0 <= hits <= tokens or tokens <= 0:
            raise TrialStop("无法确认试跑缓存计量")
        window = self.windows.setdefault(session, deque(maxlen=5))
        window.append((tokens, hits))
        if len(window) == 5 and sum(h for _, h in window) * 10 < sum(t for t, _ in window) * 7:
            raise TrialStop("同一会话后续五轮加权缓存读取低于七成")
