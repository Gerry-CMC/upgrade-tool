"""``UpgradePlanner`` —— 生成 :class:`UpgradePlanDocument`（PRD §11.2 / §11.4 / §16.2）。

职责：

1. **动作判定**（**不做版本比较**，见下）：无 Adapter → UNSUPPORTED，零命中 → NO_MATCH，
   多命中 → BLOCK(``AMBIGUOUS_FIRMWARE_MATCH``)，其余一律 UPGRADE；
2. **``rollback_*`` 保留字段**落盘（自动回退已停用，恒为 NONE / C）；
3. **risk_level 计算**（§11.4，输入 = Device 快照 + ``reboot_required``）；
4. **order_hint 排序权重**（§16.2：非启动盘先、启动盘最后、RAID→HBA）；
5. **覆盖率统计**（``summary``）：``matched/devices_total`` 低于阈值 → ``plan`` 非零退出（§11.2）。

**V1.14：动作判定不再看版本高低**（同版本 / 降级一样刷）。用户既然已经选定了目标
（GUI 第 2 步点名，或 CLI 显式给出范围与计划），工具再按版本高低判 SKIP / BLOCK
只会逼着人去改仓库或改计划文件；现场"把这一版重刷一遍"与"把高版本刷回仓库那一版"
都是正常诉求。安全网并未消失：无 Adapter / 无 Manifest 仍分别判 UNSUPPORTED / NO_MATCH，
执行期的预检、FLASH_BOUNDARY、计数守恒、升级后版本验证
全部照旧 —— 它们校验的是"**实际有没有刷成目标版本**"，与目标从哪来无关。

**BLOCK 只作用于升级规划路径**（§2.3）。
凡**仍需**比较版本的地方（计划一致性、升级后验证），一律走
:func:`~firmware_manager.versioning.version_compare` —— 禁止字符串 / 浮点比较（约束 4）。
"""

from __future__ import annotations

import hashlib
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Final

from ...config import Settings
from ...constants import (
    DEFAULT_ORDER_HINT_BOOT_DEVICE,
    DEFAULT_ORDER_HINT_HBA,
    DEFAULT_ORDER_HINT_RAID,
    UNHEALTHY_ARRAY_STATES,
    Component,
    DeviceType,
    ErrorCode,
    PlanAction,
    RiskLevel,
    RollbackPath,
)
from ...core.activation import needs_ac_power_cycle, needs_power_cycle
from ...core.models.device import Device
from ...core.models.host import Host
from ...core.models.manifest import FirmwareManifest
from ...core.models.plan import (
    COMPONENT_ORDER,
    CardMember,
    CardMemberVersion,
    ComponentPlan,
    PlanScope,
    PlanSummary,
    UpgradePlanDocument,
    UpgradePlanEntry,
)
from ...versioning import version_compare
from .card_group import controller_number, group_by_physical_card, pick_primary

__all__ = ["RollbackTarget", "UpgradePlanner"]

#: 风险等级严重度 —— 同卡合并时"取最坏"用的排序（§11.4）。
_RISK_SEVERITY: Final[dict[str, int]] = {"low": 0, "medium": 1, "high": 2}

#: 逻辑索引解析不出来时的排序哨兵：排在所有能解析的成员之后（稳定即可）。
_NO_INDEX_SORT: Final[int] = 999


@dataclass(frozen=True, slots=True)
class RollbackTarget:
    """用户在界面上**点名**的目标（GUI「第 2 步 · 版本」）。

    ⚠️ **自动回退已停用（2026-09-29）**：本类型不再参与计划生成，保留只为兼容旧调用方。

    * ``version`` —— 要用到哪一版；
    * ``artifact`` —— 该版本镜像在**主控侧**的路径（``RollbackManager._local_path``
      按本地路径解析，所以这里给绝对路径，而不是仓库内的相对文件名）。

    **它不是"绕过安全约束的开关"**：仅当 ``version`` 与设备当前版本规范化相等时
    才会被采用，否则一律按 §10.3 决策表退化 —— 与"没有点名"时的行为一致。
    这条限制防的是"把卡刷成第三个版本"。
    """

    version: str
    artifact: str


