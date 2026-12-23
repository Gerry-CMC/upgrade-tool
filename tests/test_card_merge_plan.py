"""计划期"同卡多控制器合并"单测（``UpgradePlanner.merge_same_card_entries``，§11.3）。

锚定 2026-09-30 现场：srv-003 上一张 Linkdata 2230-18i 的两个控制器
（``0000:81:00.0`` / ``0000:81:00.1``）被排成两条 UPGRADE，c1 先刷完整卡生效，
c0 执行前被判 ``STALE_PLAN``。合并后只应剩一条条目，且执行期会校验整卡。
"""

from __future__ import annotations

import pytest

from firmware_manager.constants import (
    ControllerMode,
    DeviceType,
    ErrorCode,
    HealthStatus,
    PlanAction,
    RiskLevel,
)
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.plan import CardMember, UpgradePlanEntry

pytestmark = pytest.mark.failure_scenario

_TARGET = "2.10.0.6"
_FW_ID = "linkdata-2230-18i-2.10.0.6"


@pytest.fixture
def planner(settings_path):
    from firmware_manager.config import load_settings
    from firmware_manager.core.planner.planner import UpgradePlanner

    return UpgradePlanner(settings=load_settings(settings_path), firmware_repo_hash="0" * 64)


def _device(
    *,
    device_id: str,
    pci_address: str,
    index: str,
    host_id: str = "srv-003",
    serial: str = "P020100300000142",
    version: str = "2.10.0.7",
) -> Device:
    return Device(
        device_id=device_id,
        host_id=host_id,
        device_type=DeviceType.RAID,
        vendor="linkdata",
        model="2230-18i",
        serial=serial,
        pci_address=pci_address,
        pci_vendor_id="1ff2",
        pci_device_id="20a2",
        controller_mode=ControllerMode.RAID,
        controller_index_raw=index,
        firmware_version=version,
        adapter="LinkdataRAIDAdapter",
        health=HealthStatus.OPTIMAL,
    )


def _entry(
    device: Device,
    *,
    action: PlanAction = PlanAction.UPGRADE,
    order_hint: int = 200,
    risk: RiskLevel = RiskLevel.HIGH,
    reboot: bool = False,
) -> UpgradePlanEntry:
    payload: dict[str, object] = {
        "host_id": device.host_id,
        "device_id": device.device_id,
        "pci_address": device.pci_address,
        "serial": device.serial,
        "controller_alias": device.controller_index_raw,
        "controller_mode": device.controller_mode,
        "current_version": device.firmware_version or "unknown",
        "target_version": _TARGET,
        "action": action,
        "risk_level": risk,
        "order_hint": order_hint,
        "reboot_after_upgrade": reboot,
    }
    if action is PlanAction.UPGRADE:
        payload["firmware_id"] = _FW_ID
        payload["firmware_sha256"] = "a" * 64
    else:
        payload["reason"] = ErrorCode.UNSUPPORTED_DEVICE
    return UpgradePlanEntry(**payload)


def _srv003_pair() -> tuple[Device, Device]:
    """现场那张卡：c0 是启动盘（order_hint 900）、c1 排在前面（200）。"""
    c0 = _device(device_id="d-0000_81_00_0", pci_address="0000:81:00.0", index="c0")
    c1 = _device(
        device_id="d-0000_81_00_1-P020100300000142",
        pci_address="0000:81:00.1",
        index="c1",
    )
    return c0, c1


def test_two_controllers_of_one_card_merge_into_one_entry(planner) -> None:
    """现场复现：两条 UPGRADE 合并成一条，成员、顺序、聚合口径全部正确。"""
    c0, c1 = _srv003_pair()
    entries = [
        _entry(c1, order_hint=200, risk=RiskLevel.MEDIUM),
        _entry(c0, order_hint=900, risk=RiskLevel.HIGH),
    ]
    merged = planner.merge_same_card_entries(entries, [c0, c1])

    assert len(merged) == 1
    only = merged[0]
    # 主控制器 = pick_primary = 逻辑索引最小的 c0
    assert only.device_id == "d-0000_81_00_0"
    # 成员按索引升序登记，且含自身
    assert [member.controller_alias for member in only.card_members] == ["c0", "c1"]
    assert [member.device_id for member in only.card_members] == [
        "d-0000_81_00_0",
        "d-0000_81_00_1-P020100300000142",
    ]
    # 聚合口径取最保守：启动盘权重 900 保留、风险取 high
    assert only.order_hint == 900
    assert only.risk_level is RiskLevel.HIGH
    # 执行期校验集合 = 整卡两个控制器
    assert len(only.verified_members()) == 2


