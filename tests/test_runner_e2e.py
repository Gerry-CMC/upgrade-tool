"""``TaskRunner.run`` 的**全链路**回归 —— 补上"没有端到端测试"这个洞。

为什么单独一份：本仓库原本只测 ``TaskRunner`` 的**零件**（锁、命令模板），
从不驱动 ``run()`` 走完一遍。于是三条断链同时活着：

* ``_reboot_decision`` 之后直接跳 ``_verify``，重启子流程（下发 reboot / 等回环 /
  重连 / 设备存在性探测）**从来没被调用过** —— 需要重启激活的固件停在
  ``REBOOT_RISK_CONFIRM``，而 ``VERIFYING`` 不在它的出边里 → ``IllegalStateTransition``；
* ``RollbackManager`` 构造时没传 ``adapter`` → 第一次 ``decide()`` 就抛
  ``FwManagerError``，而 ``run()`` 只有 ``finally``、没有 except，异常穿透整批；
* ``_verify`` 读的是 **flash 之前**的 ``_live_device`` 快照。

这些都只有"真跑一遍 run()"才照得出来。夹具用 ``MockAdapter`` + 一个假执行通道，
不碰真机。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from firmware_manager.adapters.mock import MockAdapter
from firmware_manager.config import Settings
from firmware_manager.constants import (
    ControllerMode,
    DeviceType,
    ErrorCode,
    HealthStatus,
    RiskLevel,
    TaskFsmState,
)
from firmware_manager.core.executor.fsm import TERMINAL_TASK_STATES
from firmware_manager.core.executor.runner import TaskRunner
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.paths import Layout
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20260923T110000-GERRY-PC-001"
_HOST_ID = "srv-001"
_DEVICE_ID = "d-0000_3b_00_0"


# ---------------------------------------------------------------------- #
# 一套够真的假执行通道
# ---------------------------------------------------------------------- #
class _FakeExecutor:
    """内存 shell：锁的 mkdir/printf、stat 判龄都在本地真跑。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.commands: list[str] = []

    def run(self, command: str, *, timeout: int | None = None) -> CommandResult:
        import subprocess

        self.commands.append(command)
        _, _, rest = command.partition("bash -c ")
        script = rest[1:-1] if rest.startswith(("'", '"')) else rest
        try:
            import shlex

            script = shlex.split(rest)[0] if rest else command
        except (ValueError, IndexError):
            script = command
        proc = subprocess.run(
            ["bash", "-c", script.replace("/run/lock/fwmanager", str(self.root))],
            capture_output=True,
            text=True,
            check=False,
        )
        return CommandResult(
            command=command,
            return_code=proc.returncode,
            stdout=proc.stdout,
            stderr=proc.stderr,
            raw_stdout=proc.stdout,
        )


def _manifest(*, reboot_required: bool) -> FirmwareManifest:
    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": "bcm-9440-8i-6.14-to-7.20",
            "vendor": "broadcom",
            "device_type": "raid",
            "adapter": "MockAdapter",
            "identity": {"pci": [{"vendor": "1000", "device": "10e2"}], "board_ids": ["BD01"]},
            "target_version": "7.20",
            "version": {"field": "FW Package", "regex": "FW Package\\s+([0-9.]+)"},
            "firmware": {"file": "firmware/x.bin", "sha256": "a" * 64},
            "upgrade": {"tool": "storcli64", "min_tool_version": "007.1005", "params": {}},
            "verify": {"expected_version": "7.20"},
            "rollback": {
                "supported": True,
                "rollback_class": "B",
                "firmware_file": "firmware/rb.bin",
                "version": "6.14",
                "sha256": "b" * 64,
            },
            "reboot_required": reboot_required,
            "risk_level": "medium",
        }
    )


def _device() -> Device:
    return Device(
        device_id=_DEVICE_ID,
        host_id=_HOST_ID,
        device_type=DeviceType.RAID,
        vendor="broadcom",
        model="9440-8i",
        pci_address="0000:3b:00.0",
        pci_vendor_id="1000",
        pci_device_id="10e2",
        controller_mode=ControllerMode.RAID,
        firmware_version="6.14",
        health=HealthStatus.OPTIMAL,
        adapter="MockAdapter",
    )


