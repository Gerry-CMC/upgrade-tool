"""升级成功后自动清理目标机上被传送的文件（用户口径：无感知善后）。

钉住三件事：

1. 清理只碰 ``<remote_work_dir>/<job_id>/<task_id>/``（主控生成的路径），越权路径一律拒绝；
2. **只清理升级成功的 Task** —— 失败目录要留给现场定位与人工处置；
3. 清理是**尽力而为**：连不上/删不掉绝不改动 Task 结果、绝不抛异常。

为什么在 Job 收尾才删（而不是某个 Task 一成功就删）：同主机多张同型号卡共用同一份远端
镜像，删早了会让后续卡片的复用（实测哈希）必然失败、退化成每张卡重传一遍；故清理挂在
``JobOrchestrator._run_batches`` 的末尾（全部主机重启与逐卡校验都收口之后）。
"""

from __future__ import annotations

import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest

from firmware_manager.constants import DeviceType, ErrorCode, HealthStatus, TaskFsmState
from firmware_manager.core.models.adapter_result import AdapterResult
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.paths import Layout
from firmware_manager.transport.sftp import SFTPManager

_JOB = "JOB-20261020T120000-GERRY-PC-001"


def _job() -> UpgradeJob:
    return UpgradeJob(
        job_id=_JOB,
        name="cleanup",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=("srv-a",),
    )


def _host(host_id: str = "srv-a") -> Host:
    return Host(id=host_id, hostname=host_id, address="10.0.0.1", username="root")


def _task(
    task_id: str,
    host_id: str = "srv-a",
    *,
    state: TaskFsmState = TaskFsmState.SUCCESS,
) -> UpgradeTask:
    return UpgradeTask(
        task_id=task_id,
        job_id=_JOB,
        host_id=host_id,
        device_id="d-0000_01_00_0",
        state=state,
    )


def _device() -> Device:
    return Device(
        device_id="d-0000_01_00_0",
        host_id="srv-a",
        device_type=DeviceType.RAID,
        vendor="broadcom",
        model="9440-8i",
        pci_address="0000:01:00.0",
        pci_vendor_id="1000",
        pci_device_id="10e2",
        firmware_version="6.14",
        health=HealthStatus.OPTIMAL,
        adapter="MockAdapter",
    )


