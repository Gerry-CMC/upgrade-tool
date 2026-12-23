"""机器级重启裁决 —— **本机只要有一张卡选了「不重启」，整台机器都不重启**。

用户口径（2026-10-09）：

> 当一台机器上有多张不同类型的卡时，其中一张卡选择不重启，那么该机器就不重启，
> 即使其它类型的卡选择了重启，只要有选择不重启的，则该机器不重启。

**为什么是机器级**：重启是主机级副作用（一次 ``shutdown -r`` 断掉整机），机器不可能
"只为 RAID 重启、不影响同机 NIC"；而「机器是否重启」在 GUI 第 2 步是**逐产品**选的，
同一台机器上插了 NIC + RAID 时两行可以选相反的值。

**裁决方向只有一个：不重启**（选「不重启」意味着"不要打断这台机器"，
任何"反正另一张卡要重启"的推断都会推翻它）。

本文件钉三层，缺一层都会让规则形同虚设：

1. **纯函数**：:func:`~firmware_manager.core.planner.reboot_policy.apply_host_reboot_policy`
   的裁决与"不误伤"（全「是」的机器必须照旧重启）；
2. **计划层**：``UpgradePlanner.build_document`` 落盘的计划与 ``summary`` 必须已经是
   裁决后的口径（否则用户看到的计划说"要重启"、执行却不动）；
3. **执行层**：``build_tasks_from_plan`` 对**本规则落地之前生成的 / 手工编辑的**计划
   文件必须**再判一次**（那些条目上仍留着"同机另一张卡要重启"）。
"""

from __future__ import annotations

import pytest

from firmware_manager.constants import PlanAction
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.plan import UpgradePlanEntry
from firmware_manager.core.planner.reboot_policy import (
    apply_host_reboot_policy,
    host_reboot_vetoes,
    reboot_choice_after_policy,
)
from tests.conftest import make_device
from tests.test_force_passthrough import (
    _REPO_HASH,
    _context,
    _host,
    _manifest,
)

pytestmark = pytest.mark.failure_scenario


def _entry(host_id: str, device_id: str, *, reboot: bool | None, action=PlanAction.UPGRADE):
    return UpgradePlanEntry(
        host_id=host_id,
        device_id=device_id,
        current_version="1.0.0",
        target_version="1.1.0",
        # ``action=UPGRADE`` 必须锁定固件包与哈希（§11.3 的模型校验器）。
        firmware_id="fw-1.1.0",
        firmware_sha256="a" * 64,
        action=action,
        reboot_after_upgrade=reboot,
    )


def _cold_entry(host_id: str, device_id: str, *, cold: bool, reboot: bool | None = True):
    return _entry(host_id, device_id, reboot=reboot).model_copy(
        update={"power_cycle_after_upgrade": cold}
    )


# ---------------------------------------------------------------------- #
# 1. 纯函数：裁决本身
# ---------------------------------------------------------------------- #
def test_one_no_reboot_card_suppresses_the_whole_host() -> None:
    """同机一「是」一「否」→ **两条都变「否」**（用户口径的直译）。"""
    entries = [
        _entry("srv-005", "d-nic", reboot=True),
        _entry("srv-005", "d-raid", reboot=False),
    ]
    result = apply_host_reboot_policy(entries)
    assert [item.reboot_after_upgrade for item in result] == [False, False], (
        "本机有一张卡选了「不重启」，整机都不该重启"
    )


def test_all_yes_still_reboots() -> None:
    """全「是」→ 原样返回（**不得误伤**：这条不成立的话，规则会把所有重启都吃掉）。"""
    entries = [
        _entry("srv-005", "d-nic", reboot=True),
        _entry("srv-005", "d-raid", reboot=True),
    ]
    result = apply_host_reboot_policy(entries)
    assert [item.reboot_after_upgrade for item in result] == [True, True]
    assert result == entries


def test_cold_boot_requirement_spreads_to_the_whole_host() -> None:
    """同机有一张卡要「断电冷启动」→ **整机每一条**都盖上这个标记。

    执行期是**单个 Task 的 Runner** 在读它（重启只做一次，是主机级动作），不盖全的话
    读到的值就取决于"先跑到哪条 Task" —— 那正是"同一台机器上两张卡行为不一致"的来源。
    """
    entries = [
        _cold_entry("srv-005", "d-nic", cold=True),
        _cold_entry("srv-005", "d-raid", cold=False),
    ]
    result = apply_host_reboot_policy(entries)
    assert [item.power_cycle_after_upgrade for item in result] == [True, True]


def test_cold_boot_does_not_leak_to_another_host() -> None:
    entries = [
        _cold_entry("srv-005", "d-nic", cold=True),
        _cold_entry("srv-006", "d-raid", cold=False),
    ]
    result = apply_host_reboot_policy(entries)
    assert [item.power_cycle_after_upgrade for item in result] == [True, False]


