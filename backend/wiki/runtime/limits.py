"""问答角色调用边界、构建用量与发送计费关口。"""

from __future__ import annotations

import asyncio
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from math import isfinite
from time import monotonic
from typing import Literal
from uuid import uuid4

from ..domain.build_usage import BUILD_ROLES, BuildRole, BuildUsage, RoleUsage
from ..model_route import BANK_EVAL
from .build_funds import BuildFunds, BuildFundsError, MemoryBuildFunds
from .context_budget import MODEL_WINDOW, MODEL_OUTPUT
from .protocol import ModelReply, ModelRequest, RejectedModelReply, Role, RuntimeFailure, Usage
from ..application.build_records import record


@dataclass(frozen=True)
class RoleLimit:
    seconds: float  # 单侧问答共享的安全时限，单位秒，覆盖预读、选证和正文生成。


ROLE_LIMITS: dict[Role, RoleLimit] = {
    "analyst": RoleLimit(3600),
    "baseline": RoleLimit(3600),
}
_DEFAULT_OUTPUT_TOKENS = MODEL_OUTPUT  # 官方默认输出上限，含推理，用于费用预留。
# 项目尚未校准同版分词器。预留最大可计费输入，不把费用估算当作容量拒绝依据。
MAX_INPUT_TOKENS = MODEL_WINDOW  # 官方快速模型的上下文容量，单位词元。
_INPUT_MICRO_CNY = 2  # 高峰时段缓存未命中，每个输入词元的微元数。
_OUTPUT_MICRO_CNY = 8  # 高峰时段每个输出词元的微元数，输出已含推理。
_CLOSE_SECONDS = 1.0  # 在调度下一次尝试前确认前次传输已退出的最大等待秒数


@dataclass(frozen=True)
class BuildLimits:
    requests: int | None = None  # 整图请求次数，显式注入才生效。
    seconds: float = (180 + 30) * 60  # 上游观察窗与收尾合计的整图安全时限，秒。
    tokens: int | None = None  # 整图词元上限，显式注入才生效。

    def __post_init__(self) -> None:
        if (any(value is not None and (type(value) is not int or value < 1) for value in (self.requests, self.tokens))
                or not isfinite(self.seconds) or self.seconds <= 0):
            raise ValueError("构建预算必须为正数")


class BuildLimitReached(RuntimeFailure):
    """构建总量耗尽必须停止后续调度，不能按单个阶段失败补跑。"""

    def __init__(self, reason: Literal["请求次数", "时间", "词元", "传输收尾", "费用", "费用账本"]) -> None:
        super().__init__("BUDGET_EXHAUSTED")
        self.reason = reason  # 仅固定中文类型进入事件和报告
        message = {
            "传输收尾": "上次请求在收尾时限内未退出，已停止后续调用",
            "费用": "累计构建费用预算不足，无法覆盖完整请求，已停止后续调用",
            "费用账本": "构建费用账本不可用，已停止后续调用",
        }.get(reason, f"整次构建的{reason}预算已耗尽")
        self.args = (message,)


@dataclass
class Reservation:
    request: ModelRequest  # 交给传输的完整请求，使用官方默认输出上限。
    charge_id: str  # 本地请求编号，用于持久化预留和幂等结算。
    input_tokens: int  # 输入预估，收到完整计量时替换
    output_tokens: int  # 本次输出预留，失败或缺失用量时保留
    sent: bool = False  # 是否已成功预留并进入传输，只有此状态才能结算。
    usage: Usage = Usage()  # 已收到的回执，字段只接受首次有效回报。