class UpgradePlanner:
    def __init__(self, *, settings: Settings, firmware_repo_hash: str) -> None:
        self._settings = settings
        self._repo_hash = firmware_repo_hash

    # ==================================================================
    # 单条目
    # ==================================================================
    def build_entry(
        self,
        *,
        host: Host,
        device: Device,
        manifest: FirmwareManifest | None,
        matched_count: int,
    ) -> UpgradePlanEntry:
        """单设备计划条目（risk_level、order_hint）。

        动作判定顺序（**顺序本身就是语义，不可调换**）：

        1. 无 Adapter → ``UNSUPPORTED``（只读发现，永不刷写）
        2. ``matched_count == 0`` 或 manifest 为空 → ``NO_MATCH``
        3. ``matched_count > 1`` → ``BLOCK`` + ``AMBIGUOUS_FIRMWARE_MATCH``（§2.2 歧义即阻断）
        4. 其余 → ``UPGRADE``（**不做版本比较**，见类文档「V1.14」）

        **为什么第 4 步不再按版本高低判 SKIP / BLOCK**：调用方（GUI 点名 / CLI 显式范围）
        已经选定了目标版本，工具再拦一道只会让人去改仓库或改计划文件。同版本重刷
        （例如上次刷完没重启激活、这次带重启再刷一遍）与降级重刷都是现场真实诉求。

        **留痕**：目标**不高于**设备当前版本（旧逻辑会判 SKIP / BLOCK）时写
        ``force_override="user-selected-target"``，使计划文件能自证"这一条为什么没被拦"；
        版本读不到或不可解析时不留痕（此时无从判断是否"真实升级"，且执行期预检会 fail-closed）。
        """
        # 当前版本按**组件**取（组件化升级，2026-10-15）：CPLD 与固件主体是两个
        # 独立版本号，拿固件版本当 CPLD 条目的基线，会让计划与报告都显示错值，
        # 并让"已刷写未激活"的判定永远对不上。
        component = manifest.component if manifest is not None else Component.FIRMWARE
        current = (
            device.cpld_version if component is Component.CPLD else device.firmware_version
        ) or ""

        # ⓪ 组件可用性（组件化升级，2026-10-15）：所选组件没有命令实现时**计划期**就 BLOCK
        # —— 不能等到现场"上传完固件、拿到设备锁"才发现刷不了。
        if manifest is not None and _component_unsupported(device, manifest):
            return self._entry(
                host=host,
                device=device,
                action=PlanAction.BLOCK,
                current=current,
                target=manifest.target_version,
                reason=ErrorCode.COMPONENT_COMMAND_MISSING,
                rollback_path=RollbackPath.NONE,
            )

        # ① 无适配器（含只读 PCI 兜底）
        if not _has_flashing_adapter(device):
            return self._entry(
                host=host,
                device=device,
                action=PlanAction.UNSUPPORTED,
                current=current,
                target=current,
                reason=ErrorCode.UNSUPPORTED_DEVICE,
                rollback_path=RollbackPath.NONE,
            )

        # ② 零命中
        if manifest is None or matched_count == 0:
            return self._entry(
                host=host,
                device=device,
                action=PlanAction.NO_MATCH,
                current=current,
                target=current,
                reason=ErrorCode.NO_FIRMWARE_MATCH,
                rollback_path=RollbackPath.NONE,
            )

        # ③ 多命中：禁止自动选取（尤其禁止"自动取更高版本"）
        if matched_count > 1:
            return self._entry(
                host=host,
                device=device,
                action=PlanAction.BLOCK,
                current=current,
                target=manifest.target_version,
                reason=ErrorCode.AMBIGUOUS_FIRMWARE_MATCH,
                rollback_path=RollbackPath.NONE,
            )

        # ④ 其余一律 UPGRADE：**不比较版本**，只把"同版本 / 降级"这一事实留痕。
        target = manifest.target_version
        forced: str | None = None
        if current:
            order = version_compare(current, target)
            if order.error_code is None and order.order >= 0:
                forced = "user-selected-target"

        # 回滚功能已停用（2026-09-29）：计划条目不再带任何回滚元数据。
        # 原实现（保留备查）：rollback_path, rollback_version, rollback_artifact = \
        #     self._decide_rollback_path(device=device, manifest=manifest)
        return self._entry(
            host=host,
            device=device,
            action=PlanAction.UPGRADE,
            current=current,
            target=target,
            reason=None,
            rollback_path=RollbackPath.NONE,
            manifests=(manifest,),
            force_override=forced,
        )

    def build_selected_entry(
        self,
        *,
        host: Host,
        device: Device,
        manifest: FirmwareManifest,
        allow_downgrade: bool = True,
        rollback_target: RollbackTarget | None = None,
    ) -> UpgradePlanEntry:
        """按**用户选定的固件**生成条目（GUI「选产品型号 + 选版本」路径）。

        自 V1.14 起 :meth:`build_entry` 也不再比较版本，两者的动作判定已经一致
        （都是"有 Adapter + 唯一命中 → ``UPGRADE``"）。本方法保留两处 GUI 专属能力：

        * ``rollback_target`` —— 历史入参，自动回退停用后不再生效；
        * ``allow_downgrade`` —— 调用方想保留旧安全网时，对"目标不高于现版本"判
          ``BLOCK``（GUI 默认 True：用户已在下拉里明确选了版本）。

        安全网一条都没少：

        * 无 Adapter / 无 Manifest 仍分别判 ``UNSUPPORTED`` / ``NO_MATCH``；
        * **点名的固件与设备身份不符**（型号/类型/PCI 冲突）也判 ``NO_MATCH`` ——
          见方法体内 ② 的说明（判据与分发范围同源）；
        * 保留的回滚字段按"无回滚能力"落盘（决策表已停用）；
        * ``risk_level`` / ``order_hint`` 仍按 §11.4 / §16.2 计算；
        * 执行期的 FLASH_BOUNDARY、预检、计数守恒、升级后版本验证全部照旧 ——
          它们校验的是"**实际有没有刷成目标版本**"，与目标从哪来无关。

        **降级 / 重刷留痕**：设备当前版本不低于所选目标（旧逻辑会判 SKIP / BLOCK）时，
        写入 ``force_override="user-selected-target"``。计划文件因此能回答
        "这台机器为什么被降级刷了"——没有这条记录，审计只能看到一条无异常的 UPGRADE。
        """
        # 当前版本按**组件**取（组件化升级，2026-10-15）：CPLD 与固件主体是两个
        # 独立版本号，拿固件版本当 CPLD 条目的基线，会让计划与报告都显示错值，
        # 并让"已刷写未激活"的判定永远对不上。
        component = manifest.component if manifest is not None else Component.FIRMWARE
        current = (
            device.cpld_version if component is Component.CPLD else device.firmware_version
        ) or ""

        # ⓪ 组件可用性（组件化升级，2026-10-15）：所选组件没有命令实现时**计划期**就 BLOCK
        # —— 不能等到现场"上传完固件、拿到设备锁"才发现刷不了。
        if manifest is not None and _component_unsupported(device, manifest):
            return self._entry(
                host=host,
                device=device,
                action=PlanAction.BLOCK,
                current=current,
                target=manifest.target_version,
                reason=ErrorCode.COMPONENT_COMMAND_MISSING,
                rollback_path=RollbackPath.NONE,
            )

        # ① 无适配器（含只读 PCI 兜底）：只读发现，永不刷写（§11.1）
        if not _has_flashing_adapter(device):
            return self._entry(
                host=host,
                device=device,
                action=PlanAction.UNSUPPORTED,
                current=current,
                target=manifest.target_version,
                reason=ErrorCode.UNSUPPORTED_DEVICE,
                rollback_path=RollbackPath.NONE,
            )

        target = manifest.target_version

        # ② 点名的固件与**这台设备**的身份对不上 → NO_MATCH（只读，绝不刷写）
        #
        # 现场复现（2026-09-28）：第 2 步选 9560-16i，目标机上实际插的是 9560-8i，
        # 两款卡在 products.yaml 里共用同一个 PCI ID（``1000:10e2``），于是设备按 PCI
        # 被归到了 9560-16i 名下、计划里出现一条 UPGRADE —— 而分发/执行期用
        # ``Matcher.manifest_matches_device`` 判"这台机器要不要收这份固件"时按**型号**
        # 判否，结果是"计划说 1 台待刷、传送却说没有任何主机有这款卡"，用户点了
        # 「一键升级」后一路走到执行才失败。
        #
        # 判据复用分发那一份（:meth:`Matcher.manifest_matches_device`），**不另写一份**：
        # "计划里排得进去"与"分发时送得出去"必须是同一个判据，否则两者必然漂移。
        # 缺字段（型号/PCI 读不到）时该判据退化放行，所以 lspci 级别的只读发现不受影响。
        if not _manifest_serves_device(manifest, device):
            return self._entry(
                host=host,
                device=device,
                action=PlanAction.NO_MATCH,
                current=current,
                target=target,
                reason=ErrorCode.NO_FIRMWARE_MATCH,
                rollback_path=RollbackPath.NONE,
            )

        # ③ 用户选的版本低于/等于设备现版本：留痕（或按开关阻断）
        forced: str | None = None
        order = version_compare(current, target) if current else None
        if order is not None and order.error_code is None and order.order >= 0:
            if not allow_downgrade:
                return self._entry(
                    host=host,
                    device=device,
                    action=PlanAction.BLOCK,
                    current=current,
                    target=target,
                    reason=ErrorCode.VERSION_CANONICAL_MISMATCH,
                    rollback_path=RollbackPath.NONE,
                    manifests=(manifest,),
                )
            forced = "user-selected-target"

        # 回滚功能已停用（2026-09-29）：计划条目不再带任何回滚元数据，
        # 调用方传来的 ``rollback_target`` 一并失效（GUI 已不再提供该入口）。
        return self._entry(
            host=host,
            device=device,
            action=PlanAction.UPGRADE,
            current=current,
            target=target,
            reason=None,
            rollback_path=RollbackPath.NONE,
            manifests=(manifest,),
            force_override=forced,
        )

    def build_pair_entry(
        self,
        *,
        host: Host,
        device: Device,
        manifests: Sequence[FirmwareManifest],
        allow_downgrade: bool = True,
    ) -> UpgradePlanEntry:
        """CPLD + 固件同升：**一条条目、两个组件**（组件化升级，2026-10-15）。

        顺序固定 **CPLD → 固件**，两次刷写之间**不复位**。三条约束都有现场依据：

        * **顺序**：``products.yaml`` 里 ps3cli 的固件命令自带 ``ResetNow``（刷完即复位
          激活）。先刷固件的话，卡会在 CPLD 刷写之前先复位一次 —— 那正是要避免的中间态；
          先刷 CPLD 则不触发复位。执行顺序的唯一声明处是 ``COMPONENT_ORDER``，
          本方法按它排序，不另写一份。
        * **一条条目**：一个 Task 唯一对应一台设备（``(host_id, device_id)`` 在计划 / 库 /
          调度里都唯一），拆成两条 Task 会在 ``Layout`` 目录与设备锁上撞车。
        * **条目不带「激活方式」**：``ComponentPlan`` 刻意不存 ``activation``；是否重启仍
          由条目级 ``reboot_after_upgrade``（操作员在第 2 步选）与
          ``power_cycle_after_upgrade``（包声明，取 ``any``）唯一决定。

        安全网与 :meth:`build_selected_entry` 逐条同源：⓪ 组件可用性、① 只读兜底、
        ② 身份闸门、③ 降级留痕、④ 其余 UPGRADE。**任一组件被拦，整条条目就被拦** ——
        只刷一半的「同升」不是用户要的东西，半途报错更难处置。
        """
        ordered = tuple(sorted(manifests, key=lambda item: COMPONENT_ORDER.index(item.component)))
        picked = [item.component for item in ordered]
        if len(set(picked)) != len(picked):
            msg = f"{device.device_id}: 同升的包声明了重复组件 {picked} —— 拒绝（会刷两遍）"
            raise ValueError(msg)

        # 每个组件各自的现版本：CPLD 读 cpld_version、固件读 firmware_version。拿固件版本
        # 当 CPLD 的基线，会让计划与报告都显示错值，并让「已刷写未激活」的判定永远对不上。
        current_of = {
            Component.CPLD: device.cpld_version or "",
            Component.FIRMWARE: device.firmware_version or "",
        }

        for manifest in ordered:
            if _component_unsupported(device, manifest):
                return self._entry(
                    host=host,
                    device=device,
                    action=PlanAction.BLOCK,
                    current=current_of[manifest.component],
                    target=manifest.target_version,
                    reason=ErrorCode.COMPONENT_COMMAND_MISSING,
                    rollback_path=RollbackPath.NONE,
                    manifests=(manifest,),
                )

        first = ordered[0]
        if not _has_flashing_adapter(device):
            return self._entry(
                host=host,
                device=device,
                action=PlanAction.UNSUPPORTED,
                current=current_of[first.component],
                target=current_of[first.component],
                reason=ErrorCode.UNSUPPORTED_DEVICE,
                rollback_path=RollbackPath.NONE,
            )

        for manifest in ordered:
            if not _manifest_serves_device(manifest, device):
                return self._entry(
                    host=host,
                    device=device,
                    action=PlanAction.NO_MATCH,
                    current=current_of[manifest.component],
                    target=manifest.target_version,
                    reason=ErrorCode.NO_FIRMWARE_MATCH,
                    rollback_path=RollbackPath.NONE,
                    manifests=(manifest,),
                )

        forced: str | None = None
        for manifest in ordered:
            current = current_of[manifest.component]
            if not current:
                continue
            order = version_compare(current, manifest.target_version)
            if order.error_code is None and order.order >= 0:
                if not allow_downgrade:
                    return self._entry(
                        host=host,
                        device=device,
                        action=PlanAction.BLOCK,
                        current=current,
                        target=manifest.target_version,
                        reason=ErrorCode.VERSION_CANONICAL_MISMATCH,
                        rollback_path=RollbackPath.NONE,
                        manifests=(manifest,),
                    )
                forced = "user-selected-target"

        # 风险口径取**固件**那一份：CPLD 与固件是两个独立版本号，而条目只有一个
        # ``risk_level``。固件主体是刷新面更大、失败后更难恢复的那一侧。
        subject = next((item for item in ordered if item.component is Component.FIRMWARE), first)
        return self._entry(
            host=host,
            device=device,
            action=PlanAction.UPGRADE,
            current=current_of[subject.component],
            target=subject.target_version,
            reason=None,
            rollback_path=RollbackPath.NONE,
            manifests=ordered,
            components=tuple(
                ComponentPlan(
                    component=manifest.component,
                    current_version=current_of[manifest.component] or None,
                    target_version=manifest.target_version,
                    manifest_id=manifest.id,
                    image_sha256=manifest.firmware.sha256,
                )
                for manifest in ordered
            ),
            force_override=forced,
        )

    #     def _decide_rollback_path(
    #         self,
    #         *,
    #         device: Device,
    #         manifest: FirmwareManifest,
    #         rollback_target: RollbackTarget | None = None,
    #     ) -> tuple[RollbackPath, str | None, str | None]:
    #         """§10.3 路径决策表逐条退化判定（**plan 阶段就告警，不等到失败才发现无米下锅**）。

    #         顺序即优先级，任一条不满足即退化到下一档：

    #         1. ``BACKUP_BANK``：``prefer_backup_bank`` 且**实测** ``backup_bank_version``
    #            与 ``original_version`` 规范化相等。**关键**：flash 后 backup bank 会被同步为新固件，
    #            若不等就切 bank，等于把设备刷成第三个版本 —— 这是最危险的虚假回滚，故必须**实测**。
    #         2. ``REPO_IMAGE``：``firmware_file`` 存在且 ``rollback.version == original_version``。
    #            ``firmware_file`` 版本不等时**不可用**（会把设备刷成第三个版本，PRD §10.3 明确）。
    #            若调用方给了 ``rollback_target``（GUI 里用户点名的「回滚版本」），
    #            它**优先于** Manifest 自带的 ``rollback.firmware_file``，但仍须通过同一条
    #            版本硬条件 —— 点名是"用哪份镜像"，不是"跳过校验"。
    #         3. ``DUMPED_IMAGE``：Adapter 支持 ``dump_firmware``（Backup 阶段会转储并回收到主控）。
    #         4. ``NONE``：均不可得 → 等同类型 C，plan 阶段即告警 ``ROLLBACK_NO_ARTIFACT``。

    #         ``rollback_artifact`` 是**取用定位符**而非文件路径：模型层要求非 NONE 路径必须登记
    #         固件定位，故对 bank / dump 两条路径登记语义化标识（真实文件在运行时由
    #         ``Layout`` 依 ``device_id`` 解析，plan 阶段不锁死主控绝对路径，
    #         否则换工作目录或迁移 job 后计划即失效）。
    #         """
    #         original = device.firmware_version or ""

    # 1) 双镜像 bank
    #         if manifest.rollback.supported and manifest.rollback.prefer_backup_bank:
    #             measured = device.backup_bank_version
    #             if measured and original and version_compare(measured, original).order == 0:
    #                 return RollbackPath.BACKUP_BANK, measured, "backup_bank"
    # 实测版本不符 → **必须**退化，绝不"先切了再说"
    # （flash 后 bank 已被同步为新固件，切过去得到的是新版本，不是回滚）

    # 2) 仓库镜像。两种来源，优先级：**用户点名 > Manifest 声明**。
    #
    #    用户点名（GUI「回滚版本」）先判，因为那是明确的人工指令：
    #    "万一失败，用仓库里这一版刷回去"。但它仍受同一条硬条件约束 ——
    #    版本必须等于设备当前版本，否则会把卡刷成第三个版本（§10.3）。
    #    用点名版本**自己的固件镜像**（不是目标版本 manifest 里的 rollback 文件），
    #    因为用户要的就是"刷回那一版"。
    #         if manifest.rollback.supported and rollback_target is not None:
    #             declared = rollback_target.version
    #             if declared and original and version_compare(declared, original).order == 0:
    #                 return (
    #                     RollbackPath.REPO_IMAGE,
    #                     declared,
    #                     rollback_target.artifact,
    #                 )
    # 版本不匹配 → 顺延到 Manifest 声明的镜像 / 转储兜底，绝不"先刷了再说"

    #         if manifest.rollback.supported and manifest.rollback.firmware_file:
    #             declared = manifest.rollback.version
    #             if declared and original and version_compare(declared, original).order == 0:
    #                 return (
    #                     RollbackPath.REPO_IMAGE,
    #                     declared,
    #                     manifest.rollback.firmware_file,
    #                 )
    # 版本不匹配 → 退化（若强行使用会把设备刷成第三个版本）

    # 3) 转储镜像兜底
    #         if _adapter_supports_dump(device):
    #             return RollbackPath.DUMPED_IMAGE, original or None, "running_fw.bin"

    # 4) 无固件
    #         return RollbackPath.NONE, None, None

    def _entry(
        self,
        *,
        host: Host,
        device: Device,
        action: PlanAction,
        current: str,
        target: str,
        reason: ErrorCode | None,
        rollback_path: RollbackPath,
        manifests: Sequence[FirmwareManifest] = (),
        components: tuple[ComponentPlan, ...] | None = None,
        rollback_version: str | None = None,
        rollback_artifact: str | None = None,
        force_override: str | None = None,
    ) -> UpgradePlanEntry:
        """统一构造条目，集中处理 risk_level / order_hint。

        ``manifests`` 是本条目要刷的**全部组件包**（组件化升级，2026-10-15）：单组件一条、
        CPLD+固件同升两条。``components`` 不给时按 ``manifests`` 派生 —— 单组件路径就靠
        这一步把「组件信息」放进唯一真源，规划器**不再直接写** current_version /
        target_version / component / firmware_id / firmware_sha256 那五个旧键。
        """
        manifests = tuple(manifests)
        # 回滚功能已停用（2026-09-29）：条目一律按"无回滚能力"落盘。
        # 回滚字段保留在模型里只为兼容既有计划文件与下游解析（值恒为 NONE / C）。
        rollback_ready = False
        # 重启口径取 ``any``：两个组件里任何一个声明要重启，整条条目就要重启。
        # 乐观取值（取 any 的反面）会让 CPLD 刷完不激活 —— 白刷。
        reboot_required = any(item.reboot_required for item in manifests)
        gap = _major_gap(current, target) if action is PlanAction.UPGRADE else 0

        risk = self.compute_risk_level(
            device=device,
            reboot_required=reboot_required,
            version_gap_major=gap,
            will_be_flashed=action is PlanAction.UPGRADE,
        )
        order = self.compute_order_hint(device=device)

        if components is None:
            # 单组件路径：组件随**包本身**走 —— 条目锁定的是哪份 Manifest，组件就是它
            # 声明的那一个。非 UPGRADE 的条目不会被刷，照样带一个「纯观察组件」（只填
            # 版本、不锁包），这样报告与界面读 current_version 拿得到「当前是什么版本」。
            locked = action is PlanAction.UPGRADE
            components = (
                ComponentPlan(
                    component=manifests[0].component if manifests else Component.FIRMWARE,
                    current_version=current or None,
                    target_version=target or current or None,
                    manifest_id=manifests[0].id if locked else None,
                    image_sha256=manifests[0].firmware.sha256 if locked else None,
                ),
            )
        derived_components = components

        payload: dict[str, object] = {
            "host_id": host.id,
            "device_id": device.device_id,
            "pci_address": device.pci_address,
            "serial": device.serial,
            "controller_alias": device.metadata.get("logical_index") or device.controller_index_raw,
            "controller_mode": device.controller_mode,
            "components": derived_components,
            "action": action,
            "risk_level": risk,
            # 保留字段（恒为 False / C / NONE）—— 回滚功能已停用。
            "rollback_supported": rollback_ready,
            "rollback_class": "C",
            "rollback_path": RollbackPath.NONE,
            "order_hint": order,
        }
        if action is PlanAction.UPGRADE:
            # 「刷完还要断电冷启动」是**包声明**，与"要不要重启"（操作员在第 2 步选）
            # 不是一回事：这里只盖章"这台设备需要冷启动"，是否真重启、用哪条命令由
            # apply_host_reboot_policy + 执行期读本字段决定（2026-10-13，B-1）。
            # 同升时取 ``any``：两个包里任何一个要求冷启动，整条条目就要求冷启动。
            payload["power_cycle_after_upgrade"] = any(
                needs_power_cycle(item.effective_activation) for item in manifests
            )
            payload["ac_power_cycle_after_upgrade"] = any(
                needs_ac_power_cycle(item.effective_activation) for item in manifests
            )
        if reason is not None:
            payload["reason"] = reason
        if force_override:
            # 软阻断被显式覆盖的记录（§11.2）。GUI 的"按用户选定版本刷"在
            # 降级/已达标场景会带上它，使计划文件能自证"这一条为什么没被拦"。
            payload["force_override"] = force_override
        return UpgradePlanEntry(**payload)

    # ==================================================================
    # 同卡归组（§11.3，2026-09-30）
    # ==================================================================
    def merge_same_card_entries(
        self,
        entries: Sequence[UpgradePlanEntry],
        devices: Sequence[Device],
    ) -> list[UpgradePlanEntry]:
        """把"同一张物理卡上的多个控制器"合并为**一条**计划条目。

        **为什么**：一张卡在 PCI 上可能是多个 function（Linkdata 2230-18i 的
        ``0000:81:00.0`` / ``0000:81:00.1``，同 Serial Number、同 Bus/Device），
        而厂商刷写是**整卡生效**的。拆成两条 Task 时，前一条刷完复位后整卡固件
        都变了，后一条执行前的计划一致性校验读到"实测 ≠ 计划基线"，必然判
        ``STALE_PLAN``（现场：``JOB-20260930T014344-GERRY-PC-001``，
        c1 成功后 c0 被判过期）。

        **归组判据**见 :mod:`~firmware_manager.core.planner.card_group`：
        ① 同 PCI 设备（零误判，来自 PCI 枚举的硬件事实）；
        ② 同序列号 + 同 PCI 型号（覆盖多芯片卡）。
        判不出来就**不合并** —— 漏合并只是退回旧行为（可见、可修），
        误合并会让另一张卡被静默跳过（不可见的漏刷）。

        **只合并 ``UPGRADE`` 条目**：``NO_MATCH`` / ``UNSUPPORTED`` / ``BLOCK``
        不会被刷写，也就改不了兄弟的基线；并进来反而会让"这台为什么没排进刷写"
        的结论凭空消失。

        **聚合口径一律取最保守**：

        * ``order_hint`` 取成员**最大**值 —— 卡上只要有一个控制器是启动盘，
          整张卡都按启动盘排在最后（§16.2 的"启动盘最后"是安全约束）；
        * ``risk_level`` 取成员**最坏**值 —— 风险评估里任何乐观取值都是负债；
        * ``components``（组件 + 所锁定的包）保持主控制器
          （:func:`~...card_group.pick_primary`）的值：执行期的一致性校验与刷写
          都打在主控制器上，其余成员由执行期逐一校验版本；**成员锁定的组件不一致时
          直接不合并**（见函数体 —— 合并只会取主控制器那一份，把另一个静默丢掉）。
        * 成员行的版本**按组件**记：``CardMember.components`` 是完整口径（CPLD 与固件
          各一个版本号）；单值 ``current_version`` 只表达**主体**那一份，供只认单值的
          展示口径（报告列、CLI 摘要）沿用。

        返回**新列表**；被合并掉的条目从结果中消失，其位置由主条目承接，
        原有相对顺序保持不变（便于人工 diff 两份 ``plan.yaml``）。
        """
        by_device = {device.device_id: device for device in devices if device.device_id}
        # 条目在列表中的原始位置 + 条目本身，按 device_id 索引。
        seats: dict[str, tuple[int, UpgradePlanEntry]] = {}
        for position, entry in enumerate(entries):
            if entry.action is not PlanAction.UPGRADE:
                continue
            if entry.device_id in by_device:
                seats[entry.device_id] = (position, entry)
        if len(seats) < 2:  # 不足两条，不可能有"同卡多控制器"
            return list(entries)

        groups = group_by_physical_card([by_device[device_id] for device_id in seats])

        merged_at: dict[int, UpgradePlanEntry] = {}
        swallowed: set[int] = set()
        for members in groups:
            if len(members) < 2:
                continue
            hits = [seats[member.device_id] for member in members if member.device_id in seats]
            if len(hits) < 2:
                continue
            # 组件化升级（2026-10-15）：成员的**组件与所锁定的包**必须完全一致才合并。
            # 不一致说明它们不是同一次刷写（例如一个命中固件、一个命中 CPLD）。合并会
            # 取主控制器那一份、把另一个**静默丢掉** —— 与本文档「漏合并可见可修、
            # 误合并不可见」同一条理由：退回不合并。
            signatures = {
                tuple(
                    (item.component, item.manifest_id, item.target_version)
                    for item in entry.components
                )
                for _, entry in hits
            }
            if len(signatures) != 1:
                continue
            primary = pick_primary(members)
            primary_hit = seats.get(primary.device_id or "")
            # 条目内容取主控制器，**位置取组内最早出现的那一条**：这样合并前后
            # 整份计划的相对顺序不会因为"主控制器恰好排在后面"而整体后移，
            # 人工 diff 两份 plan.yaml 时看到的差异才只是"少了一条"。
            anchor_entry = primary_hit[1] if primary_hit is not None else hits[0][1]
            anchor_position = min(position for position, _ in hits)
            ordered = sorted(members, key=_member_sort_key)
            # 成员版本必须**按组件**记（2026-10-16）：CPLD 与固件是两个独立版本号，单值
            # ``current_version`` 只够表达"主体那一份"。上面的签名一致已保证
            # ``anchor_entry.components`` 就是全体成员的组件清单。
            anchor_components = anchor_entry.components
            subject = next(
                (
                    item.component
                    for item in anchor_components
                    if item.component is Component.FIRMWARE
                ),
                anchor_components[0].component if anchor_components else Component.FIRMWARE,
            )
            merged_at[anchor_position] = anchor_entry.model_copy(
                update={
                    "card_members": tuple(
                        CardMember(
                            device_id=member.device_id or "",
                            pci_address=member.pci_address,
                            serial=member.serial,
                            controller_alias=_alias_of(member),
                            current_version=member.version_of(subject),
                            components=tuple(
                                CardMemberVersion(
                                    component=item.component,
                                    current_version=member.version_of(item.component),
                                )
                                for item in anchor_components
                            ),
                        )
                        for member in ordered
                    ),
                    "order_hint": max(entry.order_hint for _, entry in hits),
                    "risk_level": _worst_risk([entry.risk_level for _, entry in hits]),
                    # 重启口径按产品盖章，同一张卡的成员必然同值；取 ``any`` 只是
                    # 让"任何一个成员要求重启"都不会被主条目的取值吞掉。
                    "reboot_after_upgrade": any(
                        bool(entry.reboot_after_upgrade) for _, entry in hits
                    ),
                }
            )
            swallowed.update(position for position, _ in hits)

        if not merged_at:
            return list(entries)

        result: list[UpgradePlanEntry] = []
        for position, entry in enumerate(entries):
            if position in merged_at:
                result.append(merged_at[position])
            elif position in swallowed:
                continue
            else:
                result.append(entry)
        return result

    # ==================================================================
    # 文档组装
    # ==================================================================
    def build_document(
        self,
        *,
        entries: list[UpgradePlanEntry],
        snapshot_hash: str,
        scope_include: tuple[str, ...] = (),
        scope_exclude: tuple[str, ...] = (),
        scope_hosts: tuple[str, ...] = (),
    ) -> UpgradePlanDocument:
        """组装 plan 文档并计算 ``summary`` 覆盖率（§11.2 必填字段）。

        **先做机器级重启裁决**（:func:`~firmware_manager.core.planner.reboot_policy.
        apply_host_reboot_policy`，2026-10-09 用户口径）：同一台机器上只要有一张卡选了
        「不重启」，**整机都不重启** —— 重启是主机级副作用，机器不可能"只为其中一张卡
        重启"，而同机不同产品在第 2 步可以选相反的值。

        **裁决必须在这里做**：``summary.reboot_after_upgrade``、落盘的计划文件、
        执行期 Task 的 ``reboot_required`` 三者都从这份 ``entries`` 派生 ——
        放在下游任何一处都会让三份口径漂移（用户看到的计划说"要重启"、执行却不动）。
        """
        from .reboot_policy import apply_host_reboot_policy

        entries = apply_host_reboot_policy(entries)
        summary = self._summarize(entries)
        return UpgradePlanDocument(
            generated_at=datetime.now(tz=timezone.utc),
            generator=f"FirmwareManager/{_generator_version()}",
            firmware_repo_hash=self._repo_hash,
            snapshot_hash=snapshot_hash,
            scope=PlanScope(include=scope_include, exclude=scope_exclude, hosts=scope_hosts),
            summary=summary,
            plans=list(entries),
        )

    @staticmethod
    def _summarize(entries: list[UpgradePlanEntry]) -> PlanSummary:
        """按动作统计覆盖率 —— **一律按设备数加权**，不是按条目数。

        ``matched`` 的定义是"**仓库确实认识这台设备**"，即 UNIQUE 命中之后的三种结论
        （UPGRADE / SKIP / BLOCK）。注意 BLOCK 也要计入 matched：BLOCK 是"匹配上了但
        不能刷"（版本太高、歧义等），与"仓库里根本没有这份固件"（NO_MATCH）是
        完全不同的运维动作 —— 前者去改计划/仓库声明，后者去补固件包。
        NO_MATCH 与 UNSUPPORTED 才是真正的"未覆盖"。

        **加权的原因（2026-09-30 起）**：同卡多控制器会合并成一条条目
        （:meth:`merge_same_card_entries`）。若仍按条目数统计，一张卡的两个控制器
        只算一台，``devices_total`` 凭空少算 → 覆盖率 ``matched / devices_total``
        虚高，而这条指标正是"95 台 BLOCK 还闷头继续"的拦截依据（§11.2）。
        故用 ``card_members`` 的设备数作权重；未归组的条目权重为 1。
        """
        by_action: dict[PlanAction, int] = {}
        rollback_ready = 0
        reboot_after = 0
        for entry in entries:
            weight = len(entry.card_members) if entry.card_members else 1
            by_action[entry.action] = by_action.get(entry.action, 0) + weight
            if entry.action is PlanAction.UPGRADE:
                if entry.rollback_path is not RollbackPath.NONE:
                    rollback_ready += weight
                if entry.reboot_after_upgrade:
                    reboot_after += weight
        return PlanSummary(
            devices_total=sum(by_action.values()),
            matched=(
                by_action.get(PlanAction.UPGRADE, 0)
                + by_action.get(PlanAction.SKIP, 0)
                + by_action.get(PlanAction.BLOCK, 0)
            ),
            no_match=by_action.get(PlanAction.NO_MATCH, 0),
            unsupported=by_action.get(PlanAction.UNSUPPORTED, 0),
            rollback_ready=rollback_ready,
            upgrade_planned=by_action.get(PlanAction.UPGRADE, 0),
            reboot_after_upgrade=reboot_after,
        )

    @staticmethod
    def compute_risk_level(
        *,
        device: Device,
        reboot_required: bool,
        version_gap_major: int = 0,
        will_be_flashed: bool = True,
    ) -> str:
        """§11.4 计算输入 → ``high`` / ``medium`` / ``low``（任一命中取该等级）。

        ``high`` 优先于 ``medium`` 优先于 ``low`` —— 这是"取最坏"而非"取平均"：
        风险评估里任何一条乐观判断都是负债。

        **回滚功能已停用（2026-09-29）**：原输入 ``rollback_path`` 及其两条判据
        （"无回滚固件 → high""转储镜像 → medium"）已移除。该因子描述的是
        "失败后能否自动恢复"的**设备间差异**；回滚整体停用后所有设备都没有自动
        恢复能力，该差异不复存在，继续保留只会让每台设备都被判 ``high``，
        使执行前确认弹窗的"高风险台数"失去区分度（§7.5 的告警疲劳）。

        ``will_be_flashed=False``（SKIP / BLOCK / NO_MATCH / UNSUPPORTED）时直接给
        ``low``：风险等级描述的是"**执行**这条计划的风险"，不执行则无风险。
        若对不执行的设备也标 ``high``，执行前一次性确认弹窗里的"高风险台数"
        会虚高（把根本不会被碰的设备也算进去），真正需要重点关注的设备反而被淹没。
        """
        if not will_be_flashed:
            return RiskLevel.LOW.value

        # ---- high ----
        if device.is_boot_device == "yes":
            return RiskLevel.HIGH.value
        if reboot_required:
            return RiskLevel.HIGH.value
        # 回滚功能已停用：原"无回滚固件 → high"判据已移除（见 docstring）。
        if device.health in UNHEALTHY_ARRAY_STATES:
            return RiskLevel.HIGH.value

        # ---- medium ----
        # 回滚功能已停用：原"转储镜像路径 → medium"判据已移除。
        # 启动盘状态未知（采集失败）：无法排除高风险，保守取 medium 而非 low。
        # 注意此处**不能**升级为 high —— 否则一次 lsblk 采集失败会让全部设备
        # 被判高风险，执行前确认里的高风险统计随即失去区分度，运维会转而习惯性
        # 点"继续"，风险分层与报告高亮随即失效（告警疲劳）。medium 是恰当的
        # "需留意的未知"。
        if device.is_boot_device == "unknown":
            return RiskLevel.MEDIUM.value
        if version_gap_major > 1:
            return RiskLevel.MEDIUM.value

        # ---- low ----
        return RiskLevel.LOW.value

    @staticmethod
    def compute_order_hint(*, device: Device) -> int:
        """§16.2 顺序权重：越小越先执行；启动盘控制器最后（风险最高者最后动）。

        两段式设计：

        * 启动盘控制器 → ``900``（常量 ``DEFAULT_ORDER_HINT_BOOT_DEVICE``），恒最后；
        * RAID → ``100``，HBA → ``200``：同机上 RAID 先做，先在存储链路健康的前提下
          处理 HBA，便于在 HBA 前确认阵列未受影响。

        **回滚功能已停用（2026-09-29）**：原第三段"无回滚固件的设备 ``+1000`` 后置"
        已移除（回滚整体停用后，所有设备都没有自动恢复能力，该后置对相对顺序无意义）。

        ``order_hint`` 只影响**实际会被执行**的设备之间谁先谁后；未被执行（SKIP /
        BLOCK / NO_MATCH / UNSUPPORTED）的设备其权重无实际作用，但仍稳定计算，
        使 plan diff 不因这些设备而变化。
        """
        if device.is_boot_device == "yes":
            return DEFAULT_ORDER_HINT_BOOT_DEVICE
        return (
            DEFAULT_ORDER_HINT_RAID
            if device.device_type is DeviceType.RAID
            else DEFAULT_ORDER_HINT_HBA
        )

    @staticmethod
    def snapshot_hash(devices: list[Device]) -> str:
        """发现快照哈希：``device_id + pci_address + serial + current_version``（§11.2）。

        排序后再哈希，保证同一组设备无论发现顺序如何都得到同一哈希
        （否则每次 plan 都产生新哈希，⑤ 哈希一致性检查形同虚设）。
        字段用 ``|`` 分隔、行用 ``\\n``，避免拼接歧义（``ab|c`` 与 ``a|bc``）。
        """
        lines = sorted(
            "|".join(
                [
                    device.host_id,
                    str(device.device_id or ""),
                    device.pci_address or "",
                    device.serial or "",
                    device.firmware_version or "",
                ]
            )
            for device in devices
        )
        return hashlib.sha256("\n".join(lines).encode("utf-8")).hexdigest()

    def coverage_ok(self, document: UpgradePlanDocument) -> tuple[bool, float]:
        """``matched / devices_total`` 与阈值比较；不足须让 ``plan`` 以非零退出码结束。"""
        ratio = document.summary.match_ratio
        return (not document.summary.coverage_below(self._settings.plan.min_match_ratio)), ratio


