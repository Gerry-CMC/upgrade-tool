"""ORM 模型（PRD §23）——持久层，与 pydantic 领域模型分离。

* 身份列一律 ``host_id`` / ``device_id``，**不存在** ``c0/c1`` 列作键（约束 2）；
* 时间列存 UTC（``TaskEvent.timestamp`` 为主控 UTC 时钟，§23 时钟基准）；
* 凭据不落库：``Host.password`` / ``private_key`` 只存在于运行期 :class:`SecretStr`，
  库中仅存 ``bmc_credentials_env`` 这类**环境变量名**（约束 12，CI 凭据零泄漏扫描）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    ForeignKeyConstraint,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship

__all__ = [
    "Base",
    "DeviceRow",
    "FirmwarePackageRow",
    "HostRow",
    "TaskEventRow",
    "UpgradeJobRow",
    "UpgradePlanRow",
    "UpgradeTaskRow",
]


class Base(DeclarativeBase):
    """声明式基类。"""


class HostRow(Base):
    __tablename__ = "hosts"

    host_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    hostname: Mapped[str] = mapped_column(String(253))
    address: Mapped[str] = mapped_column(String(128), doc="仅连接与展示，禁止作关联键")
    port: Mapped[int] = mapped_column(Integer, default=22)
    username: Mapped[str] = mapped_column(String(64))
    enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    product_hint: Mapped[str | None] = mapped_column(String(128))
    bmc_address: Mapped[str | None] = mapped_column(String(128))
    bmc_username: Mapped[str | None] = mapped_column(String(64), doc="BMC 登录账号（非敏感）")
    bmc_credentials_env: Mapped[str | None] = mapped_column(String(128), doc="环境变量名，非凭据值")
    #: ``bmc_password`` **绝不建列**：明文口令不落库（约束 12）。
    last_scan_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    devices: Mapped[list[DeviceRow]] = relationship(
        back_populates="host", cascade="all, delete-orphan"
    )


class DeviceRow(Base):
    __tablename__ = "devices"
    __table_args__ = (Index("ix_devices_host_pci", "host_id", "pci_address", unique=True),)

    device_id: Mapped[str] = mapped_column(
        String(128), primary_key=True, doc="BDF → serial → board_id 派生"
    )
    host_id: Mapped[str] = mapped_column(ForeignKey("hosts.host_id"), index=True)
    device_type: Mapped[str] = mapped_column(String(16))
    vendor: Mapped[str | None] = mapped_column(String(64))
    model: Mapped[str | None] = mapped_column(String(128))
    serial: Mapped[str | None] = mapped_column(String(128))
    pci_address: Mapped[str | None] = mapped_column(String(32))
    pci_vendor_id: Mapped[str | None] = mapped_column(String(8))
    pci_device_id: Mapped[str | None] = mapped_column(String(8))
    subsystem_vendor_id: Mapped[str | None] = mapped_column(String(8))
    subsystem_device_id: Mapped[str | None] = mapped_column(String(8))
    board_id: Mapped[str | None] = mapped_column(String(128))
    psid: Mapped[str | None] = mapped_column(String(128))
    slot: Mapped[str | None] = mapped_column(String(64))
    controller_mode: Mapped[str] = mapped_column(String(16), default="UNKNOWN")
    is_boot_device: Mapped[str] = mapped_column(String(8), default="unknown", doc="yes/no/unknown")
    #: 逻辑索引快照，**仅作展示与运行时定位**；无索引、无外键、无目录键用途（§8）。
    controller_index_raw: Mapped[str | None] = mapped_column(String(8))
    firmware_version: Mapped[str | None] = mapped_column(String(64))
    firmware_version_canonical: Mapped[str | None] = mapped_column(String(64))
    #: CPLD 实测版本（组件化升级，2026-10-16）。它驱动 CPLD 组件的版本校验与计划期
    #: 基线；漏了这一列 → 库里恒为空 → GUI「设备」页与计划期的「现版本」都看不到
    #: CPLD 版本。旧库由 Database._ADDED_COLUMNS 加列补齐（不重建表）。
    cpld_version: Mapped[str | None] = mapped_column(String(64))
    backup_bank_version: Mapped[str | None] = mapped_column(String(64))
    driver_version: Mapped[str | None] = mapped_column(String(64))
    health: Mapped[str] = mapped_column(String(16), default="UNKNOWN")
    adapter: Mapped[str | None] = mapped_column(String(64))
    discovered_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))

    host: Mapped[HostRow] = relationship(back_populates="devices")
    tasks: Mapped[list[UpgradeTaskRow]] = relationship(back_populates="device")


class FirmwarePackageRow(Base):
    """Manifest 的持久化投影（**只存数据与能力，不存命令**，§9 D1）。"""

    __tablename__ = "firmware_packages"

    firmware_id: Mapped[str] = mapped_column(String(128), primary_key=True)
    manifest_version: Mapped[int] = mapped_column(Integer, default=1)
    vendor: Mapped[str] = mapped_column(String(64))
    device_type: Mapped[str] = mapped_column(String(16))
    adapter: Mapped[str] = mapped_column(String(64))
    target_version: Mapped[str] = mapped_column(String(64))
    firmware_file: Mapped[str] = mapped_column(String(512))
    firmware_sha256: Mapped[str] = mapped_column(String(64))
    tool: Mapped[str] = mapped_column(String(64))
    min_tool_version: Mapped[str | None] = mapped_column(String(64))
    tool_sha256: Mapped[str | None] = mapped_column(String(64))
    rollback_supported: Mapped[bool] = mapped_column(Boolean, default=False)
    rollback_class: Mapped[str] = mapped_column(String(2), default="C")
    rollback_version: Mapped[str | None] = mapped_column(String(64))
    rollback_sha256: Mapped[str | None] = mapped_column(String(64))
    reboot_required: Mapped[bool] = mapped_column(Boolean, default=False)
    risk_level: Mapped[str] = mapped_column(String(8), default="medium")
    repo_hash: Mapped[str | None] = mapped_column(String(64))
    identity_json: Mapped[str | None] = mapped_column(
        Text, doc="identity 段的原文 JSON，供消歧展示"
    )


class UpgradeJobRow(Base):
    __tablename__ = "upgrade_jobs"
    __table_args__ = (
        UniqueConstraint("job_id", name="uq_jobs_job_id"),
        # 最热的两条查询都按它排序（list_jobs / existing_job_ids 的
        # ``ORDER BY created_at DESC, job_id DESC … LIMIT``）：没有索引时 Job 历史
        # 过千后每次 Dashboard/保留策略都是全表扫描 + 排序。（旧库补索引见
        # ``engine.Database._ensure_indexes`` —— create_all 不给已存在的表补。）
        Index("ix_jobs_created", "created_at", "job_id"),
    )

    job_id: Mapped[str] = mapped_column(
        String(96), primary_key=True, doc="含主控标识，UNIQUE 防多主控冲突"
    )
    name: Mapped[str] = mapped_column(String(128))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    created_by: Mapped[str] = mapped_column(String(128))
    controller_host: Mapped[str] = mapped_column(String(64), index=True)
    status: Mapped[str] = mapped_column(String(32), default="PENDING")
    concurrency: Mapped[int] = mapped_column(Integer, default=10)
    dry_run: Mapped[bool] = mapped_column(Boolean, default=False)
    plan_file: Mapped[str | None] = mapped_column(String(512))
    plan_snapshot_hash: Mapped[str | None] = mapped_column(String(64))
    plan_repo_hash: Mapped[str | None] = mapped_column(String(64))
    # 列默认值必须与 DEFAULT_MAX_ROLLBACK_ATTEMPTS 一致（0 = 不自动重试）。
    # 正常路径由 Repository 显式写入 job.max_rollback_attempts，这里的默认值只在
    # "某条写入路径漏了该字段"时兜底 —— 兜底成 1 会让"默认不自动重试"静默失效。
    max_rollback_attempts: Mapped[int] = mapped_column(Integer, default=0)
    #: 操作员"机器是否重启"选择（升级完成后逐主机统一重启一次）。旧库无此列时按 False。
    host_reboot_after: Mapped[bool] = mapped_column(Boolean, default=False)
    force_overrides_json: Mapped[str | None] = mapped_column(Text)
    host_ids_json: Mapped[str | None] = mapped_column(Text)

    tasks: Mapped[list[UpgradeTaskRow]] = relationship(back_populates="job")


class UpgradePlanRow(Base):
    """持久化计划元数据，使"计划一致性校验"与审计可回溯（§23 实体补充）。"""

    __tablename__ = "upgrade_plans"
    __table_args__ = (
        Index("ix_plans_job_host_device", "job_id", "host_id", "device_id", unique=True),
    )

    plan_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    plan_version: Mapped[int] = mapped_column(Integer, default=1)
    generated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    generator: Mapped[str] = mapped_column(String(64))
    firmware_repo_hash: Mapped[str] = mapped_column(String(64))
    snapshot_hash: Mapped[str] = mapped_column(String(64))
    scope_json: Mapped[str | None] = mapped_column(Text)
    summary_json: Mapped[str | None] = mapped_column(Text)
    job_id: Mapped[str | None] = mapped_column(ForeignKey("upgrade_jobs.job_id"), index=True)
    host_id: Mapped[str] = mapped_column(String(64))
    device_id: Mapped[str] = mapped_column(String(128))
    action: Mapped[str] = mapped_column(String(16))
    reason: Mapped[str | None] = mapped_column(String(64), doc="§19.3 错误码，禁止自由文本")
    rollback_path: Mapped[str] = mapped_column(String(16), default="NONE")
    order_hint: Mapped[int] = mapped_column(Integer, default=100)


class UpgradeTaskRow(Base):
    __tablename__ = "upgrade_tasks"
    __table_args__ = (
        UniqueConstraint("job_id", "device_id", name="uq_tasks_job_device"),
        Index("ix_tasks_job_final", "job_id", "final_state"),
    )

    task_id: Mapped[str] = mapped_column(String(32))
    job_id: Mapped[str] = mapped_column(ForeignKey("upgrade_jobs.job_id"), primary_key=True)
    device_id: Mapped[str] = mapped_column(ForeignKey("devices.device_id"), primary_key=True)
    host_id: Mapped[str] = mapped_column(ForeignKey("hosts.host_id"), index=True)
    state: Mapped[str] = mapped_column(String(32), default="PENDING", index=True)
    result: Mapped[str | None] = mapped_column(String(16))
    rollback_result: Mapped[str] = mapped_column(String(16), default="N/A")
    final_state: Mapped[str | None] = mapped_column(String(24), index=True)
    # ---- 发现时快照（§13.2：断点恢复不得依赖重算）----
    pci_address: Mapped[str | None] = mapped_column(String(32))
    serial: Mapped[str | None] = mapped_column(String(128))
    controller_alias: Mapped[str | None] = mapped_column(String(8), doc="仅展示，禁止参与键计算")
    controller_mode: Mapped[str] = mapped_column(String(16), default="UNKNOWN")
    card_members_json: Mapped[str | None] = mapped_column(
        Text, doc="同卡控制器清单（JSON）：执行期整卡版本校验用（§11.3，2026-09-30）"
    )
    #: 逐组件快照与进度（JSON）—— 组件信息的**唯一真源**（组件同升，2026-10-15）。
    #: 老库由 ``Database._ADDED_COLUMNS`` 补列；NULL = 本次改动之前的历史行。
    components_json: Mapped[str | None] = mapped_column(
        Text, doc="逐组件快照与进度（JSON）：组件列表的唯一真源（2026-10-15）"
    )
    is_boot_device: Mapped[str] = mapped_column(String(8), default="unknown")
    # ⚠ **历史遗留列**（2026-10-15 起停止读写）：组件信息已收敛到 ``components_json``。
    # 物理列留着是因为 SQLite 删列要重建表，而本仓的迁移形态只有「加列」一种
    # （见 ``engine.Database._ADDED_COLUMNS``）。读取侧仅在 ``components_json`` 为
    # NULL（本次改动之前的历史行）时回落它们。**新代码不得再读写这几列。**
    current_version: Mapped[str | None] = mapped_column(String(64))
    original_version: Mapped[str | None] = mapped_column(String(64), doc="现场核对基线")
    target_version: Mapped[str | None] = mapped_column(String(64))
    firmware_id: Mapped[str | None] = mapped_column(ForeignKey("firmware_packages.firmware_id"))
    firmware_sha256: Mapped[str | None] = mapped_column(String(64))
    adapter: Mapped[str | None] = mapped_column(String(64))
    tool_version: Mapped[str | None] = mapped_column(String(64))
    reboot_required: Mapped[bool] = mapped_column(Boolean, default=False)

    rollback_class: Mapped[str] = mapped_column(String(2), default="C")
    rollback_path: Mapped[str] = mapped_column(String(16), default="NONE")
    rollback_version: Mapped[str | None] = mapped_column(String(64))
    rollback_artifact: Mapped[str | None] = mapped_column(String(512))
    backup_path: Mapped[str | None] = mapped_column(String(512), doc="主控侧目录，键为 device_id")

    upgrade_attempt: Mapped[int] = mapped_column(Integer, default=0)
    rollback_attempt: Mapped[int] = mapped_column(Integer, default=0)
    rollback_attempt_manual: Mapped[int] = mapped_column(Integer, default=0)
    flash_boundary_crossed: Mapped[bool] = mapped_column(
        Boolean, default=False, doc='"设备是否被写操作触碰"的分界（约束 5）'
    )

    forced: Mapped[bool] = mapped_column(Boolean, default=False)
    force_reason: Mapped[str | None] = mapped_column(String(1000))
    forced_by: Mapped[str | None] = mapped_column(String(128))
    operator: Mapped[str | None] = mapped_column(String(128))
    order_hint: Mapped[int] = mapped_column(Integer, default=100)
    risk_level: Mapped[str] = mapped_column(String(8), default="medium")

    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True))
    error_code: Mapped[str | None] = mapped_column(String(64))
    error_message: Mapped[str | None] = mapped_column(Text)

    job: Mapped[UpgradeJobRow] = relationship(back_populates="tasks")
    device: Mapped[DeviceRow] = relationship(back_populates="tasks")
    events: Mapped[list[TaskEventRow]] = relationship(
        back_populates="task",
        cascade="all, delete-orphan",
        primaryjoin=(
            "and_(UpgradeTaskRow.job_id == TaskEventRow.job_id,"
            " UpgradeTaskRow.device_id == TaskEventRow.device_id)"
        ),
    )


class TaskEventRow(Base):
    __tablename__ = "task_events"
    __table_args__ = (
        UniqueConstraint("task_id", "seq", name="uq_events_task_seq"),
        # 复合外键指向 ``upgrade_tasks(job_id, device_id)``：TaskEvent 挂 Task 的唯一可靠方式。
        # 若只按 ``task_id`` 建单列外键会误挂到其他 Job 内同名（TASK-001）的 Task 上。
        ForeignKeyConstraint(
            ["job_id", "device_id"],
            ["upgrade_tasks.job_id", "upgrade_tasks.device_id"],
            name="fk_events_task",
        ),
    )

    event_id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    task_id: Mapped[str] = mapped_column(String(32), index=True)
    job_id: Mapped[str] = mapped_column(String(96), index=True)
    host_id: Mapped[str] = mapped_column(String(64))
    device_id: Mapped[str] = mapped_column(String(128))
    seq: Mapped[int] = mapped_column(Integer, doc="Task 内单调递增")
    name: Mapped[str] = mapped_column(String(32))
    state: Mapped[str] = mapped_column(String(32))
    stage: Mapped[str | None] = mapped_column(String(16))
    timestamp: Mapped[datetime] = mapped_column(DateTime(timezone=True), doc="主控 UTC")
    attempt: Mapped[int] = mapped_column(Integer, default=0)
    rollback_attempt: Mapped[int] = mapped_column(Integer, default=0)
    flash_boundary_crossed: Mapped[bool] = mapped_column(Boolean, default=False)
    error_code: Mapped[str | None] = mapped_column(String(64))
    message: Mapped[str | None] = mapped_column(Text, doc="已脱敏")
    command: Mapped[str | None] = mapped_column(Text, doc="已脱敏")
    return_code: Mapped[int | None] = mapped_column(Integer)
    stdout: Mapped[str | None] = mapped_column(Text, doc="已脱敏")
    stderr: Mapped[str | None] = mapped_column(Text, doc="已脱敏")

    task: Mapped[UpgradeTaskRow] = relationship(
        back_populates="events",
        primaryjoin=(
            "and_(UpgradeTaskRow.job_id == TaskEventRow.job_id,"
            " UpgradeTaskRow.device_id == TaskEventRow.device_id)"
        ),
        foreign_keys="[TaskEventRow.job_id, TaskEventRow.device_id]",
    )