@dataclass
class _RoleMeter:
    requests: int = 0  # 已发起请求数，含失败、中断和补跑。
    reported_requests: int = 0  # 输入和输出词元都已回报的请求数。
    input_tokens: int | None = None  # 已回报输入词元合计，从未回报为空。
    output_tokens: int | None = None  # 已回报输出词元合计，从未回报为空。
    reasoning_tokens: int = 0  # 已回报推理词元合计，用于全部请求均报告时展示。
    reasoning_reports: int = 0  # 实际回报推理用量的请求数，含回报零。
    estimated: int = 0  # 缺失输入估算和输出预留共计的词元数。
    wait_seconds: float = 0.0  # 等待模型的累计秒数，含失败或取消。

    def settle(self, reservation: Reservation, usage: Usage) -> None:
        old = reservation.usage
        if old.input_tokens is None and usage.input_tokens is not None:
            self.input_tokens = (self.input_tokens or 0) + usage.input_tokens
            self.estimated -= reservation.input_tokens
        if old.output_tokens is None and usage.output_tokens is not None:
            self.output_tokens = (self.output_tokens or 0) + usage.output_tokens
            self.estimated -= reservation.output_tokens
        if old.reasoning_tokens is None and usage.reasoning_tokens is not None:
            self.reasoning_tokens += usage.reasoning_tokens
            self.reasoning_reports += 1
        merged = Usage(
            old.input_tokens if old.input_tokens is not None else usage.input_tokens,
            old.output_tokens if old.output_tokens is not None else usage.output_tokens,
            old.reasoning_tokens if old.reasoning_tokens is not None else usage.reasoning_tokens,
        )
        if ((old.input_tokens is None or old.output_tokens is None)
                and merged.input_tokens is not None and merged.output_tokens is not None):
            self.reported_requests += 1
        reservation.usage = merged

    def snapshot(self, agent: BuildRole) -> RoleUsage:
        return RoleUsage(
            agent=agent, requests=self.requests, reported_requests=self.reported_requests,
            input_tokens=self.input_tokens, output_tokens=self.output_tokens,
            reasoning_tokens=self.reasoning_tokens if self.requests and self.reasoning_reports == self.requests else None,
            estimated_tokens=self.estimated, elapsed_ms=round(self.wait_seconds * 1000),
        )


