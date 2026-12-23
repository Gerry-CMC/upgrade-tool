"""阶段标签（``TaskStage`` ↔ 中文名 ↔ 日志文件）与"结论词"的校准。

背景（2026-09-27 现场反馈，``JOB-20260927T060324-GERRY-PC-001`` / srv-001 /
Broadcom HBA 9500-8i）：用户拿到的日志里有两处"状态描述和命令执行不匹配"——

1. 「刷写固件 · ``storcli64 /call show all``」—— 那一刻真正的 flash 还没下发。
   那条 ``/call show all`` 是刷写前的**绑定留痕**（"刷的是哪张卡"），只读，却因为
   ``_controller_binding_note`` 在 ``_stage`` 翻到 ``UPGRADE`` **之后**才被调用，
   顶上了「刷写固件」的名头。
2. 「预检 · ``sudo -n bash -c 'mkdir … owner.meta'``」与
   「校验版本 · ``rm -f …/owner.meta``」—— 取锁/释放锁被上一步的标签盖住。

外加一条与"看日志"直接相关的展示缺陷：工具探测命令以
``|| echo fwmanager-tool-missing`` 收尾（退出码**恒为 0**），而日志只按退出码判结论，
于是"目标机上没装 sas4ircu"被渲染成「成功」—— 用户据此以为"配置里只写了
storcli64，为什么在用 sas4ircu"。

判据全部取自**真实链路**：夹具只替换远端通道（``_FakeExecutor``）与落盘
（``_write_remote_log``），``_note_remote``（盖 ``stage`` 的地方）保持真实实现 ——
换成自己造记录，本文件就什么也验不到了。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from firmware_manager.adapters.base import TOOL_PROBE_MISSING, AdapterContext
from firmware_manager.adapters.broadcom.hba import BroadcomHBAAdapter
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
from firmware_manager.core.models.remote_event import STAGE_LABEL, RemoteRecord, RemoteRecordKind
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.logstore.log_manager import _STAGE_FILE
from firmware_manager.paths import STAGE_LOG_NAMES, Layout
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20260927T060324-GERRY-PC-001"
_TASK_ID = "TASK-001"
_HOST_ID = "srv-001"
_DEVICE_ID = "d-0000_41_00_0-SKC0465049"

#: 与随包发布的 ``config/products.yaml`` 里 9500-8i 那一行逐字一致。
_TABLE_COMMAND = "storcli64 /c{c_index} download file={remote_fw} ResetNow"

#: 现场 ``storcli64 /call show all`` 的回显：一台机器两张卡（c0 = MegaRAID 9560-8i
#: @ ``00:42:00:00``，c1 = HBA 9500-8i @ ``00:41:00:00``），且 ``Controller = N``
#: 每个控制器出现两次（命令级表头 + ``Basics``）。照现场日志原文抄，别简化 ——
#: 简化版会让切块逻辑切不出块，用例以"复校失败"的形式假红。
_SHOW_ALL = """\
CLI Version = 007.2203.0000.0000 May 11, 2022
Operating system = Linux 5.14.0-284.11.1.el9_2.x86_64
Controller = 0
Status = Success
Description = None


Basics :
======
Controller = 0
Model = MegaRAID 9560-8i 4GB
Serial Number = SPE1027088
SAS Address = 500062b21cf1ff80
PCI Address = 00:42:00:00


Version :
=======
Firmware Version = 5.300.02-4030


CLI Version = 007.2203.0000.0000 May 11, 2022
Operating system = Linux 5.14.0-284.11.1.el9_2.x86_64
Controller = 1
Status = Success
Description = None


Basics :
======
Controller = 1
Adapter Type =   SAS3808(A0)
Model = HBA 9500-8i
Serial Number = SKC0465049
SAS Address =  500062b20bea4cc0
PCI Address = 00:41:00:00