class _StubSFTP:
    """只回答"远端文件哈希"的假 SFTP —— 真的 ``_upload_and_verify`` 会做 flash 前复校。

    故意**不**把整个上传阶段桩掉：上一版这里直接替掉 `_upload_and_verify`，于是
    真代码里"UPLOADING 直跳 FLASH_BOUNDARY"这条非法转移永远照不出来（现场
    症状：上传成功后整个 Job 报 ``IllegalStateTransition``）。
    """

    def __init__(self, digest: str) -> None:
        self.digest = digest

    def remote_sha256(self, _remote_path: str) -> str:
        return self.digest


class _StubRunner(TaskRunner):
    """把"外部世界"整体替换成一堆受控返回，只为把 ``run()`` 走完。

    每个被覆写的方法都对应一个真实副作用（SSH / 远程命令 / 重启）。被测的是
    **状态机序列本身** —— 那正是三条断链所在：序列一旦缺环就会抛
    ``IllegalStateTransition``，而零件级测试永远走不到那个位置。
    """

    def __init__(self, **kwargs) -> None:
        super().__init__(**kwargs)
        self.reboots = 0
        self.presence_probes = 0
        self.rollback_entered = 0
        self.flash_fails = False
        #: 把"flash 前复校"把成不一致，验证 UPLOAD_VERIFY 的失败出口只能去 ABORTED。
        self.upload_hash_mismatch = False
        self._manifest_for_test: FirmwareManifest | None = None
        self._context_for_test = None
        self._pipeline: list[TaskFsmState] = []

    # --- 传输与发现 ---
    def _ensure_ssh(self, *, reconnect: bool = False) -> object:
        from firmware_manager.core.models.adapter_result import AdapterResult

        adapter = MockAdapter(
            ssh=None,
            sftp=_StubSFTP("f" * 64 if self.upload_hash_mismatch else "a" * 64),
            executor=None,
        )  # type: ignore[arg-type]
        assert self._context_for_test is not None, "夹具必须先绑好 AdapterContext"
        adapter.bind_context(self._context_for_test)
        self._adapter = adapter
        self._ssh = SimpleNamespace(privilege_prefix=lambda: "")
        return AdapterResult.ok(message="stub 通道就绪")

    def _discover(self, task: UpgradeTask) -> UpgradeTask:
        self._live_device = self._device
        return self._transition(task, to_state=TaskFsmState.MATCHING, message="stub 发现完成")

    def _match(self, task: UpgradeTask) -> UpgradeTask:
        self._manifest = self._manifest_for_test
        return self._transition(task, to_state=TaskFsmState.PLAN_GUARD, message="stub 匹配完成")

    def _plan_guard(self, task: UpgradeTask) -> UpgradeTask:
        return self._transition(task, to_state=TaskFsmState.PREFLIGHT, message="stub 计划校验通过")

    def _preflight(self, task: UpgradeTask) -> UpgradeTask:
        return self._transition(
            task, to_state=TaskFsmState.DEVICE_LOCK_ACQUIRE, message="stub 预检通过"
        )

    def _acquire_device_lock(self, task: UpgradeTask) -> UpgradeTask:
        self._lock_acquired = True
        return self._transition(task, to_state=TaskFsmState.BACKUP, message="stub 锁已获取")

    def _backup(self, task: UpgradeTask) -> UpgradeTask:
        return self._transition(task, to_state=TaskFsmState.UPLOADING, message="stub 备份完成")

    # 注意：`_upload_and_verify` **不**被桩掉 —— 它自己就是本文件要验的对象
    # （``UPLOADING → UPLOAD_VERIFY → FLASH_BOUNDARY`` 两跳都得真走一遇）。

    def _upgrade(self, task: UpgradeTask) -> UpgradeTask:
        """默认成功；``flash_fails=True`` 时按真实出口落 ``UPGRADE_FAILED``。

        ``UPGRADE_FAILED`` 只能从 ``UPGRADING`` 进入（转移表），所以失败也必须先
        越过分界 —— 与真实 ``_upgrade`` 一致（它先落到 ``UPGRADING`` 再判结果）。
        """
        task = self._transition(task, to_state=TaskFsmState.UPGRADING, message="stub 越过分界")
        if getattr(self, "flash_fails", False):
            return self._fail_post_flash(task, ErrorCode.UPGRADE_COMMAND_FAILED, "stub flash 失败")
        return self._transition(
            task, to_state=TaskFsmState.REBOOT_DECISION, message="stub flash 完成"
        )

    def _rollback_chain(self, task: UpgradeTask) -> UpgradeTask:
        """计数器：回滚功能已停用（2026-09-29），基类已不再有这个入口。

        保留覆写是为了让「回滚链路**从未**被进入」这条断言有可观测的落点 ——
        万一将来有人把回滚链路接回去，``rollback_entered`` 立刻非零、用例会红。
        """
        self.rollback_entered += 1
        return task

    def _refresh_live_device(self) -> Device | None:
        """重发现返回"已刷成目标版本"的设备 —— 验证引擎据此判成功。"""
        refreshed = self._device.model_copy(update={"firmware_version": "7.20"})
        self._live_device = refreshed
        return refreshed

    def _issue_reboot(self) -> bool:
        self.reboots += 1
        return True

    def _wait_until_reachable(self, *, require_down: bool = False) -> bool:
        return True

    def _probe_presence(self) -> bool:
        self.presence_probes += 1
        return True

    def _load_backup(self):
        from firmware_manager.core.backup.manager import BackupSet

        return BackupSet(
            job_id=self._job.job_id,
            host_id=_HOST_ID,
            device_id=_DEVICE_ID,
            directory=self._layout.device_backup_dir(  # type: ignore[union-attr]
                self._job.job_id, _HOST_ID, _DEVICE_ID
            ),
        )

    # --- 观测 ---
    def _transition(self, task, **kwargs):
        outcome = super()._transition(task, **kwargs)
        self._pipeline.append(outcome.state)
        return outcome