class BuildMeter:
    def __init__(
        self, limits: BuildLimits, *, funds: BuildFunds | MemoryBuildFunds | None = None,
        subscription_metered: bool = False, generic_recovery: bool = False,
    ) -> None:
        self.limits = limits  # 仅本次图执行使用的不可变上限
        self.generic_recovery = generic_recovery
        self.prior_requests = 0
        self.prior_tokens = 0
        self.prior_seconds = 0.0
        self.started = monotonic()  # 墙钟间隔使用单调时钟，单位秒
        self._subscription_metered = BANK_EVAL or subscription_metered  # 专用渠道核实订阅，仍保留整图次数及时间。
        self._funds = None if self._subscription_metered else (funds if funds is not None else MemoryBuildFunds())
        self._funds_unavailable = False  # 本图遇到账本错误后不能继续发送模型请求。
        self._cost_overdrawn = False  # 是否收到超过累计费用上限的实际计量。
        self._dispatch_closed = False  # 已关闭的构建只接收在途回执，禁止新增模型和工具调用。
        self._roles: dict[Role, _RoleMeter] = {role: _RoleMeter() for role in BUILD_ROLES}  # 按角色记账，整图总量从此汇总。
        self._sampled_requests = 0  # 上次进度采样已发起请求数，用于同轮工具去重。
        self._closing: set[asyncio.Task[ModelReply]] = set()  # 所有待确认退出的传输。
        self._pending: dict[str, Reservation] = {}  # 等待预检和实际在途请求，缺失回执退出后不再等待。
        self._changed = asyncio.Event()  # 一笔在途请求结束后重新核对预算。

    @property
    def requests(self) -> int:
        return self.prior_requests + sum(role.requests for role in self._roles.values())

    @property
    def reported(self) -> int:
        return sum((role.input_tokens or 0) + (role.output_tokens or 0) for role in self._roles.values())

    @property
    def estimated(self) -> int:
        return sum(role.estimated for role in self._roles.values())

    @property
    def tokens(self) -> int:
        return self.prior_tokens + self.reported + self.estimated

    def remaining(self) -> float:
        return max(0.0, self.limits.seconds - self.prior_seconds - (monotonic() - self.started))

    def checkpoint(self) -> None:
        if self.remaining() <= 0:
            raise BuildLimitReached("时间")
        if self._funds_unavailable:
            raise BuildLimitReached("费用账本")
        if self._cost_overdrawn:
            raise BuildLimitReached("费用")
        if self.limits.tokens is not None and self.tokens > self.limits.tokens:
            raise BuildLimitReached("词元")

    def check_next(self) -> None:
        self.checkpoint()
        if self.limits.requests is not None and self.requests >= self.limits.requests:
            raise BuildLimitReached("请求次数")
        if self.limits.tokens is not None and self.tokens >= self.limits.tokens:
            raise BuildLimitReached("词元")

    async def drain(self) -> None:
        if self._closing:
            await asyncio.wait(tuple(self._closing), timeout=min(_CLOSE_SECONDS, self.remaining()))

    async def before_attempt(self) -> None:
        self.check_next()
        if not self.generic_recovery:
            await self.drain()
            self.check_next()
            self._check_transport_closed()

    def _check_transport_closed(self) -> None:
        if any(not task.done() for task in self._closing):
            raise BuildLimitReached("传输收尾")

    def close_dispatch(self) -> None:
        self._dispatch_closed = True

    def check_dispatch(self) -> None:
        if self._dispatch_closed:
            raise RuntimeFailure("CANCELLED")

    async def wait_for_funds(self, reservation: Reservation, stop: asyncio.Event | None) -> None:
        """在途请求可能释放额度时等待。短暂占位防止并发预检者争用同一份余额。"""
        while True:
            if stop is not None and stop.is_set():
                raise RuntimeFailure("CANCELLED")
            await self.before_attempt()
            self.check_dispatch()
            if self._funds is None:
                # 订阅由专用网关在实际发出前检查，构建和问答共享同一份配额及停止信号。
                self._pending[reservation.charge_id] = reservation
                return
            try:
                balance = self._funds.balance()
            except BuildFundsError as failure:
                self._funds_unavailable = True
                raise BuildLimitReached("费用账本") from failure
            required = sum(item.input_tokens * _INPUT_MICRO_CNY + item.output_tokens * _OUTPUT_MICRO_CNY
                           for item in (*self._pending.values(), reservation) if not item.sent)
            if balance.covers(required):
                self._pending[reservation.charge_id] = reservation
                return
            if not self._pending:
                raise BuildLimitReached("费用")
            changed = self._changed
            try:
                await asyncio.wait_for(changed.wait(), timeout=min(self.remaining(), 0.25))
            except TimeoutError:
                pass  # 定期核对取消和整图截止时间。

    def release(self, reservation: Reservation) -> None:
        self._pending.pop(reservation.charge_id, None)
        self._changed.set()
        self._changed = asyncio.Event()

    def track_closing(self, task: asyncio.Task[ModelReply], reservation: Reservation) -> None:
        self._closing.add(task)

        def exited(future: asyncio.Task[ModelReply]) -> None:
            self._closing.discard(future)
            try:
                if reservation.sent and not future.cancelled():
                    error = future.exception()
                    if error is None:
                        self.settle(reservation, future.result().usage)
                    elif isinstance(error, RejectedModelReply):
                        self.settle(reservation, error.usage)
            finally:
                self.release(reservation)

        task.add_done_callback(exited)

    def reserve(self, request: ModelRequest) -> Reservation:
        """估算完整报文及默认输出费用，实际发送前才入账。"""
        self.check_next()
        request = replace(request, max_tokens=None)
        input_tokens = MAX_INPUT_TOKENS
        if self.limits.tokens is not None and self.tokens + input_tokens + _DEFAULT_OUTPUT_TOKENS > self.limits.tokens:
            raise BuildLimitReached("词元")
        return Reservation(request, uuid4().hex, input_tokens, _DEFAULT_OUTPUT_TOKENS)

    def record_send(self, reservation: Reservation) -> None:
        self.check_dispatch()
        self.check_next()
        # 异步预检期间，其他并行请求也可能开始收尾。
        if not self.generic_recovery:
            self._check_transport_closed()
        if reservation.sent:
            raise RuntimeFailure("INVALID_RESULT")
        if self.limits.tokens is not None and self.tokens + reservation.input_tokens + reservation.output_tokens > self.limits.tokens:
            raise BuildLimitReached("词元")
        role = self._roles[reservation.request.role]
        try:
            covered = self._funds is None or self._funds.reserve(
                reservation.charge_id, reservation.input_tokens * _INPUT_MICRO_CNY,
                reservation.output_tokens * _OUTPUT_MICRO_CNY,
            )
        except BuildFundsError as failure:
            self._funds_unavailable = True
            raise BuildLimitReached("费用账本") from failure
        if not covered:
            raise BuildLimitReached("费用")
        reservation.sent = True
        role.requests += 1
        role.estimated += reservation.input_tokens + reservation.output_tokens

    def settle(self, reservation: Reservation, usage: Usage) -> None:
        if not reservation.sent:
            raise ValueError("尚未实际发送的请求不能结算")
        # 完成用量采集后才由调用方裁决用户取消和整图预算。
        self._roles[reservation.request.role].settle(reservation, usage)
        input_cost = None if self._funds is None or usage.input_tokens is None else usage.input_tokens * _INPUT_MICRO_CNY
        output_cost = None if self._funds is None or usage.output_tokens is None else usage.output_tokens * _OUTPUT_MICRO_CNY
        # 构建档案磁盘写入失败不能抹去已经收到的用量或延迟释放额度。
        if self._funds is not None and (input_cost is not None or output_cost is not None):
            try:
                balance = self._funds.settle(reservation.charge_id, input_cost, output_cost)
            except BuildFundsError:
                self._funds_unavailable = True
            else:
                self._cost_overdrawn = not balance.covers(0)
        record("回执计量", charge_id=reservation.charge_id, input_tokens=usage.input_tokens,
               output_tokens=usage.output_tokens, reasoning_tokens=usage.reasoning_tokens,
               input_micro_cny=input_cost, output_micro_cny=output_cost)

    def record_wait(self, reservation: Reservation, seconds: float) -> None:
        self._roles[reservation.request.role].wait_seconds += seconds

    def snapshot(self) -> BuildUsage:
        self._sampled_requests = self.requests
        try:
            balance = self._funds.balance() if self._funds is not None else None
        except BuildFundsError:
            self._funds_unavailable = True
            balance = None
        return BuildUsage(
            request_limit=self.limits.requests, token_limit=self.limits.tokens,
            cost_limit_micro_cny=balance.limit_micro_cny if balance is not None else None,
            cost_used_micro_cny=balance.used_micro_cny if balance is not None else None,
            cost_reserved_micro_cny=balance.reserved_micro_cny if balance is not None else None,
            time_limit_ms=max(1, round(self.limits.seconds * 1000)),
            elapsed_ms=round((monotonic() - self.started) * 1000),
            roles=[self._roles[role].snapshot(role) for role in BUILD_ROLES],
        )

    def snapshot_after_request(self) -> BuildUsage | None:
        """每次模型应答后只在首个已有工具事件上附带累计快照。"""
        return self.snapshot() if self.requests != self._sampled_requests else None

    def summary(self) -> str:
        request_cap = f"/{self.limits.requests}" if self.limits.requests is not None else ""
        token_cap = f"/{self.limits.tokens}" if self.limits.tokens is not None else ""
        return (f"构建累计请求 {self.requests}{request_cap}，耗时 {monotonic() - self.started:.2f}/"
                f"{self.limits.seconds:g} 秒，词元 {self.tokens}{token_cap}"
                f"（网关报告 {self.reported}，估算及预留 {self.estimated}）")


_meter: ContextVar[BuildMeter | None] = ContextVar("wiki_build_meter", default=None)


def current_meter() -> BuildMeter | None:
    return _meter.get()


@contextmanager
def build_scope(meter: BuildMeter) -> Iterator[None]:
    previous = _meter.set(meter)
    try:
        yield
    finally:
        _meter.reset(previous)
