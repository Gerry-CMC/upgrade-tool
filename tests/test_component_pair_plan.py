"""CPLD + 固件同升的**计划期**契约（组件化升级，2026-10-15）。

用户诉求原文: "CPLD+固件同升是否方便实现？逻辑是先升级CPLD、再升级固件，最后掉电重启"
（CPLD 需掉电重启才生效）。

本模块钉住五件事，每一件失效都会造成**静默的错刷、漏刷或只刷一半**：

1. **一条条目、两个组件**，顺序恒为 CPLD → 固件（执行顺序的唯一声明处是
   ``COMPONENT_ORDER``，规划器不另写一份）；
2. 每个组件**各自锁定自己的包**（manifest_id / image_sha256 / target_version）——
   不能出现「CPLD 组件锁着固件包」；
3. 每个组件的**现版本取各自的读数**（CPLD 读 ``cpld_version``、固件读
   ``firmware_version``）—— 拿固件版本当 CPLD 基线，会让「已刷写未激活」的判定
   永远对不上；
4. ``power_cycle_after_upgrade`` 取两个包的 **any** —— 乐观取舍等于 CPLD 白刷；
5. ``plan.yaml`` 里**没有**旧单值键（component / current_version / target_version /
   firmware_id / firmware_sha256），只有 ``components``（D2「旧字段不保留」）。
"""

from __future__ import annotations

import pytest

from firmware_manager.constants import (
    Component,
    ControllerMode,
    DeviceType,
    ErrorCode,
    HealthStatus,
    PlanAction,
    RiskLevel,
)
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.plan import ComponentPlan, UpgradePlanEntry

pytestmark = pytest.mark.failure_scenario

_FW_VERSION = "2.10.0.6"
_CPLD_VERSION = "1.0.0.5"
_FW_ID = "linkdata-2230-18i-2.10.0.6"
_CPLD_ID = "linkdata-2230-18i-cpld-1.0.0.5"
#: 旧单值键全集 —— 序列化里出现任何一个都说明 D2 被破坏。
_LEGACY_KEYS = ("component", "current_version", "target_version", "firmware_id", "firmware_sha256")


@pytest.fixture
def planner(settings_path):
    from firmware_manager.config import load_settings
    from firmware_manager.core.planner.planner import UpgradePlanner

    return UpgradePlanner(settings=load_settings(settings_path), firmware_repo_hash="0" * 64)


def _manifest(
    *,
    identifier: str,
    component: Component,
    version: str,
    activation: str | None = None,
) -> FirmwareManifest:
    """最小可用 Manifest（真实 Schema，走 pydantic 校验）。"""
    payload: dict[str, object] = {
        "manifest_version": 1,
        "id": identifier,
        "vendor": "linkdata",
        "device_type": "raid",
        "adapter": "LinkdataRAIDAdapter",
        "component": component.value,
        "identity": {
            "pci": [{"vendor": "1ff2", "device": "20a2"}],
            "controller_modes": ["RAID"],
        },
        "target_version": version,
        "version": {"field": "FW Version", "regex": r"FW Version\s+([0-9]+\.[0-9]+)"},
        "firmware": {"file": "firmware/m1.bin", "sha256": "a" * 64},
        "upgrade": {"tool": "ps3cli", "min_tool_version": "1.0"},
        "verify": {"expected_version": version},
        "rollback": {"supported": False, "rollback_class": "C"},
        "reboot_required": activation is not None and activation != "hot_apply",
    }
    if activation is not None:
        payload["activation"] = activation
    return FirmwareManifest.model_validate(payload)


def _fw_manifest(*, activation: str | None = None) -> FirmwareManifest:
    return _manifest(
        identifier=_FW_ID,
        component=Component.FIRMWARE,
        version=_FW_VERSION,
        activation=activation,
    )


def _cpld_manifest(*, activation: str | None = None) -> FirmwareManifest:
    return _manifest(
        identifier=_CPLD_ID,
        component=Component.CPLD,
        version=_CPLD_VERSION,
        activation=activation,
    )