def test_distinct_cards_are_not_merged(planner) -> None:
    """不同 Bus/Device 且序列号不同 → 两张卡，各自成条。"""
    c0, _ = _srv003_pair()
    other = _device(
        device_id="d-0000_41_00_0-S123178261000005",
        pci_address="0000:41:00.0",
        index="c0",
        serial="S123178261000005",
    )
    entries = [_entry(c0), _entry(other)]
    merged = planner.merge_same_card_entries(entries, [c0, other])

    assert len(merged) == 2
    assert all(entry.card_members == () for entry in merged)


def test_single_controller_card_is_untouched(planner) -> None:
    """单控制器卡（本次的 41:00.0）不该被塞进任何成员列表。"""
    lone = _device(
        device_id="d-0000_41_00_0-S123178261000005",
        pci_address="0000:41:00.0",
        index="c0",
        serial="S123178261000005",
    )
    entries = [_entry(lone)]
    merged = planner.merge_same_card_entries(entries, [lone])

    assert len(merged) == 1
    assert merged[0].card_members == ()
    # 未归组时执行期仍校验"自己"，行为与合并前一致
    assert [member.device_id for member in merged[0].verified_members()] == [lone.device_id]


def test_non_upgrade_sibling_does_not_trigger_merge(planner) -> None:
    """同卡只有一个 UPGRADE、另一个 UNSUPPORTED → 不合并，UNSUPPORTED 结论必须保留。

    把不可刷的兄弟并进来会让"这台为什么没排进刷写"的结论凭空消失（§11.2）。
    """
    c0, c1 = _srv003_pair()
    entries = [_entry(c0), _entry(c1, action=PlanAction.UNSUPPORTED)]
    merged = planner.merge_same_card_entries(entries, [c0, c1])

    assert len(merged) == 2
    assert {entry.action for entry in merged} == {PlanAction.UPGRADE, PlanAction.UNSUPPORTED}
    assert all(entry.card_members == () for entry in merged)


def test_merge_keeps_relative_order_of_entries(planner) -> None:
    """合并后条目顺序不变：主条目承接原位置，被吞掉的条目不留空位。"""
    c0, c1 = _srv003_pair()
    other = _device(
        device_id="d-0000_41_00_0-S123178261000005",
        pci_address="0000:41:00.0",
        index="c0",
        serial="S123178261000005",
    )
    entries = [_entry(c1), _entry(other), _entry(c0)]
    merged = planner.merge_same_card_entries(entries, [c0, c1, other])

    assert [entry.device_id for entry in merged] == [
        "d-0000_81_00_0",
        "d-0000_41_00_0-S123178261000005",
    ]


def test_summary_counts_devices_not_entries(planner) -> None:
    """覆盖率必须按**设备数**统计 —— 否则合并会让 devices_total 凭空少算。"""
    c0, c1 = _srv003_pair()
    entries = [_entry(c1), _entry(c0)]
    merged = planner.merge_same_card_entries(entries, [c0, c1])
    document = planner.build_document(
        entries=merged,
        snapshot_hash="0" * 64,
        scope_hosts=("srv-003",),
    )

    assert len(document.plans) == 1  # 一条条目……
    assert document.summary.devices_total == 2  # ……但仍是两台设备
    assert document.summary.upgrade_planned == 2
    assert document.summary.matched == 2
    assert document.summary.match_ratio == 1.0


def test_reboot_flag_is_not_swallowed(planner) -> None:
    """成员里任一要求重启，合并后就必须仍是"要重启"。"""
    c0, c1 = _srv003_pair()
    entries = [_entry(c0, reboot=False), _entry(c1, reboot=True)]
    merged = planner.merge_same_card_entries(entries, [c0, c1])

    assert merged[0].reboot_after_upgrade is True


def test_merge_is_idempotent(planner) -> None:
    """再跑一次合并不能改变结果（GUI 可能在多处调用）。"""
    c0, c1 = _srv003_pair()
    once = planner.merge_same_card_entries([_entry(c1), _entry(c0)], [c0, c1])
    twice = planner.merge_same_card_entries(once, [c0, c1])

    assert [entry.model_dump() for entry in twice] == [entry.model_dump() for entry in once]


