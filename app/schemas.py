"""控制器 API 的 Pydantic 请求模型（同时决定 /docs 中的表单与示例）。"""

from __future__ import annotations

import re
from typing import Literal

from pydantic import BaseModel, Field, field_validator

from . import settings

# Kubernetes 命名空间/账号名的小写 RFC1123 标签规则
_RFC1123_LABEL = r"^[a-z0-9]([-a-z0-9]*[a-z0-9])?$"


class DrillConfigIn(BaseModel):
    """演练场景配置：停摆区间 + 补跑时限 + 计划日期。

    所有时间均为 UTC（ISO8601，可带 ``Z``）。默认值就是
    2026-11-01 纽约秋季拨回日的标准双 01:30 场景，可直接提交，
    也可在 /docs 中改成自己的停摆区间与补跑截止时刻。
    """

    timezone: str = Field(
        default=settings.DEFAULT_TIMEZONE,
        description="计划所用时区（IANA 名），默认 America/New_York",
        examples=["America/New_York"],
    )
    local_time: str = Field(
        default=settings.DEFAULT_LOCAL_TIME,
        pattern=r"^([01]\d|2[0-3]):[0-5]\d$",
        description="纽约当地每天的巡检时刻 HH:MM，默认 01:30",
        examples=["01:30"],
    )
    dates: list[str] = Field(
        default_factory=lambda: list(settings.DEFAULT_DATES),
        description=(
            "要生成计划的纽约本地日期（YYYY-MM-DD）。"
            "2026-11-01 为秋季拨回日，当天 01:30 会生成两个不同 UTC 瞬间。"
        ),
        examples=[["2026-11-01"]],
    )
    initial_clock: str = Field(
        default=settings.DEFAULT_INITIAL_CLOCK,
        description="演练开始时的虚拟时钟（UTC ISO8601）",
        examples=["2026-11-01T04:00:00Z"],
    )
    outage_start: str = Field(
        default=settings.DEFAULT_OUTAGE_START,
        description="停摆区间起点（UTC）：控制器不可用开始",
        examples=["2026-11-01T05:00:00Z"],
    )
    outage_end: str = Field(
        default=settings.DEFAULT_OUTAGE_END,
        description="停摆区间终点（UTC）：控制器恢复时刻，推进时钟到此处之后才可跑轮次",
        examples=["2026-11-01T07:30:00Z"],
    )
    catchup_deadline: str = Field(
        default=settings.DEFAULT_CATCHUP_DEADLINE,
        description="补跑时限/截止时刻（UTC）：虚拟时钟超过它仍未建成的计划点将跳过",
        examples=["2026-11-01T12:00:00Z"],
    )
    namespace: str = Field(
        default=settings.DEFAULT_NAMESPACE,
        min_length=1,
        max_length=63,
        description="模拟 K8s 命名空间",
        examples=["inspection"],
    )


class ClockAdvanceIn(BaseModel):
    """推进虚拟时钟：二选一。"""

    minutes: float | None = Field(default=None, ge=0, le=100000, description="向前推进的分钟数")
    seconds: float | None = Field(default=None, ge=0, le=10000000, description="向前推进的秒数")
    to: str | None = Field(default=None, description="直接设置到该 UTC 时刻（ISO8601）")


class RestrictedInspectionIn(BaseModel):
    """受限巡检选项：补跑 Job 以指定 ServiceAccount 运行，并先做授权核查。

    控制器会在创建 Job 前，通过模拟 Kubernetes API 的
    ``SubjectAccessReview`` 接口核查该账号对 ``pods`` / ``events`` 的
    ``list`` 授权（先集群级、集群拒绝再逐命名空间），核查实发次数受
    ``auth_check_quota`` 限制并**单独计数**（不占用 Job 查询/创建额度）。
    """

    service_account: str = Field(
        ..., min_length=1, max_length=253, pattern=_RFC1123_LABEL,
        description="补跑 Job 使用的 ServiceAccount 名称（位于 Job 所在命名空间）",
        examples=["inspector-sa"],
    )
    target_namespaces: list[str] = Field(
        ..., min_length=1,
        description="本轮要巡检的命名空间列表（去重、按字典序处理）",
        examples=[["team-a", "team-b"]],
    )
    auth_check_quota: int = Field(
        ..., ge=1, le=200,
        description=(
            "本轮授权核查（SubjectAccessReview）次数上限；按实发次数单独计数，"
            "不占用 Job 查询/创建额度；额度用尽而未发出的核查项记为 unverified"
        ),
        examples=[1],
    )

    @field_validator("target_namespaces")
    @classmethod
    def _validate_namespaces(cls, value: list[str]) -> list[str]:
        cleaned: list[str] = []
        for item in value:
            name = (item or "").strip()
            if len(name) > 63 or not re.match(_RFC1123_LABEL, name):
                raise ValueError(f"非法命名空间名（需符合 RFC1123 标签）: {item!r}")
            if name not in cleaned:
                cleaned.append(name)
        if not cleaned:
            raise ValueError("target_namespaces 至少包含一个命名空间")
        return sorted(cleaned)


class RoundIn(BaseModel):
    """执行一个恢复轮次。"""

    quota: int = Field(
        ..., ge=1, le=200,
        description="本轮 Job API 调用额度；查询和创建各扣 1，用尽即停，下轮再设新额度",
        examples=[2],
    )
    note: str | None = Field(default=None, description="本轮备注（可选）", examples=["恢复后第一轮，额度2"])
    inspection: RestrictedInspectionIn | None = Field(
        default=None,
        description=(
            "可选：受限巡检选项。填写后本轮先对 ServiceAccount 做 pods/events list "
            "授权核查（SubjectAccessReview，独立额度），仅当至少一项获准时才创建 Job，"
            "且 Job 只逐命名空间巡检获准的资源；无获准项则暂缓建单（held_authorization）"
        ),
    )


class FaultIn(BaseModel):
    """故障注入控制（一次性，作用于下一次创建）。"""

    mode: Literal[
        "off",
        "disconnect_before_write",
        "drop_response_after_commit",
    ] = Field(
        ...,
        description=(
            "off=关闭；disconnect_before_write=创建请求未落库即断开；"
            "drop_response_after_commit=建成后丢失回执"
        ),
    )
    one_shot: bool = Field(default=True, description="是否一次性触发（默认是）")
