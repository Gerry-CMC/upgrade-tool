"""「已刷写、但按声明不会立刻生效」的归因提示（2026-10-12）。

现场口径：有些产品卡**重启**（甚至**断电冷启动**）后才重载固件。操作员在第 2 步选
「不重启」时，升级后读到的必然还是旧版本 —— 旧实现只丢一句
「升级验证失败：版本（实测 X）」，既没有下一步，也无法与「刷写其实没成功」区分。

本文件钉住三件事：

1. **触发条件**：三重判据里只有版本没过 + 固件声明了非热生效方式 + 实测版本与
   升级前基准规范化后相等；声明 `reboot_required` 时还要求操作员明确选不重启，
   声明 `power_cycle_required` 时**不看**这一条（普通重启本就不生效，2026-10-13）；
2. **它不是成功判定**：错误码仍是 `VERIFY_VERSION_MISMATCH`、任务仍是失败 ——
   提示只多给一句下一步，不许把"疑似"说成"成功"；
3. **声明不许自相矛盾**：`activation` 与 `reboot_required` 各说各话时
   Manifest 拒绝加载（否则 §11.4 风险分级与校验归因会各读一个、同时被污染）。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from pydantic import ValidationError

from firmware_manager.config import Settings
from firmware_manager.constants import Activation, ErrorCode, TaskFsmState
from firmware_manager.core.activation import POWER_CYCLE_COMMAND
from firmware_manager.core.backup.manager import BackupSet
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.core.verify.verifier import VerifyEngine, VerifyVerdict

pytestmark = pytest.mark.failure_scenario

_SHA = "a" * 64
_TARGET = "2.10.0.6"
_ORIGINAL = "6.14"


def _manifest_payload(
    *, reboot_required: bool, activation: Activation | None = None
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "manifest_version": 1,
        "id": "test-pkg",
        "vendor": "broadcom",
        "device_type": "raid",
        "adapter": "MockAdapter",
        "identity": {"models": ["9440-8i"], "controller_modes": ["RAID"]},
        "target_version": _TARGET,
        "version": {"field": "FW Package", "regex": r"FW Package\s+([0-9.]+)"},
        "firmware": {"file": "fw.bin", "sha256": _SHA},
        "upgrade": {"tool": "storcli64"},
        "verify": {"expected_version": _TARGET},
        "reboot_required": reboot_required,
        "risk_level": "medium",
    }
    if activation is not None:
        payload["activation"] = activation
    return payload


def _manifest(*, reboot_required: bool, activation: Activation | None = None) -> FirmwareManifest:
    """最小合法 Manifest（不写盘、不依赖固件仓库）。"""
    return FirmwareManifest(
        **_manifest_payload(reboot_required=reboot_required, activation=activation)
    )


def _task(
    *, reboot_required: bool = False, original_version: str | None = _ORIGINAL
) -> UpgradeTask:
    return UpgradeTask(
        task_id="TASK-001",
        job_id="JOB-20261012T120000-GERRY-PC-001",
        host_id="srv001",
        device_id="d-0000_3b_00_0",
        state=TaskFsmState.VERIFYING,
        current_version=_ORIGINAL,
        original_version=original_version,
        target_version=_TARGET,
        reboot_required=reboot_required,
    )


def _backup(tmp_path: Path) -> BackupSet:
    """无配置基线 → 配置比对按"跳过"处理（本文件只关心版本这一项）。"""
    return BackupSet(
        job_id="JOB-20261012T120000-GERRY-PC-001",
        host_id="srv001",
        device_id="d-0000_3b_00_0",
        directory=tmp_path,
    )


def _verify(
    *, host: Host, device: Device, task: UpgradeTask, firmware: FirmwareManifest, backup: BackupSet
):
    engine = VerifyEngine(settings=Settings())
    return engine.verify_upgrade(
        host=host, task=task, device=device, firmware=firmware, backup=backup
    )


def _note(*, task: UpgradeTask, firmware: FirmwareManifest, verdict: VerifyVerdict, actual):
    return VerifyEngine._pending_activation_note(
        task=task, firmware=firmware, verdict=verdict, actual=actual
    )


def _mismatch(**overrides: Any) -> VerifyVerdict:
    base: dict[str, Any] = {
        "version_ok": False,
        "health_ok": True,
        "config_ok": True,
        "actual_version": _ORIGINAL,
    }
    base.update(overrides)
    return VerifyVerdict(**base)


# ---------------------------------------------------------------------- #
# 1. 该给提示的情形
# ---------------------------------------------------------------------- #
def test_hint_appears_when_reboot_declared_and_operator_declined(
    host: Host, device_factory, tmp_path: Path
) -> None:
    """选「不重启」+ 固件声明需重启 + 版本没变 → 提示"重启后复验"，而不是干巴巴一句失败。"""
    result = _verify(
        host=host,
        device=device_factory(firmware_version=_ORIGINAL),
        task=_task(reboot_required=False),
        firmware=_manifest(reboot_required=True),
        backup=_backup(tmp_path),
    )

    assert not result.is_success
    assert result.error_code is ErrorCode.VERIFY_VERSION_MISMATCH, (
        "错误码是排障入口，不许为了文案好看换成别的码"
    )
    assert "归因提示" in result.message
    assert "重启后生效" in result.message
    assert "重启主机后重新校验" in result.message
    assert "既不是成功，也不是已证实的失败" in result.message, (
        "版本没变既可能是'写了没激活'、也可能是'命令返回 0 但什么都没做'——提示不能替人下结论"
    )


def test_power_cycle_declaration_names_cold_boot(
    host: Host, device_factory, tmp_path: Path
) -> None:
    """``power_cycle_required`` 必须点名"断电冷启动、普通重启不生效"。"""
    result = _verify(
        host=host,
        device=device_factory(firmware_version=_ORIGINAL),
        task=_task(reboot_required=False),
        firmware=_manifest(reboot_required=True, activation=Activation.POWER_CYCLE_REQUIRED),
        backup=_backup(tmp_path),
    )

    assert not result.is_success
    assert "掉电冷启动" in result.message
    assert "普通重启不生效" in result.message
    assert "断电冷启动后重新校验" in result.message
    # 只说"断电冷启动"还不够：现场要的是**能照着敲的命令**（§29 一跳信息），
    # 而平台自己不下发电源指令（§14 / D3），所以必须原样给到人手里。
    assert POWER_CYCLE_COMMAND in result.message


# ---------------------------------------------------------------------- #
# 2. 不该给提示的情形（负向对照）
# ---------------------------------------------------------------------- #
def test_no_hint_when_operator_chose_reboot(host: Host, device_factory, tmp_path: Path) -> None:
    """选了重启、重启后版本还没变 = **真失败**，不许再挂"预期未激活"。"""
    result = _verify(
        host=host,
        device=device_factory(firmware_version=_ORIGINAL),
        task=_task(reboot_required=True),
        firmware=_manifest(reboot_required=True),
        backup=_backup(tmp_path),
    )

    assert not result.is_success
    assert "归因提示" not in result.message


def test_no_hint_for_hot_apply_firmware(host: Host, device_factory, tmp_path: Path) -> None:
    """刷完即生效的固件版本没变就是真失败 —— 没有任何"等激活"的余地。"""
    result = _verify(
        host=host,
        device=device_factory(firmware_version=_ORIGINAL),
        task=_task(reboot_required=False),
        firmware=_manifest(reboot_required=False, activation=Activation.HOT_APPLY),
        backup=_backup(tmp_path),
    )

    assert not result.is_success
    assert "归因提示" not in result.message


def test_no_hint_when_actual_is_a_third_version(host: Host, device_factory, tmp_path: Path) -> None:
    """实测既不是原版本、也不是目标版本 → 属未知中间态，必须走人工，别拿激活提示盖住。"""
    result = _verify(
        host=host,
        device=device_factory(firmware_version="2.10.0.5"),
        task=_task(reboot_required=False),
        firmware=_manifest(reboot_required=True),
        backup=_backup(tmp_path),
    )

    assert not result.is_success
    assert "归因提示" not in result.message


def test_note_is_silent_when_health_failed() -> None:
    """健康度坏了就不是"等激活"——只有"仅版本未过"才谈得上预期未激活。"""
    assert (
        _note(
            task=_task(reboot_required=False),
            firmware=_manifest(reboot_required=True),
            verdict=_mismatch(health_ok=False),
            actual=_ORIGINAL,
        )
        is None
    )


def test_note_is_silent_when_config_topology_drifted() -> None:
    """配置拓扑漂移是独立结论，用激活提示盖上去会把真问题说小。"""
    assert (
        _note(
            task=_task(reboot_required=False),
            firmware=_manifest(reboot_required=True),
            verdict=_mismatch(config_ok=False),
            actual=_ORIGINAL,
        )
        is None
    )


def test_note_is_silent_when_version_is_unreadable() -> None:
    """读不到版本 ≠ 版本没变（§2.5 fail-closed），不许按"待激活"处理。"""
    assert (
        _note(
            task=_task(reboot_required=False),
            firmware=_manifest(reboot_required=True),
            verdict=_mismatch(actual_version=None),
            actual=None,
        )
        is None
    )


def test_note_is_silent_without_original_baseline() -> None:
    """「没变」必须有基准才成立；没有 original_version 就不猜。"""
    # 2026-10-15：``original_version`` 已是派生视图，**不能**再用 ``model_copy`` 直接改
    # （那会落进 __dict__ 被 property 遮住，更新无声丢弃）。改成构造时就给 None。
    baseline_less = _task(reboot_required=False, original_version=None)
    assert (
        _note(
            task=baseline_less,
            firmware=_manifest(reboot_required=True),
            verdict=_mismatch(),
            actual=_ORIGINAL,
        )
        is None
    )


# ---------------------------------------------------------------------- #
# 2b. 冷启动声明：已选重启也要给提示（2026-10-13）
# ---------------------------------------------------------------------- #
def test_power_cycle_hint_fires_even_when_operator_chose_reboot(
    host: Host, device_factory, tmp_path: Path
) -> None:
    """声明 power_cycle_required 的卡普通重启不生效 —— 已重启仍没变版本，必须提示冷启动。

    旧实现见 `task.reboot_required` 为真就 `return None`，现场只看到"版本不匹配"，
    永远想不到还要断电冷启动（用户 2026-10-13 报的正是这个）。
    """
    result = _verify(
        host=host,
        device=device_factory(firmware_version=_ORIGINAL),
        task=_task(reboot_required=True),
        firmware=_manifest(reboot_required=True, activation=Activation.POWER_CYCLE_REQUIRED),
        backup=_backup(tmp_path),
    )

    assert not result.is_success
    assert result.error_code is ErrorCode.VERIFY_VERSION_MISMATCH
    assert "归因提示" in result.message
    assert "掉电冷启动" in result.message
    assert "普通重启不生效" in result.message
    assert "普通重启不足以激活" in result.message
    assert "断电冷启动后重新校验" in result.message
    assert POWER_CYCLE_COMMAND in result.message


def test_reboot_hint_stays_silent_when_operator_already_chose_reboot() -> None:
    """声明 reboot_required 且已选重启 → 版本没变是真实失败，不许拿"待激活"开脱。"""
    assert (
        _note(
            task=_task(reboot_required=True),
            firmware=_manifest(reboot_required=True),
            verdict=_mismatch(),
            actual=_ORIGINAL,
        )
        is None
    )


def test_power_cycle_hint_still_silent_when_version_is_a_third_version() -> None:
    """冷启动声明也不能盖住"读到第三个版本"——那不是"没变"，是未知中间态。"""
    assert (
        _note(
            task=_task(reboot_required=True),
            firmware=_manifest(reboot_required=True, activation=Activation.POWER_CYCLE_REQUIRED),
            verdict=_mismatch(actual_version="2.10.0.5"),
            actual="2.10.0.5",
        )
        is None
    )


# ---------------------------------------------------------------------- #
# 3. 声明与推导
# ---------------------------------------------------------------------- #
def test_legacy_manifest_derives_activation_from_reboot_required() -> None:
    """既有仓库的 manifest 只写 reboot_required —— 不回落它，所有包都成了"未声明"。"""
    assert _manifest(reboot_required=True).effective_activation is Activation.REBOOT_REQUIRED
    assert _manifest(reboot_required=False).effective_activation is Activation.HOT_APPLY


def test_manifest_rejects_contradictory_activation_declaration() -> None:
    """两个字段描述同一件事，矛盾即 fail-fast —— 不许静默取其一。"""
    with pytest.raises(ValidationError, match="矛盾"):
        _manifest(reboot_required=False, activation=Activation.REBOOT_REQUIRED)
    with pytest.raises(ValidationError, match="矛盾"):
        _manifest(reboot_required=True, activation=Activation.HOT_APPLY)