# ---------------------------------------------------------------------- #
# 用例：把 run() 走完，断言状态机序列
# ---------------------------------------------------------------------- #
def _drive(
    tmp_path: Path,
    *,
    reboot_required: bool,
    flash_fails: bool = False,
    max_rollback_attempts: int = 0,
) -> tuple[UpgradeTask, _StubRunner]:
    """把 Task 从 PENDING 推到终态，返回最终 Task 与 Runner（供断言副作用）。

    ``max_rollback_attempts`` 默认 0（= 关闭自动回滚，代码默认值）：flash 失败时
    任务会直接落 ``FAILED``，**不进**回滚链路。要验回滚链路请显式调大。
    """
    from firmware_manager.adapters.base import AdapterContext

    settings = Settings().model_copy(
        update={
            "execution": Settings().execution.model_copy(
                update={"max_rollback_attempts": max_rollback_attempts}
            )
        }
    )
    layout = Layout(root=tmp_path)
    job = UpgradeJob(
        job_id=_JOB_ID,
        name="runner-e2e",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=(_HOST_ID,),
    )
    device = _device()
    task = UpgradeTask(
        task_id="TASK-001",
        job_id=job.job_id,
        host_id=_HOST_ID,
        device_id=device.device_id,
        pci_address=device.pci_address,
        current_version="6.14",
        original_version="6.14",
        target_version="7.20",
        # 重启意图的**唯一来源**是 Task 自己（操作员在第 2 步的必选，由
        # ``build_tasks_from_plan`` 盖章）。Manifest 的同名字段只是兜底来源，
        # 执行期不再读它 —— 见 ``TaskRunner._reboot_decision``。
        reboot_required=reboot_required,
    )
    runner = _StubRunner(
        job=job,
        host=Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root"),
        device=device,
        settings=settings,
        state=None,  # 不落库：本用例只验状态机序列
        repo=None,
        layout=layout,
    )
    runner._manifest_for_test = _manifest(reboot_required=reboot_required)  # type: ignore[attr-defined]
    runner.flash_fails = flash_fails
    runner._context_for_test = AdapterContext.build(
        layout=layout, job_id=job.job_id, task_id=task.task_id
    )  # type: ignore[attr-defined]
    return runner.run(task), runner


def test_run_reaches_terminal_state_when_reboot_not_required(tmp_path: Path) -> None:
    """``reboot_required=false``：走 DEVICE_PRESENCE_PROBE 分支，不重启。"""
    result, runner = _drive(tmp_path, reboot_required=False)

    assert result.state in TERMINAL_TASK_STATES, f"未到终态：{result.state}"
    assert runner.reboots == 0, "无需重启激活时不得下发 reboot"
    assert runner.presence_probes == 1, "无需重启也应探测设备是否还在总线上"


