"""``UpgradeTask`` 单设备任务模型（PRD §13.2 / §14）。

**快照字段的必要性（§13.2）**：崩溃恢复可能在硬件状态已变化后执行。
Task 自带 ``pci_address / serial / original_version / firmware_sha256 / backup_path`` 快照，
使"判定当前该走哪条路"不依赖重新推导。

**FLASH_BOUNDARY 原则（约束 5）**：越过 flash 下发之后的失败即视为"设备已被写操作触碰"，
由 :attr:`UpgradeTask.flash_boundary_crossed` 承载判定输入。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Any, Final

from pydantic import Field, field_validator, model_validator
from typing_extensions import Self

from ...constants import (
    COMPONENT_LABELS,
    DEFAULT_MAX_ROLLBACK_ATTEMPTS,
    JOB_ID_PATTERN,
    POST_FLASH_STATES,
    SHA256_PATTERN,
    TASK_ID_PATTERN,
    BootDeviceState,
    Component,
    ComponentOutcome,
    ControllerMode,
    ErrorCode,
    FinalState,
    PlanAction,
    ReportCategory,
    RiskLevel,
    RollbackClass,
    RollbackPath,
    RollbackResult,
    TaskFsmState,
    UpgradeResult,
)
from ...identity import assert_path_safe
from .base import FrozenSchemaModel, UtcDatetime
from .plan import CardMember

__all__ = ["TaskComponent", "UpgradeTask", "component_versions_text", "firmware_subject"]

_JOB_ID_RE: Final[re.Pattern[str]] = re.compile(JOB_ID_PATTERN)
_TASK_ID_RE: Final[re.Pattern[str]] = re.compile(TASK_ID_PATTERN)


class TaskComponent(FrozenSchemaModel):
    """Task 里**一个**组件的快照 + 运行期进度（组件同升，2026-10-15）。

    前六个字段是从计划条目抄入的**快照**（§13.2：崩溃恢复不得依赖重算）；
    其余是**运行期进度**，逐组件推进并落盘 —— ``flash_issued`` 尤其关键：它既是
    「本组件已被触碰」的唯一判据，也是「同一组件不得重复下发」的依据。
    """

    component: Component = Component.FIRMWARE
    current_version: str | None = None
    original_version: str | None = Field(default=None, description="升级前基准版本")
    target_version: str | None = None
    manifest_id: str | None = Field(default=None, description="锁定的包 id（= manifest.id）")
    image_sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)

    # ---- 运行期（逐组件推进）----
    remote_path: str | None = Field(default=None, description="本组件已上传的远端路径")
    uploaded: bool = Field(default=False, description="本组件镜像已上传且 sha256 校验通过")
    flash_issued: bool = Field(
        default=False,
        description="本组件刷写命令已下发；不得对 flash_issued 的组件重复下发",
    )
    outcome: ComponentOutcome | None = Field(
        default=None, description="本组件执行结论（Task 级终态仍由 FinalState 表达）"
    )
    error_code: ErrorCode | None = Field(default=None, description="本组件失败时的 §19.3 错误码")


def component_versions_text(components: Iterable[Any], attr: str) -> str:
    """逐组件版本 → 单值列文本（组件同升，2026-10-16）。

    ``UpgradeTask._sole_component`` / ``UpgradePlanEntry._sole_component`` 在多组件下
    会**抛异常**（那是给执行期调用方的护栏：静默挑一个会让「拿固件版本去比 CPLD 目标」
    这类错位变成静默错误）。而界面与进度快照的「当前版本 / 升级前基准 / 目标版本」
    各只有一格，CPLD 与固件两个版本号都得挤上这一格，故按组件拼接。

    单组件（及 0 组件）给出裸版本 / 空串，与旧行为逐字一致。

    文本**只有这一处归属**：``gui.workers`` 的两条行映射（Task 行 / 计划行）与
    ``ProgressSnapshot.of_task`` 的版本快照都取这里 —— 同一台设备在「信号行」与
    「快照行」里必须是同一个字符串，否则收口前后页面上的版本会互相打脸。
    """
    items = tuple(components or ())
    if not items:
        return ""
    if len(items) == 1:
        return str(getattr(items[0], attr, None) or "")
    return "；".join(
        f"{COMPONENT_LABELS.get(item.component, item.component.value)}"
        f" {getattr(item, attr, None) or '?'}"
        for item in items
    )


def firmware_subject(components: Iterable[Any]) -> Any | None:
    """多组件里代表**旧单值口径**的那一个组件（固件主体）。

    ``firmware_id`` / ``firmware_sha256`` / ``current_version`` 这些旧单值键记录的
    一直是「卡的固件」（归属规则见 ``runner.route_legacy_component_keys``），
    组件化后多组件下读单值视图会**抛**（那是护栏，见 ``_sole_component``）。

    仍按旧口径消费它们的调用方（§11.3 第 ④ 项哈希复核 / 预检的 ``match_unambiguous``
    与 ``firmware_sha256`` / CLI 容量估算）要的是**固件主体那一份** —— 它们的调用方
    手上也只有主体那份 Manifest，读别的组件等于「拿固件哈希去比 CPLD 的包」。

    0 组件返回 ``None``；没有固件组件时退回第一个（只升 CPLD 的单组件口径
    = 那一个组件，逐字不变）。
    """
    items = tuple(components or ())
    if not items:
        return None
    return next((item for item in items if item.component is Component.FIRMWARE), items[0])


class UpgradeTask(FrozenSchemaModel):
    """**每一个硬件设备对应一条 Task**（§13.2）。"""

    task_id: str
    job_id: str
    host_id: str
    device_id: str

    state: TaskFsmState = TaskFsmState.PENDING
    result: UpgradeResult | None = None
    rollback_result: RollbackResult = RollbackResult.N_A
    final_state: FinalState | None = Field(default=None, description="最终业务态（§13.3 互斥守恒）")

    # ---- 发现时快照：断点恢复不得依赖重算 ----
    pci_address: str | None = None
    serial: str | None = None
    controller_alias: str | None = Field(default=None, description="仅展示（c0），执行期重新解析")
    controller_mode: ControllerMode = ControllerMode.UNKNOWN
    card_members: tuple[CardMember, ...] = Field(
        default=(),
        description=(
            "同卡全部控制器（**含自身**）；空元组 = 单控制器卡或 2026-09-30 之前的老计划。"
            "执行期据此校验**整卡**版本 —— 少校验一个成员，就会出现"
            "报告说成功、实际漏刷的静默失败"
        ),
    )
    is_boot_device: BootDeviceState = "unknown"
    #: **本条 Task 要刷的组件**，有序（组件同升，2026-10-15）。由计划条目抄入，
    #: 是组件信息的**唯一真源**；``component`` / ``current_version`` / ``original_version``
    #: / ``target_version`` / ``firmware_id`` / ``firmware_sha256`` 是**派生只读视图**，
    #: 只在单组件时有意义，多组件读出即报错（见 :meth:`_sole_component`）。
    components: tuple[TaskComponent, ...] = Field(
        default=(), description="本条要刷的组件，有序（CPLD → 固件）"
    )
    adapter: str | None = None
    tool_version: str | None = Field(default=None, description="执行期实测厂商工具版本")
    reboot_required: bool = False

    # ---- 保留的回滚元数据（回滚功能已停用 2026-09-29；字段保留供旧数据与报告兼容）----
    rollback_class: RollbackClass = RollbackClass.C
    rollback_path: RollbackPath = RollbackPath.NONE
    rollback_version: str | None = None
    rollback_artifact: str | None = Field(
        default=None, description="主控侧备用镜像路径（保留字段）"
    )
    backup_path: str | None = Field(
        default=None, description="主控侧备份目录（含转储镜像、config.txt）"
    )

    # ---- 尝试次数与留痕 ----
    upgrade_attempt: int = Field(default=0, ge=0)
    rollback_attempt: int = Field(default=0, ge=0, description="自动重试计数（保留字段）")
    rollback_attempt_manual: int = Field(
        default=0, ge=0, description="人工重试计数（仅审计，保留字段）"
    )
    flash_boundary_crossed: bool = Field(
        default=False,
        description='是否已下发 flash 命令："设备是否被写操作触碰"的唯一分界（约束 5）',
    )

    forced: bool = False
    force_reason: str | None = None
    forced_by: str | None = None
    operator: str | None = Field(default=None, description="触发人（OS 账号 + 主控主机名）")
    plan_action: PlanAction | None = Field(
        default=None, description="来源计划动作（计划驱动执行时回填）"
    )
    order_hint: int = 100
    risk_level: RiskLevel = RiskLevel.MEDIUM

    started_at: UtcDatetime | None = None
    finished_at: UtcDatetime | None = None
    error_code: ErrorCode | None = Field(default=None, description="取自 §19.3")
    error_message: str | None = Field(default=None, max_length=4000)

    @model_validator(mode="before")
    @classmethod
    def _lift_single_component(cls, data: object) -> object:
        """把**单组件**形状提升为 1 元素 ``components``（§13.2 向后兼容）。

        两个来源会这样进来：2026-10-15 之前的数据库行，以及版本 1 计划派生出的 Task。
        提升后**删掉**旧键 —— 模型是 ``extra=forbid``，不删就报「未知字段」。

        顺带的好处：既有调用方仍可用 ``UpgradeTask(..., component=..., target_version=...)``
        这种单组件写法构造，行为逐字不变（等价于 1 元素 ``components``）。
        """
        if not isinstance(data, dict):
            return data
        if data.get("components"):
            return data
        legacy = (
            "component",
            "firmware_id",
            "firmware_sha256",
            "target_version",
            "current_version",
            "original_version",
        )
        if not any(key in data for key in legacy):
            return data
        data = dict(data)
        data["components"] = (
            {
                "component": data.pop("component", Component.FIRMWARE),
                "current_version": data.pop("current_version", None),
                "original_version": data.pop("original_version", None),
                "target_version": data.pop("target_version", None),
                "manifest_id": data.pop("firmware_id", None),
                "image_sha256": data.pop("firmware_sha256", None),
            },
        )
        for key in legacy:
            data.pop(key, None)
        return data

    def _sole_component(self) -> TaskComponent | None:
        """单值派生视图的唯一实现。**三态语义，缺一不可**：

        * **1 个组件** → 返回它，单值视图可用；
        * **0 个组件** → 返回 ``None``：不是「随便挑一个」，而是「**没有组件信息**」
          （2026-10-15 之前的历史行、尚未填写的 Task）。单值视图一律给 ``None`` ——
          与这些字段当年本就可空的行为一致；
        * **> 1 个组件** → **报错**：双组件下单值视图没有正确答案，静默挑一个会让
          「拿固件版本去比 CPLD 目标」这类错位变成静默错误。
        """
        if not self.components:
            return None
        if len(self.components) > 1:
            msg = (
                f"{self.task_id}: 本条有 {len(self.components)} 个组件，"
                "单值视图（component / current_version / original_version / target_version /"
                " firmware_id / firmware_sha256）无意义 —— 请按 components 逐组件读取"
            )
            raise ValueError(msg)
        return self.components[0]

    @property
    def component(self) -> Component | None:
        """派生只读视图（0 组件 → ``None``；多组件 → 报错）。"""
        item = self._sole_component()
        return item.component if item is not None else None

    @property
    def current_version(self) -> str | None:
        """派生只读视图（0 组件 → ``None``；多组件 → 报错）。"""
        item = self._sole_component()
        return item.current_version if item is not None else None

    @property
    def original_version(self) -> str | None:
        """派生只读视图（0 组件 → ``None``；多组件 → 报错）。"""
        item = self._sole_component()
        return item.original_version if item is not None else None

    @property
    def target_version(self) -> str | None:
        """派生只读视图（0 组件 → ``None``；多组件 → 报错）。"""
        item = self._sole_component()
        return item.target_version if item is not None else None

    @property
    def firmware_id(self) -> str | None:
        """派生只读视图（0 组件 → ``None``；多组件 → 报错）。"""
        item = self._sole_component()
        return item.manifest_id if item is not None else None

    @property
    def firmware_sha256(self) -> str | None:
        """派生只读视图（0 组件 → ``None``；多组件 → 报错）。"""
        item = self._sole_component()
        return item.image_sha256 if item is not None else None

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
            msg = f"task_id 必须形如 TASK-001：{value!r}"
            raise ValueError(msg)
        return value

    @field_validator("host_id", "device_id")
    @classmethod
    def _path_keys(cls, value: str) -> str:
        return assert_path_safe(value, "Task 目录键")

    @model_validator(mode="after")
    def _consistency(self) -> Self:
        if self.rollback_path is RollbackPath.NONE and self.rollback_artifact:
            msg = f"{self.task_id}: rollback_path=NONE 却登记了 rollback_artifact"
            raise ValueError(msg)
        if self.forced and not (self.force_reason and self.forced_by):
            msg = f"{self.task_id}: forced=True 必须同时留痕 force_reason 与 forced_by（§17.1）"
            raise ValueError(msg)
        if self.final_state is not None and self.finished_at is None:
            # 终态未记录完成时间属数据缺陷（报告耗时统计与超时判定基线），允许但须由 State Manager 补齐
            pass
        return self

    # ---------------- 语义辅助（不含业务决策，仅暴露判据）----------------
    @property
    def may_attempt_rollback(self) -> bool:
        """触发前置条件（§14 关键约束 1）：**未越过 FLASH_BOUNDARY 即视为设备未被写操作触碰**。

        flash 之前失败只能 ABORT / BLOCK —— 设备未被写操作触碰过，绝不能为了"恢复"再刷它一次。
        """
        return self.flash_boundary_crossed or self.state in POST_FLASH_STATES

    def auto_rollback_budget_left(self, limit: int | None = None) -> int:
        """还剩几次**自动**重试预算（§14 关键约束 5；回滚功能已停用，仅保留字段与判据）。

        ``limit`` 必须传**本次 Job 生效的上限**（``settings.execution.max_rollback_attempts``）：
        Task 本身不持有 Settings，若在这里回落到常量默认值，用户在配置里调大的
        上限会被静默忽略 —— 表现是"配置改了却不生效"。
        ``None`` 时才用代码默认值（仅供无 Settings 的展示场景）。
        """
        budget = DEFAULT_MAX_ROLLBACK_ATTEMPTS if limit is None else int(limit)
        return max(budget - self.rollback_attempt, 0)

    @property
    def display_label(self) -> str:
        """``0000:3b:00.0 (c0)`` —— BDF 为主，c0 仅括注展示（§19.2）。"""
        if self.controller_alias:
            return f"{self.pci_address or self.device_id} ({self.controller_alias})"
        return self.pci_address or self.device_id

    @property
    def report_category(self) -> ReportCategory | None:
        """报告分类归属（与 ``final_state`` 一一对应，是 §20 守恒的结构保证）。"""
        from ...constants import FINAL_STATE_REPORT_CATEGORY

        return FINAL_STATE_REPORT_CATEGORY.get(self.final_state) if self.final_state else None
