"""刷写阶段的**命令归属**与**命令内容**（现场反馈 JOB-20260924T090739）。

现场反馈原文（GUI 日志页）::

    [17:07:48] [172.17.235.30] 刷写固件　172.17.235.30　成功
      · $ cd /tmp/fwmanager/dist && /tmp/fwmanager/dist/ps3cli /call show all

据此怀疑"刷写命令被写成了 ``show all``"。翻 ``upgrade.log`` 后结论是
**命令没错、阶段标签错了**：

* 那条 ``ps3cli /call show all`` 是下发 flash **之前**的 cIndex 复校
  （``TaskRunner._check_controller_index_drift`` → ``LinkdataRAIDAdapter.
  resolve_controller_index``），**只读**；而 ``_upgrade`` 一进来就把 ``_stage``
  置成 ``UPGRADE``，于是它被记成「刷写固件」—— 而真正的 flash 命令（下面第 2 例
  断言的那一行）在同一份日志里晚了约三分钟才出现。
* 真正下发的那一行**逐字等于** ``products.yaml`` 的 ``upgrade_command`` 填完
  占位符的样子，没有任何被自动追加的参数。

两个用例分别钉住这两件事。判据全部取自**真实链路**：夹具只替换远端通道
（``_FakeExecutor``）与落盘（``_write_remote_log``），``_note_remote`` 这个
"盖 stage 的地方"保持真实实现 —— 换成自己造记录，本用例就什么也验不到了。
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
    TaskStage,
)
from firmware_manager.core.executor.runner import TaskRunner
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.remote_event import RemoteRecord, RemoteRecordKind
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.paths import Layout
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20260924T090739-GERRY-PC-001"
_TASK_ID = "TASK-002"
_HOST_ID = "srv-003"
_DEVICE_ID = "d-0000_81_00_1-P020100300000142"

#: 与随包发布的 ``config/products.yaml`` 里 Linkdata RAID 那几行逐字一致。
_TABLE_COMMAND = "ps3cli /c{c_index} download file={remote_fw} ResetNow"

#: 现场 ``ps3cli /call show all`` 的回显（照 JOB-20260924T090739 的 ``upgrade.log``
#: 抄下来，只砍掉与判定无关的行）。
#:
#: 两个细节必须保住，否则本用例会以"复校失败"的形式假红：
#:
#: * 身份字段是 ``Controller = N``（段头 ``Controller 0:`` **不是**身份），
#:   而 ``/call show all`` 里 ``Controller = N`` 每个控制器出现两次（表头 + Basics），
#:   切块逻辑靠"同索引合并"处理；
#: * ``PCI Address`` 写在 ``Bus:`` 段里，形如 ``0000:81:00.0``。
_SHOW_ALL = """\
CLI Version      = 2.10.0.6 Sep 08 2026 14:05:58
Operating System = Linux 5.14.0-162.6.1.el9_1.x86_64
Controller 0:
------------
    Status      = Success
    Description = None
    Basics:
    ------
        Controller                   = 0
        Brand                        = Linkdata
        Product Name                 = 2230-18i
        Serial Number                = P020100300000000
    Version:
    -------
        Firmware Version   = 2.10.0.6
    Bus:
    ---
        PCI Address      = 0000:81:00.0
        Vendor ID        = 0x1ff2
Controller 1:
------------
    Status      = Success
    Description = None
    Basics:
    ------
        Controller                   = 1
        Brand                        = Linkdata
        Product Name                 = 3260-10i
        Serial Number                = P020100300000142
    Version:
    -------
        Firmware Version   = 2.10.0.6
    Bus:
    ---
        PCI Address      = 0000:81:00.1
        Vendor ID        = 0x1ff2
