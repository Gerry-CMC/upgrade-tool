"""``core/planner/card_group`` 单测 —— "同一张物理卡"判定（§11.3）。

用例锚定 2026-09-30 现场（``JOB-20260930T014344-GERRY-PC-001``）：
Linkdata 2230-18i 一张卡在 PCI 上是 ``0000:81:00.0`` / ``0000:81:00.1`` 两个 function，
同 Serial Number、同 Bus/Device。判据必须把这两条并成一张卡，
否则计划会排两条 Task、后一条必被判 ``STALE_PLAN``。
"""

from __future__ import annotations

from firmware_manager.constants import ControllerMode, DeviceType, HealthStatus
from firmware_manager.core.models.device import Device
from firmware_manager.core.planner.card_group import (
    card_key_of,
    group_by_physical_card,
    pick_primary,
    same_physical_card,
)


def _device(
    *,
    device_id: str,
    pci_address: str | None,
    serial: str | None = None,
    host_id: str = "srv-003",
    index: str | None = None,
    vendor_id: str | None = "1ff2",
    device_pci_id: str | None = "20a2",
) -> Device:
    """构造一台 Linkdata 2230-18i 控制器（字段口径照抄现场发现结果）。"""
    return Device(
        device_id=device_id,
        host_id=host_id,
        device_type=DeviceType.RAID,
        vendor="linkdata",
        model="2230-18i",
        serial=serial,
        pci_address=pci_address,
        pci_vendor_id=vendor_id,
        pci_device_id=device_pci_id,
        controller_mode=ControllerMode.RAID,
        controller_index_raw=index,
        firmware_version="2.10.0.7",
        adapter="LinkdataRAIDAdapter",
        health=HealthStatus.OPTIMAL,
    )


def _srv003_pair() -> tuple[Device, Device]:
    """现场那张卡：同 serial、同 Bus/Device，仅 function 不同。"""
    c0 = _device(
        device_id="d-0000_81_00_0",
        pci_address="0000:81:00.0",
        serial="P020100300000142",
        index="c0",
    )
    c1 = _device(
        device_id="d-0000_81_00_1-P020100300000142",
        pci_address="0000:81:00.1",
        serial="P020100300000142",
        index="c1",
    )
    return c0, c1


# ======================================================================
# 判据 ①：同 PCI 设备
# ======================================================================
def test_same_pci_device_different_function_is_one_card() -> None:
    """现场复现：``81:00.0`` 与 ``81:00.1`` 是同一张卡的两个控制器。"""
    c0, c1 = _srv003_pair()
    assert same_physical_card(c0, c1) is True
    groups = group_by_physical_card([c0, c1])
    assert len(groups) == 1
    assert groups[0] == [c0, c1]


def test_same_pci_device_still_merges_when_serial_is_missing() -> None:
    """判据 ① 不依赖序列号 —— 序列号读不到时，PCI 拓扑仍能判定同卡。

    这正是判据 ① 比判据 ② 可靠的地方：它来自 PCI 枚举，不靠厂商烧号。
    """
    c0 = _device(device_id="d-0000_81_00_0", pci_address="0000:81:00.0", serial=None, index="c0")
    c1 = _device(device_id="d-0000_81_00_1", pci_address="0000:81:00.1", serial=None, index="c1")
    assert same_physical_card(c0, c1) is True


def test_different_pci_device_is_not_merged() -> None:
    """不同 Bus/Device 且序列号也不同 → 两张卡，各自成条。"""
    first, _ = _srv003_pair()
    other = _device(
        device_id="d-0000_41_00_0-S123178261000005",
        pci_address="0000:41:00.0",
        serial="S123178261000005",
        index="c0",
    )
    assert same_physical_card(first, other) is False
    groups = group_by_physical_card([first, other])
    assert len(groups) == 2


def test_bdf_compared_after_normalization() -> None:
    """``storcli`` 打的 ``0000:81:00:0`` 与 ``lspci`` 的 ``0000:81:00.0`` 必须判成同一台。

    两种写法都真实出现在现场（见 ``identity.normalize_pci_address`` 的说明），
    归一前直接比字符串会把同一张卡判成两张。
    """
    dotted = _device(device_id="d-a", pci_address="0000:81:00.0", index="c0")
    coloned = _device(device_id="d-b", pci_address="0000:81:00:0", index="c0")
    assert same_physical_card(dotted, coloned) is True