# ======================================================================
# 模块级工具
# ======================================================================
# def _class_for_path(path: RollbackPath, manifest: FirmwareManifest | None) -> str:
#     """由**实际选定的回滚路径**反推 ``rollback_class``（§10.3）。

#     * ``BACKUP_BANK`` / ``DUMPED_IMAGE`` → ``B``：依赖硬件双镜像或现场转储，
#       属"有条件可回滚"（bank 需过实测版本硬条件；转储需 Backup 阶段成功）。
#     * ``REPO_IMAGE`` → 保留 Manifest 声明的类别（``A`` 为随包提供确定性固件；
#       若声明为 ``B`` 则如实为 ``B``）。
#     * ``NONE`` → ``C``。
#     """
#     if path is RollbackPath.NONE:
#         return "C"
#     if path in (RollbackPath.BACKUP_BANK, RollbackPath.DUMPED_IMAGE):
#         return "B"
#     if manifest is not None and manifest.rollback.supported:
#         declared = manifest.rollback.rollback_class.value
#         return declared if declared != "C" else "B"
#     return "B"


#: 引擎的 lspci 只读兜底写进 ``Device.adapter`` 的名字。它**不是一个 Adapter**：
#: ``ADAPTER_REGISTRY`` 里查不到，能力恒为"只读发现"。
#: 判据的**唯一归属地**是 ``adapters.registry.has_flashing_adapter`` ——
#: planner / matcher / 执行期都该问它，别再各写一份。
PCI_FALLBACK_ADAPTER: Final[str] = "PciFallback"