def _device(
    *,
    device_id: str = "d-0000_81_00_0",
    pci_address: str = "0000:81:00.0",
    index: str = "c0",
    host_id: str = "srv-003",
    serial: str = "P020100300000142",
    firmware_version: str = "2.10.0.4",
    cpld_version: str | None = "1.0.0.1",
    adapter: str = "LinkdataRAIDAdapter",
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
        firmware_version=firmware_version,
        cpld_version=cpld_version,
        backup_bank_version=firmware_version,
        adapter=adapter,
        health=HealthStatus.OPTIMAL,
    )


def _host():
    from firmware_manager.core.models.host import Host

    return Host(id="srv-003", hostname="srv-003", address="10.0.0.3", username="root")


def _pair(planner, device, **kwargs) -> UpgradePlanEntry:
    return planner.build_pair_entry(
        host=_host(),
        device=device,
        manifests=(_cpld_manifest(), _fw_manifest()),
        **kwargs,
    )


def _entry(
    device: Device,
    *,
    component: Component = Component.FIRMWARE,
    manifest_id: str = _FW_ID,
    action: PlanAction = PlanAction.UPGRADE,
    order_hint: int = 200,
    risk: RiskLevel = RiskLevel.HIGH,
) -> UpgradePlanEntry:
    """直接造条目（绕开规划器，专测归组闸门）。"""
    target = _CPLD_VERSION if component is Component.CPLD else _FW_VERSION
    current = device.cpld_version if component is Component.CPLD else device.firmware_version
    payload: dict[str, object] = {
        "host_id": device.host_id,
        "device_id": device.device_id,
        "pci_address": device.pci_address,
        "serial": device.serial,
        "controller_alias": device.controller_index_raw,
        "controller_mode": device.controller_mode,
        "components": (
            ComponentPlan(
                component=component,
                current_version=current,
                target_version=target,
                manifest_id=manifest_id,
                image_sha256="a" * 64,
            ),
        ),
        "action": action,
        "risk_level": risk,
        "order_hint": order_hint,
    }
    if action is PlanAction.UPGRADE:
        payload["reboot_after_upgrade"] = False
    else:
        payload["reason"] = ErrorCode.UNSUPPORTED_DEVICE
    return UpgradePlanEntry(**payload)


# ---------------------------------------------------------------------- #
# 1) 一条条目、两个组件，顺序恒为 CPLD → 固件
# ---------------------------------------------------------------------- #
def test_pair_entry_locks_both_components_in_canonical_order(planner) -> None:
    entry = _pair(planner, _device())

    assert entry.action is PlanAction.UPGRADE
    assert [item.component for item in entry.components] == [
        Component.CPLD,
        Component.FIRMWARE,
    ], (
        "先 CPLD 再固件 —— products.yaml 里 ps3cli 的固件命令自带 ResetNow，"
        "先刷固件会在 CPLD 刷写之前先复位一次，而那正是要避免的中间态"
    )
    cpld, firmware = entry.components
    assert cpld.manifest_id == _CPLD_ID
    assert cpld.target_version == _CPLD_VERSION
    assert cpld.image_sha256 == "a" * 64
    assert firmware.manifest_id == _FW_ID
    assert firmware.target_version == _FW_VERSION
    assert entry.reason is None


def test_pair_entry_is_canonical_even_when_caller_swaps_the_manifests(planner) -> None:
    """调用方给反了也要落成 CPLD → 固件（顺序的唯一声明处在 COMPONENT_ORDER）。"""
    entry = planner.build_pair_entry(
        host=_host(),
        device=_device(),
        manifests=(_fw_manifest(), _cpld_manifest()),
    )

    assert [item.component for item in entry.components] == [Component.CPLD, Component.FIRMWARE]


def test_pair_entry_rejects_two_manifests_of_the_same_component(planner) -> None:
    """同一组件两份包 = 会把同一个组件刷两遍，必须拒绝。"""
    with pytest.raises(ValueError, match="重复组件"):
        planner.build_pair_entry(
            host=_host(),
            device=_device(),
            manifests=(_fw_manifest(), _fw_manifest()),
        )


