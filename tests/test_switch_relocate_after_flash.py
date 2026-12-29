"""PCIe Switch 升级后 BDF 重新枚举 —— 升级后验证必须认得出同一张卡。

现场事实（2026-12-29，srv-010 / 172.17.235.251，Stars C82 PSW 63104，ps3cli 3.9.0.4）：
刷写 3.9.0.4 成功后 PCIe 重新枚举，Switch 的 BDF 从 ``0000:23:00.0`` 变成新地址
（lspci 上出现 30:00.0 / 31:00.0），而 ``ps3cli /pswN show pcieswinfo`` 仍是唯一一条
``/psw0``。旧实现按"老 BDF 在不在"判存在性 → 判 ``DEVICE_LOST``（CRITICAL）；
即便过了这一步，升级后重发现按 device_id（BDF 派生）/ BDF / 序列号也全落空
（序列号可能是多颗物料共用的出厂值 ``P020100110000000``）→ 拿不到实测版本。

本模块钉住四件事：

1. ``Ps3SwitchAdapter.relocate_after_flash`` 用**逻辑索引**把卡认回来、用**新 BDF** 重建快照；
2. 认不回来（索引解析不出 / 编号消失 / 序列号不符 / BDF 没变）一律 ``None``（fail-closed）；
3. 多颗共用出厂 SN 时按**索引**而不是按序列号区分（psw1 → 31:00.0，不是 30:00.0）；
4. ``TaskRunner._probe_presence`` / ``_presence_probe`` 接上它并留痕，之后重发现按新 BDF 命中。
"""

from __future__ import annotations

import re
from datetime import datetime, timezone
from pathlib import Path

import pytest

from firmware_manager.adapters.linkdata.switch import Ps3SwitchAdapter
from firmware_manager.config import Settings
from firmware_manager.constants import Component, DeviceType, TaskFsmState
from firmware_manager.core.executor.runner import TaskRunner
from firmware_manager.core.models.adapter_result import AdapterResult
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import TaskComponent, UpgradeTask
from firmware_manager.identity import derive_device_id
from firmware_manager.paths import Layout
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20261229T100000-GERRY-PC-001"
_HOST_ID = "srv-010"
_OLD_BDF = "0000:23:00.0"
_NEW_BDF = "0000:30:00.0"
#: 多颗物料共用的出厂原始序列号（现场原话："有些 Serial Number 使用的出厂原始值"）。
_SHARED_SN = "P020100110000000"