def _member_sort_key(device: Device) -> tuple[int, str]:
    """``card_members`` 的排列顺序：按逻辑索引升序，其次 ``device_id``。

    顺序必须稳定 —— 同一份发现结果两次生成的 ``plan.yaml`` 要能逐字节 diff。
    """
    number = controller_number(device)
    return (number if number is not None else _NO_INDEX_SORT, device.device_id or "")


def _alias_of(device: Device) -> str | None:
    """逻辑索引快照 —— 与 :meth:`UpgradePlanner._entry` 同一口径。

    ``metadata.logical_index`` 优先（发现引擎写入的展示别名），其次
    ``controller_index_raw``。两者都取不到时给 ``None``：执行期会重新解析索引，
    计划里缺这一项不影响正确性（``CardMember`` 允许为空）。
    """
    raw = device.metadata.get("logical_index") or device.controller_index_raw
    return str(raw).strip() if raw else None


def _worst_risk(levels: Sequence[RiskLevel]) -> RiskLevel:
    """取最坏的风险等级（``low`` < ``medium`` < ``high``）。

    认不出的取值按 ``medium`` 计（与 :meth:`UpgradePlanner.compute_risk_level`
    对"未知"的处理一致：不乐观，也不无差别拉满）。
    """
    return max(levels, key=lambda level: _RISK_SEVERITY.get(level.value, 1))


