"""存在性探测只筛目标设备（2026-10-14 现场反馈）。

**用户原话**："刷写前校验等执行：``lspci -nnD`` 命令打印有些多，能否只针对所需要
（选择的目标设备）的设备进行筛选打印？"

**改前**：``probe_pci_presence`` 每次下发都 dump **整机** ``lspci -nnD``，再在 Python 里
逐行找目标 BDF。一台插满卡的机器上百行，而一次刷写里这条命令要重复好几遍
（刷写前预检、刷写后存在性探测、rescan 重探测窗口）。

**改后**：命令带上 pciutils 的槽位选择器 ``-s <BDF>``（``lspci -nnD -s 0000:41:00.0``）。
``lspci.c`` 的 ``main`` 以 ``return (seen_errors ? 2 : 0)`` 收尾 —— 选不中设备时输出为空、
退出码仍为 0，所以"输出里有没有目标 BDF 行"与改前扫全量输出**逐字等价**；``-s`` 只筛
显示、不改总线扫描，掉卡判定不受影响。

本文件钉住三点：① 命令确实收窄到目标 BDF；② 收窄后 True/False 判定与改前一致；
③ BDF 缺失 / 非法时退回**整机**命令（不拿畸形地址去筛，否则等于掩盖真实掉卡）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from firmware_manager.adapters.broadcom.hba import BroadcomHBAAdapter
from firmware_manager.adapters.broadcom.raid import BroadcomRAIDAdapter
from firmware_manager.adapters.linkdata.raid import LinkdataRAIDAdapter
from firmware_manager.adapters.linkdata.switch import Ps3SwitchAdapter
from firmware_manager.adapters.parsing import (
    LSPCI_PRESENCE_COMMAND,
    lspci_presence_command,
)
from firmware_manager.constants import DeviceType
from firmware_manager.core.models.device import Device
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario


class _FakeExecutor:
    """按固定回执回答，并把下发过的命令原样记下来。"""

    def __init__(self, *, stdout: str = "", return_code: int = 0) -> None:
        self.commands: list[str] = []
        self._stdout = stdout
        self._return_code = return_code

    def run(
        self, command: str, *, timeout: int | None = None, record: bool = True
    ) -> CommandResult:
        self.commands.append(command)
        return CommandResult(command=command, return_code=self._return_code, stdout=self._stdout)


_ADAPTERS = (LinkdataRAIDAdapter, Ps3SwitchAdapter, BroadcomRAIDAdapter, BroadcomHBAAdapter)


def _adapter(cls, executor=None):
    return cls(ssh=SimpleNamespace(), sftp=SimpleNamespace(), executor=executor, settings=None)


def _device(pci_address: str | None) -> Device:
    if pci_address is None:
        return Device(host_id="srv-test", device_type=DeviceType.RAID, serial="SN-1")
    return Device(host_id="srv-test", device_type=DeviceType.RAID, pci_address=pci_address)


# ---------------------------------------------------------------------- #
# 1) 命令构造：三种现场 BDF 形态都收敛到同一个 ``-s``
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0000:41:00.0", "lspci -nnD -s 0000:41:00.0"),  # lspci
        ("0000:41:00:0", "lspci -nnD -s 0000:41:00.0"),  # storcli 四段全冒号
        ("41:00.0", "lspci -nnD -s 0000:41:00.0"),  # 三段短形态（无 domain）
        ("0100:41:00.0", "lspci -nnD -s 0100:41:00.0"),  # 非 0 domain 原样保留
    ],
)
def test_presence_command_selects_the_target_bdf(raw: str, expected: str) -> None:
    assert lspci_presence_command(raw) == expected


@pytest.mark.parametrize("raw", [None, "", "   ", "not-a-bdf", "0000:41:00.8"])
def test_presence_command_falls_back_to_the_whole_machine(raw: str | None) -> None:
    """畸形 BDF 不进 ``-s``：解析失败会让 ``lspci`` 退出 1，而调用方把"命令失败"保守判成"设备仍在"。"""
    assert lspci_presence_command(raw) == LSPCI_PRESENCE_COMMAND
    assert " -s " not in lspci_presence_command(raw)


# ---------------------------------------------------------------------- #
# 2) 收窄后判定不变（四个具体 Adapter 各走一遍，顺带钉住 import 接线）
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("cls", _ADAPTERS)
def test_probe_narrows_the_command_and_still_sees_the_device(cls) -> None:
    executor = _FakeExecutor(stdout="0000:41:00.0 Class [0104]: Device [1ff2:30a2]\n")
    assert _adapter(cls, executor).probe_pci_presence(_device("0000:41:00.0")) is True
    assert executor.commands == ["lspci -nnD -s 0000:41:00.0"]


@pytest.mark.parametrize("cls", _ADAPTERS)
def test_probe_reports_missing_when_the_filter_matches_nothing(cls) -> None:
    """``-s`` 选不中 → 空输出 + 退出码 0（``lspci.c`` 的 ``seen_errors`` 没置位）→ 判不可见。"""
    executor = _FakeExecutor(stdout="", return_code=0)
    assert _adapter(cls, executor).probe_pci_presence(_device("0000:41:00.0")) is False
    assert executor.commands == ["lspci -nnD -s 0000:41:00.0"]


@pytest.mark.parametrize("cls", _ADAPTERS)
def test_probe_still_treats_a_failed_command_as_present(cls) -> None:
    """通道故障 / 目标机没有 lspci 不得误判成砖卡 —— 改前如此，改后不变（§14 约束 7）。"""
    executor = _FakeExecutor(stdout="", return_code=127)
    assert _adapter(cls, executor).probe_pci_presence(_device("0000:41:00.0")) is True


def test_probe_without_a_bdf_issues_no_command() -> None:
    executor = _FakeExecutor()
    assert _adapter(LinkdataRAIDAdapter, executor).probe_pci_presence(_device(None)) is True
    assert executor.commands == []
