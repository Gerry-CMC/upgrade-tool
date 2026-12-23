"""转储运行固件前必须**先建出远端任务目录**（V1.23 现场：JOB-20260930T031548）。

现场原文（GUI 日志页 / ``backup.log``）::

    [11:15:51] 备份　172.17.235.30　退出码 1
      · $ cd /tmp/fwmanager/dist && /tmp/fwmanager/dist/ps3cli /c0 upload fw \
file=/tmp/fwmanager/JOB-20260930T031548-GERRY-PC-001/TASK-001/running_fw.bin
      Controller 0:
      ------------
          Status      = Failure
          Description = Directory does not exist

命令方向、阶段归属都是对的（``upload`` 在 ps3cli 里是"卡 → 主机"的读命令，
属 ``TaskStage.BACKUP``）。错的是**时机**：``Layout.remote_work_dir`` 生成的
``<work_dir>/<job>/<task_id>/`` 此前**唯一**的创建点是 ``_upload_firmware``
（UPLOAD 阶段），而转储发生在更早的 BACKUP 阶段 —— 于是目标目录必然不存在。

更糟的是它是**静默**的：转储失败被降级成 ``not_supported``，备份照常返回成功
（消息尾只写"运行固件转储不可用"），Job 照常跑完 —— 现场快照里的"运行固件镜像"
从来没拿到过。所以这里既钉"先建目录再下发"，也钉"建不出来就一条命令都不许发"。

负向验证：删掉 ``dump_firmware`` 里那句 ``_ensure_remote_task_dir()``，
前两个用例立刻变红；把 ``_ensure_remote_task_dir`` 的失败分支改成继续下发，
第三个用例变红。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from firmware_manager.adapters.base import AdapterContext
from firmware_manager.adapters.linkdata.raid import LinkdataRAIDAdapter
from firmware_manager.config import Settings
from firmware_manager.constants import (
    BACKUP_FILE_RUNNING_FW,
    ControllerMode,
    DeviceType,
    ErrorCode,
    HealthStatus,
)
from firmware_manager.core.models.adapter_result import AdapterResult
from firmware_manager.core.models.device import Device
from firmware_manager.paths import Layout
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20260930T031548-GERRY-PC-001"
_TASK_ID = "TASK-001"
_HOST_ID = "srv-003"
_DEVICE_ID = "d-0000_81_00_0-P020100300000142"

#: 现场 ``ps3cli /c0 upload fw file=…`` 的回执：退出码 1 + ``Directory does not exist``。
_DUMP_FAILURE = """\
CLI Version      = 2.10.0.7 Sep 23 2026 13:41:55
Operating System = Linux 5.14.0-162.6.1.el9_1.x86_64
Controller 0:
------------
    Status      = Failure
    Description = Directory does not exist
