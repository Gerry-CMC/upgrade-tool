"""数据库层（PRD §23）——单文件 SQLite ``firmware_manager.db`` + **WAL + busy_timeout**。

数据关系（V1.1 修正层级）::

    Host ──1:N──> Device ──1:N──> UpgradeTask ──1:N──> TaskEvent
                                     ↑
    UpgradeJob ──1:N─────────────────┘        （Task 属于 Job，非反向）

    FirmwarePackage ──N:1──> UpgradePlan ──1:1──> UpgradeTask

约束：

* ``UpgradeJob.job_id`` **UNIQUE**（含主控标识，防多主控冲突）；
* ``(UpgradeTask.job_id, UpgradeTask.device_id)`` 复合唯一 —— 一次 Job 内一设备一 Task；
* ``TaskEvent (task_id, seq)`` 唯一，``seq`` 单调递增（断点恢复据此判序）；
* ``TaskEvent.timestamp`` 一律主控 UTC。
"""

from __future__ import annotations

from .engine import Database, build_engine, configure_pragmas
from .orm import Base
from .repository import Repository

__all__ = ["Base", "Database", "Repository", "build_engine", "configure_pragmas"]
