"""CPLD + 固件同升的**执行期**契约（组件化升级，2026-10-15）。

用户诉求原文: "逻辑是先升级CPLD、再升级固件，最后掉电重启"。

本模块调的是**真的** ``_upload_and_verify`` 与 ``_upgrade``（一条都不桩），钉住四件事：

1. 两份包**都**要上传，顺序 CPLD → 固件；
2. flash **先 CPLD 再固件**；组件之间**不等待**（D3），稳定期只在最后一次之后给一次；
3. 逐组件留痕（``outcome`` / ``flash_issued``）—— 报告靠它说清「设备被写到了哪一步」；
4. **刷到一半失败**：已刷的记 ``SUCCEEDED``、失败的记 ``FAILED``、后面的记 ``NOT_ATTEMPTED``，
   且失败文案里带上「哪些已刷、哪个没刷」。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from firmware_manager.adapters.base import AdapterContext
from firmware_manager.adapters.mock import FaultPlan, MockAdapter
from firmware_manager.config import Settings
from firmware_manager.constants import (
    Component,
    ComponentOutcome,
    DeviceType,
    ErrorCode,
    TaskFsmState,
)
from firmware_manager.core.executor.runner import TaskRunner
from firmware_manager.core.models.adapter_result import AdapterResult
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.plan import ComponentPlan, UpgradePlanEntry
from firmware_manager.core.models.task import TaskComponent, UpgradeTask
from firmware_manager.paths import Layout

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20261016T080000-GERRY-PC-001"
_TASK_ID = "TASK-001"
_HOST_ID = "srv-003"
_DEVICE_ID = "d-0000_81_00_0"
_FW_SHA = "a" * 64
#: CPLD 与固件是**两份不同的包**，哈希必须不同 —— 真机事故（2026-10-16）恰恰是
#: "两份包共用一个远端文件名"被"两份哈希相同"的夹具掩盖了。
_CPLD_SHA = "c" * 64
#: 远端文件名是跨机边界上的约定（Adapter 侧唯一归属），在此钉住。
_FW_FILE_NAME = "firmware.bin"
_CPLD_FILE_NAME = "cpld.bin"
_FW_ID = "linkdata-2230-18i-2.10.0.6"
_CPLD_ID = "linkdata-2230-18i-cpld-1.0.0.5"


class _StubSFTP:
    """按**远端文件名**回答哈希的假 SFTP（flash 前复校走的就是这一个调用）。

    必须按名字区分：真机事故（2026-10-16）正出在"两个组件共用一个文件名" ——
    只回一个常量的假 SFTP 永远发现不了那件事。
    """

    def __init__(self, by_name: dict[str, str] | None = None) -> None:
        self.by_name = (
            by_name if by_name is not None else {_CPLD_FILE_NAME: _CPLD_SHA, _FW_FILE_NAME: _FW_SHA}
        )
        self.seen: list[str] = []

    def remote_sha256(self, remote_path: str) -> str:
        name = remote_path.rsplit("/", 1)[-1]
        self.seen.append(name)
        return self.by_name.get(name, "")


class _PairAdapter(MockAdapter):
    """记录每个组件是否被上传 / 刷写，并可指定哪个组件的 flash 失败。"""

    def __init__(self, *, fail_component: Component | None = None, **kwargs) -> None:
        super().__init__(**kwargs)
        self.uploads: list[Component] = []
        self.flashed: list[Component] = []
        self.fail_component = fail_component

    def upload(self, device, firmware):
        self.uploads.append(firmware.component)
        return super().upload(device, firmware)

    def upgrade(self, device, firmware):
        self.flashed.append(firmware.component)
        if firmware.component is self.fail_component:
            return AdapterResult.failed(
                ErrorCode.UPGRADE_COMMAND_FAILED,
                f"{firmware.component.value} 刷写失败（测试注入）",
            )
        return super().upgrade(device, firmware)


class _RecordingRunner(TaskRunner):
    """记录每一次转移的文案 —— 失败说明里必须能看出"设备被写到了哪一步"。"""

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.messages: list[str] = []

    def _transition(self, task, **kwargs):
        self.messages.append(str(kwargs.get("message", "")))
        return super()._transition(task, **kwargs)


def _manifest(
    *, component: Component, identifier: str, version: str, sha256: str = _FW_SHA
) -> FirmwareManifest:
    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": identifier,
            "vendor": "linkdata",
            "device_type": "raid",
            "adapter": "MockAdapter",
            "component": component.value,
            "identity": {"pci": [{"vendor": "1ff2", "device": "20a2"}]},
            "target_version": version,
            "version": {"field": "FW Version", "regex": "FW Version\\s+([0-9.]+)"},
            "firmware": {"file": "firmware/x.bin", "sha256": sha256},
            "upgrade": {"tool": "ps3cli", "min_tool_version": "1.0", "params": {}},
            "verify": {"expected_version": version},
            "rollback": {"supported": False, "rollback_class": "C"},
            "reboot_required": False,
            "risk_level": "medium",
        }
    )


def _cpld_manifest() -> FirmwareManifest:
    return _manifest(
        component=Component.CPLD, identifier=_CPLD_ID, version="1.0.0.5", sha256=_CPLD_SHA
    )


def _fw_manifest() -> FirmwareManifest:
    return _manifest(component=Component.FIRMWARE, identifier=_FW_ID, version="2.10.0.6")


def _task(state: TaskFsmState) -> UpgradeTask:
    return UpgradeTask(
        task_id=_TASK_ID,
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        pci_address="0000:81:00.0",
        state=state,
        components=(
            TaskComponent(
                component=Component.CPLD,
                current_version="1.0.0.1",
                target_version="1.0.0.5",
                manifest_id=_CPLD_ID,
                image_sha256=_FW_SHA,
            ),
            TaskComponent(
                component=Component.FIRMWARE,
                current_version="2.10.0.4",
                target_version="2.10.0.6",
                manifest_id=_FW_ID,
                image_sha256=_FW_SHA,
            ),
        ),
    )


def _runner(tmp_path: Path, *, fail_component: Component | None = None) -> _RecordingRunner:
    layout = Layout(root=tmp_path)
    device = Device(
        device_id=_DEVICE_ID,
        host_id=_HOST_ID,
        device_type=DeviceType.RAID,
        vendor="linkdata",
        model="2230-18i",
        pci_address="0000:81:00.0",
        pci_vendor_id="1ff2",
        pci_device_id="20a2",
        firmware_version="2.10.0.4",
        cpld_version="1.0.0.1",
        adapter="MockAdapter",
    )
    runner = _RecordingRunner(
        job=UpgradeJob(
            job_id=_JOB_ID,
            name="pair-execution",
            created_by="tester@GERRY-PC",
            controller_host="GERRY-PC",
            created_at=datetime.now(timezone.utc),
            host_ids=(_HOST_ID,),
        ),
        host=Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root"),
        device=device,
        settings=Settings(),
        state=None,  # 不落库：``_transition`` 无 StateManager 时照样过 FSM 校验
        repo=None,
        layout=layout,
    )
    adapter = _PairAdapter(
        ssh=None,
        sftp=_StubSFTP(),
        executor=None,
        fault_plan=FaultPlan(),  # type: ignore[arg-type]
        fail_component=fail_component,
    )
    adapter.bind_context(AdapterContext.build(layout=layout, job_id=_JOB_ID, task_id=_TASK_ID))
    runner._adapter = adapter
    runner._manifest = _fw_manifest()
    # 仓库侧只回答这两份包（本夹具不接真仓库）。
    runner._load_manifests = lambda: (_cpld_manifest(), _fw_manifest())  # type: ignore[method-assign]
    runner._current_task_id = _TASK_ID
    return runner


def _outcomes(task: UpgradeTask) -> dict[Component, ComponentOutcome | None]:
    return {item.component: item.outcome for item in task.components}


def test_upload_sends_both_component_packages(tmp_path: Path) -> None:
    runner = _runner(tmp_path)

    task = runner._upload_and_verify(_task(TaskFsmState.UPLOADING))

    assert task.state is TaskFsmState.FLASH_BOUNDARY
    assert [item.value for item in runner._adapter.uploads] == ["cpld", "firmware"]


def test_pair_upload_verifies_each_component_in_its_own_remote_file(tmp_path: Path) -> None:
    """真机复现（2026-10-16 JOB-20261016T085144-GERRY-PC-001 的 TASK-001）。

    旧实现给**所有**组件都返回 ``firmware.bin``：CPLD 与固件先后写到同一路径，后者覆盖
    前者；flash 前复校读到的遂是**固件包**，报
    ``FW_SHA256_MISMATCH``（期望 = CPLD Manifest 的哈希，实测 = 固件包的哈希）。

    那次报错**恰好**拦住了"把固件二进制刷进 CPLD"的不可逆错刷 —— 本用例钉住的是
    "两个组件各占一个远端文件、复校逐个读各自的路径"，不再靠哈希不同这个偶然。
    """
    runner = _runner(tmp_path)

    task = runner._upload_and_verify(_task(TaskFsmState.UPLOADING))

    assert task.state is TaskFsmState.FLASH_BOUNDARY, runner.messages
    assert runner._adapter._sftp.seen == [_CPLD_FILE_NAME, _FW_FILE_NAME], (
        "复校必须逐组件读**各自**的远端文件；读同一个文件就是真机那次事故"
    )
    assert runner._adapter._uploaded_firmware_name(_cpld_manifest()) == _CPLD_FILE_NAME
    assert runner._adapter._uploaded_firmware_name(_fw_manifest()) == _FW_FILE_NAME


def test_flash_burns_cpld_before_firmware_and_records_both(tmp_path: Path) -> None:
    runner = _runner(tmp_path)
    task = runner._upload_and_verify(_task(TaskFsmState.UPLOADING))

    task = runner._upgrade(task)

    assert [item.value for item in runner._adapter.flashed] == ["cpld", "firmware"]
    assert task.state is TaskFsmState.REBOOT_DECISION
    assert _outcomes(task) == {
        Component.CPLD: ComponentOutcome.SUCCEEDED,
        Component.FIRMWARE: ComponentOutcome.SUCCEEDED,
    }
    assert all(item.flash_issued for item in task.components)


class _StubEngine:
    """只回答"某个组件达没达标"的假校验引擎 —— 不碰设备、不碰仓库。

    为什么值得单独桩：``_verify`` 的组件循环才是被测对象（"每个组件各验一次"），
    真引擎的行为已被 ``test_card_verify_members`` / ``test_component_selection`` 覆盖。
    """

    def __init__(self, *, bad: Component | None = None) -> None:
        self.bad = bad
        self.asked: list[Component] = []

    def verify_upgrade(self, *, host, task, device, firmware, backup):
        self.asked.append(firmware.component)
        if firmware.component is self.bad:
            return AdapterResult.failed(
                ErrorCode.VERIFY_VERSION_MISMATCH,
                f"{firmware.component.value} 实测版本未达目标（测试注入）",
            )
        return AdapterResult.ok(message=f"{firmware.component.value} 达标")


def _verify_only_runner(tmp_path: Path, engine: _StubEngine, monkeypatch) -> _RecordingRunner:
    """装配一个只跑 ``_verify`` 的 Runner：重发现与备份都不参与。"""
    runner = _runner(tmp_path)
    monkeypatch.setattr(runner, "_build_verify_engine", lambda: engine)
    monkeypatch.setattr(runner, "_load_backup", lambda: None)
    monkeypatch.setattr(runner, "_refresh_until_ready", lambda _task: None)
    return runner


def test_verify_asks_about_every_component(tmp_path: Path, monkeypatch) -> None:
    engine = _StubEngine()
    runner = _verify_only_runner(tmp_path, engine, monkeypatch)

    result = runner._verify(_task(TaskFsmState.VERIFYING))

    assert engine.asked == [Component.CPLD, Component.FIRMWARE], "每个组件都要各验一次"
    assert result.state is TaskFsmState.SUCCESS
    assert _outcomes(result) == {
        Component.CPLD: ComponentOutcome.SUCCEEDED,
        Component.FIRMWARE: ComponentOutcome.SUCCEEDED,
    }


def test_cpld_that_did_not_take_effect_is_never_reported_as_success(
    tmp_path: Path, monkeypatch
) -> None:
    """**T6 存在的理由**：固件达标、CPLD 没生效 —— 绝不能报 SUCCESS。

    只验主体那一份时，这正是最危险的静默假成功：报告说成功，设备上 CPLD 还是旧版本，
    而 CPLD 要掉电重启才生效，人工也不会在这一轮发现。
    """
    engine = _StubEngine(bad=Component.CPLD)
    runner = _verify_only_runner(tmp_path, engine, monkeypatch)

    result = runner._verify(_task(TaskFsmState.VERIFYING))

    assert result.state is TaskFsmState.UPGRADE_FAILED
    assert _outcomes(result) == {
        Component.CPLD: ComponentOutcome.FAILED,
        Component.FIRMWARE: ComponentOutcome.SUCCEEDED,
    }
    assert any("CPLD" in message for message in runner.messages), runner.messages


def test_no_wait_between_the_two_flashes(tmp_path: Path, monkeypatch) -> None:
    """D3：CPLD 刷完卡**不复位**，所以两次 flash 之间不等待；稳定期只在最后一次之后给一次。

    把 ``POST_FLASH_SETTLE_SECONDS`` 故意调大：若实现退化成"每刷一个组件等一次"，
    这里会数到 2 次 —— 那既无依据，又白拖现场时间。
    """
    from firmware_manager.core.executor import runner as runner_module

    monkeypatch.setattr(runner_module, "POST_FLASH_SETTLE_SECONDS", 30)
    sleeps: list[float] = []
    monkeypatch.setattr(runner_module.time, "sleep", sleeps.append)

    runner = _runner(tmp_path)
    task = runner._upload_and_verify(_task(TaskFsmState.UPLOADING))
    runner._upgrade(task)

    assert len(sleeps) == 1, f"两次 flash 之间不得等待（D3）；实际等待 {len(sleeps)} 次：{sleeps}"


def test_firmware_failure_says_what_was_already_burned(tmp_path: Path) -> None:
    runner = _runner(tmp_path, fail_component=Component.FIRMWARE)
    task = runner._upload_and_verify(_task(TaskFsmState.UPLOADING))

    task = runner._upgrade(task)

    assert task.state is TaskFsmState.UPGRADE_FAILED
    assert _outcomes(task) == {
        Component.CPLD: ComponentOutcome.SUCCEEDED,
        Component.FIRMWARE: ComponentOutcome.FAILED,
    }
    assert any(
        "CPLD已刷成功" in message and "固件未完成" in message for message in runner.messages
    ), f"失败文案必须说清设备被写到了哪一步：{runner.messages}"


def test_cpld_failure_leaves_firmware_untouched(tmp_path: Path) -> None:
    runner = _runner(tmp_path, fail_component=Component.CPLD)
    task = runner._upload_and_verify(_task(TaskFsmState.UPLOADING))

    task = runner._upgrade(task)

    assert [item.value for item in runner._adapter.flashed] == ["cpld"], (
        "CPLD 失败后**不得**再下发固件 flash —— 顺序的意义就是先确认 CPLD 成功"
    )
    assert _outcomes(task) == {
        Component.CPLD: ComponentOutcome.FAILED,
        Component.FIRMWARE: ComponentOutcome.NOT_ATTEMPTED,
    }
    assert task.state is TaskFsmState.UPGRADE_FAILED


def _pair_entry() -> UpgradePlanEntry:
    return UpgradePlanEntry(
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        pci_address="0000:81:00.0",
        action="UPGRADE",
        components=(
            ComponentPlan(
                component=Component.CPLD,
                manifest_id=_CPLD_ID,
                image_sha256=_FW_SHA,
                target_version="1.0.0.5",
            ),
            ComponentPlan(
                component=Component.FIRMWARE,
                manifest_id=_FW_ID,
                image_sha256=_FW_SHA,
                target_version="2.10.0.6",
            ),
        ),
    )


class _RepoStub:
    """只回答"这两份包在仓库里的文件哈希"（本夹具不接真仓库）。"""

    def file_sha256(self, manifest: FirmwareManifest) -> str:
        return {_CPLD_ID: "c" * 64, _FW_ID: "f" * 64}[manifest.id]


def test_plan_guard_asks_for_every_component_package_hash(tmp_path: Path, monkeypatch) -> None:
    """§11.3 第 ④ 项在**执行链上**逐组件：两个锁定的包各要一份仓库实际哈希。

    这条钉的是 runner 的接线（不只是 checker 的单测）：只给主体那一份时，"CPLD 包被换"
    在现场永远不会被发现 —— 而那正是同升最要防的静默漏刷。
    """
    from firmware_manager.core.planner.consistency import PlanConsistencyCheck

    runner = _runner(tmp_path)
    runner._entry = _pair_entry()
    runner._firmware_repo = _RepoStub()  # type: ignore[assignment]

    captured: dict = {}
    monkeypatch.setattr(
        PlanConsistencyCheck,
        "verify",
        lambda self, entry, **kwargs: captured.update(kwargs) or [],
    )

    runner._plan_guard(_task(TaskFsmState.MATCHING))

    assert captured["repo_file_sha256_by_component"] == {
        Component.CPLD: "c" * 64,
        Component.FIRMWARE: "f" * 64,
    }


def test_preflight_checks_both_component_packages(tmp_path: Path, monkeypatch) -> None:
    """预检拿到的是**两份** Manifest（逐组件），不是只有主体那一份。"""
    from firmware_manager.core.preflight.checks import PreflightEngine, PreflightReport

    runner = _runner(tmp_path)
    captured: dict = {}

    def _capture(self, **kwargs):
        captured.update(kwargs)
        return PreflightReport()

    monkeypatch.setattr(PreflightEngine, "run_upgrade_preflight", _capture)

    runner._preflight(_task(TaskFsmState.PREFLIGHT))

    passed = captured["firmware_manifests"]
    assert {item.component for item in passed} == {Component.CPLD, Component.FIRMWARE}
    assert captured["firmware"].component is Component.FIRMWARE, (
        "单值的 firmware= 仍是主体那一份（预检里其余单值检查按它判）"
    )