# ---------------------------------------------------------------------- #
# 2) 每个组件的现版本取各自的读数
# ---------------------------------------------------------------------- #
def test_pair_entry_current_versions_come_from_each_component(planner) -> None:
    """拿固件版本当 CPLD 基线，会让「已刷写未激活」的判定永远对不上。"""
    device = _device(firmware_version="2.10.0.4", cpld_version="1.0.0.1")
    entry = _pair(planner, device)
    cpld, firmware = entry.components

    assert cpld.current_version == "1.0.0.1"
    assert firmware.current_version == "2.10.0.4"


# ---------------------------------------------------------------------- #
# 3) power_cycle_after_upgrade 取两个包的 any
# ---------------------------------------------------------------------- #
def test_pair_entry_power_cycle_is_any_of_the_two(planner) -> None:
    neither = planner.build_pair_entry(
        host=_host(), device=_device(), manifests=(_cpld_manifest(), _fw_manifest())
    )
    assert neither.power_cycle_after_upgrade is False

    only_cpld = planner.build_pair_entry(
        host=_host(),
        device=_device(),
        manifests=(_cpld_manifest(activation="power_cycle_required"), _fw_manifest()),
    )
    assert only_cpld.power_cycle_after_upgrade is True, (
        "任一组件声明要冷启动，整条条目就要冷启动 —— 乐观取舍会让 CPLD 白刷"
    )


# ---------------------------------------------------------------------- #
# 4) 任一组件刷不了 → 整条条目被拦（只刷一半的「同升」不是用户要的东西）
# ---------------------------------------------------------------------- #
def test_pair_entry_blocks_whole_entry_when_cpld_has_no_command(planner) -> None:
    """MockAdapter 只声明 FIRMWARE：CPLD 刷不了就不许进刷写窗口。"""
    entry = _pair(planner, _device(adapter="MockAdapter"))

    assert entry.action is PlanAction.BLOCK
    assert entry.reason is ErrorCode.COMPONENT_COMMAND_MISSING
    assert [item.component for item in entry.components] == [Component.CPLD], (
        "报告要能说清是**哪个组件**不被支持"
    )


# ---------------------------------------------------------------------- #
# 5) plan.yaml 序列化：只有 components，没有旧单值键（D2 旧字段不保留）
# ---------------------------------------------------------------------- #
def test_entry_serializes_components_and_drops_legacy_keys(planner) -> None:
    """``dump_plan`` 写的正是 ``document.model_dump(mode="json")``，故在这一层钉。"""
    entry = _pair(planner, _device())
    dumped = entry.model_dump(mode="json")

    assert "components" in dumped
    for legacy in _LEGACY_KEYS:
        assert legacy not in dumped, f"{legacy} 不得再出现在计划条目里（D2 旧字段不保留，不做双写）"
    assert UpgradePlanEntry.model_validate(dumped) == entry


# ---------------------------------------------------------------------- #
# 6) 同卡归组的组件闸门
# ---------------------------------------------------------------------- #
def _two_controllers() -> tuple[Device, Device]:
    c0 = _device()
    c1 = _device(device_id="d-0000_81_00_1", pci_address="0000:81:00.1", index="c1")
    return c0, c1


def test_card_merge_refuses_members_with_different_components(planner) -> None:
    """组件不一致就不合并 —— 合并只会取主控制器那一份，把另一个静默丢掉。"""
    c0, c1 = _two_controllers()
    entries = [
        _entry(c0, component=Component.CPLD, manifest_id=_CPLD_ID),
        _entry(c1, component=Component.FIRMWARE, manifest_id=_FW_ID),
    ]

    merged = planner.merge_same_card_entries(entries, [c0, c1])

    assert len(merged) == 2


def test_card_merge_still_merges_members_with_identical_components(planner) -> None:
    c0, c1 = _two_controllers()
    entries = [_entry(c0), _entry(c1)]

    merged = planner.merge_same_card_entries(entries, [c0, c1])

    assert len(merged) == 1
    assert merged[0].card_members, "合并后必须登记成员（含自身）"
    assert [item.component for item in merged[0].components] == [Component.FIRMWARE]
