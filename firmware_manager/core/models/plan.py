"""``UpgradePlan`` 升级计划模型（PRD §11.2）——执行唯一依据（但不得盲信，§11.3 R34）。

``plan.yaml`` 是对外接口：``plan_version`` / ``generated_at`` / ``firmware_repo_hash`` /
``snapshot_hash`` / ``scope`` / ``summary`` 全为必填，供 ``upgrade`` 做计划一致性五项硬校验，
并作为审计凭证随 Job 版本化留存（§11.3）。
"""

from __future__ import annotations

import re
from typing import Final

from pydantic import Field, field_validator, model_validator
from typing_extensions import Self

from ...constants import (
    CONTROLLER_ALIAS_PATTERN,
    ORDER_HINT_MAX,
    ORDER_HINT_MIN,
    PLAN_VERSION_SUPPORTED,
    PLAN_VERSIONS_READABLE,
    SHA256_PATTERN,
    Component,
    ControllerMode,
    ErrorCode,
    PlanAction,
    RiskLevel,
    RollbackClass,
    RollbackPath,
)
from ...identity import assert_path_safe
from .base import FrozenSchemaModel, UtcDatetime

__all__ = [
    "CardMember",
    "CardMemberVersion",
    "ComponentPlan",
    "PlanScope",
    "PlanSummary",
    "UpgradePlanDocument",
    "UpgradePlanEntry",
]

_ALIAS_RE: Final[re.Pattern[str]] = re.compile(CONTROLLER_ALIAS_PATTERN)


class CardMemberVersion(FrozenSchemaModel):
    """某个同卡成员在**某一个组件**上的计划期实测版本（组件化升级，2026-10-16）。

    为什么单值 ``CardMember.current_version`` 不够：CPLD 与固件是两个独立版本号，
    "CPLD + 固件"同升条目上同一个成员**同时**有两个版本。只留一个字段必然挑错一个，
    报告里的"成员版本"就与实际不符（而它正是人工核对整卡时的依据）。
    """

    component: Component = Component.FIRMWARE
    current_version: str | None = None


class CardMember(FrozenSchemaModel):
    """同一张物理卡上的一个控制器（§11.3 同卡归组，2026-09-30 新增）。

    **为什么必须记进计划**：一张卡在 PCI 上可能表现为多个 function
    （Linkdata 2230-18i 的 ``0000:81:00.0`` / ``0000:81:00.1``，同 Serial Number、
    同 Bus/Device），而厂商刷写是**整卡生效**的 —— 只刷其中一个，另一个的固件
    也跟着变。若把两个控制器拆成两条 Task，前一条刷完后后一条的计划基线即失效，
    执行前必然被判 ``STALE_PLAN``（现场：``JOB-20260930T014344-GERRY-PC-001``）。
    故计划期就合成一条，并把全部成员登记在此，执行期据此校验**整卡**版本 ——
    少校验一个成员，就会出现"报告说成功、实际漏刷"的静默失败。

    ``controller_alias`` 仍是**本次发现快照**，执行期必须重新解析（禁止作身份）。
    """

    device_id: str
    pci_address: str | None = Field(
        default=None, description="该控制器的 BDF，执行期定位与漂移校验用"
    )
    serial: str | None = None
    controller_alias: str | None = Field(
        default=None,
        description="厂商逻辑索引快照（c0/p0/psw0/shca0…），仅执行期定位用",
    )
    current_version: str | None = Field(
        default=None,
        description=(
            "计划期实测版本（**主体**口径：有固件取固件，否则取唯一那份），供报告展示"
            "与执行期核对；组件维度的真值见 components"
        ),
    )
    components: tuple[CardMemberVersion, ...] = Field(
        default=(),
        description=(
            "该成员各组件各自实测的版本（组件化升级，2026-10-16）。同升条目上"
            "current_version 只够表达主体那一份，这里是完整口径"
        ),
    )

    @field_validator("device_id")
    @classmethod
    def _path_key(cls, value: str) -> str:
        return assert_path_safe(value, "同卡成员目录键")

    @field_validator("controller_alias")
    @classmethod
    def _alias(cls, value: str | None) -> str | None:
        """形态校验复用 :data:`CONTROLLER_ALIAS_PATTERN`（厂商前缀白名单）。

        别自己写 ``^c\\d+$``：Switch 的别名是 ``psw1``、NIC 是 ``p0``、IB 是 ``shca0``
        —— 写死 c 前缀会让这些产品线**连计划都生成不出来**（构造条目即校验失败）。
        """
        if value is None:
            return None
        if not _ALIAS_RE.match(value.strip()):
            msg = f"同卡成员 controller_alias 应为厂商逻辑索引形态(c0/p0/psw0/shca0…)：{value!r}"
            raise ValueError(msg)
        return value.strip()


