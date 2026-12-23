"""``TaskEvent`` 全生命周期事件（PRD §15.2 / §23）。

* 时间戳一律以**主控 UTC 时钟**记录（§23 时钟基准），目标机原始输出时间仅作原始文本保留；
* ``(task_id, seq)`` 唯一，``seq`` 单调递增 —— 断点恢复据此判序；
* 所有文本落地前须过 :func:`~firmware_manager.logstore.redact.redact`（约束 12）。
"""

from __future__ import annotations

import re
from enum import Enum
from typing import Final

from pydantic import Field, field_validator

from ...constants import JOB_ID_PATTERN, TASK_ID_PATTERN, ErrorCode, TaskFsmState, TaskStage
from ...identity import assert_path_safe
from .base import FrozenSchemaModel, UtcDatetime

__all__ = ["TaskEvent", "TaskEventName"]

_JOB_ID_RE: Final[re.Pattern[str]] = re.compile(JOB_ID_PATTERN)
_TASK_ID_RE: Final[re.Pattern[str]] = re.compile(TASK_ID_PATTERN)


class TaskEventName(str, Enum):
    """§15.2 持久化的关键事件点（``*`` 标记为断点恢复必读的五点）。"""

    STATE_TRANSITION = "STATE_TRANSITION"
    CONNECTED = "CONNECTED"
    DISCOVERY_FINISHED = "DISCOVERY_FINISHED"
    MATCH_FINISHED = "MATCH_FINISHED"
    PLAN_GUARD_RESULT = "PLAN_GUARD_RESULT"
    PREFLIGHT_RESULT = "PREFLIGHT_RESULT"
    LOCK_ACQUIRED = "LOCK_ACQUIRED"
    LOCK_RELEASED = "LOCK_RELEASED"
    LOCK_STOLEN = "LOCK_STOLEN"
    BACKUP_FINISHED = "BACKUP_FINISHED"
    UPLOAD_VERIFIED = "UPLOAD_VERIFIED"
    #: * 升级开始
    UPGRADE_STARTED = "UPGRADE_STARTED"
    #: * flash 命令已下发（越过 FLASH_BOUNDARY，此后失败即视为设备已被写操作触碰）
    UPGRADE_COMMAND_SENT = "UPGRADE_COMMAND_SENT"
    #: * 升级命令已结束（退出码已回收）
    UPGRADE_FINISHED = "UPGRADE_FINISHED"
    #: * flash 成功后、进入存在性探测/校验前的设备稳定等待
    POST_FLASH_SETTLE = "POST_FLASH_SETTLE"
    REBOOT_CONFIRMED = "REBOOT_CONFIRMED"
    PRESENCE_PROBE_RESULT = "PRESENCE_PROBE_RESULT"
    PCI_RESCAN_TRIGGERED = "PCI_RESCAN_TRIGGERED"
    VERIFY_FINISHED = "VERIFY_FINISHED"
    #: * 升级后校验重读版本时，设备未就绪（show 退出码非 0 / 版本读不到）的有界重试
    VERIFY_RETRY = "VERIFY_RETRY"
    #: 升级成功后的善后：目标机上本次 Task 的传送文件已被自动清理（或清理未完成）
    REMOTE_CLEANUP = "REMOTE_CLEANUP"
    #: * 回滚开始（已停用，保留枚举）
    ROLLBACK_STARTED = "ROLLBACK_STARTED"
    ROLLBACK_COMMAND_SENT = "ROLLBACK_COMMAND_SENT"
    #: * 回滚结束（已停用，保留枚举）
    ROLLBACK_FINISHED = "ROLLBACK_FINISHED"
    FINAL_STATE_SET = "FINAL_STATE_SET"
    MANUAL_ROLLBACK = "MANUAL_ROLLBACK"
    HEARTBEAT = "HEARTBEAT"
    ERROR = "ERROR"


class TaskEvent(FrozenSchemaModel):
    """一次状态转移 / 一个关键动作 = 一条事件（审计与断点恢复的唯一真相源）。"""

    task_id: str
    job_id: str
    host_id: str
    device_id: str
    seq: int = Field(ge=1, description="Task 内单调递增序号")
    name: TaskEventName
    state: TaskFsmState
    stage: TaskStage | None = None
    timestamp: UtcDatetime
    attempt: int = Field(default=0, ge=0)
    rollback_attempt: int = Field(default=0, ge=0)
    flash_boundary_crossed: bool = False
    error_code: ErrorCode | None = None
    message: str = Field(default="", max_length=4000)
    command: str | None = Field(default=None, description="脱敏后的命令文本")
    return_code: int | None = None
    stdout: str | None = Field(default=None, description="脱敏后")
    stderr: str | None = Field(default=None, description="脱敏后")

    @field_validator("job_id")
    @classmethod
    def _job_shape(cls, value: str) -> str:
        if not _JOB_ID_RE.match(value):
            msg = f"job_id 形态非法：{value!r}"
            raise ValueError(msg)
        return value

    @field_validator("task_id")
    @classmethod
    def _task_shape(cls, value: str) -> str:
        if not _TASK_ID_RE.match(value):
            msg = f"task_id 形态非法：{value!r}"
            raise ValueError(msg)
        return value

    @field_validator("host_id", "device_id")
    @classmethod
    def _path_keys(cls, value: str) -> str:
        return assert_path_safe(value, "TaskEvent 目录键")

    @property
    def order_key(self) -> tuple[str, int]:
        """断点恢复判序键（§23：``(task_id, seq)`` 唯一）。"""
        return (self.task_id, self.seq)