def _component_unsupported(device: Device, manifest: FirmwareManifest) -> bool:
    """所选组件在本设备的 Adapter 里**没有可用的刷写命令**（组件化升级，2026-10-15）。

    判据是 Adapter 的 :attr:`~firmware_manager.adapters.base.DeviceAdapter.SUPPORTED_COMPONENTS`
    —— "这一类卡有没有实现该组件的刷写命令"，与"仓库里有没有该组件的包"是两件事：
    后者由 Matcher / :func:`~firmware_manager.product_scope.manifest_of_product` 负责
    （没有包是 ZERO 命中 → ``NO_FIRMWARE_MATCH``）。

    为什么在**计划期**判：现场刷不了的那一刻，固件已上传、设备锁已拿到、设备正处在
    刷写窗口里。计划期给出 ``COMPONENT_COMMAND_MISSING`` 才是可处置的。
    """
    component = getattr(manifest, "component", Component.FIRMWARE)
    if component is Component.FIRMWARE:
        return False
    try:
        from ...adapters.registry import get_adapter

        adapter_cls = get_adapter(device.adapter)
    except Exception:
        return True
    supported = getattr(adapter_cls, "SUPPORTED_COMPONENTS", (Component.FIRMWARE,))
    return component not in supported


def _has_flashing_adapter(device: Device) -> bool:
    """这台设备背后有没有**真能刷写**的 Adapter（§11.1）。

    委托给 :func:`firmware_manager.adapters.registry.has_flashing_adapter`：
    判据（"名字能在 ``ADAPTER_REGISTRY`` 里查到"，而不是"名字非空"）只该有一份。
    读它的 docstring 看 ``PciFallback`` 是怎么把一个"只读条目"变成一条
    注定失败的 ``UPGRADE`` 的。
    """
    from ...adapters.registry import has_flashing_adapter

    return has_flashing_adapter(device)