def test_cold_boot_ignores_entries_that_will_not_run() -> None:
    """SKIP / BLOCK 的条目根本不进执行 —— 让它们参与投票会凭空给整机加一次冷启动。"""
    skipped = _entry("srv-005", "d-raid", reboot=True, action=PlanAction.SKIP).model_copy(
        update={"power_cycle_after_upgrade": True}
    )
    result = apply_host_reboot_policy([_cold_entry("srv-005", "d-nic", cold=False), skipped])
    assert [item.power_cycle_after_upgrade for item in result] == [False, True]


def test_hosts_are_independent() -> None:
    """被否决的机器不影响别的机器：srv-a 全「是」照旧重启，srv-b 有一张「否」→ 整机不重启。"""
    entries = [
        _entry("srv-a", "d-1", reboot=True),
        _entry("srv-b", "d-2", reboot=True),
        _entry("srv-b", "d-3", reboot=False),
    ]
    result = apply_host_reboot_policy(entries)
    flags = {(item.host_id, item.device_id): item.reboot_after_upgrade for item in result}
    assert flags[("srv-a", "d-1")] is True, "另一台机器不该被牵连"
    assert flags[("srv-b", "d-2")] is False
    assert flags[("srv-b", "d-3")] is False


def test_non_upgrade_entries_do_not_vote() -> None:
    """``action != UPGRADE`` 的条目不投票 —— 否则"某张卡被 SKIP 掉"会静默改掉整机行为。"""
    entries = [
        _entry("srv-005", "d-nic", reboot=True),
        _entry("srv-005", "d-skip", reboot=False, action=PlanAction.SKIP),
    ]
    result = apply_host_reboot_policy(entries)
    assert result[0].reboot_after_upgrade is True, "SKIP 的条目不该否决本机的重启"
    assert result[1].reboot_after_upgrade is False  # 未参与裁决，原样保留


def test_missing_stamp_counts_as_no_reboot() -> None:
    """``None``（老计划 / CLI 未盖章）与 ``False`` 同义 —— 既有口径就是 ``bool(None) == False``。

    裁决只把"写了「是」"的条目改成 ``False``；``None`` **原样保留**（它是一个独立的
    审计状态"计划没盖章"，执行语义已经是"不重启"，不必改写成另一个取值）。
    """
    entries = [
        _entry("srv-005", "d-nic", reboot=True),
        _entry("srv-005", "d-raid", reboot=None),
    ]
    result = apply_host_reboot_policy(entries)
    assert result[0].reboot_after_upgrade is False, "写了「是」的那条必须被改写成「否」"
    assert result[1].reboot_after_upgrade is None, "未盖章的条目原样保留"
    assert all(not item.reboot_after_upgrade for item in result), "两条的执行语义都是「不重启」"
    assert host_reboot_vetoes(entries) == {"srv-005": ["d-raid"]}


def test_entries_without_a_veto_are_returned_as_is() -> None:
    """无否决时**不复制对象**（调用方靠"有没有变"比对差异，无谓复制会掩盖真实差异）。"""
    entries = [
        _entry("srv-a", "d-1", reboot=True),
        _entry("srv-a", "d-2", reboot=True),
    ]
    result = apply_host_reboot_policy(entries)
    assert result == entries
    assert all(new is old for new, old in zip(result, entries, strict=True)), (
        "没被改的条目应原样返回"
    )


def test_only_the_vetoed_hosts_true_entries_are_copied() -> None:
    """只有"被否决主机上原本写了「是」"的条目被改写，其余条目保持**同一个对象**。"""
    keep = _entry("srv-a", "d-1", reboot=True)
    drop = _entry("srv-b", "d-2", reboot=True)
    already = _entry("srv-b", "d-3", reboot=False)
    result = apply_host_reboot_policy([keep, drop, already])
    assert result[0] is keep, "没被否决的主机不该被复制"
    assert result[1] is not drop
    assert result[1].reboot_after_upgrade is False
    assert result[2] is already, "本来就是「否」的条目不必再复制一份"


def test_reboot_choice_after_policy_reports_the_effective_decision() -> None:
    """``reboot_choice_after_policy`` 给出"这台机器最终会不会重启"（不写回条目）。"""
    entries = [
        _entry("srv-a", "d-1", reboot=True),
        _entry("srv-b", "d-2", reboot=True),
        _entry("srv-b", "d-3", reboot=False),
        _entry("srv-c", "d-4", reboot=False),
    ]
    assert reboot_choice_after_policy(entries, "srv-a") is True
    assert reboot_choice_after_policy(entries, "srv-b") is False
    assert reboot_choice_after_policy(entries, "srv-c") is False
    assert reboot_choice_after_policy(entries, "srv-unknown") is False


