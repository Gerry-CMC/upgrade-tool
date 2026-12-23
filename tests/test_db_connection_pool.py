"""连接池与读事务：读方法必须结束事务、归还连接（缺陷 3 / B3-15）。

读方法用 ``scoped_session`` 只 ``execute``、不 commit/rollback/close 时，SQLAlchemy 会为
第一次查询开启事务并**一直持有那条连接**；``scoped_session`` 又按线程缓存 Session，于是
每个执行过读的线程都占着一条连接不放。``QueuePool`` 被占满后（默认 5+10），后续读写全部
卡在 ``pool_timeout`` 上，症状是随机的 ``QueuePool limit ... overflow ... reached``。

这里把池显式调成 1 条 + 0 溢出（生产里由 ``resolve_pool_sizes`` 按 ``max_hosts`` 推导），
连续多轮读 + 多线程读，断言每轮之后池里没有连接被占着。
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from pathlib import Path

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import DeviceType, JobStatus, TaskFsmState
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import UpgradeTask

_HOST_ID = "srv-pool"
_JOB_ID = "JOB-20261022T000000-GERRY-PC-001"
_TASK_ID = "TASK-001"
_DEVICE_ID = "d-0000_41_00_0"
_PCI = "0000:41:00.0"


@pytest.fixture()
def pooled(tmp_path: Path):
    """真库 + 只开 1 条连接的 QueuePool（``pool_timeout`` 压到 2s，退化为快速失败）。"""
    from firmware_manager.database.engine import Database
    from firmware_manager.database.repository import Repository

    database = Database(
        tmp_path / "pool.db", Settings(), pool_size=1, max_overflow=0, pool_timeout=2
    )
    database.create_all()
    repo = Repository(database)
    _seed(repo)
    try:
        yield database, repo
    finally:
        database.dispose()


def _seed(repo) -> None:
    """落好读方法要碰的整条外键链：host / device / job / task。"""
    repo.upsert_host(Host(id=_HOST_ID, address="10.0.0.9", username="root"))
    repo.upsert_devices(
        [
            Device(
                device_id=_DEVICE_ID,
                host_id=_HOST_ID,
                device_type=DeviceType.HBA,
                vendor="Linkdata",
                model="2230-18i",
                pci_address=_PCI,
                adapter="LinkdataHbaAdapter",
            )
        ]
    )
    repo.save_job(
        UpgradeJob(
            job_id=_JOB_ID,
            name="pool",
            created_by="tester@GERRY-PC",
            controller_host="GERRY-PC",
            created_at=datetime.now(timezone.utc),
            host_ids=(_HOST_ID,),
            status=JobStatus.RUNNING,
        )
    )
    repo.save_task(
        UpgradeTask(
            task_id=_TASK_ID,
            job_id=_JOB_ID,
            host_id=_HOST_ID,
            device_id=_DEVICE_ID,
            pci_address=_PCI,
            state=TaskFsmState.CONNECTING,
        )
    )


def test_read_methods_release_the_connection_each_round(pooled) -> None:
    """同一线程连续多轮读：每轮结束后 ``checkedout()`` 必须回到 0（池只有 1 条）。"""
    database, repo = pooled
    pool = database.engine.pool

    for _ in range(30):
        assert repo.get_job(_JOB_ID) is not None
        assert repo.tasks_of_job(_JOB_ID)
        assert repo.events_of(_TASK_ID, job_id=_JOB_ID) == []
        assert repo.running_tasks()
        assert repo.get_task(_JOB_ID, _TASK_ID) is not None
        assert repo.get_task_by_device(_JOB_ID, _DEVICE_ID) is not None
        assert pool.checkedout() == 0, "读方法没结束事务：连接被 Session 一直占着"


def test_concurrent_reads_do_not_exhaust_a_one_connection_pool(pooled) -> None:
    """多线程各自持 Session：池只放 1 条也不得排队超时（回归 B3-15）。"""
    database, repo = pooled

    def read_once(_index: int) -> list[str]:
        return [task.device_id for task in repo.tasks_of_job(_JOB_ID)]

    with ThreadPoolExecutor(max_workers=4) as executor:
        results = list(executor.map(read_once, range(8)))

    assert results == [[_DEVICE_ID]] * 8
    assert database.engine.pool.checkedout() == 0


def test_database_pool_is_derived_from_max_hosts() -> None:
    """池容量与 ``execution.max_hosts`` 对齐，而不是 SQLAlchemy 的 5+10 默认值。"""
    from firmware_manager.database.engine import resolve_pool_sizes

    assert resolve_pool_sizes(10) == (15, 5)
    assert resolve_pool_sizes(2) == (7, 5)
    assert resolve_pool_sizes(0) == (6, 5)  # 兜底：不建出容量为 0 的池
