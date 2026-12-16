"""构建用量的脱敏快照，只允许固定的角色标识和累计数字。"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, NonNegativeInt, PositiveInt, model_validator

from .plan import Stage

BuildRole = Literal["builder", Stage]  # 规划及四个执行角色，不包含问答。
BUILD_ROLES: tuple[BuildRole, ...] = ("builder", "extractor", "resolver", "analyzer", "organizer")


class RoleUsage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    agent: BuildRole  # 构建角色标识。
    requests: NonNegativeInt  # 已发起请求数，含失败和补跑。
    reported_requests: NonNegativeInt  # 同时回报输入与输出词元的请求数。
    input_tokens: NonNegativeInt | None  # 已回报输入词元合计，从未回报为空。
    output_tokens: NonNegativeInt | None  # 已回报输出词元合计，含推理，从未回报为空。
    reasoning_tokens: NonNegativeInt | None  # 全部请求均回报时合计，含任一缺报或未请求时为空。
    estimated_tokens: NonNegativeInt  # 未结算输入估算和输出预留之和。
    elapsed_ms: NonNegativeInt  # 等待模型的累计毫秒，含失败，不含本地工具。

    @model_validator(mode="after")
    def _consistent_receipts(self) -> "RoleUsage":
        if self.reported_requests > self.requests:
            raise ValueError("完整回执数不能超过角色请求数。")
        if not self.requests:
            if (self.input_tokens is not None or self.output_tokens is not None or self.reasoning_tokens is not None
                    or self.estimated_tokens or self.elapsed_ms):
                raise ValueError("未发起请求的角色没有模型用量。")
        if self.reported_requests and (self.input_tokens is None or self.output_tokens is None):
            raise ValueError("完整回执需要同时计入输入和输出词元。")
        if self.reported_requests == self.requests and self.estimated_tokens:
            raise ValueError("全部用量均已结算时不能保留估算。")
        return self


class BuildUsage(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    request_limit: PositiveInt | None  # 本次构建请求上限，无单独限制时为空。
    token_limit: PositiveInt | None  # 本次构建词元上限，无单独限制时为空。
    cost_limit_micro_cny: PositiveInt | None = None  # 累计构建费用上限，单位微元，旧记录为空。
    cost_used_micro_cny: NonNegativeInt | None = None  # 截至采样已结算累计保守估算，含历史，单位微元。
    cost_reserved_micro_cny: NonNegativeInt | None = None  # 截至采样在途及缺报预留，单位微元。
    time_limit_ms: PositiveInt  # 本次构建图实际使用的总时限，毫秒。
    elapsed_ms: NonNegativeInt  # 从进入构建图到采样的实际毫秒，包含本地工作。
    roles: list[RoleUsage] = Field(min_length=len(BUILD_ROLES), max_length=len(BUILD_ROLES))  # 每种角色一行。

    @model_validator(mode="after")
    def _check_snapshot(self) -> "BuildUsage":
        amounts = (self.cost_limit_micro_cny, self.cost_used_micro_cny, self.cost_reserved_micro_cny)
        if sum(value is not None for value in amounts) not in (0, 3):
            raise ValueError("费用快照需要同时提供累计上限、已结算估算和预留。")
        if len({role.agent for role in self.roles}) != len(BUILD_ROLES):
            raise ValueError("构建用量的角色不能重复。")
        return self
