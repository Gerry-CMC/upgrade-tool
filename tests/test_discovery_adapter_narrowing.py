"""发现按**产品类型 + Adapter** 收窄：只探这台设备真正会用到的工具。

**现场症状**：srv-001 上只插着一张 Broadcom 9500-8i（``products.yaml`` 里
``tool: storcli64``），日志里却依次探了 ``ps3cli``、``sxecli``、``nvmupdate64e``、
``shcacli`` …，每条未命中都被渲染成「⚠ 失败原因：命令以退出码 1 结束」，
看着像故障，其实是"这台机器上没有别的厂商的工具"。

**为什么只按类型收窄不够**：``HBA`` 类型下**有两个厂商实现** ——
``BroadcomHBAAdapter``（``sas4ircu`` / ``storcli64``）与 ``Ps3HBAAdapter``
（``ps3cli``）。用户选了 Broadcom 的卡，Linkdata 那族照样会被探一次。

修法：``DiscoveryEngine(adapter_names=...)`` 再收窄一层，界面按所选产品的
``resolved_adapter``（``(tool, device_type)`` 的解析结果）传入。
传 ``None`` / 空 = 不收窄（CLI ``scan`` 的默认行为不变）。
"""

from __future__ import annotations

import pytest

from firmware_manager.adapters.registry import ensure_adapters_loaded
from firmware_manager.config import Settings
from firmware_manager.constants import DeviceType
from firmware_manager.core.discovery.engine import DiscoveryEngine
from firmware_manager.core.models.host import Host

pytestmark = pytest.mark.failure_scenario


def _engine(**kwargs) -> DiscoveryEngine:
    ensure_adapters_loaded()  # 注册表是懒加载的，不触发就只剩 mock
    return DiscoveryEngine(
        host=Host(id="srv-001", address="10.0.0.1", username="root", password="pw"),
        settings=Settings(),
        **kwargs,
    )


def test_hba_type_has_two_vendor_implementations() -> None:
    """前置事实：HBA 类型下确实有两个厂商实现 —— 这正是"只按类型收窄不够"的原因。

    这条同时是后面两个用例的**正对照**：没有它，"收窄后只剩一个"可能只是因为
    注册表本来就是空的（假绿灯）。
    """
    names = set(_engine()._usable_adapters(DeviceType.HBA, simulation=False))

    assert {"BroadcomHBAAdapter", "Ps3HBAAdapter"} <= names, names


def test_adapter_narrowing_keeps_only_the_requested_implementation() -> None:
    """``adapter_names`` 收窄后，同类型的另一个厂商实现不再参与探测。

    负向验证：把 ``_usable_adapters`` 里的 ``self._adapter_names is None or …``
    这一条去掉（= 修复前的行为），本用例立刻变红。
    """
    engine = _engine(adapter_names=("BroadcomHBAAdapter",))

    assert engine._usable_adapters(DeviceType.HBA, simulation=False) == [
        "BroadcomHBAAdapter"
    ]


def test_adapter_narrowing_applies_across_every_type() -> None:
    """收窄是**全局**过滤：点了 Broadcom HBA，别的类型的 Adapter 也一个都不探。

    这正是"只探设备实际会用到的工具"该有的语义 —— 用户选的是那一款卡，
    RAID / NIC / IB 的厂商 CLI 在这台机器上有没有、装没装，都不该由本次扫描去问。
    （``_run_discovery`` 据此把 ``scan_types`` 收成只剩 HBA。）
    """
    engine = _engine(adapter_names=("BroadcomHBAAdapter",))

    for device_type in (DeviceType.RAID, DeviceType.NIC, DeviceType.IB, DeviceType.SWITCH):
        assert engine._usable_adapters(device_type, simulation=False) == [], (
            device_type
        )


def test_empty_adapter_names_means_no_narrowing() -> None:
    """``None`` / 空元组 = 不收窄（CLI ``scan`` 与"没选产品"的 GUI 都走这条）。"""
    for value in (None, (), []):
        engine = _engine(adapter_names=value)
        names = set(engine._usable_adapters(DeviceType.HBA, simulation=False))
        assert {"BroadcomHBAAdapter", "Ps3HBAAdapter"} <= names, (value, names)
