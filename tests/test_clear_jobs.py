"""``Repository.clear_jobs`` 的护栏：删库顺序 + 返回被删 job_id + 可重复调用。

钉的是「清空 Job 历史」入口背后的**外键删除顺序**（2026-10-03）。四张表都有外键依赖：

* ``task_events`` 通过复合外键挂在 ``upgrade_tasks(job_id, device_id)``；
* ``upgrade_tasks`` / ``upgrade_plans`` 都对 ``upgrade_jobs.job_id`` 建外键。

删除顺序一旦颠倒（如先删 job 再删 event），SQLite 的外键约束会当场报错 —— 而这个
顺序只有在真实表上跑一遍才测得出来，纯静态检查发现不了。故本文件把一条完整的
``job → plan → task → event`` 链合法落库，再调 ``clear_jobs``，让它要么整条删干净、
要么在这里就红。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from firmware_manager.constants import JobStatus, TaskFsmState
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.core.models.task_event import TaskEvent, TaskEventName

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20261003T000000-GERRY-PC-001"


def _job(job_id: str) -> UpgradeJob:
    return UpgradeJob(
        job_id=job_id,
        name="clear-jobs",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=("srv001",),
        status=JobStatus.SUCCESS,
    )


def _task(job_id: str, device_id: str) -> UpgradeTask:
    return UpgradeTask(
        task_id="TASK-001",
        job_id=job_id,
        host_id="srv001",
        device_id=device_id,
        pci_address="0000:3b:00.0",
        state=TaskFsmState.SUCCESS,
        current_version="0.42",
        original_version="0.42",
        target_version="0.43",
    )


def _seed_chain(ctx, host: Host, device) -> None:
    """把 host → device → job → task → event 一条完整链合法落库。

    host / device 必须先入库：``upgrade_tasks`` 对 devices / jobs 都建外键（SQLite 开启
    了 FK 约束，见 :meth:`Repository.clear_devices` 的说明）。
    """
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])
    ctx.repo.save_job(_job(_JOB_ID))
    ctx.repo.save_task(_task(_JOB_ID, device.device_id))
    ctx.repo.append_event(
        TaskEvent(
            task_id="TASK-001",
            job_id=_JOB_ID,
            host_id="srv001",
            device_id=device.device_id,
            seq=1,
            name=TaskEventName.HEARTBEAT,
            state=TaskFsmState.SUCCESS,
            timestamp=datetime.now(timezone.utc),
            message="护栏事件",
        )
    )


def test_clear_jobs_removes_whole_chain_and_returns_ids(ctx, host, device) -> None:
    """整条链删干净，且返回删除前的 job_id（GUI 据此清理磁盘目录）。"""
    _seed_chain(ctx, host, device)
    assert ctx.repo.existing_job_ids() == [_JOB_ID]
    assert [t.task_id for t in ctx.repo.tasks_of_job(_JOB_ID)] == ["TASK-001"]

    deleted = ctx.repo.clear_jobs()

    assert deleted == [_JOB_ID]
    assert ctx.repo.existing_job_ids() == []
    assert ctx.repo.tasks_of_job(_JOB_ID) == []


def test_clear_jobs_is_idempotent_on_empty(ctx) -> None:
    """空库上调用不炸，返回空列表（GUI 可无脑调用，不必先判空）。"""
    assert ctx.repo.clear_jobs() == []


def test_clear_jobs_leaves_inventory_and_ledger(ctx, host, device) -> None:
    """删 Job 不越权删台账：device 属另一套语义，须原样保留。"""
    _seed_chain(ctx, host, device)

    ctx.repo.clear_jobs()

    assert ctx.repo.devices_of(host.id)
    assert ctx.repo.all_devices()
