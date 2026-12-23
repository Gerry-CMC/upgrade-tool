"""主机级重启的**独立性**（2026-10-09 用户口径）。

用户原话：

> 当 A 主机上的所有设备刷写完即可进入重启，无需等待其它机器刷写完成，更无需等待
> A 机器重启完成后，B 或其他机器再重启；即当一台机器上的所有设备刷写完成后即刻重启，
> 不应受其它机器影响，每台机器都应独立重启，不应该串行。

旧实现把重启统一放在**批次循环之后**、并逐台串行 —— 两台机器一起升级时，
一台 20 分钟的重启会把另一台早已刷完的机器一起拖住，且"重启阶段"要等**所有**
机器都刷完才开始。

本文件钉住两条不变量：

1. **触发时机**：某主机的全部 Task 一收口就立刻重启它，不等同批 / 后续批次里的
   其它主机刷完；
2. **并发**：多台主机的重启**重叠**执行（不是一台接一台）。

（"每台设备的收尾校验各用绑定自己 device 的 Runner"另见
``tests/test_host_reboot.py::test_host_reboot_pass_reboots_when_all_devices_succeeded``。）
"""

from __future__ import annotations

import threading
import time
from datetime import datetime, timezone

import pytest

from tests.test_force_passthrough import (
    _context,
)

pytestmark = pytest.mark.failure_scenario


def _build_plan(ctx, host_ids: tuple[str, ...]):
    """每台主机一台设备的最小 Job（Task 全部 ``PENDING``、要求重启）。"""
    from firmware_manager.constants import DeviceType, HealthStatus, TaskFsmState
    from firmware_manager.core.models.device import Device
    from firmware_manager.core.models.host import Host
    from firmware_manager.core.models.job import UpgradeJob
    from firmware_manager.core.models.task import UpgradeTask
    from firmware_manager.core.orchestrator import OrchestrationPlan

    job = UpgradeJob(
        job_id="JOB-20261009T015021-GERRY-PC-001",
        name="reboot-parallel",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=host_ids,
    )
    hosts = [
        Host(id=host_id, hostname=host_id, address=f"10.0.0.{index}", username="root")
        for index, host_id in enumerate(host_ids, start=1)
    ]
    for host in hosts:
        ctx.repo.upsert_host(host)
    ctx.repo.save_job(job)

    devices = [
        Device(
            device_id=f"d-{index:02d}",
            host_id=host.id,
            device_type=DeviceType.RAID,
            vendor="linkdata",
            model="3260-18i 8G",
            pci_address=f"0000:{index:02d}:00.0",
            pci_vendor_id="1ff2",
            pci_device_id="30a2",
            firmware_version="2.10.0.7",
            health=HealthStatus.OPTIMAL,
            adapter="MockAdapter",
        )
        for index, host in enumerate(hosts, start=1)
    ]
    ctx.repo.upsert_devices(devices)

    tasks = []
    for index, device in enumerate(devices, start=1):
        task = UpgradeTask(
            task_id=f"TASK-{index:03d}",
            job_id=job.job_id,
            host_id=device.host_id,
            device_id=device.device_id,
            state=TaskFsmState.PENDING,
            reboot_required=True,
        )
        ctx.repo.save_task(task)
        tasks.append(task)
    return OrchestrationPlan(document=None, job=job, tasks=tasks, host_map={})


def _key(task):
    return (task.host_id, task.device_id)


def test_a_host_reboots_as_soon_as_its_own_devices_finish(tmp_path) -> None:
    """A 机刷完立刻重启；B 机的刷写**不必**等 A 的重启结束。

    负向验证（把 ``_dispatch_ready_reboots`` 挪回批次循环之后 → 立刻红）：
    B 的 ``_run_one`` 会一直等不到 ``srv-a`` 开始重启，5 秒后断言失败。
    """
    from firmware_manager.constants import TaskFsmState
    from firmware_manager.core.orchestrator import JobOrchestrator

    ctx = _context(tmp_path)
    plan = _build_plan(ctx, ("srv-a", "srv-b"))
    orchestrator = JobOrchestrator(ctx, plan=plan)

    order: list[str] = []
    a_reboot_started = threading.Event()

    def _fake_run_one(task, *_args, **_kwargs):
        if task.host_id == "srv-b":
            # 旧实现把重启统一放在批次循环**之后**，B 的刷写与 A 的重启没有交集，
            # 这里会一直等到超时。
            assert a_reboot_started.wait(timeout=5), (
                "srv-b 的刷写一直等不到 srv-a 开始重启 —— 重启仍被全局屏障挡住"
            )
        order.append(f"flash-done:{task.host_id}")
        return task.model_copy(update={"state": TaskFsmState.REBOOT_PENDING})

    def _fake_reboot_host(*, host_tasks, by_device, document):
        host_id = host_tasks[0].host_id
        order.append(f"reboot-start:{host_id}")
        if host_id == "srv-a":
            a_reboot_started.set()
            time.sleep(0.3)
        order.append(f"reboot-end:{host_id}")
        return {
            _key(task): task.model_copy(update={"state": TaskFsmState.SUCCESS})
            for task in host_tasks
        }

    orchestrator._run_one = _fake_run_one  # type: ignore[assignment]
    orchestrator._reboot_host = _fake_reboot_host  # type: ignore[assignment]

    results = orchestrator.run(keep_going=True)

    assert all(task.state is TaskFsmState.SUCCESS for task in results), results
    assert order.index("reboot-start:srv-a") < order.index("flash-done:srv-b"), (
        f"srv-a 必须先于 srv-b 的刷写收尾开始重启：{order}"
    )
    assert order.index("flash-done:srv-b") < order.index("reboot-end:srv-a"), (
        f"srv-b 的刷写不得等 srv-a 重启结束（重启被串行化了）：{order}"
    )