# ---------------------------------------------------------------------- #
# 传输层：清理的边界就是"主控生成的目录"，一个字节都不多删
# ---------------------------------------------------------------------- #
def test_cleanup_and_rmdir_stay_inside_the_job_whitelist(
    workspace: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """``cleanup_remote`` 只删根**之内**的路径；``remove_empty_dir`` 只删空壳（用 rmdir）。"""
    layout = Layout(root=workspace)
    job_root = layout.remote_job_dir(_JOB)
    task_dir = layout.remote_work_dir(_JOB, "TASK-001")
    manager = SFTPManager(ssh=object(), settings=None)  # type: ignore[arg-type]
    manager.set_whitelist_root(job_root)
    commands: list[str] = []
    monkeypatch.setattr(manager, "_ssh_run", lambda command: commands.append(command) or None)

    assert manager.cleanup_remote(task_dir).is_success
    # Job 目录本身是"根"，不是"根内的文件" —— 严格口径拒绝，免得一次 rm -rf 抹掉整批目录。
    assert manager.cleanup_remote(job_root).is_blocked
    assert manager.cleanup_remote("/etc").is_blocked
    # 空壳回收走 rmdir：目录一旦非空（失败目录留着证据）它自己就失败，绝不递归。
    assert manager.remove_empty_dir(job_root).is_success
    assert manager.remove_empty_dir("/etc/passwd").is_blocked

    assert len(commands) == 2, commands
    assert "rm -rf" in commands[0] and commands[0].endswith(task_dir)
    assert "rmdir" in commands[1] and "rm -rf" not in commands[1]


# ---------------------------------------------------------------------- #
# TaskRunner：逐 Task 删目录 + 收空壳，开短会话且必关
# ---------------------------------------------------------------------- #
class _FakeSSH:
    """假会话，只记录"建过、关过"——清理只用到 ``connect`` / ``close``。"""

    #: 与真实 SSHManager 同形：RemoteExecutor 要按连接串行，替身必须提供命令锁。
    command_lock = threading.RLock()

    instances: list[_FakeSSH] = []

    def __init__(self, host: object, settings: object) -> None:
        self.host = host
        self.closed = False
        _FakeSSH.instances.append(self)

    def connect(self) -> AdapterResult:
        return AdapterResult.ok()

    def close(self) -> None:
        self.closed = True


class _FakeSFTP:
    instances: list[_FakeSFTP] = []

    def __init__(self, ssh: object, settings: object) -> None:
        self.roots: list[str] = []
        self.cleaned: list[str] = []
        self.emptied: list[str] = []
        self.result = AdapterResult.ok()
        _FakeSFTP.instances.append(self)

    def set_whitelist_root(self, root: str) -> None:
        self.roots.append(root)

    def cleanup_remote(self, remote_dir: str) -> AdapterResult:
        self.cleaned.append(remote_dir)
        return self.result

    def remove_empty_dir(self, remote_dir: str) -> AdapterResult:
        self.emptied.append(remote_dir)
        return self.result


def _runner(tmp_path: Path) -> tuple[Any, Layout]:
    from firmware_manager.core.executor.runner import TaskRunner

    root = tmp_path / "ws"
    root.mkdir(parents=True, exist_ok=True)
    layout = Layout(root=root)
    runner = TaskRunner(
        job=_job(),
        host=_host(),
        device=None,
        settings=None,
        layout=layout,
    )  # type: ignore[arg-type]
    return runner, layout


def test_runner_cleans_every_task_dir_and_reclaims_the_empty_job_dir(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeSSH.instances = []
    _FakeSFTP.instances = []
    monkeypatch.setattr("firmware_manager.transport.ssh.SSHManager", _FakeSSH)
    monkeypatch.setattr("firmware_manager.transport.sftp.SFTPManager", _FakeSFTP)
    runner, layout = _runner(tmp_path)

    runner.cleanup_remote_work_dirs([_task("TASK-001"), _task("TASK-002")])

    job_root = layout.remote_job_dir(_JOB)
    sftp = _FakeSFTP.instances[-1]
    assert sftp.roots == [job_root], sftp.roots
    assert sftp.cleaned == [
        layout.remote_work_dir(_JOB, "TASK-001"),
        layout.remote_work_dir(_JOB, "TASK-002"),
    ]
    assert sftp.emptied == [job_root], "成功目录删净后要顺手收掉空壳 Job 目录"
    assert _FakeSSH.instances[-1].closed is True, "短会话必须关掉，别在 Job 收尾泄漏 SSH"


def test_runner_cleanup_is_silent_when_the_host_is_unreachable(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeSSH.instances = []
    _FakeSFTP.instances = []
    monkeypatch.setattr("firmware_manager.transport.sftp.SFTPManager", _FakeSFTP)

    class _DeadSSH(_FakeSSH):
        def connect(self) -> AdapterResult:
            return AdapterResult.failed(ErrorCode.HOST_UNREACHABLE, "主机失联")

    monkeypatch.setattr("firmware_manager.transport.ssh.SSHManager", _DeadSSH)
    runner, _layout = _runner(tmp_path)

    runner.cleanup_remote_work_dirs([_task("TASK-001")])  # 不抛异常

    assert _FakeSFTP.instances == [], "没连上就不该建 SFTP 通道"
    assert _DeadSSH.instances[-1].closed is True


def test_runner_cleanup_failure_never_touches_the_upgrade_result(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _FakeSSH.instances = []
    _FakeSFTP.instances = []
    monkeypatch.setattr("firmware_manager.transport.ssh.SSHManager", _FakeSSH)

    class _DeniedSFTP(_FakeSFTP):
        def __init__(self, ssh: object, settings: object) -> None:
            super().__init__(ssh, settings)
            self.result = AdapterResult.failed(ErrorCode.PERM_DENIED, "permission denied")

    monkeypatch.setattr("firmware_manager.transport.sftp.SFTPManager", _DeniedSFTP)
    runner, layout = _runner(tmp_path)

    runner.cleanup_remote_work_dirs([_task("TASK-001")])  # 不抛异常

    denied = _DeniedSFTP.instances[-1]
    assert denied.cleaned == [layout.remote_work_dir(_JOB, "TASK-001")]
    assert denied.emptied, "一个 Task 删不掉也要走到 rmdir，不能中断后续主机的清理"


# ---------------------------------------------------------------------- #
# 编排层：只清理"升级成功 + 拿得到 Host"的 Task，且挂在 Job 收尾
# ---------------------------------------------------------------------- #
def _plan(host_map: dict[str, Host]) -> Any:
    from firmware_manager.core.orchestrator import OrchestrationPlan

    return OrchestrationPlan(document=None, job=_job(), tasks=[], host_map=host_map)


def test_orchestrator_sweeps_only_successful_tasks_on_reachable_hosts() -> None:
    from firmware_manager.core.orchestrator import JobOrchestrator

    orchestrator = JobOrchestrator(object(), plan=_plan({"srv-a": _host()}))  # type: ignore[arg-type]
    calls: list[list[str]] = []

    class _Recorder:
        def cleanup_remote_work_dirs(self, tasks: list[UpgradeTask]) -> None:
            calls.append([task.task_id for task in tasks])

        def close(self) -> None:
            calls.append(["closed"])

    orchestrator._make_runner = lambda *a, **k: _Recorder()  # type: ignore[method-assign]

    completed = {
        ("srv-a", "d-1"): _task("TASK-001", "srv-a"),
        ("srv-a", "d-2"): _task("TASK-002", "srv-a", state=TaskFsmState.FAILED),
        ("srv-b", "d-3"): _task("TASK-001", "srv-b"),  # host_map 里没有 srv-b → 连不上
    }

    orchestrator._cleanup_remote_work_dirs(completed, by_device={}, document=None)

    assert calls == [["TASK-001"], ["closed"]], calls


def test_run_invokes_the_cleanup_sweep_after_all_tasks(tmp_path: Path) -> None:
    """``_run_batches`` 末尾必须真的调用清理 —— 否则"自动清理"只是一句注释。"""
    from firmware_manager.core.orchestrator import JobOrchestrator, OrchestrationPlan
    from tests.test_force_passthrough import _context

    ctx = _context(tmp_path)
    job = _job()
    ctx.repo.save_job(job)
    host = _host()
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([_device()])
    task = _task("TASK-001", state=TaskFsmState.PENDING)
    ctx.repo.save_task(task)
    plan = OrchestrationPlan(document=None, job=job, tasks=[task], host_map={})
    orchestrator = JobOrchestrator(ctx, plan=plan)
    orchestrator._run_one = lambda item, *a, **k: item.model_copy(  # type: ignore[method-assign]
        update={"state": TaskFsmState.SUCCESS}
    )

    seen: list[dict[Any, UpgradeTask]] = []
    orchestrator._cleanup_remote_work_dirs = lambda completed, **kw: seen.append(  # type: ignore[method-assign]
        dict(completed)
    )

    results = orchestrator.run(keep_going=True)

    assert [item.state for item in results] == [TaskFsmState.SUCCESS]
    assert seen, "run() 收尾没有触发远端清理"
    assert all(item.state is TaskFsmState.SUCCESS for item in seen[0].values())