def test_run_suspends_at_reboot_pending_when_reboot_required(tmp_path: Path) -> None:
    """``reboot_required=true``：``run()`` 在 flash 成功后**挂起**在 ``REBOOT_PENDING``。

    **为什么不是在这里重启**：重启是主机级副作用。同主机的设备是串行的，若这条 Task
    一刷完就 reboot，会把本机其他正在刷写/上传的设备一并打断。因此 run() 到挂起点
    为止，真正的重启由编排层在该主机**全部设备收口后**统一执行（见
    ``JobOrchestrator._reboot_hosts_after_upgrade`` / ``TaskRunner.run_host_reboot``）。
    """
    result, runner = _drive(tmp_path, reboot_required=True)

    assert result.state is TaskFsmState.REBOOT_PENDING, f"应挂起等待主机级重启，实际 {result.state}"
    assert runner.reboots == 0, "不得在单台设备 run() 里就地重启（会打断同机其他设备）"
    assert runner.presence_probes == 0, "挂起期间不应做存在性探测"


def test_run_does_not_raise_on_the_reboot_path(tmp_path: Path) -> None:
    """回归：重启路径**不得**抛异常（``run()`` 的契约是不中途抛）。

    真机上异常的后果不是"这一台失败"，而是穿透 ``ThreadPoolExecutor.map``
    让整批主机一起中断、且不产出报告。
    """
    try:
        _drive(tmp_path, reboot_required=True)
    except Exception as exc:
        pytest.fail(f"重启路径抛出了异常：{type(exc).__name__}: {exc}")


def test_verify_reads_a_refreshed_device_not_the_pre_flash_snapshot(tmp_path: Path) -> None:
    """验证必须基于**重读**的设备版本，而不是 flash 前的快照（§2.5 第 2 条）。

    夹具里"重发现"把版本改成 7.20（目标版本），而 flash 前快照是 6.14。
    若 ``_verify`` 仍用快照就会判 ``VERIFY_VERSION_MISMATCH`` → ``UPGRADE_FAILED``，
    本用例随即失败 —— 这正是它要钉住的行为。
    """
    result, _runner = _drive(tmp_path, reboot_required=False)

    assert result.state is TaskFsmState.SUCCESS, (
        f"应用重读后的版本判成功，实际 {result.state}"
        f"（err={result.error_code.value if result.error_code else None}）"
    )


# ---------------------------------------------------------------------- #
# flash 失败路径：按**自动回滚开关**分流，且**不得**抛异常
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("reboot_required", [False, True])
def test_flash_failure_never_raises_on_either_rollback_setting(
    tmp_path: Path, reboot_required: bool
) -> None:
    """flash 失败 → ``UPGRADE_FAILED`` → 按回滚开关分流，**两条路都不抛异常**。

    这是最要紧的一条：``UPGRADE_FAILED`` 是**非终态**（终态判断拦不住它），
    而它的出边只有 ``ROLLBACK_DECISION`` 与 ``FAILED``。修复前代码会带着这个状态
    继续走 ``_reboot_decision``/``_verify``，抛 ``IllegalStateTransition`` 穿透
    ``ThreadPoolExecutor.map``：**整批主机中断、不出报告，而那张刚刷坏的卡
    连一次回滚都没试过** —— 恰恰是硬件风险最高的场景。
    """
    try:
        result, runner = _drive(tmp_path, reboot_required=reboot_required, flash_fails=True)
    except Exception as exc:
        pytest.fail(f"flash 失败路径抛出了异常：{type(exc).__name__}: {exc}")

    assert result.state in TERMINAL_TASK_STATES, f"未到终态：{result.state}"
    # 失败之后不得再假装重启/验证
    assert runner.reboots == 0, "flash 都失败了，不得再下发 reboot"
    assert runner.presence_probes == 0, "flash 都失败了，不得再做存在性探测"
    # 回滚功能已停用（2026-09-29）：任何配置下都不进回滚链路
    assert runner.rollback_entered == 0, "回滚功能已停用，不得进入回滚链路"
    assert result.state is TaskFsmState.FAILED, f"应直接落 FAILED，实际 {result.state}"