COMPONENT_ORDER: Final[tuple[Component, ...]] = (Component.CPLD, Component.FIRMWARE)
"""同一设备多个组件的**固定刷写顺序**（组件同升，2026-10-15）。

CPLD 必须排在固件主体之前：``config/products.yaml`` 里 ps3cli 的固件命令带
``ResetNow``，它当场激活该卡；先刷 CPLD 才能保证 CPLD 的写入不被固件的激活动作打断。
顺序由规划器唯一决定，模型层再校验一次 —— 顺序错了等于「刷错东西」，不能只靠约定。
"""


class ComponentPlan(FrozenSchemaModel):
    """条目 / Task 里**一个**组件的升级意图与观察（组件同升，2026-10-15）。

    ``manifest_id`` 就是 :attr:`FirmwareManifest.id`（本仓 ``firmware_packages`` 表把同一个
    值叫 ``firmware_id``，那是历史称呼；字段名在此收敛为 ``manifest_id``，不再沿用
    那个「CPLD 也叫 firmware_id」的包袱名）。
    """

    component: Component = Component.FIRMWARE
    #: 计划期实测版本（**观察**）。非 UPGRADE 条目也带它，供报告展示「当前是什么版本」。
    current_version: str | None = None
    #: 目标版本（**意图**）。非 UPGRADE 条目为空。
    target_version: str | None = None
    #: 锁定的包 id。UPGRADE 必填；执行期据此取包，**绝不重新匹配**。
    manifest_id: str | None = None
    #: 锁定包内镜像的 sha256。UPGRADE 必填；上传后与刷写前都比对。
    image_sha256: str | None = Field(default=None, pattern=SHA256_PATTERN)