def _manifest_serves_device(manifest: FirmwareManifest, device: Device) -> bool:
    """这份 Manifest 能不能服务**这台设备**（用户点名路径上的身份闸门）。

    委托给 :meth:`Matcher.manifest_matches_device` —— 那是"要不要把这份固件送到这台
    机器"的判据，分发范围（``distribute.plan_host_scope``）用的就是它。
    **计划期必须问同一个问题**，否则会出现"计划说 1 台待刷、传送却说没有任何主机有
    这款卡"（2026-09-28 现场：选 9560-16i、机上实际是 9560-8i，两款共用 PCI ID
    ``1000:10e2``，靠型号才能分家）。

    只认**确定冲突**（设备类型不符 / PCI 全是别的卡 / 型号对不上）；任何一项读不到
    都只让判据退化、不让它判否 —— 与 :meth:`Matcher.match` 的 fail-closed 不同：
    这里拦的是"点了名但点错了型号"，不是"该刷哪一份"。
    """
    from ..matcher.matcher import Matcher

    return Matcher.manifest_matches_device(manifest, device)


# def _adapter_supports_dump(device: Device) -> bool:
#     """设备所属 Adapter 是否支持 ``dump_firmware``（决定 ``DUMPED_IMAGE`` 是否可用）。

#     plan 阶段无连接可问实例能力，故用**类级**判据：Adapter 是否覆写了基类的
#     ``dump_firmware`` 抽象方法。覆写即"有实现" —— 基类版本恒为
#     ``raise NotImplementedError``，未覆写者调用必抛异常。