def test_flash_failure_never_enters_the_rollback_chain_even_when_the_limit_is_raised(
    tmp_path: Path,
) -> None:
    """对照组：即使把 ``max_rollback_attempts`` 调大，flash 失败也**不进**回滚链路。

    回滚功能已停用（2026-09-29）：上限这个旋钮不再有任何执行期效果，
    失败一律直接落 ``FAILED`` 转人工。
    """
    result, runner = _drive(
        tmp_path, reboot_required=False, flash_fails=True, max_rollback_attempts=1
    )

    assert runner.rollback_entered == 0, "回滚功能已停用，调大上限也不得进回滚链路"
    assert result.state is TaskFsmState.FAILED, f"应直接落 FAILED，实际 {result.state}"
    assert result.state in TERMINAL_TASK_STATES, f"未到终态：{result.state}"


# ---------------------------------------------------------------------- #
# 重启子流程 + 真库：``risk_level`` 归一（现场 JOB-20260924T023343 / TASK-002）
# ---------------------------------------------------------------------- #
class _RebootFlowRunner(TaskRunner):
    """只覆写重启子流程的三个外部动作，其余一律走真实实现（含 ``_emit`` / StateManager）。

    与 ``_StubRunner`` 的区别正是本用例的要害：**绝不打桩 ``_reboot_subflow``**。
    一旦打桩，``_emit(..., task_updates={"risk_level": ...})`` 这条真代码路径就照不到，
    而缺陷恰恰活在这条路径上（见下）。
    """

    def __init__(self, *, reboot_required: bool, **kwargs) -> None:
        super().__init__(**kwargs)
        self._manifest_for_test = _manifest(reboot_required=reboot_required)

    def _ensure_ssh(self, *, reconnect: bool = False) -> object:
        from firmware_manager.core.models.adapter_result import AdapterResult

        adapter = MockAdapter(ssh=None, sftp=_StubSFTP("a" * 64), executor=None)  # type: ignore[arg-type]
        assert self._context_for_test is not None, "夹具必须先绑好 AdapterContext"
        adapter.bind_context(self._context_for_test)
        self._adapter = adapter
        self._ssh = SimpleNamespace(privilege_prefix=lambda: "")
        return AdapterResult.ok(message="stub 通道就绪")

    def _discover(self, task: UpgradeTask) -> UpgradeTask:
        self._live_device = self._device
        return self._transition(task, to_state=TaskFsmState.MATCHING, message="stub 发现完成")

    def _match(self, task: UpgradeTask) -> UpgradeTask:
        self._manifest = self._manifest_for_test
        return self._transition(task, to_state=TaskFsmState.PLAN_GUARD, message="stub 匹配完成")

    def _plan_guard(self, task: UpgradeTask) -> UpgradeTask:
        return self._transition(task, to_state=TaskFsmState.PREFLIGHT, message="stub 计划校验通过")

    def _preflight(self, task: UpgradeTask) -> UpgradeTask:
        return self._transition(
            task, to_state=TaskFsmState.DEVICE_LOCK_ACQUIRE, message="stub 预检通过"
        )

    def _acquire_device_lock(self, task: UpgradeTask) -> UpgradeTask:
        self._lock_acquired = True
        return self._transition(task, to_state=TaskFsmState.BACKUP, message="stub 锁已获取")

    def _backup(self, task: UpgradeTask) -> UpgradeTask:
        return self._transition(task, to_state=TaskFsmState.UPLOADING, message="stub 备份完成")

    def _upgrade(self, task: UpgradeTask) -> UpgradeTask:
        task = self._transition(task, to_state=TaskFsmState.UPGRADING, message="stub 越过分界")
        return self._transition(
            task, to_state=TaskFsmState.REBOOT_DECISION, message="stub flash 完成"
        )

    # 重启子流程的三个外部副作用：桩掉；``_reboot_subflow`` 本体（含 _emit）**保持真实**。
    def _issue_reboot(self) -> bool:
        return True

    def _wait_until_reachable(self, *, require_down: bool = False) -> bool:
        return True

    def _refresh_live_device(self) -> Device | None:
        refreshed = self._device.model_copy(update={"firmware_version": "7.20"})
        self._live_device = refreshed
        return refreshed


