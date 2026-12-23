"""刷写前校验窗口内的"控制器明细"只读一次（V1.23 现场：JOB-20260930T031548）。

现场 ``pre_flash.log`` 里是**两条逐字相同**的命令，相隔 1.4 秒::

    [03:15:54.534] PRE_FLASH … ps3cli /call show all
    [03:15:55.944] PRE_FLASH … ps3cli /call show all

它们来自两个**不同的**只读校验，各自去 Adapter 要了一次同样的输出：

1. ``_check_controller_index_drift`` → ``resolve_controller_index``（cIndex 复校）；
2. ``_controller_model_mismatch`` → ``_binding_evidence`` → ``controller_binding_of``（型号复核）。

``_binding_evidence`` 的缓存只覆盖了第三条（绑定留痕），前两条之间没有共享 ——
因为 ``_controller_detail_text()`` 每次都新发命令。现在给它加了**窗口内**快照缓存，
由 ``TaskRunner._upgrade`` 在进入窗口时用 ``reset_controller_snapshot()`` 显式切分。

**为什么必须"显式切分"而不是简单缓存**：``_controller_detail_text`` 在发现期
（``discover``）与备份期（``_index_for``）也会被读。若沿用那份文本，cIndex 复校就
变成"拿旧文本跟自己比"、恒相等 —— ``CONTROLLER_INDEX_DRIFT`` 静默失效，
而它拦的是"命令打到另一张卡上"这类不可逆错误。第二个用例专门钉这一点。

负向验证：删掉 ``runner._upgrade`` 里那句 ``adapter.reset_controller_snapshot()``，
``test_pre_flash_recheck_is_a_fresh_read_not_the_discovery_snapshot`` 立刻变红
（复校读到旧快照，c0 == c0，漂移报不出来）；去掉 ``_controller_detail_text`` 的缓存，
第一个用例变红。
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
    ControllerMode,
    DeviceType,
    HealthStatus,
    TaskFsmState,
)
from firmware_manager.core.executor.runner import TaskRunner
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.remote_event import RemoteRecord, RemoteRecordKind
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.paths import Layout
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20260930T031548-GERRY-PC-001"
_TASK_ID = "TASK-001"
_HOST_ID = "srv-003"
_DEVICE_ID = "d-0000_81_00_0-P020100300000142"
_BDF = "0000:81:00.0"
_SERIAL = "P020100300000142"

#: 与随包发布的 ``config/products.yaml`` 里 Linkdata RAID 那几行逐字一致。
_TABLE_COMMAND = "ps3cli /c{c_index} download file={remote_fw} ResetNow"


def _show_all(*, controller: int, bdf: str) -> str:
    """一份 ``ps3cli /call show all`` 回显：单个控制器块，BDF 挂在它名下。

    ``controller`` 就是这一块自称的编号 —— 用它来构造"两次解析不一致"的场景。
    """
    return (
        "CLI Version      = 2.10.0.7 Sep 23 2026 13:41:55\n"
        "Operating System = Linux 5.14.0-162.6.1.el9_1.x86_64\n"
        f"Controller {controller}:\n"
        "------------\n"
        "    Status      = Success\n"
        "    Description = None\n"
        "    Basics:\n"
        "    ------\n"
        f"        Controller                   = {controller}\n"
        "        Brand                        = Linkdata\n"
        "        Product Name                 = 2230-18i\n"
        f"        Serial Number                = {_SERIAL}\n"
        "    Version:\n"
        "    -------\n"
        "        Firmware Version   = 2.10.0.6\n"
        "    Bus:\n"
        "    ---\n"
        f"        PCI Address      = {bdf}\n"
        "        Vendor ID        = 0x1ff2\n"
    )


# ---------------------------------------------------------------------- #
# 假远端通道
# ---------------------------------------------------------------------- #
class _ScriptedExecutor:
    """按顺序回答 ``show all``；用尽后重复最后一份（并把每条命令回灌给真实观察点）。"""

    def __init__(self, on_command: Any, responses: list[str]) -> None:
        self.on_command = on_command
        self.responses = list(responses)
        self.show_all_calls = 0

    def _emit(
        self,
        command: str,
        kind: RemoteRecordKind,
        *,
        return_code: int | None = 0,
        output: str | None = None,
    ) -> None:
        self.on_command(
            RemoteRecord(
                at="2026-09-30T03:15:54.534517+00:00",
                kind=kind,
                command=command,
                return_code=return_code,
                output=output,
            )
        )

    def run(self, command: str, *, timeout: int | None = None) -> CommandResult:
        if "show all" in command:
            index = min(self.show_all_calls, len(self.responses) - 1)
            output = self.responses[index]
            self.show_all_calls += 1
        else:
            output = ""
        self._emit(command, RemoteRecordKind.RUN, output=output)
        return CommandResult(command=command, return_code=0, stdout=output, raw_stdout=output)

    def submit(self, command: str, *, job_id: str, task_id: str, remote_dir: str) -> Any:
        self._emit(command, RemoteRecordKind.SUBMIT, return_code=None)
        return SimpleNamespace(command=command)

    def poll_until_done(self, pending: Any, *, deadline_seconds: int) -> Any:
        self._emit(pending.command, RemoteRecordKind.POLL, output="Status = Success")
        return SimpleNamespace(ok=True, return_code=0, timed_out=False)

    def tail(self, pending: Any, *, lines: int) -> str:
        return "Status = Success"

    def truth_check_required(self, result: Any) -> bool:
        return False


class _StubSFTP:
    def __init__(self, digest: str) -> None:
        self.digest = digest

    def remote_sha256(self, remote_path: str) -> str:
        return self.digest


class _RecordingRunner(TaskRunner):
    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.records: list[RemoteRecord] = []

    def _write_remote_log(self, record: RemoteRecord) -> None:
        self.records.append(record)


# ---------------------------------------------------------------------- #
# 夹具
# ---------------------------------------------------------------------- #
def _device(*, controller_index_raw: str = "c0") -> Device:
    return Device(
        device_id=_DEVICE_ID,
        host_id=_HOST_ID,
        device_type=DeviceType.RAID,
        vendor="Linkdata",
        model="2230-18i",
        pci_address=_BDF,
        pci_vendor_id="1ff2",
        pci_device_id="20a2",
        controller_mode=ControllerMode.RAID,
        controller_index_raw=controller_index_raw,
        firmware_version="2.10.0.6",
        health=HealthStatus.OPTIMAL,
        adapter="LinkdataRAIDAdapter",
    )


def _manifest() -> FirmwareManifest:
    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": "linkdata-2230-18i-2.10.0.7",
            "vendor": "Linkdata",
            "device_type": "hba",
            "adapter": "LinkdataRAIDAdapter",
            "identity": {"pci": [{"vendor": "1ff2", "device": "20a2"}]},
            "target_version": "2.10.0.7",
            "version": {"field": "Firmware Version", "regex": r"Firmware Version\s*=\s*([0-9.]+)"},
            "firmware": {"file": "firmware/2230-18i.bin", "sha256": "a" * 64},
            "upgrade": {"tool": "ps3cli", "min_tool_version": "1.0.0", "params": {}},
            "verify": {"expected_version": "2.10.0.7"},
            "rollback": {"supported": False},
            "reboot_required": False,
            "risk_level": "high",
        }
    )


def _drive(
    tmp_path: Path,
    responses: list[str],
    *,
    controller_index_raw: str = "c0",
    prefill_snapshot: bool = False,
    on_adapter: Any = None,
) -> tuple[UpgradeTask, list[RemoteRecord], LinkdataRAIDAdapter]:
    """把 Task 停在 ``FLASH_BOUNDARY`` 上，只驱动**真实的** ``_upgrade``。

    ``prefill_snapshot=True`` 时先手工读一次控制器明细，模拟"发现期 / 备份期已经读过"
    —— 用来验证刷写前窗口不会复用那份旧快照。
    """
    settings = Settings()
    layout = Layout(root=tmp_path)
    device = _device(controller_index_raw=controller_index_raw)
    manifest = _manifest()

    context = AdapterContext.build(layout=layout, job_id=_JOB_ID, task_id=_TASK_ID).bind(
        flash_command=_TABLE_COMMAND
    )

    runner = _RecordingRunner(
        job=SimpleNamespace(job_id=_JOB_ID),
        host=SimpleNamespace(id=_HOST_ID),
        device=device,
        settings=settings,
        state=None,
        repo=None,
        layout=layout,
    )
    adapter = LinkdataRAIDAdapter(
        ssh=SimpleNamespace(),
        sftp=_StubSFTP(manifest.firmware.sha256),
        executor=_ScriptedExecutor(runner._note_remote, responses),
        settings=settings,
    )
    adapter.bind_context(context)
    runner._adapter = adapter
    runner._manifest = manifest
    runner._live_device = device

    if on_adapter is not None:
        on_adapter(adapter)
    if prefill_snapshot:
        adapter.resolve_controller_index(device.pci_address)

    task = UpgradeTask(
        task_id=_TASK_ID,
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=device.device_id,
        pci_address=device.pci_address,
        current_version="2.10.0.6",
        original_version="2.10.0.6",
        target_version="2.10.0.7",
        state=TaskFsmState.FLASH_BOUNDARY,
    )
    return runner._upgrade(task), runner.records, adapter


def _show_all_records(records: list[RemoteRecord]) -> list[RemoteRecord]:
    return [record for record in records if "/call show all" in record.command]


# ---------------------------------------------------------------------- #
# 1. 窗口内只发一条
# ---------------------------------------------------------------------- #
def test_pre_flash_window_issues_exactly_one_controller_show_all(tmp_path: Path) -> None:
    """cIndex 复校 + 型号复核 + 绑定留痕，三条校验共用**一条** ``/call show all``。

    修之前是两条（绑定留痕靠 ``_binding_evidence`` 的缓存消掉了第三条）。
    """
    task, records, _adapter = _drive(tmp_path, [_show_all(controller=0, bdf=_BDF)])

    guards = _show_all_records(records)
    assert len(guards) == 1, (
        f"刷写前发了 {len(guards)} 条重复的 show all：{[r.command for r in guards]}"
    )
    assert task.state is TaskFsmState.REBOOT_DECISION, task.error_message


def test_the_single_command_still_covers_both_checks(tmp_path: Path) -> None:
    """共用一条命令 ≠ 少做一次校验：cIndex 复校与型号复核都必须真的跑过。

    这是"省命令"与"省校验"的分界线 —— 只数命令条数会把两者混为一谈。
    """
    seen: list[str] = []

    def _spy(adapter: LinkdataRAIDAdapter) -> None:
        original = adapter.controller_binding_of
        adapter.controller_binding_of = lambda pci: (seen.append(pci), original(pci))[1]  # type: ignore[method-assign]

    task, records, _adapter = _drive(tmp_path, [_show_all(controller=0, bdf=_BDF)], on_adapter=_spy)

    assert task.state is TaskFsmState.REBOOT_DECISION, task.error_message
    assert seen == [_BDF], "型号复核（controller_binding_of）没有跑"
    assert [record for record in records if "download file=" in record.command], (
        "flash 命令没下发 —— 只读守卫没走完"
    )


# ---------------------------------------------------------------------- #
# 2. 窗口边界：不复用发现期 / 备份期的旧快照（负向验证的核心）
# ---------------------------------------------------------------------- #
def test_pre_flash_recheck_is_a_fresh_read_not_the_discovery_snapshot(tmp_path: Path) -> None:
    """下发前那次 cIndex 解析必须是**新读**，否则 ``CONTROLLER_INDEX_DRIFT`` 形同虚设。

    构造：先手工读一次（自称 ``Controller = 0``）把快照填上，随后目标机改口
    说同一个 BDF 属于 ``Controller = 1``，而发现期快照是 ``c0``。
    只要刷写前那次是**新读**，就必然报漂移；若复用了旧文本，两边都是 c0、静默放行。

    删掉 ``runner._upgrade`` 里的 ``adapter.reset_controller_snapshot()``，本用例变红。
    """
    task, records, _adapter = _drive(
        tmp_path,
        [_show_all(controller=0, bdf=_BDF), _show_all(controller=1, bdf=_BDF)],
        controller_index_raw="c0",
        prefill_snapshot=True,
    )

    # 无 StateManager 时 ``_transition`` 只校验 FSM、不写 error_code，故以"状态 + 有没有
    # 越过 flash"作判据：漂移在只读守卫里就被拦下，flash 一条都不该发。
    assert task.state is TaskFsmState.UPGRADE_FAILED, (
        f"cIndex 漂移没被拦下（state={task.state}）—— "
        "说明下发前那次解析复用了旧快照，这道防线已经失效"
    )
    assert not [record for record in records if "download file=" in record.command], (
        "cIndex 漂移之后仍然下发了 flash —— 命令可能打到另一张卡上"
    )


def test_a_stable_controller_index_still_passes(tmp_path: Path) -> None:
    """反向：两次读到的都是 c0 时不该误报漂移（护栏不能靠"总是报错"来通过）。"""
    task, records, _adapter = _drive(
        tmp_path,
        [_show_all(controller=0, bdf=_BDF), _show_all(controller=0, bdf=_BDF)],
        controller_index_raw="c0",
        prefill_snapshot=True,
    )

    assert task.state is TaskFsmState.REBOOT_DECISION, (
        f"稳定不漂的 cIndex 被误判成失败：state={task.state}"
    )
    assert [record for record in records if "download file=" in record.command]


# ---------------------------------------------------------------------- #
# 3. Adapter 层的缓存语义（不依赖 runner）
# ---------------------------------------------------------------------- #
def _bare_adapter(tmp_path: Path, responses: list[str]) -> LinkdataRAIDAdapter:
    layout = Layout(root=tmp_path)
    adapter = LinkdataRAIDAdapter(
        ssh=SimpleNamespace(),
        sftp=_StubSFTP("a" * 64),
        executor=_ScriptedExecutor(lambda _record: None, responses),
        settings=Settings(),
    )
    adapter.bind_context(AdapterContext.build(layout=layout, job_id=_JOB_ID, task_id=_TASK_ID))
    return adapter


def test_resolve_and_binding_share_one_snapshot(tmp_path: Path) -> None:
    """``resolve_controller_index`` 与 ``controller_binding_of`` 同一份快照只读一次。"""
    adapter = _bare_adapter(tmp_path, [_show_all(controller=0, bdf=_BDF)])

    resolved = adapter.resolve_controller_index(_BDF)
    binding = adapter.controller_binding_of(_BDF)

    assert resolved.is_success and resolved.payload["controller_index"] == "c0"
    assert binding is not None and binding.get("controller_index") == "c0"
    assert adapter._executor.show_all_calls == 1, (
        "两次读取各发了一条命令 —— 缓存没生效"
    )


def test_reset_forces_the_next_read_to_hit_the_wire(tmp_path: Path) -> None:
    """``reset_controller_snapshot()`` 之后必须重新下发 —— 这就是窗口切分的手段。"""
    adapter = _bare_adapter(tmp_path, [_show_all(controller=0, bdf=_BDF)])

    adapter.resolve_controller_index(_BDF)
    assert adapter._executor.show_all_calls == 1

    adapter.reset_controller_snapshot()
    adapter.resolve_controller_index(_BDF)

    assert adapter._executor.show_all_calls == 2, (
        "清空快照后仍然走了缓存 —— 窗口切分没生效"
    )
