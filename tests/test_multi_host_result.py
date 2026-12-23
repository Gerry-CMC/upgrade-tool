"""多主机 Job 的结果汇总 —— ``task_id`` 只在**主机内**唯一，不得拿它当 Job 级字典键。

现场（2026-10-03，``JOB-20261003T032957-GERRY-PC-001``）：两台机器（srv-003 / srv-004）
一起升级，开始时『任务执行』页显示 2 台，**跑完只剩 1 台**。

根因：``JobOrchestrator._run_batches`` 的结果汇总字典 ``completed`` 曾以
``task.task_id`` 为键，而 ``build_tasks_from_plan`` 让**每台主机都从 ``TASK-001``
起编号**（为的是日志里 ``TASK-003`` 能读作"本机第 3 台"）。于是后完成的 Task
覆盖先完成的，``run()`` 返回的两条坍缩成同一台 —— 报告与界面随之少一台。

本文件钉住：**Job 内唯一键是 ``(host_id, device_id)``**，与 ``upgrade_tasks``
的主键 ``(job_id, device_id)`` 同构。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from tests.test_force_passthrough import (
    _context,
    _host,  # noqa: F401
)

pytestmark = pytest.mark.failure_scenario


def _task(host_id: str, device_id: str, job_id: str, *, task_id: str = "TASK-001"):
    from firmware_manager.constants import TaskFsmState
    from firmware_manager.core.models.task import UpgradeTask

    return UpgradeTask(
        task_id=task_id,
        job_id=job_id,
        host_id=host_id,
        device_id=device_id,
        state=TaskFsmState.PENDING,
    )


def test_task_key_is_unique_across_hosts_but_task_id_is_not() -> None:
    """``task_id`` 跨主机重名（都是 ``TASK-001``）时，``_task_key`` 必须仍能分开。"""
    from firmware_manager.core.orchestrator import _task_key

    job_id = "JOB-20261003T032957-GERRY-PC-001"
    a = _task("srv-001", "d-0000_81_00_0", job_id)
    b = _task("srv-002", "d-0000_27_00_0", job_id)

    assert a.task_id == b.task_id == "TASK-001", "本用例的前提：两条 Task 的 task_id 相同"
    assert _task_key(a) != _task_key(b)
    assert _task_key(a) == ("srv-001", "d-0000_81_00_0")


def test_multi_host_job_result_does_not_collapse(tmp_path) -> None:
    """两台主机、task_id 都是 ``TASK-001`` → ``run()`` 必须返回**两条不同的** Task。

    负向验证：把 ``_run_batches`` 的 ``completed`` 改回以 ``task_id`` 为键 →
    本用例立刻红（结果只剩一台，``len(results) == 1`` 集合也只剩一个 host）。
    """
    from firmware_manager.constants import DeviceType, FinalState, HealthStatus, TaskFsmState
    from firmware_manager.core.models.device import Device
    from firmware_manager.core.models.host import Host
    from firmware_manager.core.models.job import UpgradeJob
    from firmware_manager.core.orchestrator import JobOrchestrator, OrchestrationPlan

    ctx = _context(tmp_path)
    job = UpgradeJob(
        job_id="JOB-20261003T032957-GERRY-PC-001",
        name="multi-host",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=("srv-001", "srv-002"),
    )
    hosts = [
        Host(id="srv-001", hostname="srv-001", address="10.0.0.1", username="root"),
        Host(id="srv-002", hostname="srv-002", address="10.0.0.2", username="root"),
    ]
    for host in hosts:
        ctx.repo.upsert_host(host)
    ctx.repo.save_job(job)

    devices = [
        Device(
            device_id=f"d-0000_{index:02d}_00_0",
            host_id=host.id,
            device_type=DeviceType.RAID,
            vendor="broadcom",
            model="9440-8i",
            pci_address=f"0000:{index:02d}:00.0",
            pci_vendor_id="1000",
            pci_device_id="10e2",
            firmware_version="6.14",
            health=HealthStatus.OPTIMAL,
            adapter="MockAdapter",
        )
        for index, host in enumerate(hosts, start=1)
    ]
    ctx.repo.upsert_devices(devices)

    # 关键前提：每台主机的 Task 都叫 TASK-001（``build_tasks_from_plan`` 的实际口径）。
    tasks = [
        _task(device.host_id, device.device_id, job.job_id, task_id="TASK-001")
        for device in devices
    ]
    for task in tasks:
        ctx.repo.save_task(task)

    plan = OrchestrationPlan(document=None, job=job, tasks=tasks, host_map={})
    orchestrator = JobOrchestrator(ctx, plan=plan)

    def _fake_run_one(item, _runner_cls, _by_device, _document):
        return item.model_copy(
            update={"state": TaskFsmState.SUCCESS, "final_state": FinalState.SUCCESS}
        )

    orchestrator._run_one = _fake_run_one  # type: ignore[assignment]

    results = orchestrator.run(keep_going=True)

    assert len(results) == 2, f"两台主机的结果被坍缩成了 {len(results)} 条"
    assert {(t.host_id, t.device_id) for t in results} == {
        ("srv-001", "d-0000_01_00_0"),
        ("srv-002", "d-0000_02_00_0"),
    }, "结果里必须两台机器都在（现场症状：跑完只剩一台）"