"""


# ---------------------------------------------------------------------- #
# 假远端通道：按命令回固定输出，并把每条命令回灌给**真实**观察点
# ---------------------------------------------------------------------- #
class _FakeExecutor:
    """只负责"回答"与"上报"，不做任何判断。

    ``on_command`` 传的就是 ``TaskRunner._note_remote``：本用例要验的正是它盖的
    ``stage``，所以必须走真实观察点。
    """

    def __init__(self, on_command: Any, show_all: str) -> None:
        self.on_command = on_command
        self.show_all = show_all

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
                at="2026-09-24T09:07:48.753312+00:00",
                kind=kind,
                command=command,
                return_code=return_code,
                output=output,
            )
        )

    def run(self, command: str, *, timeout: int | None = None) -> CommandResult:
        output = self.show_all if "show all" in command else ""
        self._emit(command, RemoteRecordKind.RUN, output=output)
        return CommandResult(command=command, return_code=0, stdout=output, raw_stdout=output)

    def submit(self, command: str, *, job_id: str, task_id: str, remote_dir: str) -> Any:
        # 真实实现里 SUBMIT 这一条就是"下发那一刻"——命令文本与最终执行的一字不差。
        self._emit(command, RemoteRecordKind.SUBMIT, return_code=None, output=None)
        return SimpleNamespace(command=command)

    def poll_until_done(self, pending: Any, *, deadline_seconds: int) -> Any:
        self._emit(pending.command, RemoteRecordKind.POLL, output="Status = Success")
        return SimpleNamespace(ok=True, return_code=0, timed_out=False)

    def tail(self, pending: Any, *, lines: int) -> str:
        return "Status = Success"

    def truth_check_required(self, result: Any) -> bool:
        return False


class _StubSFTP:
    """只回答"远端文件哈希"—— ``upgrade`` 下发前要做一次复校。"""

    def __init__(self, digest: str) -> None:
        self.digest = digest

    def remote_sha256(self, remote_path: str) -> str:
        return self.digest


class _RecordingRunner(TaskRunner):
    """只截流"落盘"这一步；``_note_remote``（盖 ``stage`` 的地方）保持真实。"""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.records: list[RemoteRecord] = []

    def _write_remote_log(self, record: RemoteRecord) -> None:
        self.records.append(record)


# ---------------------------------------------------------------------- #
# 夹具
# ---------------------------------------------------------------------- #
def _device() -> Device:
    return Device(
        device_id=_DEVICE_ID,
        host_id=_HOST_ID,
        device_type=DeviceType.RAID,
        vendor="Linkdata",
        model="3260-10i",
        pci_address="0000:81:00.1",
        pci_vendor_id="1ff2",
        pci_device_id="30a2",
        controller_mode=ControllerMode.RAID,
        controller_index_raw="c1",
        firmware_version="2.10.0.6",
        health=HealthStatus.OPTIMAL,
        adapter="LinkdataRAIDAdapter",
    )


def _manifest() -> FirmwareManifest:
    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": "linkdata-3260-10i-2.9-to-2.10",
            "vendor": "Linkdata",
            "device_type": "raid",
            "adapter": "LinkdataRAIDAdapter",
            "identity": {"pci": [{"vendor": "1ff2", "device": "30a2"}]},
            "target_version": "2.10.0.6",
            "version": {"field": "Firmware Version", "regex": r"Firmware Version\s*=\s*([0-9.]+)"},
            "firmware": {"file": "firmware/3260-10i.bin", "sha256": "a" * 64},
            "upgrade": {"tool": "ps3cli", "min_tool_version": "2.10.0.6", "params": {}},
            "verify": {"expected_version": "2.10.0.6"},
            "rollback": {"supported": False},
            "reboot_required": False,
            "risk_level": "low",
        }
    )


def _drive_upgrade(tmp_path: Path) -> tuple[UpgradeTask, list[RemoteRecord]]:
    """把 Task 停在 ``FLASH_BOUNDARY`` 上，只驱动**真实的** ``_upgrade``。"""
    settings = Settings()
    layout = Layout(root=tmp_path)
    device = _device()
    manifest = _manifest()

    context = AdapterContext.build(layout=layout, job_id=_JOB_ID, task_id=_TASK_ID).bind(
        flash_command=_TABLE_COMMAND
    )

    runner = _RecordingRunner(
        job=SimpleNamespace(job_id=_JOB_ID),
        host=SimpleNamespace(id=_HOST_ID),
        device=device,
        settings=settings,
        state=None,  # 不落库：本用例只验观察点
        repo=None,
        layout=layout,
    )
    runner._adapter = LinkdataRAIDAdapter(
        ssh=SimpleNamespace(),
        sftp=_StubSFTP(manifest.firmware.sha256),
        executor=_FakeExecutor(runner._note_remote, _SHOW_ALL),
        settings=settings,
    )
    runner._adapter.bind_context(context)
    runner._manifest = manifest
    runner._live_device = device

    task = UpgradeTask(
        task_id=_TASK_ID,
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=device.device_id,
        pci_address=device.pci_address,
        current_version="2.9.0.1",
        original_version="2.9.0.1",
        target_version="2.10.0.6",
        # ``_upgrade`` 的入口态就是分界点（``FLASH_BOUNDARY → UPGRADING``）。
        state=TaskFsmState.FLASH_BOUNDARY,
    )
    return runner._upgrade(task), runner.records


def _first(records: list[RemoteRecord], needle: str) -> RemoteRecord:
    hits = [record for record in records if needle in record.command]
    assert hits, f"没有下发过含 {needle!r} 的命令：{[r.command for r in records]}"
    return hits[0]


# ---------------------------------------------------------------------- #
# 1. 只读守卫不得被记成「刷写固件」
# ---------------------------------------------------------------------- #
def test_cindex_recheck_is_not_labelled_as_flash(tmp_path: Path) -> None:
    """下发 flash 之前的 cIndex 复校归 ``pre_flash``，不再冒充「刷写固件」。

    这一条正是现场那条日志的复现：修之前 ``guard.stage`` 是 ``upgrade``，
    GUI 就会打出「刷写固件 · ps3cli /call show all 成功」—— 用户据此以为
    刷写命令被写错了，而那一刻真正的 flash 还没下发。
    """
    _result, records = _drive_upgrade(tmp_path)

    guard = _first(records, "/call show all")
    assert guard.stage == TaskStage.PRE_FLASH.value, (
        f"只读的 cIndex 复校被记成了「{guard.stage_label}」：{guard.command}"
    )
    assert guard.stage_label == "刷写前校验"

    # 两段必须分得开：真正的刷写记录仍然归 ``upgrade``。
    flash = _first(records, "download file=")
    assert flash.stage == TaskStage.UPGRADE.value
    assert flash.stage_label == "刷写固件"


def test_flash_command_carries_no_extra_parameters(tmp_path: Path) -> None:
    """下发的那一行 = ``products.yaml`` 的 ``upgrade_command`` 填完占位符，**一个多余参数都没有**。

    反向断言同样重要：厂商手册里那一串可选开关（``fwtype`` / ``nosigchk`` /
    ``noverchk`` / ``force`` / ``nodelay``）与内置模板的 ``activate`` 都不许被
    自动追加 —— "工具替厂商决定刷法"是最难在事后发现的一类偏差。
    """
    _result, records = _drive_upgrade(tmp_path)

    sent = _first(records, "download file=").command
    expected = _TABLE_COMMAND.format(
        c_index=1,
        remote_fw=f"{Layout(root=tmp_path).remote_work_dir(_JOB_ID, _TASK_ID)}/firmware.bin",
    )

    assert sent == expected, f"下发的不是产品表那一行：{sent}"
    for extra in ("fwtype", "nosigchk", "noverchk", "force", "nodelay", "activate"):
        assert extra not in sent, f"命令里多出了 {extra!r}：{sent}"


# ---------------------------------------------------------------------- #
# 2. flash 成功后统一等设备稳定再进校验
# ---------------------------------------------------------------------- #
def test_post_flash_settle_waits_after_successful_flash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """flash 成功返回后、进存在性探测/校验前必须有一段设备稳定等待。

    针对现场误判：带 ``resetnow`` 的刷写会让设备复位、驱动重载，立刻跑
    ``show`` 会撞上“驱动未就绪（ioctl 失败）”的暂态而误报校验失败。
    这里只验“真的有等”：把等待时长设成非零、拦截 ``time.sleep``，断言成功
    路径上确实睡了一次（具体秒数由常量控制，不限适配器）。conftest 的 autouse
    夹具默认把这个常量压到 0，本用例显式改回非零以触发真实分支。
    """
    from firmware_manager.core.executor import runner as runner_mod

    monkeypatch.setattr(runner_mod, "POST_FLASH_SETTLE_SECONDS", 7, raising=True)
    slept: list[float] = []
    monkeypatch.setattr(runner_mod.time, "sleep", lambda seconds: slept.append(seconds))

    result, _records = _drive_upgrade(tmp_path)

    assert result.state is TaskFsmState.REBOOT_DECISION, result.error_message
    assert slept == [7.0], f"flash 成功后没有按设定等待设备稳定：{slept}"


# ---------------------------------------------------------------------- #
# 3. 校验重读版本：未就绪时按轮重试
# ---------------------------------------------------------------------- #
def _settle_runner(tmp_path: Path) -> _RecordingRunner:
    """搭一个只需验证 :meth:`_refresh_until_ready` 循环逻辑的 Runner（不连真机）。"""
    runner = _RecordingRunner(
        job=SimpleNamespace(job_id=_JOB_ID),
        host=SimpleNamespace(id=_HOST_ID),
        device=_device(),
        settings=Settings(),
        state=None,
        repo=None,
        layout=Layout(root=tmp_path),
    )
    runner._live_device = _device()
    return runner


def test_verify_retries_until_version_readable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """前几轮 show 读不到版本（未就绪），某一轮读到就立即返回，不再重试。

    判据只看"版本读不读得到"（所有适配器共用），不依赖厂商退出码。
    """
    from firmware_manager.core.executor import runner as runner_mod

    monkeypatch.setattr(runner_mod, "POST_FLASH_VERIFY_RETRY_ROUNDS", 3, raising=True)
    monkeypatch.setattr(runner_mod, "POST_FLASH_VERIFY_RETRY_INTERVAL_SECONDS", 4, raising=True)
    slept: list[float] = []
    monkeypatch.setattr(runner_mod.time, "sleep", lambda seconds: slept.append(seconds))

    runner = _settle_runner(tmp_path)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runner, "_emit", lambda *args, **kwargs: None)
    ready = _device()
    not_ready = ready.model_copy(
        update={"firmware_version": "", "firmware_version_canonical": None}
    )
    sequence = iter([not_ready, not_ready, ready])  # 首轮 + 重试1 = 未就绪；重试2 = 就绪
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runner, "_refresh_live_device", lambda: next(sequence))

    result = runner._refresh_until_ready(SimpleNamespace())

    assert result is not None and result.firmware_version == "2.10.0.6"
    assert slept == [4.0, 4.0], f"重试节奏不对（应在读到版本前等两轮）：{slept}"


def test_verify_gives_up_after_retry_rounds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """轮数用尽仍读不到版本 → 返回最后一次结果（仍未就绪），交由验证引擎 fail-closed。"""
    from firmware_manager.core.executor import runner as runner_mod

    monkeypatch.setattr(runner_mod, "POST_FLASH_VERIFY_RETRY_ROUNDS", 2, raising=True)
    monkeypatch.setattr(runner_mod, "POST_FLASH_VERIFY_RETRY_INTERVAL_SECONDS", 3, raising=True)
    slept: list[float] = []
    monkeypatch.setattr(runner_mod.time, "sleep", lambda seconds: slept.append(seconds))

    runner = _settle_runner(tmp_path)
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runner, "_emit", lambda *args, **kwargs: None)
    ready = _device()
    not_ready = ready.model_copy(
        update={"firmware_version": "", "firmware_version_canonical": None}
    )
    # 永远读不到：首轮 + 2 轮重试都是未就绪。
    # noinspection PyUnresolvedReferences
    monkeypatch.setattr(runner, "_refresh_live_device", lambda: not_ready)

    result = runner._refresh_until_ready(SimpleNamespace())

    assert result is not None and not (result.firmware_version or "").strip()
    assert slept == [3.0, 3.0], f"重试次数应与设定轮数一致：{slept}"