def test_two_hosts_reboot_in_parallel_not_serially(tmp_path) -> None:
    """两台主机的重启必须**重叠**执行（串行的话墙钟 ≈ 2× 单台）。

    负向验证（把 ``reboot_pool`` 换成逐台同步调用 → 立刻红）：
    两台的重启不再重叠，且墙钟翻倍。
    """
    from firmware_manager.constants import TaskFsmState
    from firmware_manager.core.orchestrator import JobOrchestrator

    ctx = _context(tmp_path)
    plan = _build_plan(ctx, ("srv-a", "srv-b"))
    orchestrator = JobOrchestrator(ctx, plan=plan)

    order: list[str] = []
    per_host_seconds = 0.5

    def _fake_run_one(task, *_args, **_kwargs):
        return task.model_copy(update={"state": TaskFsmState.REBOOT_PENDING})

    def _fake_reboot_host(*, host_tasks, by_device, document):
        host_id = host_tasks[0].host_id
        order.append(f"start:{host_id}")
        time.sleep(per_host_seconds)
        order.append(f"end:{host_id}")
        return {
            _key(task): task.model_copy(update={"state": TaskFsmState.SUCCESS})
            for task in host_tasks
        }

    orchestrator._run_one = _fake_run_one  # type: ignore[assignment]
    orchestrator._reboot_host = _fake_reboot_host  # type: ignore[assignment]

    started = time.monotonic()
    results = orchestrator.run(keep_going=True)
    elapsed = time.monotonic() - started

    assert all(task.state is TaskFsmState.SUCCESS for task in results), results
    starts = [index for index, item in enumerate(order) if item.startswith("start:")]
    ends = [index for index, item in enumerate(order) if item.startswith("end:")]
    assert len(starts) == len(ends) == 2, f"两台主机各重启一次：{order}"
    assert max(starts) < min(ends), f"两台主机的重启没有重叠（被串行化了）：{order}"
    assert elapsed < per_host_seconds * 1.8, (
        f"两台主机的重启没有并发：耗时 {elapsed:.2f}s（单台 {per_host_seconds}s）"
    )


def test_a_host_is_never_dispatched_for_reboot_twice(tmp_path) -> None:
    """同一台主机只提交一次重启（``rebooted`` 去重），且结果并回 Job 结果集。"""
    from firmware_manager.constants import TaskFsmState
    from firmware_manager.core.orchestrator import JobOrchestrator

    ctx = _context(tmp_path)
    plan = _build_plan(ctx, ("srv-a",))
    orchestrator = JobOrchestrator(ctx, plan=plan)

    calls: list[str] = []

    def _fake_run_one(task, *_args, **_kwargs):
        return task.model_copy(update={"state": TaskFsmState.REBOOT_PENDING})

    def _fake_reboot_host(*, host_tasks, by_device, document):
        calls.append(host_tasks[0].host_id)
        return {
            _key(task): task.model_copy(update={"state": TaskFsmState.SUCCESS})
            for task in host_tasks
        }

    orchestrator._run_one = _fake_run_one  # type: ignore[assignment]
    orchestrator._reboot_host = _fake_reboot_host  # type: ignore[assignment]

    results = orchestrator.run(keep_going=True)

    assert calls == ["srv-a"], f"同一台主机只应提交一次重启：{calls}"
    assert results[0].state is TaskFsmState.SUCCESS, "重启后的终态必须并回结果集"