#     **必须先确保 adapters 包已导入**：Adapter 通过 ``@register_adapter`` 装饰器
#     在模块导入时注册；若只 ``import registry`` 而不导入 ``adapters`` 包，
#     注册表里只有 MockAdapter，真实 Adapter 会被漏判为"不支持转储"，
#     进而让本可回滚的设备在 plan 中被错误标记为无固件（§10.3 固件覆盖率虚低）。
#     """
#     if not device.adapter:
#         return False
#     from ...adapters import registry as registry_module
#     from ...adapters.base import DeviceAdapter

#     registry_module.ensure_adapters_loaded()
#     adapter_cls = registry_module.ADAPTER_REGISTRY.get(str(device.adapter))
#     if adapter_cls is None:
#         return False
# **要比基类的默认实现，不能用 ``vars(cls)``**：后者只看本类自己的 ``__dict__``，
# 于是"继承来的实现"会被当成没有。Linkdata 的 HBA / Switch 就是
# ``LinkdataRAIDAdapter`` 的子类，``dump_firmware`` 是继承来的 ——
# 用 ``vars`` 判会把它们误判成"不支持转储"，让这些卡的计划里多出一条
# 凭空的 ``ROLLBACK_NO_ARTIFACT`` 预检软阻断（真机上表现为"选了它、④ 被挡"）。
#     own = getattr(adapter_cls, "dump_firmware", None)
#     base = getattr(DeviceAdapter, "dump_firmware", None)
#     return own is not None and own is not base


def _major_gap(current: str, target: str) -> int:
    left = _first_int(current)
    right = _first_int(target)
    if left is None or right is None:
        return 0
    return abs(right - left)


def _first_int(version: str) -> int | None:
    """取版本串首个整数段（主版本号）。"""
    import re

    match = re.match(r"^\D*(\d+)", (version or "").strip())
    if not match:
        return None
    try:
        return int(match.group(1))
    except ValueError:  # pragma: no cover
        return None


def _generator_version() -> str:
    """生成器标识中的版本号（取自包版本，缺失时用 fixed 串）。"""
    try:
        from ... import __version__ as version  # type: ignore[attr-defined]

        return str(version)
    except Exception:
        return "1.1"