# ---------------------------------------------------------------------- #
# 2. 计划层：落盘的 plan 与 summary 必须已经是裁决后的口径
# ---------------------------------------------------------------------- #
def _document(ctx, host, devices, *, reboot_flags: list[bool | None]):
    """两台设备一条主机、逐条指定重启选择的计划文档。"""
    from firmware_manager.core.planner.planner import UpgradePlanner

    planner = UpgradePlanner(settings=ctx.settings, firmware_repo_hash=_REPO_HASH)
    entries = [
        planner.build_selected_entry(
            host=host, device=device, manifest=_manifest(), rollback_target=None
        ).model_copy(update={"reboot_after_upgrade": flag})
        for device, flag in zip(devices, reboot_flags, strict=True)
    ]
    return planner.build_document(
        entries=entries,
        snapshot_hash=planner.snapshot_hash(devices),
        scope_include=(f"host={host.id}",),
        scope_exclude=(),
        scope_hosts=(host.id,),
    )


def _two_devices(host) -> list[Device]:
    return [
        make_device(device_id="d-0000_27_00_0", host_id=host.id, pci_address="0000:27:00.0"),
        make_device(device_id="d-0000_38_00_0", host_id=host.id, pci_address="0000:38:00.0"),
    ]


def test_build_document_applies_the_policy_and_summary_follows(tmp_path) -> None:
    """计划文件与 ``summary.reboot_after_upgrade`` 都必须是裁决后的口径。"""
    ctx = _context(tmp_path)
    host = _host()
    devices = _two_devices(host)

    document = _document(ctx, host, devices, reboot_flags=[True, False])

    assert [item.reboot_after_upgrade for item in document.plans] == [False, False], (
        "计划条目上必须已经是「整机不重启」的口径"
    )
    assert document.summary.reboot_after_upgrade == 0, (
        "summary 也要跟着走，否则 CLI/GUI 会说「要重启」而执行不动"
    )


def test_build_document_keeps_reboot_when_every_card_says_yes(tmp_path) -> None:
    """全「是」时 summary 照旧计数（正向护栏：规则不能把重启全吃掉）。"""
    ctx = _context(tmp_path)
    host = _host()
    devices = _two_devices(host)

    document = _document(ctx, host, devices, reboot_flags=[True, True])

    assert [item.reboot_after_upgrade for item in document.plans] == [True, True]
    assert document.summary.reboot_after_upgrade == 2


# ---------------------------------------------------------------------- #
# 3. 执行层：老计划 / 手工编辑的计划文件也必须被挡住
# ---------------------------------------------------------------------- #
def _legacy_shaped_document(ctx, host, devices, *, reboot_flags: list[bool | None]):
    """把 ``build_document`` 的裁决**还原回去**，造出"本规则落地之前生成的计划"的形状。

    现场确实存在这类文件：手工编辑过 ``plan.yaml``、或由旧版本生成 —— 条目上仍写着
    "同机另一张卡要重启"。执行期必须自己再判一次，否则这条规则等于交给"计划够新"。
    """
    document = _document(ctx, host, devices, reboot_flags=reboot_flags)
    reverted = [
        entry.model_copy(update={"reboot_after_upgrade": flag})
        for entry, flag in zip(document.plans, reboot_flags, strict=True)
    ]
    return document.model_copy(update={"plans": reverted})


def test_build_tasks_from_plan_gates_legacy_plans(tmp_path) -> None:
    """执行装配层对**未被裁决过**的计划再判一次：整机 Task 的 ``reboot_required`` 全 False。"""
    from firmware_manager.core.orchestrator import prepare_job

    ctx = _context(tmp_path)
    host = _host()
    devices = _two_devices(host)
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices(devices)

    document = _legacy_shaped_document(ctx, host, devices, reboot_flags=[True, False])
    assert [item.reboot_after_upgrade for item in document.plans] == [True, False], (
        "前置：这份文档必须是「老计划」形状（裁决前）"
    )

    plan = prepare_job(
        ctx,
        document=document,
        hosts=[host],
        devices=devices,
        operator="tester@GERRY-PC",
        name="legacy-reboot-gate",
    )

    assert [task.reboot_required for task in plan.tasks] == [False, False], (
        "老计划里「另一张卡要重启」不该让整机重启"
    )


def test_build_tasks_from_plan_still_reboots_when_every_card_says_yes(tmp_path) -> None:
    """执行装配层的正向护栏：全「是」的老计划照旧 ``reboot_required=True``。"""
    from firmware_manager.core.orchestrator import prepare_job

    ctx = _context(tmp_path)
    host = _host()
    devices = _two_devices(host)
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices(devices)

    document = _legacy_shaped_document(ctx, host, devices, reboot_flags=[True, True])
    plan = prepare_job(
        ctx,
        document=document,
        hosts=[host],
        devices=devices,
        operator="tester@GERRY-PC",
        name="legacy-reboot-keep",
    )

    assert [task.reboot_required for task in plan.tasks] == [True, True]
