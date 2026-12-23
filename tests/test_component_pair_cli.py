"""``--component both`` 的 CLI 契约（T9，2026-10-16）。

同升在 CLI 上有两条口径（点名产品 / 匹配硬件身份），两条都必须：

1. **不猜版本**：缺 CPLD 目标版本时直接用法错误，绝不代选一个版本刷下去；
2. **不静默漏规划**：一台设备只找到一半包时不进计划，且把"缺哪一份"打印出来。

第 2 条是本仓一以贯之的口径：漏合并 / 漏规划必须**可见可修**，误合并不可见。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from click.testing import CliRunner

from firmware_manager.cli.main import cli
from firmware_manager.cli.plan import _pair_entries_by_matching
from firmware_manager.config import load_settings
from firmware_manager.constants import Component, DeviceType
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.planner.planner import UpgradePlanner

pytestmark = pytest.mark.failure_scenario

_FW_SHA = "a" * 64


def _manifest(
    *, component: Component, identifier: str, version: str, activation: str | None = None
) -> FirmwareManifest:
    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": identifier,
            "vendor": "linkdata",
            "device_type": "raid",
            "adapter": "LinkdataRAIDAdapter",
            "component": component.value,
            "identity": {"pci": [{"vendor": "1ff2", "device": "20a2"}]},
            "target_version": version,
            "version": {"field": "FW Version", "regex": "FW Version\\s+([0-9.]+)"},
            "firmware": {"file": "firmware/x.bin", "sha256": _FW_SHA},
            "upgrade": {"tool": "ps3cli", "min_tool_version": "1.0", "params": {}},
            **({"activation": activation} if activation else {}),
            "verify": {"expected_version": version},
            "rollback": {"supported": False, "rollback_class": "C"},
            # 与 activation 同义（Schema 会校验两者一致）：power_cycle/reboot 都要求 true。
            "reboot_required": activation is not None and activation != "hot_apply",
            "risk_level": "medium",
        }
    )


def _device(device_id: str = "d-0000_81_00_0") -> Device:
    return Device(
        device_id=device_id,
        host_id="srv-003",
        device_type=DeviceType.RAID,
        vendor="linkdata",
        model="2230-18i",
        pci_address="0000:81:00.0",
        pci_vendor_id="1ff2",
        pci_device_id="20a2",
        firmware_version="2.10.0.4",
        cpld_version="1.0.0.1",
        adapter="LinkdataRAIDAdapter",
    )


@pytest.fixture
def planner(settings_path) -> UpgradePlanner:
    return UpgradePlanner(settings=load_settings(settings_path), firmware_repo_hash="0" * 64)


def _host() -> Host:
    return Host(id="srv-003", hostname="srv-003", address="10.0.0.3", username="root")


# ---------------------------------------------------------------------- #
# 1. 不猜版本 —— 两条用法错误
# ---------------------------------------------------------------------- #
def test_both_without_a_cpld_version_is_a_usage_error(tmp_path: Path) -> None:
    """``both`` 缺 ``--product-version-cpld`` 必须当场拒绝，**不得**代选一个版本。"""
    result = CliRunner().invoke(
        cli,
        [
            "plan",
            "-i",
            str(tmp_path / "hosts.yaml"),
            "--firmware",
            str(tmp_path / "fw"),
            "--component",
            "both",
        ],
    )

    assert result.exit_code != 0
    assert "--product-version-cpld" in result.output


def test_a_cpld_version_without_both_is_a_usage_error(tmp_path: Path) -> None:
    """``--product-version-cpld`` 在单选组件时无意义 —— 静默忽略会让人以为生效了。"""
    result = CliRunner().invoke(
        cli,
        [
            "plan",
            "-i",
            str(tmp_path / "hosts.yaml"),
            "--firmware",
            str(tmp_path / "fw"),
            "--component",
            "firmware",
            "--product-version-cpld",
            "p=1.0.0",
        ],
    )

    assert result.exit_code != 0
    assert "只在 --component both 时有效" in result.output


def test_plan_help_lists_both_and_the_cpld_version_flag() -> None:
    result = CliRunner().invoke(cli, ["plan", "--help"])

    assert result.exit_code == 0
    assert "both" in result.output
    assert "--product-version-cpld" in result.output


# ---------------------------------------------------------------------- #
# 2. 匹配口径：两个组件都必须唯一命中
# ---------------------------------------------------------------------- #
def test_matching_both_builds_one_task_with_both_components(
    planner: UpgradePlanner,
) -> None:
    host = _host()
    device = _device()
    manifests = (
        _manifest(component=Component.FIRMWARE, identifier="fw-pkg", version="2.10.0.6"),
        _manifest(
            component=Component.CPLD,
            identifier="cpld-pkg",
            version="1.0.0.5",
            activation="power_cycle_required",
        ),
    )

    entries, unmatched = _pair_entries_by_matching(
        planner=planner,
        manifests=manifests,
        hosts=[host],
        grouped={host.id: [device]},
    )

    assert unmatched == []
    assert len(entries) == 1
    assert [item.component for item in entries[0].components] == [
        Component.CPLD,
        Component.FIRMWARE,
    ], "执行顺序恒为 CPLD → 固件"
    assert entries[0].power_cycle_after_upgrade is True, "CPLD 要掉电冷启动才生效"


def test_matching_both_skips_the_device_and_says_what_is_missing(
    planner: UpgradePlanner,
) -> None:
    """只找到固件包时：**不**规划这台设备，并写明缺「CPLD」—— 不能静默少一行。"""
    host = _host()
    device = _device()
    manifests = (_manifest(component=Component.FIRMWARE, identifier="fw-pkg", version="2.10.0.6"),)

    entries, unmatched = _pair_entries_by_matching(
        planner=planner,
        manifests=manifests,
        hosts=[host],
        grouped={host.id: [device]},
    )

    assert entries == []
    assert len(unmatched) == 1
    device_id, note = unmatched[0]
    assert device_id == device.device_id
    assert "CPLD" in note
