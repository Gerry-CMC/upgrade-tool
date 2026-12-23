"""分发时**工具跟着它的卡走**：一台只插 Broadcom 卡的机器不该收到 ``ps3cli``。

**现场症状**：srv-001 上只插着一张 Broadcom 9500-8i，日志里却在探 ``ps3cli``
（那是 Linkdata 族的工具）；「固件及工具传送」也是"只要这台机器要收固件，
就把**全部**工具一起铺过去"。

固件范围早就按"这台机器上有没有该型号的设备"拆过了（``plan_host_scope``），
但工具那一半没有对应的映射，只能整批发。本文件钉的就是这条：
``scope_tools_to_host`` 用 **Manifest 的 ``upgrade.tool``** 把工具与"它服务的固件"
绑起来，再复用**同一套**匹配判据（:meth:`Matcher.manifest_matches_device`）。

判不出的工具**保留**（宁可多送一个文件，也不让执行期报 ``TOOL_MISSING``）——
这条兜底也钉住了。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.constants import ControllerMode, DeviceType, HealthStatus
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.distribute import DistributionItem, scope_tools_to_host

pytestmark = pytest.mark.failure_scenario

#: 两条**互不相容**的产品线：Broadcom（storcli64）与 Linkdata（ps3cli）。
#: 自造 manifest 而不读项目里真实的 ``firmware/``：出厂内容会变，
#: 耦合它的用例会无端变红。
_BROADCOM = {
    "id": "broadcom-9500-8i-39.00.00.00",
    "vendor": "broadcom",
    "device_type": "hba",
    "adapter": "MockAdapter",
    "identity": {"pci": [{"vendor": "1000", "device": "00e6"}], "models": ["9500-8i"]},
    "tool": "storcli64",
}
_LINKDATA = {
    "id": "linkdata-2230-18i-2.10.0.6",
    "vendor": "linkdata",
    "device_type": "raid",
    "adapter": "MockAdapter",
    "identity": {"pci": [{"vendor": "1ff2", "device": "2230"}], "models": ["2230-18i"]},
    "tool": "ps3cli",
}


def _manifest(spec: dict) -> FirmwareManifest:
    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": spec["id"],
            "vendor": spec["vendor"],
            "device_type": spec["device_type"],
            "adapter": spec["adapter"],
            "identity": spec["identity"],
            "target_version": "1.0",
            "version": {"field": "FW Package", "regex": "FW Package\\s+([0-9.]+)"},
            "firmware": {"file": "firmware/x.bin", "sha256": "a" * 64},
            "upgrade": {"tool": spec["tool"], "min_tool_version": "1.0.0", "params": {}},
            "verify": {"expected_version": "1.0"},
            "rollback": {"supported": False},
            "reboot_required": False,
            "risk_level": "medium",
        }
    )


def _device(spec: dict, *, device_id: str) -> Device:
    vendor, device = spec["identity"]["pci"][0]["vendor"], spec["identity"]["pci"][0]["device"]
    return Device(
        device_id=device_id,
        host_id="srv-001",
        device_type=DeviceType(spec["device_type"]),
        vendor=spec["vendor"],
        model=spec["identity"]["models"][0],
        pci_address="0000:41:00.0",
        pci_vendor_id=vendor,
        pci_device_id=device,
        controller_mode=(
            ControllerMode.HBA if spec["device_type"] == "hba" else ControllerMode.RAID
        ),
        firmware_version="1.0",
        health=HealthStatus.OPTIMAL,
        adapter=spec["adapter"],
    )


def _tool(name: str) -> DistributionItem:
    """一个工具待分发项。``local_path`` 的**文件名**就是工具库里的名字。"""
    return DistributionItem(
        kind="tool",
        local_path=Path("/repo/tools") / name,
        remote_name=name,
        sha256="c" * 64,
        label=f"工具 {name}",
    )


def _scope(*, manifests, owners, devices, tools=None):
    """跑一遍范围判定，返回**实际会发出去**的工具名集合。"""
    names = tuple(owners) if tools is None else tuple(tools)
    return {
        item.remote_name
        for item in scope_tools_to_host(
            tool_items=tuple(_tool(name) for name in names),
            tool_owners=owners,
            manifests=manifests,
            devices=devices,
        )
    }


def test_only_the_tool_of_the_matching_card_is_sent() -> None:
    """只插 Broadcom 卡的机器：只收 ``storcli64``，**不收** ``ps3cli``。

    负向验证：把 ``scope_tools_to_host`` 换成"直接 ``return tuple(tool_items)``"
    （修复前的行为），本用例立刻变红。
    """
    broadcom = _manifest(_BROADCOM)
    linkdata = _manifest(_LINKDATA)
    device = _device(_BROADCOM, device_id="d-broadcom")

    sent = _scope(
        manifests=(broadcom, linkdata),
        owners={"storcli64": (broadcom.id,), "ps3cli": (linkdata.id,)},
        devices=(device,),
    )

    assert sent == {"storcli64"}, f"这台机器上没有 Linkdata 的卡，不该收到 ps3cli：{sent}"


def test_a_machine_with_both_families_gets_both_tools() -> None:
    """同一台机器上两族卡都有 → 两个工具都要给（不能因为"选了一个"就漏另一个）。"""
    broadcom = _manifest(_BROADCOM)
    linkdata = _manifest(_LINKDATA)
    devices = (
        _device(_BROADCOM, device_id="d-broadcom"),
        _device(_LINKDATA, device_id="d-linkdata"),
    )

    sent = _scope(
        manifests=(broadcom, linkdata),
        owners={"storcli64": (broadcom.id,), "ps3cli": (linkdata.id,)},
        devices=devices,
    )

    assert sent == {"storcli64", "ps3cli"}


def test_unknown_tool_is_kept_rather_than_dropped() -> None:
    """主人查不出来的工具**保留**：多送一个文件，好过执行期报 ``TOOL_MISSING``。

    这条是刻意的取舍方向（与 ``plan_host_scope`` 的"宁可多送不可漏送"同口径）。
    负向验证：把兜底改成 ``continue``（丢掉），本用例变红。
    """
    broadcom = _manifest(_BROADCOM)
    device = _device(_BROADCOM, device_id="d-broadcom")

    sent = _scope(
        manifests=(broadcom,),
        owners={"storcli64": (broadcom.id,), "未知工具": ()},
        devices=(device,),
    )

    assert sent == {"storcli64", "未知工具"}


def test_no_tool_owners_keeps_the_old_behaviour() -> None:
    """``tool_owners`` 为空 = 退回旧口径（**全部工具**）—— 兼容直接调用本函数的旧路径。"""
    broadcom = _manifest(_BROADCOM)
    device = _device(_BROADCOM, device_id="d-broadcom")

    sent = _scope(
        manifests=(broadcom,),
        owners={},
        devices=(device,),
        tools=("storcli64", "ps3cli"),
    )

    assert sent == {"storcli64", "ps3cli"}, "没有映射信息时不做过滤，避免误漏"
