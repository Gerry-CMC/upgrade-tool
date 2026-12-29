"""`firmware_manager.core.switch_guard`：PCIe Switch 强制确认的**判定与文案**。

用户口径（2026-12-28）：Switch 固件带拓扑配置，刷错型号/版本会把 PCIe 拓扑恢复默认，
所以"本次计划里有 Switch 要刷"必须被显式看见并逐台核对。本文件钉住四条：

1. 选谁：只挑 ``action=UPGRADE`` 的条目，并按 **Manifest 的 ``device_type``** 判是否 Switch；
2. 兜底：Manifest 查不到时按 ``psw`` 编号前缀保守收进来（宁可多弹，不可漏弹）；
3. 一行一个可核对的清单（主机 · BDF · 编号 · 组件 当前→目标（型号 · 包 id））；
4. 计划期提示只在真有 Switch 时才出（没有就 ``None``，不制造噪音）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from firmware_manager.constants import Component, DeviceType, ErrorCode, PlanAction
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.plan import ComponentPlan, UpgradePlanEntry
from firmware_manager.core.switch_guard import (
    SWITCH_ALIAS_PREFIX,
    SWITCH_TOPOLOGY_WARNING,
    switch_entry_line,
    switch_upgrade_entries,
    switch_warning_line,
)

pytestmark = pytest.mark.failure_scenario


def _manifest(identifier: str, device_type: str, *, model: str) -> FirmwareManifest:
    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": identifier,
            "vendor": "stars",
            "device_type": device_type,
            "adapter": "Ps3SwitchAdapter" if device_type == "switch" else "LinkdataRAIDAdapter",
            "identity": {"pci": [{"vendor": "1eb6", "device": "6011"}], "models": [model]},
            "target_version": "3.9.0.4",
            "version": {"field": "FW Version", "regex": r"FW\s+Version\s*=\s*([0-9.]+)"},
            "firmware": {"file": "x.bin", "sha256": "a" * 64},
            "upgrade": {"tool": "ps3cli", "min_tool_version": "1.0.0", "params": {}},
            "verify": {"expected_version": "3.9.0.4"},
            "rollback": {"supported": False},
            "reboot_required": False,
            "risk_level": "medium",
        }
    )


def _entry(
    *,
    host="srv-010",
    device="d-0000_23_00_0",
    bdf="0000:23:00.0",
    alias="psw0",
    manifest_id="stars-C82PSW63104-3.9.0.4",
    action=PlanAction.UPGRADE,
    reason=None,
    components=None,
) -> UpgradePlanEntry:
    if components is None:
        components = (
            ComponentPlan(
                component=Component.FIRMWARE,
                current_version="3.8.0.4",
                target_version="3.9.0.4",
                manifest_id=manifest_id,
                image_sha256="b" * 64,
            ),
        )
    return UpgradePlanEntry(
        host_id=host,
        device_id=device,
        pci_address=bdf,
        controller_alias=alias,
        action=action,
        reason=reason,
        components=components,
    )


def _document(*entries: UpgradePlanEntry) -> SimpleNamespace:
    return SimpleNamespace(plans=list(entries))


_SWITCH = _manifest("stars-C82PSW63104-3.9.0.4", "switch", model="C82 PSW 63104")
_RAID = _manifest("linkdata-3260-10i-2.10.0.6", "raid", model="3260-10i")


def test_only_switch_entries_scheduled_for_upgrade_are_selected() -> None:
    switch = _entry(alias="psw0", manifest_id=_SWITCH.id)
    raid = _entry(
        host="srv-003",
        device="d-0000_81_00_0",
        bdf="0000:81:00.0",
        alias="c0",
        manifest_id=_RAID.id,
    )
    found = switch_upgrade_entries(_document(switch, raid), [_SWITCH, _RAID])
    assert found == (switch,), "只有 Switch 条目该被收进来（RAID 不该弹窗）"


@pytest.mark.parametrize(
    ("action", "reason"),
    [
        (PlanAction.SKIP, None),
        (PlanAction.BLOCK, ErrorCode.AMBIGUOUS_FIRMWARE_MATCH),
        (PlanAction.NO_MATCH, ErrorCode.NO_FIRMWARE_MATCH),
        (PlanAction.UNSUPPORTED, ErrorCode.UNSUPPORTED_DEVICE),
    ],
)
def test_entries_not_being_flashed_do_not_trigger_the_switch_gate(
    action: PlanAction, reason: ErrorCode | None
) -> None:
    """被跳过 / 阻断 / 没匹配 / 不支持的条目不会产生 Task —— 不该让它们也弹强制确认。"""
    entry = _entry(action=action, manifest_id=_SWITCH.id, reason=reason)
    assert switch_upgrade_entries(_document(entry), [_SWITCH]) == ()


def test_psw_alias_is_a_conservative_fallback_when_the_manifest_is_missing() -> None:
    """Manifest 查不到（计划里的包 id 不在本次清单里）时按 ``psw`` 前缀保守收进来。"""
    assert SWITCH_ALIAS_PREFIX == "psw"
    entry = _entry(alias="psw1", manifest_id="unknown-package-id")
    assert switch_upgrade_entries(_document(entry), [_SWITCH]) == (entry,)

    non_switch = _entry(alias="c0", manifest_id="unknown-package-id")
    assert switch_upgrade_entries(_document(non_switch), [_SWITCH]) == ()


def test_entry_line_carries_everything_the_operator_must_check() -> None:
    entry = _entry(manifest_id=_SWITCH.id)
    line = switch_entry_line(entry, [_SWITCH])
    for needle in ("srv-010", "0000:23:00.0", "psw0", "3.8.0.4", "3.9.0.4"):
        assert needle in line, f"核对清单缺了 {needle!r}：{line}"
    assert "C82 PSW 63104" in line, line
    assert _SWITCH.id in line, line
    assert "固件" in line, line


def test_multi_component_switch_entry_lists_every_component() -> None:
    """CPLD + 固件同升：两个组件都要出现在核对行里（且不碰多组件会抛的单值视图）。"""
    entry = _entry(
        components=(
            ComponentPlan(
                component=Component.CPLD,
                current_version="V17",
                target_version="V18",
                manifest_id=_SWITCH.id,
                image_sha256="c" * 64,
            ),
            ComponentPlan(
                component=Component.FIRMWARE,
                current_version="3.8.0.4",
                target_version="3.9.0.4",
                manifest_id=_SWITCH.id,
                image_sha256="d" * 64,
            ),
        )
    )
    line = switch_entry_line(entry, [_SWITCH])
    assert "CPLD V17 → V18" in line, line
    assert "固件 3.8.0.4 → 3.9.0.4" in line, line


def test_warning_line_is_silent_without_switch_and_loud_with_one() -> None:
    raid = _entry(
        host="srv-003",
        device="d-0000_81_00_0",
        bdf="0000:81:00.0",
        alias="c0",
        manifest_id=_RAID.id,
    )
    assert switch_warning_line(_document(raid), [_SWITCH, _RAID]) is None
    assert switch_warning_line(None, [_SWITCH, _RAID]) is None

    switch = _entry(manifest_id=_SWITCH.id)
    line = switch_warning_line(_document(switch), [_SWITCH])
    assert line is not None
    assert line.startswith("⚠") and "1 台 PCIe Switch" in line, line
    assert "srv-010" in line and "psw0" in line, line
    assert "拓扑恢复默认" in line, line


def test_topology_warning_spells_out_the_irreversible_consequence() -> None:
    assert "拓扑" in SWITCH_TOPOLOGY_WARNING and "恢复" in SWITCH_TOPOLOGY_WARNING
    assert DeviceType.SWITCH.value == "switch"