def test_legacy_plan_without_card_members_still_loads() -> None:
    """老 plan.yaml（无 ``card_members`` 字段）必须照常加载 —— 向后兼容。"""
    payload = {
        "host_id": "srv-003",
        "device_id": "d-0000_81_00_0",
        "pci_address": "0000:81:00.0",
        "controller_alias": "c0",
        "current_version": "2.10.0.6",
        "target_version": "2.10.0.6",
        "firmware_id": _FW_ID,
        "firmware_sha256": "a" * 64,
        "action": "UPGRADE",
    }
    entry = UpgradePlanEntry(**payload)

    assert entry.card_members == ()
    assert [member.device_id for member in entry.verified_members()] == ["d-0000_81_00_0"]


# ======================================================================
# Task 装配与落库
# ======================================================================
def _job_and_devices(ctx, host):
    """建好外键行（host / devices / job），返回 (job, [c0, c1])。"""
    from datetime import datetime, timezone

    from firmware_manager.core.models.job import UpgradeJob

    ctx.repo.upsert_host(host)
    devices = [
        _device(
            device_id="d-0000_81_00_0", pci_address="0000:81:00.0", index="c0", host_id=host.id
        ),
        _device(
            device_id="d-0000_81_00_1-P020100300000142",
            pci_address="0000:81:00.1",
            index="c1",
            host_id=host.id,
        ),
    ]
    ctx.repo.upsert_devices(devices)
    job = UpgradeJob(
        job_id="JOB-20260930T014344-GERRY-PC-001",
        name="card-members",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=(host.id,),
    )
    ctx.repo.save_job(job)
    return job, devices


def test_task_card_members_survive_database_roundtrip(ctx, host) -> None:
    """同卡成员必须能落库再读回 —— 断点恢复靠它重建"整卡校验"集合。"""
    from firmware_manager.core.models.task import UpgradeTask

    job, _ = _job_and_devices(ctx, host)
    task = UpgradeTask(
        task_id="TASK-001",
        job_id=job.job_id,
        host_id=host.id,
        device_id="d-0000_81_00_0",
        card_members=(
            CardMember(
                device_id="d-0000_81_00_0",
                pci_address="0000:81:00.0",
                controller_alias="c0",
                current_version="2.10.0.7",
            ),
            CardMember(
                device_id="d-0000_81_00_1-P020100300000142",
                pci_address="0000:81:00.1",
                controller_alias="c1",
                current_version="2.10.0.7",
            ),
        ),
    )
    ctx.repo.save_task(task)

    back = ctx.repo.get_task_by_device(job.job_id, "d-0000_81_00_0")
    assert back is not None
    assert [member.device_id for member in back.card_members] == [
        "d-0000_81_00_0",
        "d-0000_81_00_1-P020100300000142",
    ]
    assert [member.controller_alias for member in back.card_members] == ["c0", "c1"]


def test_task_without_card_members_roundtrips_as_empty(ctx, host) -> None:
    """单控制器卡落库后读回仍是空元组（NULL 列 → 空元组，不报错）。"""
    from firmware_manager.core.models.task import UpgradeTask

    job, _ = _job_and_devices(ctx, host)
    ctx.repo.save_task(
        UpgradeTask(
            task_id="TASK-001",
            job_id=job.job_id,
            host_id=host.id,
            device_id="d-0000_81_00_0",
        )
    )

    back = ctx.repo.get_task_by_device(job.job_id, "d-0000_81_00_0")
    assert back is not None
    assert back.card_members == ()


def test_card_boot_state_takes_the_worst_member() -> None:
    """整卡启动盘状态取最坏：卡上有一个控制器承载启动盘，整张卡就按启动盘对待。

    取乐观值会让 §16.2 的"先刷非启动盘"在这张卡上失效，并低估重启风险。
    """
    from firmware_manager.cli.builders import card_boot_state

    c0 = _device(device_id="d-0000_81_00_0", pci_address="0000:81:00.0", index="c0")
    c1 = _device(device_id="d-0000_81_00_1", pci_address="0000:81:00.1", index="c1")
    c0 = c0.model_copy(update={"is_boot_device": "yes"})
    c1 = c1.model_copy(update={"is_boot_device": "no"})
    entry = _entry(c0).model_copy(
        update={
            "card_members": (
                CardMember(
                    device_id=c0.device_id or "", pci_address=c0.pci_address, controller_alias="c0"
                ),
                CardMember(
                    device_id=c1.device_id or "", pci_address=c1.pci_address, controller_alias="c1"
                ),
            )
        }
    )
    by_device = {c0.device_id or "": c0, c1.device_id or "": c1}

    assert card_boot_state(entry, by_device) == "yes"
    # 成员都查不到时保守给 unknown（不乐观地当成 no）
    assert card_boot_state(entry, {}) == "unknown"