# ======================================================================
# 判据 ②：同序列号（多芯片卡）
# ======================================================================
def test_same_serial_across_pci_devices_merges() -> None:
    """一块卡跨两个 PCI 设备（多芯片卡）：判据 ① 看不出，靠序列号 + 同型号兜住。"""
    chip_a = _device(device_id="d-chip-a", pci_address="0000:81:00.0", serial="SN-1", index="c0")
    chip_b = _device(device_id="d-chip-b", pci_address="0000:82:00.0", serial="SN-1", index="c1")
    assert same_physical_card(chip_a, chip_b) is True
    assert len(group_by_physical_card([chip_a, chip_b])) == 1


def test_same_serial_but_different_model_is_not_merged() -> None:
    """序列号相同但 PCI 型号不同 → **拒绝合并**（防厂商重复烧号导致静默漏刷）。"""
    left = _device(
        device_id="d-left", pci_address="0000:81:00.0", serial="SN-1", device_pci_id="20a2"
    )
    right = _device(
        device_id="d-right", pci_address="0000:82:00.0", serial="SN-1", device_pci_id="20a3"
    )
    assert same_physical_card(left, right) is False


def test_same_serial_without_pci_model_is_not_merged() -> None:
    """PCI 型号字段缺失 → 判据 ② 不作数（宁可不合并）。"""
    left = _device(
        device_id="d-left",
        pci_address="0000:81:00.0",
        serial="SN-1",
        vendor_id=None,
        device_pci_id=None,
    )
    right = _device(
        device_id="d-right",
        pci_address="0000:82:00.0",
        serial="SN-1",
        vendor_id=None,
        device_pci_id=None,
    )
    assert same_physical_card(left, right) is False


def test_blank_serial_is_not_a_key() -> None:
    """空序列号（含纯空白）绝不能参与合并 —— 否则全网空序列号的卡会被并成一张。"""
    left = _device(device_id="d-left", pci_address="0000:81:00.0", serial="  ")
    right = _device(device_id="d-right", pci_address="0000:82:00.0", serial="")
    assert same_physical_card(left, right) is False


# ======================================================================
# 边界：跨主机、无 BDF
# ======================================================================
def test_different_host_never_merges() -> None:
    """不同主机上的设备永不合并 —— 哪怕 BDF 与序列号都一样。"""
    here = _device(
        device_id="d-here",
        pci_address="0000:81:00.0",
        serial="SN-1",
        host_id="srv-003",
    )
    there = _device(
        device_id="d-there",
        pci_address="0000:81:00.0",
        serial="SN-1",
        host_id="srv-004",
    )
    assert same_physical_card(here, there) is False
    assert len(group_by_physical_card([here, there])) == 2


def test_device_without_bdf_falls_back_to_serial() -> None:
    """没有 BDF 时退化到序列号键；两样都没有 → 判不出，不合并。"""
    with_serial = _device(device_id="d-sn", pci_address=None, serial="SN-9")
    assert card_key_of(with_serial) == "sn:srv-003:1ff2:20a2:sn-9"

    nothing = _device(device_id="d-none", pci_address=None, serial=None)
    assert card_key_of(nothing) is None
    assert len(group_by_physical_card([nothing, nothing])) == 2


# ======================================================================
# 归组顺序与主控制器
# ======================================================================
def test_grouping_preserves_input_order() -> None:
    """组间与组内都保持输入顺序 —— 计划条目顺序必须稳定可复核。"""
    c0, c1 = _srv003_pair()
    other = _device(
        device_id="d-0000_41_00_0-S123178261000005",
        pci_address="0000:41:00.0",
        serial="S123178261000005",
    )
    groups = group_by_physical_card([c0, other, c1])
    assert groups == [[c0, c1], [other]]


def test_pick_primary_uses_smallest_controller_index() -> None:
    """主控制器取逻辑索引最小者（``c0`` 先于 ``c1``）。"""
    c0, c1 = _srv003_pair()
    assert pick_primary([c1, c0]) is c0


def test_pick_primary_is_deterministic_without_index() -> None:
    """没有逻辑索引时按 ``device_id`` 取最小 —— 两次分组必须选同一个主控制器。"""
    left = _device(device_id="d-bbb", pci_address="0000:81:00.0", index=None)
    right = _device(device_id="d-aaa", pci_address="0000:81:00.1", index=None)
    assert pick_primary([left, right]).device_id == "d-aaa"
    assert pick_primary([right, left]).device_id == "d-aaa"


def test_pick_primary_rejects_empty() -> None:
    """空成员列表是调用方的错误，直接报错而不是返回 None。"""
    import pytest

    with pytest.raises(ValueError):
        pick_primary([])