class UpgradePlanEntry(FrozenSchemaModel):
    """单设备计划条目（§11.2）。"""

    host_id: str
    device_id: str
    pci_address: str | None = Field(default=None, description="稳定身份快照，执行前一致性校验用")
    serial: str | None = Field(default=None, description="双保险身份快照")
    controller_alias: str | None = Field(
        default=None, description="仅展示（c0/p0/psw0…），执行时重新解析校验"
    )
    controller_mode: ControllerMode = ControllerMode.UNKNOWN
    #: **本条计划要刷的组件**，有序（组件同升，2026-10-15）。
    #:
    #: 这是组件信息的**唯一真源**；``component`` / ``current_version`` / ``target_version`` /
    #: ``firmware_id`` / ``firmware_sha256`` 是**派生只读视图**，只在单组件时有意义，
    #: 多组件读出即报错（见 :meth:`_sole_component`）—— 静默挑一个会让「拿固件版本去比
    #: CPLD 目标」这类错位变成静默错误。
    #:
    #: **长度规则：0 ~ 2**（实现期修正，2026-10-15）。
    #:
    #: * ``action=UPGRADE`` → 1 或 2，且**每项都必须锁定包**；
    #: * 非 UPGRADE（``BLOCK`` / ``NO_MATCH`` …）→ 0 ~ 2。0 = 无需组件信息；能解析出
    #:   组件时**必须带上**，好让报告说清是哪个组件被拦下的
    #:   （``COMPONENT_COMMAND_MISSING`` 必须指明是 CPLD 还是固件不被支持）；
    #: * > 2 一律拒绝。
    #:
    #: ⚠ 单值视图是**三态**的：1 个组件 → 该值；0 个 → ``None``（没有组件信息）；
    #: > 1 个 → 抛异常（双组件下单值无意义）。规划器对非 UPGRADE 条目仍会带 1 个
    #: 「纯观察组件」，这样报告与界面读 ``entry.current_version`` 拿得到当前版本。
    #:
    #: 同一台设备因此仍只占**一条**条目（``(host_id, device_id)`` 唯一）—— 目录键 /
    #: 设备锁 / 调度顺序 / 报告行键全部不变。
    components: tuple[ComponentPlan, ...] = Field(
        default=(), description="本条要刷的组件，有序（CPLD → 固件）"
    )

    card_members: tuple[CardMember, ...] = Field(
        default=(),
        description=(
            "同卡全部控制器（**含条目自身**）；空元组 = 未参与归组"
            "（单控制器卡，或 2026-09-30 之前生成的老计划：读取时退化为仅含自身）"
        ),
    )

    action: PlanAction
    risk_level: RiskLevel = RiskLevel.MEDIUM
    reason: ErrorCode | None = Field(default=None, description="引用 §19.3 错误码，禁止自由文本")

    #: 本设备所在主机是否在**全部设备升级完成后**统一重启（操作员在第 2 步的必选"机器是否重启"）。
    #: 这是执行期**唯一**的重启口径（``build_tasks_from_plan`` 把它翻成 Task 的
    #: ``reboot_required``，执行期不再读固件 Manifest 的同名字段）。
    #: ``True`` = 升级完成后统一重启一次；``False`` / ``None`` = 不重启
    #: （``None`` = 老计划或 CLI 未盖章，按"不重启"处理 —— 绝不回落到 Manifest）。
    reboot_after_upgrade: bool | None = Field(
        default=None, description="主机级重启选择；None 视同 False（不回落到 Manifest）"
    )

    #: 本设备所在主机是否必须**断电冷启动**才能激活本次刷入的固件（固件声明
    #: @@power_cycle_required@@，见 :mod:`core.activation`）。与 ``reboot_after_upgrade``
    #: 同一层：**计划期盖章**（``apply_host_reboot_policy`` 按主机取并集），执行期不再
    #: 回头读固件 Manifest —— 否则重启口径又变成两个来源。
    #: ¶ ``True`` = 真要重启时用断电冷启动（power cycle：主控带外默认 pyghmi、ipmitool
    #: 兜底，被控机本地 KCS 兜底）代替 ``shutdown -r``；是否真会重启仍只由
    #: ``reboot_after_upgrade`` 决定。
    power_cycle_after_upgrade: bool = Field(
        default=False,
        description="主机级冷启动要求；True 时重启改用断电冷启动（power cycle）代替热重启",
    )

    #: 本设备所在主机是否必须**AC 完全掉电**（现场拔电）才能激活本次刷入的固件
    #: （固件声明 @@ac_power_cycle_required@@，2026-10-23）。与 ``power_cycle_after_upgrade``
    #: 同层，但执行语义**相反**：那一种由平台下发 ``chassis power cycle``；这一种
    #: 平台**不下发任何命令**，只等现场拔电上电。
    #: 等待预算是**两段独立**的（2026-10-27）：等拔电取 ``timeout.ac_power_off_timeout``
    #: （默认 3600 秒 = 60 分钟 —— 拔电是人的动作，慢）；一旦观测到主机离线，等回环上电
    #: 仍取 ``timeout.reboot_timeout``（默认 900 秒）并**重新起算满额**，与自动重启口径一致。
    #: 调大前者不会放宽后者。
    #: 同机取最强（见 reboot_policy.apply_host_reboot_policy）。
    ac_power_cycle_after_upgrade: bool = Field(
        default=False,
        description="主机级 AC 完全掉电要求；True 时平台不下发任何命令，等现场拔电上电",
    )

    rollback_supported: bool = False
    rollback_class: RollbackClass = RollbackClass.C
    rollback_path: RollbackPath = RollbackPath.NONE
    rollback_version: str | None = None
    rollback_artifact: str | None = Field(
        default=None, description="主控侧备用镜像路径（保留字段），NONE 时为空"
    )

    force_override: str | None = Field(
        default=None,
        description="软阻断被显式覆盖 / 目标不高于现版本（同版本重刷、降级刷写）的留痕（§11.2）",
    )
    order_hint: int = Field(
        default=100, ge=ORDER_HINT_MIN, le=ORDER_HINT_MAX, description="§16.2 执行顺序权重"
    )

    @model_validator(mode="before")
    @classmethod
    def _lift_single_component(cls, data: object) -> object:
        """把**版本 1** 的单组件条目提升为 1 元素 ``components``（§11.2 向前兼容）。

        版本 1 的 ``plan.yaml`` 把组件信息平铺在条目上（``component`` / ``firmware_id`` /
        ``firmware_sha256`` / ``target_version`` / ``current_version``）。这里一次性提升，
        并**删掉**那些键 —— 模型是 ``extra=forbid``，不删就会报「未知字段」。

        只提升、不解释：几何形状不对（例如两个键自相矛盾）由 ``mode=after`` 的
        :meth:`_action_consistency` 负责拒绝。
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
        )
        if not any(key in data for key in legacy):
            return data
        data = dict(data)
        data["components"] = (
            {
                "component": data.pop("component", Component.FIRMWARE),
                "current_version": data.pop("current_version", None),
                "target_version": data.pop("target_version", None),
                "manifest_id": data.pop("firmware_id", None),
                "image_sha256": data.pop("firmware_sha256", None),
            },
        )
        for key in legacy:
            data.pop(key, None)
        return data

    def _sole_component(self) -> ComponentPlan | None:
        """单值派生视图的唯一实现。**三态语义，缺一不可**：

        * **1 个组件** → 返回它，单值视图可用；
        * **0 个组件** → 返回 ``None``：不是「随便挑一个」，而是「**没有组件信息**」
          （历史数据、尚未填写的 Task）。单值视图一律给 ``None`` —— 与这些字段当年
          本就可空的行为一致；
        * **> 1 个组件** → **报错**：双组件下这些单值视图没有正确答案，静默挑一个会让
          「拿固件版本去比 CPLD 目标」这类错位变成静默错误。
        """
        if not self.components:
            return None
        if len(self.components) > 1:
            msg = (
                f"{self.device_id}: 本条有 {len(self.components)} 个组件，"
                "单值视图（component / current_version / target_version / firmware_id /"
                " firmware_sha256）无意义 —— 请按 components 逐组件读取"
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

    @field_validator("host_id", "device_id")
    @classmethod
    def _path_keys(cls, value: str) -> str:
        return assert_path_safe(value, "计划条目目录键")

    @field_validator("controller_alias")
    @classmethod
    def _alias_display_only(cls, value: str | None) -> str | None:
        if value is None:
            return None
        if not _ALIAS_RE.match(value.strip()):
            msg = f"controller_alias 应为厂商逻辑索引形态(c0/p0/psw0/shca0…)且仅用于展示：{value!r}"
            raise ValueError(msg)
        return value.strip()

    @model_validator(mode="after")
    def _action_consistency(self) -> Self:
        if len(self.components) > 2:
            msg = f"{self.device_id}: components 最多 2 个（CPLD + 固件），得到 {len(self.components)}"
            raise ValueError(msg)
        order = [item.component for item in self.components]
        if len(set(order)) != len(order):
            msg = f"{self.device_id}: components 内组件重复（同一组件会被刷两遍）：{order}"
            raise ValueError(msg)
        canonical = [item for item in COMPONENT_ORDER if item in order]
        if order != canonical:
            msg = (
                f"{self.device_id}: components 顺序必须为 "
                f"{[item.value for item in COMPONENT_ORDER]}，得到 {[item.value for item in order]}"
            )
            raise ValueError(msg)
        if self.action is PlanAction.UPGRADE:
            if not self.components:
                msg = f"{self.device_id}: action=UPGRADE 必须至少锁定一个组件（§11.3）"
                raise ValueError(msg)
            for item in self.components:
                if not item.manifest_id or not item.image_sha256 or not item.target_version:
                    msg = (
                        f"{self.device_id}: action=UPGRADE 的组件 {item.component.value} 必须锁定"
                        " manifest_id / image_sha256 / target_version（§11.3）"
                    )
                    raise ValueError(msg)
            if self.reason is not None:
                msg = f"{self.device_id}: action=UPGRADE 不得携带 reason"
                raise ValueError(msg)
        if self.action in (PlanAction.BLOCK, PlanAction.NO_MATCH) and self.reason is None:
            msg = f"{self.device_id}: action={self.action.value} 必须给出 §19.3 错误码作为 reason"
            raise ValueError(msg)
        if self.rollback_path is RollbackPath.NONE and self.rollback_artifact:
            msg = f"{self.device_id}: rollback_path=NONE 时不得登记 rollback_artifact"
            raise ValueError(msg)
        if self.rollback_path is not RollbackPath.NONE and not self.rollback_artifact:
            msg = f"{self.device_id}: rollback_path={self.rollback_path.value} 必须登记备用镜像路径"
            raise ValueError(msg)
        if self.rollback_supported and self.rollback_class is RollbackClass.C:
            msg = f"{self.device_id}: rollback_supported 与 rollback_class=C 矛盾（§10.3）"
            raise ValueError(msg)
        return self

    @model_validator(mode="after")
    def _card_members_are_consistent(self) -> Self:
        """同卡成员必须"含自身、不重复"。

        **含自身**：主控制器也是这张卡上的一个控制器，执行期要一起校验；
        漏掉它就会出现"只验兄弟、不验主"的荒谬局面。

        **不重复**：重复成员会让执行期把同一个控制器校验两次，
        并使报告里的成员数虚高（同一张卡看起来有 3 个控制器）。
        """
        if not self.card_members:
            return self
        ids = [member.device_id for member in self.card_members]
        if len(set(ids)) != len(ids):
            msg = f"{self.device_id}: card_members 内 device_id 重复：{sorted(ids)}"
            raise ValueError(msg)
        if self.device_id not in ids:
            msg = f"{self.device_id}: card_members 必须包含条目自身（主控制器）"
            raise ValueError(msg)
        return self

    def verified_members(self) -> tuple[CardMember, ...]:
        """执行期要逐一校验版本的控制器集合。

        未归组（``card_members`` 为空）时退化为"只有自己" —— 这样执行期
        只需要一条代码路径：老计划、单控制器卡、同卡多控制器走的是同一条。
        """
        if self.card_members:
            return self.card_members
        # 不走 self.current_version 派生视图：多组件下它会**报错**（那是给调用方的护栏），
        # 而这里要的只是「当前版本」这一条展示信息，取首个组件即可。
        first = self.components[0] if self.components else None
        return (
            CardMember(
                device_id=self.device_id,
                pci_address=self.pci_address,
                serial=self.serial,
                controller_alias=self.controller_alias,
                current_version=first.current_version if first else None,
            ),
        )


class PlanScope(FrozenSchemaModel):
    """本次范围决策留痕（§11.2 / §11.3）。"""

    include: tuple[str, ...] = ()
    exclude: tuple[str, ...] = ()
    hosts: tuple[str, ...] = ()

    @field_validator("hosts")
    @classmethod
    def _hosts_are_ids(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(assert_path_safe(host_id, "scope.hosts") for host_id in value)


class PlanSummary(FrozenSchemaModel):
    """覆盖率指标：``plan`` 阶段即告警，禁止"95 台 BLOCK 还闷头继续"（§11.2）。"""

    devices_total: int = Field(ge=0)
    matched: int = Field(ge=0)
    no_match: int = Field(ge=0)
    unsupported: int = Field(ge=0)
    rollback_ready: int = Field(ge=0, description="具备可用备用镜像的 UPGRADE 设备数（保留字段）")
    upgrade_planned: int = Field(default=0, ge=0)
    reboot_after_upgrade: int = Field(
        default=0,
        ge=0,
        description="选定「升级完成后重启」的 UPGRADE 条目数（操作员在第 2 步的选择）",
    )

    @property
    def match_ratio(self) -> float:
        return 0.0 if self.devices_total == 0 else self.matched / self.devices_total

    def coverage_below(self, threshold: float) -> bool:
        return self.match_ratio < threshold

    def rollback_gap(self) -> int:
        """``rollback_ready < UPGRADE 数`` 的缺口（保留字段；回滚功能已停用，不再对外提示）。"""
        return max(self.upgrade_planned - self.rollback_ready, 0)


class UpgradePlanDocument(FrozenSchemaModel):
    """``plan.yaml`` / ``plan.json`` 根文档。"""

    plan_version: int = PLAN_VERSION_SUPPORTED
    generated_at: UtcDatetime
    generator: str = Field(min_length=1)
    firmware_repo_hash: str = Field(pattern=SHA256_PATTERN, description="MANIFESTS.sha256 内容哈希")
    snapshot_hash: str = Field(pattern=SHA256_PATTERN, description="发现快照哈希")
    scope: PlanScope = Field(default_factory=PlanScope)
    summary: PlanSummary
    plans: list[UpgradePlanEntry] = Field(min_length=1)

    @field_validator("plan_version")
    @classmethod
    def _version_supported(cls, value: int) -> int:
        # 读得进≠写得出一致：版本 1 的老计划仍要能载入（提升为 1 元素 components），
        # 但新产出的一律是 PLAN_VERSION_SUPPORTED。
        if value not in PLAN_VERSIONS_READABLE:
            msg = (
                f"plan_version={value} 不被支持（当前支持 {PLAN_VERSIONS_READABLE}，"
                f"写出 {PLAN_VERSION_SUPPORTED}）"
            )
            raise ValueError(msg)
        return value

    @model_validator(mode="after")
    def _unique_device_per_plan(self) -> Self:
        seen: set[tuple[str, str]] = set()
        dup: list[tuple[str, str]] = []
        for entry in self.plans:
            key = (entry.host_id, entry.device_id)
            if key in seen:
                dup.append(key)
            seen.add(key)
        if dup:
            msg = f"同一计划内一设备只能有一条条目，重复：{dup[:5]}"
            raise ValueError(msg)
        return self

    # ---------------- 执行侧读取 ----------------
    def upgrade_entries(self) -> list[UpgradePlanEntry]:
        """``upgrade --plan`` **仅执行 action=UPGRADE 的 Task**（§11.3）。"""
        return sorted(
            (entry for entry in self.plans if entry.action is PlanAction.UPGRADE),
            key=lambda entry: (entry.order_hint, entry.host_id, entry.device_id),
        )

    def untouched_entries(self) -> list[UpgradePlanEntry]:
        """非 UPGRADE 设备：全程不被刷写，但须在报告中列明（§11.3）。"""
        return [entry for entry in self.plans if entry.action is not PlanAction.UPGRADE]
