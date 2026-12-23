"""机器级重启裁决 —— **本机只要有一张卡选了「不重启」，整台机器都不重启**。

用户口径（2026-10-09）：

> 当一台机器上有多张不同类型的卡时，其中一张卡选择不重启，那么该机器就不重启，
> 即使其它类型的卡选择了重启，只要有选择不重启的，则该机器不重启。

**为什么必须是机器级**：重启是**主机级副作用** —— 一次 ``shutdown -r`` 断掉整机，
机器不可能"只为 RAID 重启、不影响同机的 NIC"。而「机器是否重启」在 GUI 第 2 步是
**逐产品**选的（同一台机器上插了 NIC + RAID 时，两行可以选不同的值），于是
"同一台机器上两条相反的选择"必然要有一个裁决规则。

**裁决方向只有一个：不重启。** 理由与 :func:`card_group.group_by_physical_card`
的 fail-safe 同源 —— 选「不重启」通常出于两种原因：这张卡自己不需要重启就能生效，
或者操作员**不愿打断这台机器**。后者是一个"不要动它"的意图，任何"反正另一张卡要重启"
的推断都会把它推翻；而选「是」被降级成「否」的代价只是"固件刷了但没激活"
（**可见**：升级后版本校验会如实报未达目标），反过来则是**不可见**的越权重启。

**只统计会执行的条目**（``action is PlanAction.UPGRADE``）：SKIP / BLOCK / NO_MATCH
的条目根本不进执行、不产生 Task，让它们参与投票会让"某张卡被 SKIP 掉"
静默改掉整机的重启行为。

**``reboot_after_upgrade`` 为 ``None`` 也算"不重启"**：``None`` = 老计划 / CLI 未盖章，
既有口径就是按 ``False`` 执行（``build_tasks_from_plan`` 的 ``bool(None)``），
此处保持一致 —— 否则"老计划 + 新计划混编"会凭空多出一次重启。
"""

from __future__ import annotations

from collections.abc import Iterable

from ...constants import PlanAction
from ..models.plan import UpgradePlanEntry

__all__ = [
    "apply_host_reboot_policy",
    "host_ac_power_cycle_hosts",
    "host_power_cycle_hosts",
    "host_reboot_vetoes",
    "reboot_choice_after_policy",
]


def host_power_cycle_hosts(entries: Iterable[UpgradePlanEntry]) -> set[str]:
    """``{host_id}`` —— 本机**有任意一张卡**声明"必须断电冷启动"。

    与 :func:`host_reboot_vetoes` 相反，这里是**取并集**：冷启动是比普通重启更狠的
    重置，能覆盖普通重启的激活效果，所以同机只要有一张卡需要它，整机就按冷启动走
    （"避免为不同卡重启两次机器"与"别把需要冷启动的卡只重启一次"两者取后者）。
    只统计会执行的条目（``action is PlanAction.UPGRADE``），理由同模块 docstring。
    """
    return {
        entry.host_id
        for entry in entries
        if entry.action is PlanAction.UPGRADE and entry.power_cycle_after_upgrade
    }


def host_ac_power_cycle_hosts(entries: Iterable[UpgradePlanEntry]) -> set[str]:
    """``{host_id}`` —— 本机**有任意一张卡**声明"必须 AC 完全掉电"（2026-10-23）。

    与 :func:`host_power_cycle_hosts` 同为**取并集**：AC 完全掉电（现场拔电）是最强的
    一档重置，同机只要有一张卡需要它，整机就按 AC 走 —— 机器不可能"只为其中一张
    卡拔一次电"。只统计会执行的条目（``action is PlanAction.UPGRADE``），理由同模块
    docstring。
    """
    return {
        entry.host_id
        for entry in entries
        if entry.action is PlanAction.UPGRADE and entry.ac_power_cycle_after_upgrade
    }


def host_reboot_vetoes(entries: Iterable[UpgradePlanEntry]) -> dict[str, list[str]]:
    """``{host_id: [选择「不重启」的设备 device_id …]}`` —— 只为"说清楚为什么"。

    只统计 ``action is UPGRADE`` 的条目（见模块 docstring 末两段）。
    """
    vetoes: dict[str, list[str]] = {}
    for entry in entries:
        if entry.action is not PlanAction.UPGRADE:
            continue
        if entry.reboot_after_upgrade:
            continue
        vetoes.setdefault(entry.host_id, []).append(entry.device_id)
    return vetoes


def apply_host_reboot_policy(
    entries: Iterable[UpgradePlanEntry],
) -> list[UpgradePlanEntry]:
    """把机器级裁决盖回条目：被否决的主机，其**全部** UPGRADE 条目的重启标志清零。

    没被否决的条目**原样返回**（不 ``model_copy``）：调用方可能是"逐条比对
    有没有变"的场景，无谓的对象复制会掩盖真正的差异。
    """
    materialized = list(entries)
    vetoes = host_reboot_vetoes(materialized)
    cold_boot = host_power_cycle_hosts(materialized)
    ac_cold_boot = host_ac_power_cycle_hosts(materialized)
    if not vetoes and not cold_boot and not ac_cold_boot:
        return materialized
    result: list[UpgradePlanEntry] = []
    for entry in materialized:
        if entry.action is not PlanAction.UPGRADE:
            result.append(entry)
            continue
        updates: dict[str, object] = {}
        # 已经是「不重启」的不必再造一个对象（``None`` 也在这一支里：它的执行语义
        # 已经是"不重启"，把它写成 ``False`` 只是换个写法、不改变行为）。
        if entry.host_id in vetoes and entry.reboot_after_upgrade:
            updates["reboot_after_upgrade"] = False
        # 冷启动要求**盖到本机每一条**：执行期由单个 Task 的 Runner 读它，
        # 而"重启一次"是主机级动作 —— 不盖全，读到的值就取决于先跑到哪条 Task。
        if entry.host_id in cold_boot and not entry.power_cycle_after_upgrade:
            updates["power_cycle_after_upgrade"] = True
        # AC 完全掉电要求同样**盖到本机每一条**，且是**最强**的一档：它把自动下发
        # 标志清成 False —— 平台对 AC 不下发任何命令，留着 True 会让
        # _check_cold_boot_channel 去探一条根本用不到的通道并凭空硬阻断。
        # 无条件写 False（上一条可能刚把它置 True）。
        if entry.host_id in ac_cold_boot:
            if not entry.ac_power_cycle_after_upgrade:
                updates["ac_power_cycle_after_upgrade"] = True
            updates["power_cycle_after_upgrade"] = False
        result.append(entry.model_copy(update=updates) if updates else entry)
    return result


def reboot_choice_after_policy(entries: Iterable[UpgradePlanEntry], host_id: str) -> bool:
    """按本规则算出的"这台机器最终会不会重启"（供 UI / 提示使用，不写回条目）。"""
    materialized = list(entries)
    if host_id in host_reboot_vetoes(materialized):
        return False
    return any(
        entry.action is PlanAction.UPGRADE
        and entry.host_id == host_id
        and bool(entry.reboot_after_upgrade)
        for entry in materialized
    )
