"""``TaskScheduler.host_batches`` 的单机并行度语义（§16）。

钉住一个曾经静默失效的参数：``execution.max_devices_per_host``。旧实现里
``host_batches`` 每批对每台主机**只取一个** Task，无论配置为何值，同主机设备恒串行
—— 于是"设成 2"没有任何效果，而估算与界面显示却已按"单机并行 2"在报（口径自相矛盾）。

本文件锁死修复后的行为：

* ``max_devices_per_host=1``（默认）→ 同主机设备逐个落在不同批（主机内串行，旧行为）；
* ``max_devices_per_host=d>1`` → 同主机至多 d 张卡落进**同一批**（并行）；
* 跨主机并行度仍由 ``max_hosts`` 约束（一批内的主机数不超过它）。
"""

from __future__ import annotations

from datetime import datetime, timezone

from firmware_manager.config import ExecutionSettings, Settings
from firmware_manager.constants import TaskFsmState
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import UpgradeTask


def _settings(*, max_hosts: int, max_devices_per_host: int) -> Settings:
    return Settings(
        execution=ExecutionSettings(max_hosts=max_hosts, max_devices_per_host=max_devices_per_host)
    )


def _scheduler(*, max_hosts: int, max_devices_per_host: int):
    from firmware_manager.core.executor.scheduler import TaskScheduler

    job = UpgradeJob(
        job_id="JOB-20261006T000000-HOST-001",
        name="scheduler-batches",
        created_by="tester@HOST",
        controller_host="HOST",
        created_at=datetime.now(timezone.utc),
        host_ids=("srv-001", "srv-002", "srv-003"),
    )
    return TaskScheduler(
        job=job, settings=_settings(max_hosts=max_hosts, max_devices_per_host=max_devices_per_host)
    )


def _task(*, host_id: str, device_id: str, order_hint: int) -> UpgradeTask:
    return UpgradeTask(
        task_id="TASK-001",
        job_id="JOB-20261006T000000-HOST-001",
        host_id=host_id,
        device_id=device_id,
        state=TaskFsmState.PENDING,
        order_hint=order_hint,
    )


def _single_host_tasks(count: int) -> list[UpgradeTask]:
    return [
        _task(host_id="srv-001", device_id=f"d-{index:03d}", order_hint=index)
        for index in range(1, count + 1)
    ]


def test_default_serial_per_host_keeps_one_task_per_host_per_batch() -> None:
    """``max_devices_per_host=1``：3 张卡分成 3 批，每批各 1 个 Task（主机内串行）。"""
    scheduler = _scheduler(max_hosts=10, max_devices_per_host=1)
    batches = scheduler.host_batches(_single_host_tasks(3))

    assert [len(batch) for batch in batches] == [1, 1, 1]
    # 顺序按 order_hint 升序，且同批不会出现同主机两张卡
    assert [task.device_id for batch in batches for task in batch] == ["d-001", "d-002", "d-003"]


def test_devices_per_host_groups_same_host_tasks_into_one_batch() -> None:
    """``max_devices_per_host=2``：3 张卡切成 [2,1] 两组 → 两批（同批内并行 2 张）。

    负向验证：旧实现（每批每主机恒取一个）会得到 [1,1,1] 三批，本用例即红。
    """
    scheduler = _scheduler(max_hosts=10, max_devices_per_host=2)
    batches = scheduler.host_batches(_single_host_tasks(3))

    assert [len(batch) for batch in batches] == [2, 1]
    assert {task.device_id for task in batches[0]} == {"d-001", "d-002"}
    assert {task.device_id for task in batches[1]} == {"d-003"}


def test_devices_per_host_at_least_count_collapses_to_single_batch() -> None:
    """``max_devices_per_host`` ≥ 单机设备数：整台主机的卡落进同一批。"""
    scheduler = _scheduler(max_hosts=10, max_devices_per_host=4)
    batches = scheduler.host_batches(_single_host_tasks(3))

    assert [len(batch) for batch in batches] == [3]


def test_multi_host_within_host_parallel_and_cross_host_bounded() -> None:
    """两台主机各 2 张卡：``max_hosts=2`` + ``max_devices_per_host=2`` → 一批 4 个 Task；
    把 ``max_hosts`` 收到 1，则两台主机分处不同批（跨主机并行度仍受限）。"""
    tasks = _single_host_tasks(2) + [
        _task(host_id="srv-002", device_id=f"d-{index:03d}", order_hint=index)
        for index in range(1, 3)
    ]

    both = _scheduler(max_hosts=2, max_devices_per_host=2).host_batches(tasks)
    assert [len(batch) for batch in both] == [4]
    assert {task.host_id for task in both[0]} == {"srv-001", "srv-002"}

    one_host_at_a_time = _scheduler(max_hosts=1, max_devices_per_host=2).host_batches(tasks)
    assert [len(batch) for batch in one_host_at_a_time] == [2, 2]
    # 每批只涉及一台主机
    assert [next(iter({task.host_id for task in batch})) for batch in one_host_at_a_time] == [
        "srv-001",
        "srv-002",
    ]
