"""``UpgradeJob`` 批量任务模型（PRD §13.1）。

``Job.status`` 是**聚合态**（由 Task 结果汇总派生），与 §14 的 Task 级状态机层级不同，
须分离存储与计算，不得混用（§13.1 术语澄清）。
"""

from __future__ import annotations

import re
from typing import Final

from pydantic import Field, field_validator, model_validator
from typing_extensions import Self

from ...constants import (
    DEFAULT_MAX_HOSTS,
    DEFAULT_MAX_ROLLBACK_ATTEMPTS,
    ERROR_CODES,
    FORCEABLE_ERROR_CODES,
    JOB_ID_PATTERN,
    ErrorCode,
    ErrorCodeSpec,
    JobStatus,
)
from ...identity import assert_path_safe, short_controller_host
from .base import FrozenSchemaModel, UtcDatetime

__all__ = ["ForceOverride", "UpgradeJob"]

_JOB_ID_RE: Final[re.Pattern[str]] = re.compile(JOB_ID_PATTERN)


class ForceOverride(FrozenSchemaModel):
    """一次 ``--force`` 覆盖软阻断的留痕（§13.1 ``force_overrides[]`` / §17.1 / §20）。"""

    device_id: str
    error_code: ErrorCode
    reason: str = Field(min_length=4, max_length=1000, description="``--reason`` 原文，禁止空泛")
    operator: str = Field(min_length=1, description="OS 账号 + 主控主机名")
    ts: UtcDatetime
    host_id: str | None = None

    @field_validator("device_id", "host_id")
    @classmethod
    def _keys(cls, value: str | None) -> str | None:
        return None if value is None else assert_path_safe(value, "ForceOverride 目录键")

    @field_validator("error_code")
    @classmethod
    def _only_soft_blocks_may_be_overridden(cls, value: ErrorCode) -> ErrorCode:
        """硬阻断永远不能被 ``--force`` 覆盖（约束 7）。"""
        if value not in FORCEABLE_ERROR_CODES:
            spec: ErrorCodeSpec | None = ERROR_CODES.get(value)
            level = spec.blocking.value if spec else "UNKNOWN"
            msg = f"{value.value} 为{level}阻断，任何参数下都不可覆盖（§17.1）"
            raise ValueError(msg)
        if not (ERROR_CODES[value].allow_force):
            msg = f"{value.value} 不允许 force"
            raise ValueError(msg)
        return value


class UpgradeJob(FrozenSchemaModel):
    """一次批量操作对应一个 Job。"""

    job_id: str
    name: str = Field(min_length=1, max_length=128)
    created_at: UtcDatetime
    created_by: str = Field(min_length=1, description="操作系统账号 + 主控主机名（审计）")
    controller_host: str = Field(
        min_length=1, description="发起本次 Job 的主控机标识（多主控并存时必需）"
    )
    status: JobStatus = JobStatus.PENDING

    host_ids: tuple[str, ...] = ()
    concurrency: int = Field(default=DEFAULT_MAX_HOSTS, ge=1, le=500)
    dry_run: bool = Field(
        default=False, description="由 CLI --dry-run / GUI 勾选出，单向写入，执行期只读"
    )

    plan_file: str | None = Field(
        default=None, description="驱动本次执行的计划文件路径（推荐计划驱动）"
    )
    plan_snapshot_hash: str | None = None
    plan_repo_hash: str | None = None

    force_overrides: tuple[ForceOverride, ...] = ()
    max_rollback_attempts: int = Field(
        default=DEFAULT_MAX_ROLLBACK_ATTEMPTS,
        ge=0,
        description="自动重试上限（回滚功能已停用，保留字段）",
    )
    #: 操作员在第 2 步的**必选**"机器是否重启"：``True`` = 每台主机在其**全部设备升级
    #: 完成后**统一重启一次（等所有设备收口，最后才重启）；``False`` = 全程不重启。
    #: 以选择为准，覆盖固件 Manifest 的 ``reboot_required`` 声明。
    host_reboot_after: bool = Field(
        default=False, description="升级完成后是否逐主机统一重启（操作员必选项，覆盖 Manifest）"
    )

    @field_validator("job_id")
    @classmethod
    def _job_id_shape(cls, value: str) -> str:
        if not _JOB_ID_RE.match(value):
            msg = f"job_id 必须形如 JOB-<UTCyyyymmddTHHMMSS>-<主控短名>-<seq>：{value!r}（§13.1）"
            raise ValueError(msg)
        return value

    @field_validator("host_ids")
    @classmethod
    def _host_keys(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(assert_path_safe(host_id, "host_id") for host_id in value)

    @field_validator("controller_host")
    @classmethod
    def _normalize_controller(cls, value: str) -> str:
        return short_controller_host(value)

    @model_validator(mode="after")
    def _job_id_must_carry_controller(self) -> Self:
        """Job ID 含主控标识，防多主控本地 SQLite 各自从 001 起冲突（§13.1 R46）。"""
        if self.controller_host not in self.job_id:
            msg = (
                f"job_id={self.job_id!r} 未包含主控标识 {self.controller_host!r}："
                "多主控场景下必然冲突（§13.1）"
            )
            raise ValueError(msg)
        return self

    @property
    def is_dry_run(self) -> bool:
        return self.dry_run

    def device_force_overrides(self, device_id: str) -> tuple[ForceOverride, ...]:
        return tuple(item for item in self.force_overrides if item.device_id == device_id)