"""


class _RecordingSFTP:
    """只记录调用顺序并如实回答；``ensure_remote_dir`` 可按需失败。"""

    def __init__(self, log: list[str], *, can_create_dir: bool = True) -> None:
        self.log = log
        self.can_create_dir = can_create_dir
        self.whitelist_root: str | None = None

    def set_whitelist_root(self, root: str) -> None:
        self.log.append(f"set_whitelist_root:{root}")
        self.whitelist_root = root

    def ensure_remote_dir(self, remote_dir: str) -> AdapterResult:
        self.log.append(f"ensure_remote_dir:{remote_dir}")
        if not self.can_create_dir:
            return AdapterResult.blocked(ErrorCode.PERM_DENIED, f"远端目录创建失败：{remote_dir}")
        return AdapterResult.ok(message=f"远端目录就绪：{remote_dir}")

    def download(self, remote_path: str, local: Path, **_: Any) -> AdapterResult:
        self.log.append(f"download:{remote_path}")
        local = Path(local)
        local.parent.mkdir(parents=True, exist_ok=True)
        local.write_bytes(b"running-firmware")
        return AdapterResult.ok(message=f"回收完成：{local.name}")


class _RecordingExecutor:
    """记录下发的命令；只有转储命令需要给出回执，其余返回空串即可。"""

    def __init__(self, log: list[str]) -> None:
        self.log = log

    def run(self, command: str, *, timeout: int | None = None) -> CommandResult:
        self.log.append(f"run:{command}")
        if "upload fw file=" in command:
            return CommandResult(
                command=command,
                return_code=0,
                stdout="Status = Success",
                raw_stdout="Status = Success",
            )
        return CommandResult(command=command, return_code=0, stdout="", raw_stdout="")


def _device() -> Device:
    return Device(
        device_id=_DEVICE_ID,
        host_id=_HOST_ID,
        device_type=DeviceType.RAID,
        vendor="Linkdata",
        model="2230-18i",
        pci_address="0000:81:00.0",
        pci_vendor_id="1ff2",
        pci_device_id="20a2",
        controller_mode=ControllerMode.RAID,
        controller_index_raw="c0",
        firmware_version="2.10.0.6",
        health=HealthStatus.OPTIMAL,
        adapter="LinkdataRAIDAdapter",
    )


def _adapter(tmp_path: Path, log: list[str], *, can_create_dir: bool = True):
    settings = Settings()
    layout = Layout(root=tmp_path)
    adapter = LinkdataRAIDAdapter(
        ssh=SimpleNamespace(),
        sftp=_RecordingSFTP(log, can_create_dir=can_create_dir),
        executor=_RecordingExecutor(log),
        settings=settings,
    )
    adapter.bind_context(AdapterContext.build(layout=layout, job_id=_JOB_ID, task_id=_TASK_ID))
    return adapter, layout


def _index_of(log: list[str], needle: str) -> int:
    hits = [position for position, entry in enumerate(log) if needle in entry]
    assert hits, f"日志里没有出现过 {needle!r}：{log}"
    return hits[0]


# ---------------------------------------------------------------------- #
# 1. 顺序：先建目录，再下发转储命令
# ---------------------------------------------------------------------- #
def test_dump_creates_the_remote_task_dir_before_the_dump_command(tmp_path: Path) -> None:
    """``ensure_remote_dir`` 必须排在 ``upload fw file=`` **之前**。

    这一条正是现场那条 ``Directory does not exist`` 的直接反证：只要目录先建出来，
    厂商工具就不会再报它。
    """
    log: list[str] = []
    adapter, layout = _adapter(tmp_path, log)

    result = adapter.dump_firmware(_device())

    assert result.is_success, result.message
    remote_dir = layout.remote_work_dir(_JOB_ID, _TASK_ID)
    mkdir_at = _index_of(log, f"ensure_remote_dir:{remote_dir}")
    dump_at = _index_of(log, "upload fw file=")
    assert mkdir_at < dump_at, f"转储命令先于建目录下发：{log}"
    assert log[dump_at].endswith(f"file={remote_dir}/{BACKUP_FILE_RUNNING_FW}")


def test_the_dump_target_is_the_layout_generated_task_dir(tmp_path: Path) -> None:
    """目标目录必须是 ``Layout`` 生成的路径（§18 第 6 条：禁止自由路径进远端）。"""
    log: list[str] = []
    adapter, layout = _adapter(tmp_path, log)

    adapter.dump_firmware(_device())

    remote_dir = layout.remote_work_dir(_JOB_ID, _TASK_ID)
    assert log[_index_of(log, "set_whitelist_root:")] == f"set_whitelist_root:{remote_dir}"


# ---------------------------------------------------------------------- #
# 2. 目录建不出来 → 一条转储命令都不许发（负向验证）
# ---------------------------------------------------------------------- #
def test_no_dump_command_is_sent_when_the_dir_cannot_be_created(tmp_path: Path) -> None:
    """建不出目录时**不许**硬发命令 —— 那只会把同一条失败再演一遍。

    修之前的行为是"照发不误、退出码 1、然后降级成 not_supported"：现场看到一条
    厂商工具的报错，却不知道根因是"我们没建目录"。
    """
    log: list[str] = []
    adapter, _layout = _adapter(tmp_path, log, can_create_dir=False)

    result = adapter.dump_firmware(_device())

    assert not result.is_success
    assert "远端工作目录不可用" in result.message
    assert not any("upload fw file=" in entry for entry in log), log


def test_missing_task_context_blocks_instead_of_writing_blindly(tmp_path: Path) -> None:
    """没有 job_id / task_id（无白名单根）时不许往远端写任何东西。"""
    adapter = LinkdataRAIDAdapter(
        ssh=SimpleNamespace(),
        sftp=_RecordingSFTP([]),
        executor=_RecordingExecutor([]),
        settings=Settings(),
    )

    result = adapter._ensure_remote_task_dir()

    assert not result.is_success
    assert "未绑定远端工作目录" in result.message


# ---------------------------------------------------------------------- #
# 3. 结构护栏：转储路径必须经由基类那一处
# ---------------------------------------------------------------------- #
def test_every_dumping_adapter_goes_through_the_shared_helper() -> None:
    """所有会写远端转储路径的 Adapter 都必须调用 ``_ensure_remote_task_dir``。

    漏掉一个的后果与现场完全一样（静默拿不到镜像），而且只在那个厂商的机器上出现。
    """
    from firmware_manager.adapters.broadcom.hba import BroadcomHBAAdapter
    from firmware_manager.adapters.broadcom.raid import BroadcomRAIDAdapter
    from firmware_manager.adapters.command_driven import CommandDrivenAdapter

    for adapter_cls in (
        LinkdataRAIDAdapter,
        BroadcomRAIDAdapter,
        BroadcomHBAAdapter,
        CommandDrivenAdapter,
    ):
        source = adapter_cls.dump_firmware.__code__.co_names
        assert "_ensure_remote_task_dir" in source, (
            f"{adapter_cls.__name__}.dump_firmware 没有先建远端任务目录 —— "
            "转储会落在还不存在的路径上（V1.23 现场）"
        )