Version :
=======
Firmware Package Build = 39.00.00.00
Firmware Version = 39.00.00.00
"""


# ---------------------------------------------------------------------- #
# 假远端通道
# ---------------------------------------------------------------------- #
class _FakeExecutor:
    """按命令回固定输出，并把每条命令回灌给**真实**观察点。"""

    def __init__(self, on_command: Any, *, extra: Any = None) -> None:
        self.on_command = on_command
        self.extra = extra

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
                at="2026-09-27T06:03:30.000000+00:00",
                kind=kind,
                command=command,
                return_code=return_code,
                output=output,
            )
        )

    def _answer(self, command: str) -> str:
        if self.extra is not None:
            answer = self.extra(command)
            if answer is not None:
                return answer
        # 现场：目标机只装了 storcli64。⚠️ ``with_tool_path`` 会把裸名改写成绝对路径
        # （``command -v <dir>/sas4ircu``），所以按**工具名子串**判，不能按
        # ``command -v sas4ircu`` 判 —— 后者会漏判、让 sas4ircu 被当成"存在"。
        if "sas4ircu" in command:
            return TOOL_PROBE_MISSING
        if "show all" in command:
            return _SHOW_ALL
        if "-v" in command:
            return "CLI Version = 007.2203.0000.0000"
        if "test -x" in command:
            return "fwmanager-tool-ok"
        if "command -v" in command:
            return "/usr/local/bin/storcli64"
        return ""

    def run(self, command: str, *, timeout: int | None = None) -> CommandResult:
        output = self._answer(command)
        self._emit(command, RemoteRecordKind.RUN, output=output)
        return CommandResult(
            command=command,
            return_code=0,
            stdout=output,
            raw_stdout=output,
        )

    def submit(self, command: str, *, job_id: str, task_id: str, remote_dir: str) -> Any:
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
def _hba_device() -> Device:
    return Device(
        device_id=_DEVICE_ID,
        host_id=_HOST_ID,
        device_type=DeviceType.HBA,
        vendor="Broadcom",
        model="HBA 9500-8i",
        pci_address="0000:41:00.0",
        pci_vendor_id="1000",
        pci_device_id="00e6",
        controller_mode=ControllerMode.HBA,
        controller_index_raw="c1",
        firmware_version="38.00.00.00",
        health=HealthStatus.OPTIMAL,
        adapter="BroadcomHBAAdapter",
    )


def _hba_manifest() -> FirmwareManifest:
    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": "broadcom-hba-9500-8i-39.00.00.00",
            "vendor": "Broadcom",
            "device_type": "hba",
            "adapter": "BroadcomHBAAdapter",
            "identity": {"pci": [{"vendor": "1000", "device": "00e6"}]},
            "target_version": "39.00.00.00",
            "version": {
                "field": "Firmware Version",
                "regex": r"Firmware Version\s*=\s*([0-9.]+)",
            },
            "firmware": {"file": "firmware/9500-8i.bin", "sha256": "a" * 64},
            "upgrade": {"tool": "storcli64", "min_tool_version": "7.0", "params": {}},
            "verify": {"expected_version": "39.00.00.00"},
            "rollback": {"supported": False},
            "reboot_required": True,
            "risk_level": "medium",
        }
    )


def _make_runner(tmp_path: Path, *, extra: Any = None) -> _RecordingRunner:
    settings = Settings()
    layout = Layout(root=tmp_path)
    device = _hba_device()
    manifest = _hba_manifest()

    runner = _RecordingRunner(
        job=SimpleNamespace(job_id=_JOB_ID),
        host=SimpleNamespace(id=_HOST_ID),
        device=device,
        settings=settings,
        state=None,  # 不落库：本用例只验观察点
        repo=None,
        layout=layout,
    )
    runner._adapter = BroadcomHBAAdapter(
        ssh=SimpleNamespace(),
        sftp=_StubSFTP(manifest.firmware.sha256),
        executor=_FakeExecutor(runner._note_remote, extra=extra),
        settings=settings,
    )
    runner._adapter.bind_context(
        AdapterContext.build(layout=layout, job_id=_JOB_ID, task_id=_TASK_ID).bind(
            flash_command=_TABLE_COMMAND
        )
    )
    runner._manifest = manifest
    runner._live_device = device
    runner._current_task_id = _TASK_ID
    return runner


def _flash_boundary_task() -> UpgradeTask:
    device = _hba_device()
    return UpgradeTask(
        task_id=_TASK_ID,
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=device.device_id,
        pci_address=device.pci_address,
        current_version="38.00.00.00",
        original_version="38.00.00.00",
        target_version="39.00.00.00",
        # ``_upgrade`` 的入口态就是分界点（``FLASH_BOUNDARY → UPGRADING``）。
        state=TaskFsmState.FLASH_BOUNDARY,
    )


# ---------------------------------------------------------------------- #
# 1) 刷写前那三条只读命令，一条都不许顶着「刷写固件」
# ---------------------------------------------------------------------- #
def test_only_real_flash_commands_are_labelled_as_flash(tmp_path: Path) -> None:
    """``upgrade`` 阶段里**只**能有真的在写设备的命令。

    现场原症状：``UPGRADE`` 阶段出现了第三条 ``storcli64 /call show all``
    （绑定留痕），日志上就是「刷写固件 · storcli64 /call show all 成功」，
    用户据此怀疑"刷写命令被写成了 show all"。

    负向验证：把 ``binding_note = self._controller_binding_note(live)`` 挪回
    ``self._stage = TaskStage.UPGRADE`` **之后**，本用例立刻变红（报出那条
    ``/call show all``）。
    """
    runner = _make_runner(tmp_path)
    runner._upgrade(_flash_boundary_task())

    upgrade_cmds = [r.command for r in runner.records if r.stage == TaskStage.UPGRADE.value]
    assert upgrade_cmds, f"没有记录落在 upgrade 阶段：{[r.command for r in runner.records]}"
    for command in upgrade_cmds:
        assert "download file=" in command, (
            f"只读命令被记成了「刷写固件」：{command}（upgrade 阶段里出现的每一条都该真的在写设备）"
        )


def test_binding_evidence_is_read_once_and_stays_pre_flash(tmp_path: Path) -> None:
    """绑定证据只读一次，且**两条都归** ``pre_flash``。

    修复前是三条：cIndex 复校一条、型号复核一条、绑定留痕一条 ——
    第三条因为 ``_stage`` 已翻页而落在 ``upgrade`` 里。
    走 :meth:`TaskRunner._binding_evidence` 的缓存后，留痕与型号复核共用同一次读取。
    """
    runner = _make_runner(tmp_path)
    runner._upgrade(_flash_boundary_task())

    show_all = [r for r in runner.records if "/call show all" in r.command]
    assert len(show_all) == 2, f"``/call show all`` 应为 2 条，实际 {len(show_all)} 条"
    for record in show_all:
        assert record.stage == TaskStage.PRE_FLASH.value, (
            f"只读命令落在「{record.stage_label}」：{record.command}"
        )
        assert record.stage_label == "刷写前校验"


# ---------------------------------------------------------------------- #
# 2) 取锁 / 释放锁归「设备锁」
# ---------------------------------------------------------------------- #
def _lock_runner(tmp_path: Path) -> _RecordingRunner:
    runner = _make_runner(tmp_path)

    def _answer(command: str) -> str | None:
        if "owner.meta" in command and command.startswith("cat "):
            return runner._lock_meta_text()
        if "mkdir" in command:
            return runner._lock_marker()
        return None

    runner._adapter._executor = _FakeExecutor(
        runner._note_remote, extra=_answer
    )
    runner._executor = runner._adapter._executor  # type: ignore[assignment]
    return runner


def test_lock_acquire_and_release_are_labelled_as_lock(tmp_path: Path) -> None:
    """取锁与释放锁各归 ``LOCK``（中文「设备锁」），不再顶着「预检」/「校验版本」。

    现场原症状：取锁被记成「预检 · sudo -n bash -c 'mkdir … owner.meta'」，
    释放锁被记成「校验版本 · rm -f …/owner.meta」—— 两条都不是那一步在做的事。

    负向验证：把 ``_acquire_device_lock`` / ``_release_lock`` 里的
    ``self._stage = TaskStage.LOCK`` 去掉，本用例报「preflight」/「verify」。
    """
    runner = _lock_runner(tmp_path)
    device = _hba_device()
    task = UpgradeTask(
        task_id=_TASK_ID,
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=device.device_id,
        pci_address=device.pci_address,
        current_version="38.00.00.00",
        original_version="38.00.00.00",
        target_version="39.00.00.00",
        state=TaskFsmState.DEVICE_LOCK_ACQUIRE,
    )
    # 让"上一步"的标签留在 _stage 上：修复前它就会盖住取锁命令。
    runner._stage = TaskStage.PREFLIGHT

    task = runner._acquire_device_lock(task)
    assert task.state is TaskFsmState.BACKUP, f"取锁未成功：{task.state} / {task.error_message}"

    runner._stage = TaskStage.VERIFY
    runner._release_lock(task)

    assert runner.records, "取锁/释放锁一条命令都没记录"
    for record in runner.records:
        assert record.stage == TaskStage.LOCK.value, (
            f"「{record.stage_label}」盖住了锁操作：{record.command}"
        )
        assert record.stage_label == "设备锁"

    commands = "\n".join(r.command for r in runner.records)
    assert "mkdir" in commands, "没有取锁命令"
    assert "rm -f" in commands, f"没有释放锁命令：{commands}"


# ---------------------------------------------------------------------- #
# 3) 阶段 ↔ 中文名 ↔ 日志文件：三张表必须互相跟得上
# ---------------------------------------------------------------------- #
def test_every_task_stage_has_a_chinese_label() -> None:
    """``TaskStage`` 的每个成员都要有中文名。

    新加一个阶段而忘了登记 ``STAGE_LABEL``，界面上会直接露出英文枚举值
    （``STAGE_LABEL.get(stage, stage)`` 只翻译不推断），现场看到的是
    「pre_flash · 172.17.229.55 成功」—— 没人知道那是什么步骤。
    """
    missing = sorted(stage.value for stage in TaskStage if stage.value not in STAGE_LABEL)
    assert not missing, f"这些阶段没有中文名：{missing}"


def test_every_task_stage_has_a_log_file() -> None:
    """每个阶段都要能落到一个设备级日志文件（``_STAGE_FILE`` 全量覆盖）。"""
    missing = sorted(stage.value for stage in TaskStage if stage not in _STAGE_FILE)
    assert not missing, f"这些阶段没有日志文件：{missing}"


def test_stage_log_names_covers_every_stage_file() -> None:
    """``STAGE_LOG_NAMES`` 必须覆盖 ``_STAGE_FILE`` 的全部产物。

    这张表是"历史 Job 回看"遍历的文件名清单（``gui/main.py::_load_history_job``）。
    漏一个的后果是**那个阶段的日志在界面上永远看不到**（文件在磁盘上，只是没人读）——
    2026-09-27 复核就发现漏了 ``presence.log``；新增 ``LOCK`` 阶段时又差点再漏一个。
    刻意允许 ``job.log`` 不在表里（Job 级流水由 ``_load_history_job`` 单独读）。
    """
    produced = {name for name in _STAGE_FILE.values() if name != "job.log"}
    missing = sorted(produced - set(STAGE_LOG_NAMES))
    assert not missing, f"STAGE_LOG_NAMES 漏了：{missing}"
    extra = sorted(set(STAGE_LOG_NAMES) - produced)
    assert not extra, f"STAGE_LOG_NAMES 里有没人写的文件：{extra}"


# ---------------------------------------------------------------------- #
# 4) 结论词：工具探测未命中 = 「未安装」，不是「成功」
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"return_code": 0, "output": "fwmanager-tool-missing"}, "未安装"),
        (
            {"return_code": 0, "output": f"cd /tmp/fwmanager/dist && {TOOL_PROBE_MISSING}"},
            "未安装",
        ),
        ({"return_code": 0, "output": "/usr/local/bin/storcli64"}, "成功"),
        ({"return_code": 0, "output": "fwmanager-tool-ok"}, "成功"),
        ({"return_code": 255, "output": "Error: ..."}, "退出码 255"),
        ({"return_code": None, "output": None}, "已提交"),
        ({"return_code": 0, "timed_out": True, "output": ""}, "超时"),
    ],
)
def test_remote_verdict_reads_the_probe_marker(payload: dict, expected: str) -> None:
    """结论词判据 = 退出码 **+ 回执标记**（``TOOL_PROBE_MISSING``）。

    探测命令以 ``|| echo fwmanager-tool-missing`` 收尾（见
    ``firmware_manager/adapters/base.py``），退出码**恒为 0** —— 只看退出码就会把
    "目标机上没装 sas4ircu"渲染成「成功」，现场据此以为"配置里只写了 storcli64，
    为什么在用 sas4ircu"（2026-09-27 现场反馈）。

    负向验证：把 ``_remote_verdict`` 里的标记分支删掉 → 前两条报「成功」。
    """
    from gui.presentation import _remote_verdict

    assert _remote_verdict(payload) == expected


def _string_literals_outside_docstrings(source: str) -> list[str]:
    """源码里**除 docstring 之外**的字符串字面量。

    判据必须是 AST 而不是文本包含：本文件的被测函数在 docstring 里**提到**了
    ``|| echo fwmanager-tool-missing``（说明它为什么存在），文本匹配会把
    "解释"当成"抄了一份"从而误报 —— 这与 ``test_product_catalog.py`` 里
    "断言会把自己变成根"是同一个坑。
    """
    import ast

    tree = ast.parse(source)
    docstrings: set[int] = set()
    for node in ast.walk(tree):
        if isinstance(node, (ast.Module, ast.ClassDef, ast.FunctionDef, ast.AsyncFunctionDef)):
            body = getattr(node, "body", None) or []
            first = body[0] if body else None
            if (
                isinstance(first, ast.Expr)
                and isinstance(first.value, ast.Constant)
                and isinstance(first.value.value, str)
            ):
                docstrings.add(id(first.value))
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def test_tool_probe_missing_marker_is_a_single_definition() -> None:
    """标记串只有一处定义：展示层必须从适配器模块取，不另抄一份。

    抄一份的后果是两边迟早漂开 —— 一边改哨兵、另一边还在比旧串，于是"未命中"
    又变回「成功」，而且**没有任何测试会红**（各自自洽）。
    """
    import ast

    import gui.presentation as presentation

    source = Path(presentation.__file__).read_text(encoding="utf-8")
    literals = _string_literals_outside_docstrings(source)
    assert TOOL_PROBE_MISSING not in literals, (
        f"展示层自己抄了一份哨兵串 {TOOL_PROBE_MISSING!r}，应改为 import TOOL_PROBE_MISSING"
    )

    imported = {
        alias.name
        for node in ast.walk(ast.parse(source))
        if isinstance(node, ast.ImportFrom) and node.module == "firmware_manager.adapters.base"
        for alias in node.names
    }
    assert "TOOL_PROBE_MISSING" in imported, "展示层没有从 firmware_manager.adapters.base 取哨兵串"
