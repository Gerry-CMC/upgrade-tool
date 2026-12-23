"""备份链路（§12）—— **Adapter 必须被真正调用**。

这是"一键升级在真机上必然失败"的直接原因所在，且是本仓库最隐蔽的一类缺陷：
``BackupManager.capture`` 曾只**校验**备份产物存在与否，却从不调用
``adapter.backup()`` —— 产物没有任何东西去写，于是每次备份都判
``BACKUP_FAILED``，流程停在 ``BLOCKED``，设备连一次都没被刷过。

单测一直没抓到它，是因为 MockAdapter 的 ``backup()`` 返回 ``ok`` 且
（默认 ``artifact_dir=None``）不落任何盘：**只测编排、不测落盘**就永远看不见。
故本文件的判据统一是"磁盘上真的出现了 config.txt"，而不是"返回值是 ok"。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.adapters.base import AdapterContext
from firmware_manager.adapters.mock import MockAdapter
from firmware_manager.config import Settings
from firmware_manager.constants import ControllerMode, DeviceType, HealthStatus
from firmware_manager.core.backup.manager import BackupManager
from firmware_manager.core.models.adapter_result import AdapterResult
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.paths import Layout

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20260923T070607-GERRY-PC-001"
_HOST_ID = "srv-001"
_DEVICE_ID = "d-0000_41_00_0-SKC0465049"


class _FailingBackupAdapter(MockAdapter):
    """备份必失败的 Adapter（模拟"控制器设置快照都采不到"的现场）。"""

    def backup(self, device: Device) -> AdapterResult:
        from firmware_manager.constants import ErrorCode

        return AdapterResult.failed(
            ErrorCode.BACKUP_FAILED, "控制器设置快照失败（仿真：目标机磁盘写满）"
        )


def _host() -> Host:
    return Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root")


def _device() -> Device:
    return Device(
        device_id=_DEVICE_ID,
        host_id=_HOST_ID,
        device_type=DeviceType.HBA,
        pci_address="0000:41:00.0",
        controller_mode=ControllerMode.HBA,
        health=HealthStatus.OPTIMAL,
    )


def test_capture_invokes_adapter_backup_and_lands_config_snapshot(tmp_path: Path) -> None:
    """``capture`` 必须调用 ``adapter.backup()``，并把 ``config.txt`` 落到白名单目录。

    判据落在**磁盘**上：只要还有一天"没人写 config.txt 却仍然判通过"，
    真机上的 ``BLOCKED(BACKUP_FAILED)`` 就会复现。

    这里把 Adapter 的产物目录对齐到 :class:`Layout` 的期望位置 —— 真机上由
    ``BackupManager`` 绑定 ``AdapterContext.backup_dir`` 完成这一步，本用例直接
    走同一条路（Adapter 先在场景里绑好上下文）。
    """
    layout = Layout(root=tmp_path)
    adapter = MockAdapter(ssh=None, sftp=None, executor=None)
    adapter.bind_context(AdapterContext.build(layout=layout, job_id=_JOB_ID, task_id="TASK-001"))
    manager = BackupManager(
        layout=layout, settings=Settings(), ssh=None, sftp=None, adapter=adapter
    )

    result = manager.capture(job_id=_JOB_ID, host=_host(), device=_device(), task_id="TASK-001")

    assert result.is_success, f"备份应通过，实际：{result.error_code} {result.message}"
    directory = layout.device_backup_dir(_JOB_ID, _HOST_ID, _DEVICE_ID)
    assert directory.is_dir(), "备份目录必须由 Adapter 真正创建"
    assert (directory / "config.txt").is_file(), "⚠ 现场快照必须落盘，否则禁止刷写（§12）"
    assert result.payload.get("backup_dir") == str(directory)


def test_capture_reports_adapter_backup_failure_as_backup_failed(tmp_path: Path) -> None:
    """Adapter 备份失败必须原样上报 ``BACKUP_FAILED``（不得因目录恰好存在而判通过）。"""
    layout = Layout(root=tmp_path)
    # 先手造一个"看起来齐活"的目录：旧实现只校验它，于是会误判为通过。
    directory = layout.device_backup_dir(_JOB_ID, _HOST_ID, _DEVICE_ID)
    directory.mkdir(parents=True)
    (directory / "config.txt").write_text("stale snapshot", encoding="utf-8")

    adapter = _FailingBackupAdapter()
    manager = BackupManager(
        layout=layout, settings=Settings(), ssh=None, sftp=None, adapter=adapter
    )

    result = manager.capture(job_id=_JOB_ID, host=_host(), device=_device(), task_id="TASK-001")

    assert not result.is_success
    assert result.error_code.value == "BACKUP_FAILED"
    assert "磁盘写满" in (result.message or "")


def test_capture_binds_backup_dir_onto_the_adapter(tmp_path: Path) -> None:
    """Core 必须把 ``Layout`` 算出的产物目录**绑定给 Adapter**，否则它无从知道写哪儿。

    真机上 Adapter 拿不到 ``backup_dir`` 就会返回"未配置备份目录"，于是即使
    :meth:`capture` 调了 ``backup()``，产物仍然落不了盘（§12 硬阻断）。
    """
    layout = Layout(root=tmp_path)
    adapter = MockAdapter(ssh=None, sftp=None, executor=None)
    manager = BackupManager(
        layout=layout, settings=Settings(), ssh=None, sftp=None, adapter=adapter
    )

    manager.capture(job_id=_JOB_ID, host=_host(), device=_device(), task_id="TASK-001")

    assert adapter.context.backup_dir == layout.device_backup_dir(_JOB_ID, _HOST_ID, _DEVICE_ID)


def test_capture_refuses_when_no_adapter_is_bound(tmp_path: Path) -> None:
    """未绑定 Adapter 时必须返回可读的失败码，而不是 ``AttributeError``。

    Core 的契约是"除标注方法外一律返回 ``AdapterResult``"，禁止裸异常穿透。
    """
    manager = BackupManager(
        layout=Layout(root=tmp_path), settings=Settings(), ssh=None, sftp=None, adapter=None
    )

    result = manager.capture(job_id=_JOB_ID, host=_host(), device=_device(), task_id="TASK-001")

    assert not result.is_success
    assert result.error_code.value == "BACKUP_FAILED"
    assert "Adapter" in (result.message or "")