class _SwitchExecutor:
    """ps3cli 模拟器：``bdfs`` 可按编号改（模拟刷写后重新枚举）。"""

    def __init__(self, bdfs: list[str], serial: str = _SHARED_SN) -> None:
        self.bdfs = list(bdfs)
        self.serial = serial
        self.commands: list[str] = []

    def run(self, command: str, *, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        match = re.search(r"/psw(\d+)\s+(show\s+\w+)$", command)
        if match is None:
            # 工具路径探测（test -x …）：回"没探到"，让命令原样下发。
            return CommandResult(command=command, return_code=1, stdout="", raw_stdout="")
        index, sub = int(match.group(1)), match.group(2).strip()
        if index >= len(self.bdfs):
            return CommandResult(command=command, return_code=1, stdout="", raw_stdout="")
        bdf = self.bdfs[index]
        if sub == "show pcieswinfo":
            text = (
                "CLI Version      = 3.9.0.4\n"
                f"PCIe Switch {index} ({bdf}):\n"
                "    Status      = Success\n"
                "    Vendor Name   = Stars\n"
                "    Product Name  = Stars PSW63104\n"
                "        Vendor ID                         = 0x1eb6\n"
                f"        Device ID                         = 0x601{index}\n"
                "        FW Version                        = 3.9.0.4\n"
            )
        elif sub == "show mfginfo":
            text = (
                f"PCIe Switch {index} ({bdf}):\n"
                "    Status      = Success\n"
                f"        |Serial Number |{self.serial}|        \n"
            )
        else:
            # 本版 ps3cli 没有 show all / show dualimage → rc=1 + 帮助页。
            return CommandResult(
                command=command,
                return_code=1,
                stdout="List of commands: show set get\n",
                raw_stdout="",
            )
        return CommandResult(command=command, return_code=0, stdout=text, raw_stdout=text)


def _adapter(executor: _SwitchExecutor) -> Ps3SwitchAdapter:
    return Ps3SwitchAdapter(ssh=None, sftp=None, executor=executor, settings=Settings())


def _switch_device(
    *, bdf: str | None = _OLD_BDF, alias: str = "psw0", serial: str = _SHARED_SN
) -> Device:
    """计划期快照里的那台 Switch（device_id 按 BDF + serial 派生）。"""
    return Device(
        host_id=_HOST_ID,
        device_type=DeviceType.SWITCH,
        vendor="Stars",
        model="Stars C82 PSW 63104",
        pci_address=bdf,
        serial=serial,
        controller_index_raw=alias,
        adapter="Ps3SwitchAdapter",
        firmware_version="3.8.0.4",
    )


# ======================================================================
# 1. 适配器：按逻辑索引重定位，身份由新 BDF 派生
# ======================================================================
def test_relocate_returns_snapshot_with_new_bdf() -> None:
    """重定位成功：BDF 换新、device_id 按新 BDF 重新派生，序列号/别名/版本原样保留。"""
    executor = _SwitchExecutor([_NEW_BDF])
    adapter = _adapter(executor)
    planned = _switch_device()

    moved = adapter.relocate_after_flash(planned)

    assert moved is not None, "按 /psw0 重读 pcieswinfo 应能拿到新 BDF"
    assert moved.pci_address == _NEW_BDF
    assert moved.device_id == derive_device_id(pci_address=_NEW_BDF, serial=_SHARED_SN)
    assert moved.device_id == "d-0000_30_00_0-P020100110000000"
    assert moved.serial == planned.serial
    assert moved.controller_index_raw == "psw0"
    assert moved.firmware_version == "3.8.0.4", "版本必须由升级后重发现去读，这里不冒充实测"


def test_relocate_returns_none_for_non_switch_alias() -> None:
    """别名不是 /psw 形态（如 c0）→ 认不回来，返回 None（不猜编号）。"""
    adapter = _adapter(_SwitchExecutor([_NEW_BDF]))

    assert adapter.relocate_after_flash(_switch_device(alias="c0")) is None


def test_relocate_returns_none_when_switch_index_gone() -> None:
    """卡真的不在了（/psw0 也 rc=1）→ None，交给 DEVICE_LOST 重探测窗口。"""
    adapter = _adapter(_SwitchExecutor([]))

    assert adapter.relocate_after_flash(_switch_device()) is None


def test_relocate_returns_none_when_serial_differs() -> None:
    """同编号但序列号不同 = 不是同一张卡（编号可能被重排）→ fail-closed。"""
    adapter = _adapter(_SwitchExecutor([_NEW_BDF], serial="PSWSN9999"))

    assert adapter.relocate_after_flash(_switch_device()) is None


def test_relocate_returns_none_when_bdf_unchanged() -> None:
    """BDF 没变不算重定位（真丢失时不能让这条兜底把 DEVICE_LOST 吞掉）。"""
    adapter = _adapter(_SwitchExecutor([_OLD_BDF]))

    assert adapter.relocate_after_flash(_switch_device()) is None


def test_relocate_drops_pre_flash_cache() -> None:
    """刷写前枚举过的快照必须作废 —— 否则读回来的是老 BDF，等于什么都没做。"""
    executor = _SwitchExecutor([_OLD_BDF])
    adapter = _adapter(executor)
    planned = _switch_device()

    found = adapter.discover()
    assert found.is_success and found.payload["devices"][0]["pci_address"] == _OLD_BDF

    executor.bdfs = [_NEW_BDF]  # 刷写完成 → PCIe 重新枚举
    moved = adapter.relocate_after_flash(planned)

    assert moved is not None and moved.pci_address == _NEW_BDF


def test_relocate_distinguishes_two_switches_sharing_factory_serial() -> None:
    """两颗共用出厂 SN 的 Switch：必须按**逻辑索引**区分（psw1 → 31:00.0，不是 30:00.0）。"""
    executor = _SwitchExecutor([_NEW_BDF, "0000:31:00.0"])
    adapter = _adapter(executor)
    planned = _switch_device(bdf="0000:24:00.0", alias="psw1")

    moved = adapter.relocate_after_flash(planned)

    assert moved is not None
    assert moved.pci_address == "0000:31:00.0", "按序列号取第一个候选会认错卡"


# ======================================================================
# 2. TaskRunner：探测接入重定位 + 留痕 + 之后按新 BDF 重发现
# ======================================================================
class _RelocatingStubAdapter:
    """只实现两个动作：老 BDF 不可见 + 按逻辑索引重定位到新 BDF。"""

    def __init__(self, relocated: Device | None) -> None:
        self.relocated = relocated
        self.probed: list[str] = []

    def probe_pci_presence(self, device: Device) -> bool:
        self.probed.append(device.pci_address or "")
        return False

    def relocate_after_flash(self, device: Device) -> Device | None:
        return self.relocated


class _NoRelocateStubAdapter:
    """没有 relocate_after_flash 能力的 Adapter（HBA / RAID / NIC）—— 行为必须一字不变。"""

    def probe_pci_presence(self, device: Device) -> bool:
        return False


class _PresentStubAdapter:
    """普通 Adapter：BDF 还在总线上（probe 直接判在）。"""

    def probe_pci_presence(self, device: Device) -> bool:
        return True


def _raid_device() -> Device:
    """非 Switch 形态的对照设备（RAID 控制器，逻辑索引 c0）。"""
    return Device(
        host_id=_HOST_ID,
        device_type=DeviceType.RAID,
        vendor="linkdata",
        model="3260-16i",
        pci_address=_OLD_BDF,
        serial="2500212730000016",
        controller_index_raw="c0",
        adapter="LinkdataRAIDAdapter",
        firmware_version="2.8.0.2",
    )


class _RecordingRunner(TaskRunner):
    """记录 ``_emit`` 的文案：重定位必须留痕（BDF 老 → 新）。"""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.events: list[str] = []

    def _emit(self, task, name, **kwargs):
        self.events.append(str(kwargs.get("message", "")))
        return super()._emit(task, name, **kwargs)


def _runner(tmp_path: Path, device: Device) -> _RecordingRunner:
    return _RecordingRunner(
        job=UpgradeJob(
            job_id=_JOB_ID,
            name="switch-relocate",
            created_by="tester@GERRY-PC",
            controller_host="GERRY-PC",
            created_at=datetime.now(timezone.utc),
            host_ids=(_HOST_ID,),
        ),
        host=Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root"),
        device=device,
        settings=Settings(),
        state=None,  # 不落库：无 StateManager 时 _emit/_transition 照样过 FSM 校验
        repo=None,
        layout=Layout(root=tmp_path),
    )


def _relocated(planned: Device) -> Device:
    return planned.model_copy(
        update={
            "pci_address": _NEW_BDF,
            "device_id": derive_device_id(pci_address=_NEW_BDF, serial=planned.serial),
        }
    )


def _presence_task(planned: Device) -> UpgradeTask:
    return UpgradeTask(
        task_id="TASK-001",
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=planned.device_id or "",
        state=TaskFsmState.DEVICE_PRESENCE_PROBE,
        components=(TaskComponent(component=Component.FIRMWARE, target_version="3.9.0.4"),),
    )


def test_probe_presence_relocates_when_old_bdf_is_gone(tmp_path: Path) -> None:
    """老 BDF 消失但重定位成功 → 探测算"在"，并把快照换成新 BDF（不再进 DEVICE_LOST 窗口）。"""
    planned = _switch_device()
    runner = _runner(tmp_path, planned)
    stub = _RelocatingStubAdapter(_relocated(planned))
    runner._adapter = stub

    assert runner._probe_presence() is True
    assert stub.probed == [_OLD_BDF]
    assert runner._live_device is not None and runner._live_device.pci_address == _NEW_BDF


def test_probe_presence_without_relocation_capability_stays_false(tmp_path: Path) -> None:
    """没有重定位能力的 Adapter（RAID/HBA/NIC）行为一字不变：仍判不可见。"""
    runner = _runner(tmp_path, _switch_device())
    runner._adapter = _NoRelocateStubAdapter()

    assert runner._probe_presence() is False
    assert runner._live_device is None


def test_probe_presence_stays_false_when_relocation_fails(tmp_path: Path) -> None:
    """有方法但认不回来（返回 None）→ 仍判不可见，交回 DEVICE_LOST 重探测窗口。"""
    runner = _runner(tmp_path, _switch_device())
    runner._adapter = _RelocatingStubAdapter(None)

    assert runner._probe_presence() is False
    assert runner._live_device is None


def test_presence_probe_emits_reenumeration_event(tmp_path: Path) -> None:
    """重定位成功要留痕：一条事件里同时给出老 BDF、新 BDF 与认定依据（逻辑索引）。"""
    planned = _switch_device()
    runner = _runner(tmp_path, planned)
    runner._adapter = _RelocatingStubAdapter(_relocated(planned))

    after = runner._presence_probe(_presence_task(planned))

    assert after.state is TaskFsmState.VERIFYING
    assert any(
        "重新枚举" in message and _OLD_BDF in message and _NEW_BDF in message
        for message in runner.events
    ), runner.events


def test_reenumeration_event_is_switch_relocation_only(tmp_path: Path) -> None:
    """非 Switch 品类不打「重新枚举」事件 —— 即使 live 快照的 BDF 与计划快照不同。

    （例如 RAID 卡靠 serial 兜底匹配到另一 BDF 的候选：那是既有路径，本轮不得改变
    它的行为/事件；「重新枚举」只属于"真的走过 Switch 重定位"这条新路径。）
    """
    planned = _raid_device()
    runner = _runner(tmp_path, planned)
    runner._live_device = planned.model_copy(
        update={
            "pci_address": _NEW_BDF,
            "device_id": derive_device_id(pci_address=_NEW_BDF, serial=planned.serial),
        }
    )
    runner._adapter = _PresentStubAdapter()

    after = runner._presence_probe(_presence_task(planned))

    assert after.state is TaskFsmState.VERIFYING
    assert not any("重新枚举" in message for message in runner.events), runner.events


def test_refresh_after_relocation_matches_by_new_bdf(tmp_path: Path, monkeypatch) -> None:
    """重定位后重发现必须命中新 BDF 那台 —— 序列号是共用出厂值，不能当唯一依据。"""
    planned = _switch_device()
    runner = _runner(tmp_path, planned)
    runner._live_device = _relocated(planned)
    discovered = _switch_device(bdf=_NEW_BDF).model_copy(update={"firmware_version": "3.9.0.4"})
    monkeypatch.setattr(
        runner, "_run_discovery", lambda: AdapterResult.ok(payload={"devices": [discovered]})
    )

    assert runner._refresh_live_device() is discovered