def _reboot_device() -> Device:
    """``is_boot_device="yes"`` —— ``reboot_risk_confirm`` 必报 ``BOOT_DEVICE`` 风险因子。

    这是从现场日志倒推出来的关键前置：只有 ``risky=True`` 才会走上
    ``task_updates["risk_level"] = <值>`` 那一支，缺陷也只在那一支暴露。
    """
    return _device().model_copy(update={"is_boot_device": "yes"})


def test_reboot_risk_update_persists_enum_not_bare_string(ctx) -> None:
    """重启风险因子命中 → ``risk_level`` 升 ``HIGH``，且**必须是枚举**而非裸串。

    现场依据（JOB-20260924T023343-GERRY-PC-001 / TASK-002）：flash 成功、进
    ``REBOOT_RISK_CONFIRM`` 采到风险因子，随后 ``save_progress`` 抛
    ``AttributeError: 'str' object has no attribute 'value'``（``_task_columns`` 里
    ``task.risk_level.value``）。根因是 ``model_copy(update=...)`` **不做字段校验**
    （pydantic v2 已实证）：``"high"`` 会被原样存进 ``risk_level``。

    后果不是"少一次升级"，而是**在设备已被刷写、尚未重启激活**的窗口里崩掉 ——
    收口只能停在 ``HOST_UNREACHABLE``，既没重启激活新固件，也没进回滚链路。

    本用例用**真库 + 真 StateManager** 走完重启子流程：裸串若复发，收口消息里会出现
    ``AttributeError``，Task 也不可能以 ``SUCCESS`` 闭环。
    """
    from firmware_manager.adapters.base import AdapterContext
    from firmware_manager.core.state.state_manager import StateManager

    settings = ctx.settings
    device = _reboot_device()
    job = UpgradeJob(
        job_id=_JOB_ID,
        name="reboot-risk",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=(_HOST_ID,),
    )
    host = Host(id=_HOST_ID, hostname=_HOST_ID, address="10.0.0.1", username="root")
    task = UpgradeTask(
        task_id="TASK-001",
        job_id=job.job_id,
        host_id=_HOST_ID,
        device_id=device.device_id,
        pci_address=device.pci_address,
        current_version="6.14",
        original_version="6.14",
        target_version="7.20",
        risk_level=RiskLevel.MEDIUM,
        # 走重启链路的前提：Task 自己带"需重启"（执行期不再读 Manifest）。
        reboot_required=True,
    )
    # 真库：外键要求 host / device / job / task 先落库。
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])
    ctx.repo.save_job(job)
    ctx.repo.save_task(task)

    runner = _RebootFlowRunner(
        reboot_required=True,
        job=job,
        host=host,
        device=device,
        settings=settings,
        state=StateManager(repo=ctx.repo, settings=settings),
        repo=ctx.repo,
        layout=ctx.layout,
    )
    runner._context_for_test = AdapterContext.build(  # type: ignore[attr-defined]
        layout=ctx.layout, job_id=job.job_id, task_id=task.task_id
    )

    result = runner.run(task)

    # 第一阶段：run() 挂起在 REBOOT_PENDING（不在此重启）
    assert result.state is TaskFsmState.REBOOT_PENDING, f"未挂起等待主机重启：{result.state}"

    # 第二阶段：编排层统一重启（run_host_reboot）后继续验证到终态
    result = runner.run_host_reboot(result)
    if result.state is TaskFsmState.DEVICE_PRESENCE_PROBE:
        result = runner.continue_after_reboot(result)

    assert result.state is TaskFsmState.SUCCESS, (
        f"重启后未走到终态：{result.state}"
        f"（err={result.error_code.value if result.error_code else None}）"
    )
    assert result.risk_level is RiskLevel.HIGH, (
        f"风险因子命中却没升级 risk_level：{result.risk_level!r}"
    )
    stored = ctx.repo.get_task(_JOB_ID, "TASK-001")
    assert stored is not None
    assert stored.risk_level is RiskLevel.HIGH, "落库后 risk_level 应为枚举"
    events = ctx.repo.events_of("TASK-001")
    crash = [e for e in events if e.message and "AttributeError" in e.message]
    assert not crash, f"重启子流程再次被裸串击穿：{crash[0].message}"
    assert all("收口" not in (e.message or "") for e in events), "不应走到收口"
