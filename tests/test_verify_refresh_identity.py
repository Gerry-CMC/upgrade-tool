"""升级后重读设备的**身份匹配**与"旧快照不冒充实测"（现场 JOB-20261022T090414-GERRY-PC-001）。

现场事实：设备实际已是目标 2.10.0.7，却被报 ``实测 2.8.0.2 ≠ 目标 2.10.0.7``。
根因：升级后重发现**只按 device_id 精确匹配** —— 计划/库里的名字没有 serial 后缀
（``d-0000_99_00_0``），而本次发现按 BDF + serial 派生的名字带后缀
（``d-0000_99_00_0-2500212730000016``）。同一张卡被判成"设备不存在"，验证于是退回
刷写前的旧快照，旧版本被当成"实测版本"。

本模块钉住三件事：

1. :func:firmware_manager.identity.match_by_identity 的判据顺序与 BDF/serial 兜底
   （全仓唯一实现，升级后重读、首次发现、崩溃恢复共用）；
2. ``TaskRunner._refresh_live_device`` 用 BDF 兜底找到同一张卡（本次事故的直接回归）；
3. 重发现失败时版本按"未知"判定，快照里的旧版本**不得**冒充实测值。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import Component, DeviceType, HealthStatus, TaskFsmState
from firmware_manager.core.executor.runner import TaskRunner, _without_stale_versions
from firmware_manager.core.models.adapter_result import AdapterResult
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import TaskComponent, UpgradeTask
from firmware_manager.identity import match_by_identity
from firmware_manager.paths import Layout

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20261022T090414-GERRY-PC-001"
_TASK_ID = "TASK-001"
_HOST_ID = "srv-007"
#: 计划/库里那台设备的名字：**没有** serial 后缀（早期扫描读不到序列号，
#: ``upsert_devices`` 按 ``(host_id, pci_address)`` 沿用了旧名）。
_PLAN_ID = "d-0000_99_00_0"
#: 本次发现按 BDF + serial 派生出来的名字。
_LIVE_ID = "d-0000_99_00_0-2500212730000016"
_PCI = "0000:99:00.0"
_SERIAL = "2500212730000016"


def _device(
    device_id: str, *, firmware: str | None = "2.8.0.2", cpld: str | None = "V02"
) -> Device:
    return Device(
        device_id=device_id,
        host_id=_HOST_ID,
        device_type=DeviceType.RAID,
        vendor="linkdata",
        model="3260-16i",
        pci_address=_PCI,
        serial=_SERIAL,
        firmware_version=firmware,
        cpld_version=cpld,
        adapter="MockAdapter",
    )


# ======================================================================
# match_by_identity：判据顺序与兜底
# ======================================================================
def test_identity_falls_back_to_bdf_when_name_gained_serial_suffix() -> None:
    """计划名无 serial 后缀、实测名带后缀 —— 必须判成同一张卡（本次事故的判据本身）。"""
    live = _device(_LIVE_ID, firmware="2.10.0.7")
    planned = _device(_PLAN_ID)

    hit = match_by_identity(
        [live],
        device_id=planned.device_id,
        pci_address=planned.pci_address,
        serial=planned.serial,
    )

    assert hit is live


def test_identity_default_prefers_device_id_but_pci_first_prefers_bdf() -> None:
    """两种口径各自优先级：默认 device_id → BDF，``pci_first`` 时 BDF 最先。"""
    by_name = Device(
        device_id="d-a", host_id=_HOST_ID, device_type=DeviceType.RAID, pci_address="0000:11:00.0"
    )
    by_bdf = Device(
        device_id="d-b", host_id=_HOST_ID, device_type=DeviceType.RAID, pci_address="0000:99:00.0"
    )

    assert (
        match_by_identity([by_name, by_bdf], device_id="d-a", pci_address="0000:99:00.0") is by_name
    )
    assert (
        match_by_identity(
            [by_name, by_bdf], device_id="d-a", pci_address="0000:99:00.0", pci_first=True
        )
        is by_bdf
    )


def test_identity_returns_none_when_nothing_matches() -> None:
    """三者都对不上就是"没找到"（fail-closed），不得退化成"取第一个候选"。"""
    assert (
        match_by_identity([_device(_LIVE_ID)], device_id="d-nope", pci_address="0000:01:00.0")
        is None
    )


# ======================================================================
# _refresh_live_device：升级后重读必须按稳定身份定位
# ======================================================================
class _RecordingRunner(TaskRunner):
    """记录 ``_emit`` 的文案 —— 重发现失败必须留痕说明"读不到实测版本"。"""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.events: list[str] = []

    def _emit(self, task, name, **kwargs):
        self.events.append(str(kwargs.get("message", "")))
        return super()._emit(task, name, **kwargs)


def _runner(tmp_path: Path, device: Device | None = None) -> _RecordingRunner:
    return _RecordingRunner(
        job=UpgradeJob(
            job_id=_JOB_ID,
            name="verify-refresh",
            created_by="tester@GERRY-PC",
            controller_host="GERRY-PC",
            created_at=datetime.now(timezone.utc),
            host_ids=(_HOST_ID,),
        ),
        host=Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root"),
        device=device or _device(_PLAN_ID),
        settings=Settings(),
        state=None,  # 不落库：无 StateManager 时 ``_emit``/``_transition`` 照样过 FSM 校验
        repo=None,
        layout=Layout(root=tmp_path),
    )


def test_refresh_finds_device_whose_name_gained_serial_suffix(tmp_path, monkeypatch) -> None:
    """本次事故的直接回归：计划名无后缀、实测名带后缀，重发现必须命中同一张卡。"""
    runner = _runner(tmp_path)
    live = _device(_LIVE_ID, firmware="2.10.0.7")
    monkeypatch.setattr(
        runner, "_run_discovery", lambda: AdapterResult.ok(payload={"devices": [live]})
    )

    refreshed = runner._refresh_live_device()

    assert refreshed is live, "BDF 兜底失效：同一张卡被当成'设备不存在'"
    assert runner._live_device is live


def test_refresh_returns_none_when_device_really_absent(tmp_path, monkeypatch) -> None:
    runner = _runner(tmp_path)
    monkeypatch.setattr(runner, "_run_discovery", lambda: AdapterResult.ok(payload={"devices": []}))

    assert runner._refresh_live_device() is None


# ======================================================================
# _verify：重发现失败时不得把旧快照的版本当"实测"
# ======================================================================
class _CapturingEngine:
    """只抓它收到的 ``device``，回答"达标" —— 被测的是传给引擎的那份快照。"""

    def __init__(self) -> None:
        self.devices: list[Device] = []

    def verify_upgrade(self, *, host, task, device, firmware, backup):
        self.devices.append(device)
        return AdapterResult.ok(message="达标")


def _verifying_task() -> UpgradeTask:
    return UpgradeTask(
        task_id=_TASK_ID,
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_PLAN_ID,
        state=TaskFsmState.VERIFYING,
        components=(TaskComponent(component=Component.FIRMWARE, target_version="2.10.0.7"),),
    )


def test_verify_never_passes_stale_version_as_measured(tmp_path, monkeypatch) -> None:
    """重发现失败时，刷写前的 2.8.0.2 不得作为"实测版本"交给验证引擎。"""
    runner = _runner(tmp_path)
    engine = _CapturingEngine()
    monkeypatch.setattr(runner, "_refresh_until_ready", lambda _task: None)
    monkeypatch.setattr(runner, "_build_verify_engine", lambda: engine)
    monkeypatch.setattr(runner, "_load_backup", lambda: None)
    monkeypatch.setattr(runner, "_ensure_manifest", lambda: object())
    monkeypatch.setattr(
        runner, "_resolve_component_manifests", lambda _task=None: ((Component.FIRMWARE, None),)
    )

    result = runner._verify(_verifying_task())

    assert engine.devices, "验证引擎必须被调用（不放过，只是不再冒充读到了版本）"
    measured = engine.devices[0]
    assert measured.firmware_version is None, "旧快照的 2.8.0.2 被当成了实测版本"
    assert measured.cpld_version is None
    assert measured.device_id == _PLAN_ID, "身份字段必须保留（健康/配置判据仍要用）"
    assert measured.pci_address == _PCI
    assert result.state is TaskFsmState.SUCCESS
    assert any("未能重新发现" in message for message in runner.events), runner.events


def test_without_stale_versions_only_clears_versions() -> None:
    """只清版本，不动身份与健康度 —— 后者对健康/配置判据仍有意义。"""
    device = _device(_PLAN_ID).model_copy(update={"health": HealthStatus.OPTIMAL})

    cleared = _without_stale_versions(device)

    assert (
        cleared.firmware_version,
        cleared.firmware_version_canonical,
        cleared.cpld_version,
        cleared.backup_bank_version,
    ) == (None, None, None, None)
    assert cleared.device_id == device.device_id
    assert cleared.pci_address == device.pci_address
    assert cleared.serial == device.serial
    assert cleared.health is HealthStatus.OPTIMAL
