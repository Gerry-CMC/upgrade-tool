"""§2.5 升级验证的**版本判等忽略大小写**（2026-10-20 现场）。

现场：Linkdata 2230-16e 的 CPLD 包 Manifest 写 target_version: v01（小写），升级后厂商工具
读回 V01（大写）—— 同一版本，却因逐字符 ASCII 比较被判 VERIFY_VERSION_MISMATCH：
"刷成功了"被报成失败（§2.5 的一次假失败；排障入口指向错误方向，现场会据此重刷）。

本文件钉住两件事：

1. **该等的等**：只差大小写 → 验证通过，且实测/目标都按**原样**回写进 message 与 payload
   （结论只有一个，原始串才是人工核对的证据）；
2. **不该等的仍不等**：V02 对 v01 必须照旧判失败 —— 忽略大小写不是放松版本判等，
   §2.3 的数值比较与 fail-closed 一条都没少。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import ErrorCode, TaskFsmState
from firmware_manager.core.backup.manager import BackupSet
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.core.verify.verifier import VerifyEngine

pytestmark = pytest.mark.failure_scenario

_SHA = "a" * 64
_TARGET = "v01"  # 现场写法：Manifest 小写
_ACTUAL = "V01"  # 现场写法：厂商工具读回大写
_ORIGINAL = "6.14"
_JOB = "JOB-20261020T120000-GERRY-PC-001"


def _manifest() -> FirmwareManifest:
    """最小合法 CPLD Manifest（照抄现场那条包的形状，不写盘、不依赖固件仓库）。"""
    return FirmwareManifest(
        manifest_version=1,
        id="linkdata-2230-16e-V01",
        vendor="linkdata",
        device_type="hba",
        adapter="Ps3HBAAdapter",
        identity={"models": ["2230-16e"], "controller_modes": ["RAID"]},
        target_version=_TARGET,
        version={"field": "FW Package", "regex": "FW Package ([0-9.]+)"},
        firmware={"file": "cpld.bin", "sha256": _SHA},
        upgrade={"tool": "ps3cli"},
        verify={"expected_version": _TARGET},
        reboot_required=False,
        risk_level="high",
        component="cpld",
    )


def _task() -> UpgradeTask:
    return UpgradeTask(
        task_id="TASK-001",
        job_id=_JOB,
        host_id="srv001",
        device_id="d-0000_3b_00_0",
        state=TaskFsmState.VERIFYING,
        current_version=_ORIGINAL,
        original_version=_ORIGINAL,
        target_version=_TARGET,
        reboot_required=False,
    )


def _backup(tmp_path: Path) -> BackupSet:
    """无配置基线 → 配置比对按「跳过」处理（本文件只关心版本这一项）。"""
    return BackupSet(
        job_id=_JOB,
        host_id="srv001",
        device_id="d-0000_3b_00_0",
        directory=tmp_path,
    )


def _cpld_device(device_factory, *, cpld_version: str) -> Device:
    """CPLD 组件走 cpld_version 字段（§2.5 按组件取版本）；make_device 只填固件字段。"""
    return device_factory(firmware_version=_ORIGINAL).model_copy(
        update={"cpld_version": cpld_version}
    )


def _verify(*, host: Host, device: Device, tmp_path: Path):
    return VerifyEngine(settings=Settings()).verify_upgrade(
        host=host, task=_task(), device=device, firmware=_manifest(), backup=_backup(tmp_path)
    )


def test_compare_version_treats_case_only_difference_as_equal() -> None:
    """只差大小写 = 同一个版本（§2.3 第 2 条，2026-10-20 修订）。"""
    verdict = VerifyEngine(settings=Settings()).compare_version(actual=_ACTUAL, expected=_TARGET)
    assert verdict.version_ok
    assert verdict.error_code is None


def test_verify_upgrade_passes_when_actual_differs_only_by_case(
    host: Host, device_factory, tmp_path: Path
) -> None:
    """真实的 §2.5 判据：重新 Discovery 读回 V01、目标 v01 → 升级验证通过。"""
    result = _verify(
        host=host, device=_cpld_device(device_factory, cpld_version=_ACTUAL), tmp_path=tmp_path
    )

    assert result.is_success, result.message
    assert "V01" in result.message and "v01" in result.message, "实测与目标按原样回写，便于人工核对"
    assert result.payload["actual_version"] == _ACTUAL
    assert result.payload["expected_version"] == _TARGET


def test_verify_upgrade_still_fails_on_a_different_version(
    host: Host, device_factory, tmp_path: Path
) -> None:
    """忽略大小写**不是**放松版本判等：V02 对 v01 仍判 VERIFY_VERSION_MISMATCH。"""
    result = _verify(
        host=host, device=_cpld_device(device_factory, cpld_version="V02"), tmp_path=tmp_path
    )

    assert not result.is_success
    assert result.error_code is ErrorCode.VERIFY_VERSION_MISMATCH
    assert "实测 V02 ≠ 目标 v01" in result.message
