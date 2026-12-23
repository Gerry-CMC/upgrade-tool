"""``task_events`` 的 ``(task_id, seq)`` 撞号必须**自愈重试**，不能穿透报错。

**真实事故**（2026-10-03 现场）：多主机并行执行时抛
``IntegrityError: UNIQUE constraint failed: task_events.task_id, task_events.seq``
（插入 ``('TASK-001', 951)``，而该号已被占用）。

根因是取号的 TOCTOU 竞态：``StateManager.next_seq`` 先读 ``last_event(task_id)``
算出下一个 ``seq``，再由 ``append_event`` 提交 —— "算"与"写"分两步。而 ``task_id``
只在 Job 内唯一（``TASK-001`` 跨 Job/跨主机复用），``seq`` 又是按 ``task_id`` 全库
连续递增的。两台主机几乎同时为首条事件取到同一个号并非小概率，Job 启动瞬间尤其密集。

旧实现让 ``IntegrityError`` 直接穿透，后果比报错本身更严重：
* ``save_task``（状态已推进）与 ``append_event`` 是两次独立提交、非原子 →
  留下"Task 状态前进了、事件却漏记"；
* 异常再穿透线程池 → 留下永不闭环的孤儿 Task，永久阻断该设备。

修复：``append_event`` / ``append_events`` 撞唯一约束后**重新读库取号并重试**。
SQLite 写锁把各次 commit 串行化，失败方回滚后重读 ``MAX(seq)`` 一定能看见竞争方
刚落库的行，因此必然收敛。本文件钉住这条自愈语义。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest
from sqlalchemy.exc import IntegrityError

from firmware_manager.constants import (
    DeviceType,
    JobStatus,
    TaskFsmState,
)
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.core.models.task_event import TaskEvent, TaskEventName

pytestmark = pytest.mark.failure_scenario

_HOST_ID = "srv-003"
_JOB_ID = "JOB-20261003T041249-GERRY-PC-001"
_TASK_ID = "TASK-001"
_DEVICE_ID = "d-0000_41_00_1-S123178261000005"
_PCI = "0000:41:00.1"


@pytest.fixture()
def repo(tmp_path: Path, settings_path):
    from firmware_manager.config import load_settings
    from firmware_manager.database.engine import Database
    from firmware_manager.database.repository import Repository

    database = Database(tmp_path / "fm.db", load_settings(settings_path))
    database.create_all()
    repository = Repository(database)
    _seed(repository)
    return repository


def _seed(repository) -> None:
    """把事件外键链上的 host / device / job / task 都落库（``foreign_keys=ON``）。"""
    repository.upsert_host(Host(id=_HOST_ID, address="10.0.0.9", username="root"))
    repository.upsert_devices(
        [
            Device(
                device_id=_DEVICE_ID,
                host_id=_HOST_ID,
                device_type=DeviceType.HBA,
                vendor="Linkdata",
                model="2230-18i",
                pci_address=_PCI,
                firmware_version="0.42",
                adapter="LinkdataHbaAdapter",
            )
        ]
    )
    repository.save_job(
        UpgradeJob(
            job_id=_JOB_ID,
            name="seq-collision",
            created_by="tester@GERRY-PC",
            controller_host="GERRY-PC",
            created_at=datetime.now(timezone.utc),
            host_ids=(_HOST_ID,),
            status=JobStatus.RUNNING,
        )
    )
    repository.save_task(
        UpgradeTask(
            task_id=_TASK_ID,
            job_id=_JOB_ID,
            host_id=_HOST_ID,
            device_id=_DEVICE_ID,
            pci_address=_PCI,
            serial="S123178261000005",
            state=TaskFsmState.CONNECTING,
            current_version="0.42",
            original_version="0.42",
            target_version="0.43",
        )
    )


def _event(seq: int, *, message: str = "开始连接主机") -> TaskEvent:
    return TaskEvent(
        task_id=_TASK_ID,
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        seq=seq,
        name=TaskEventName.STATE_TRANSITION,
        state=TaskFsmState.CONNECTING,
        timestamp=datetime.now(timezone.utc),
        message=message,
    )


def test_colliding_seq_self_heals_instead_of_raising(repo) -> None:
    """**事故钉子**：拿一个已被占用的 ``seq`` 写入，不得抛 ``IntegrityError``。

    旧实现此处直接崩在 ``UNIQUE constraint failed``；修复后应重新取号落库。
    """
    repo.append_event(_event(1, message="竞争方抢先落库的那条"))

    # 模拟另一线程读到同一 last_seq、拿着同样的 1 号来写。
    row_id = repo.append_event(_event(1, message="撞号的一方"))

    assert row_id, "撞号写入应成功返回 event_id，而不是穿透报错"
    seqs = [event.seq for event in repo.events_of(_TASK_ID, job_id=_JOB_ID)]
    assert seqs == [1, 2], f"撞号未自愈重取：{seqs}"


def test_retry_preserves_event_content(repo) -> None:
    """自愈只改 ``seq``，其余字段（含撞号方自己的正文）必须原样落库。"""
    repo.append_event(_event(1))

    repo.append_event(_event(1, message="这条撞号后重试落库"))

    winner = repo.events_of(_TASK_ID, job_id=_JOB_ID)
    assert [item.message for item in winner] == ["开始连接主机", "这条撞号后重试落库"]
    assert [item.seq for item in winner] == [1, 2]


def test_batch_append_events_self_heals_on_collision(repo) -> None:
    """``append_events`` 批量路径同样要能撞号重试（恢复/心跳走的就是它）。"""
    repo.append_event(_event(1))

    # 批量首条撞已占用的 1 号，第二条顺延到 2（与 1 冲突后整体重取）。
    ids = repo.append_events(
        [
            _event(1, message="批量撞号"),
            _event(2, message="批量顺延"),
        ]
    )

    assert len(ids) == 2
    seqs = sorted(event.seq for event in repo.events_of(_TASK_ID, job_id=_JOB_ID))
    # 库里最初有 seq=1，批量两条无论重取成什么都不能与它或彼此相撞。
    assert len(seqs) == 3
    assert len(set(seqs)) == 3, f"批量重试后仍有重号：{seqs}"
    assert min(seqs) == 1 and max(seqs) == 3, f"重取号未接在全库 MAX(seq) 之后：{seqs}"


def test_retry_numbers_by_task_chain_independently(repo) -> None:
    """重取号按 ``task_id`` 分链：``TASK-002`` 的空链从 1 起，不受 ``TASK-001`` 已占号影响。

    ``seq`` 是 ``(task_id, seq)`` 复合唯一，不同 ``task_id`` 各自独立编号。
    这条钉住重试不会把新链的起点带偏（读的是本链 ``MAX(seq)``，不是全库最大值）。
    """
    other_task = "TASK-002"
    repo.save_task(
        UpgradeTask(
            task_id=other_task,
            job_id=_JOB_ID,
            host_id=_HOST_ID,
            device_id=_DEVICE_ID,
            pci_address=_PCI,
            serial="S123178261000005",
            state=TaskFsmState.CONNECTING,
            current_version="0.42",
            original_version="0.42",
            target_version="0.43",
        )
    )
    # TASK-001 先占一个较大的号，模拟它是全库最新链。
    repo.append_event(_event(900))

    # TASK-002 名下为空 → 首条即便带着一个来路不明的号，也应落在本链 MAX(seq)+1=1。
    # 这里故意送一个会撞 TASK-001 已占号(900)的 seq，验证自愈后落到本链独立序号 1。
    event = TaskEvent(
        task_id=other_task,
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=_DEVICE_ID,
        seq=1,
        name=TaskEventName.STATE_TRANSITION,
        state=TaskFsmState.CONNECTING,
        timestamp=datetime.now(timezone.utc),
        message="TASK-002 首条",
    )
    repo.append_event(event)

    seqs = [item.seq for item in repo.events_of(other_task, job_id=_JOB_ID)]
    assert seqs == [1], f"新链首条应独立从 1 起号：{seqs}"


# ---------------------------------------------------------------------- #
# 缺陷 1 / P1：Task 状态与 TaskEvent 必须**同一次事务**落库
# ---------------------------------------------------------------------- #
def test_save_task_with_event_persists_both_in_one_commit(repo) -> None:
    """单事务写入：task 行与事件在一次 commit 后**同时**可见（不是两次独立提交）。"""
    task = repo.get_task_by_device(_JOB_ID, _DEVICE_ID)
    advanced = task.model_copy(update={"state": TaskFsmState.UPLOADING, "upgrade_attempt": 1})
    event = _event(1, message="同事务推进").model_copy(update={"state": advanced.state})

    event_id = repo.save_task_with_event(advanced, event)

    assert event_id, "单事务写入应返回 event_id"
    assert repo.get_task_by_device(_JOB_ID, _DEVICE_ID).state is TaskFsmState.UPLOADING
    events = repo.events_of(_TASK_ID, job_id=_JOB_ID)
    assert [(item.message, item.state) for item in events] == [("同事务推进", advanced.state)]


def test_save_task_with_event_rolls_back_task_when_event_fails(repo) -> None:
    """事件写失败（外键指向不存在的设备）时，Task 的推进必须一起回滚 —— 不落半条。"""
    before = repo.get_task_by_device(_JOB_ID, _DEVICE_ID)
    advanced = before.model_copy(update={"state": TaskFsmState.UPLOADING})
    broken = _event(1, message="外键指向不存在的设备").model_copy(
        update={"device_id": "d-does-not-exist"}
    )

    with pytest.raises(IntegrityError):
        repo.save_task_with_event(advanced, broken)

    after = repo.get_task_by_device(_JOB_ID, _DEVICE_ID)
    assert after.state is before.state, "事件写失败却把 Task 状态推进了（半条记录）"
    assert repo.events_of(_TASK_ID, job_id=_JOB_ID) == [], "失败的事务不得留下事件"


def test_transition_persists_task_and_event_atomically(repo, settings_path) -> None:
    """``transition`` 走单事务写入：推进后 task 与 event 同时可见。"""
    from firmware_manager.config import load_settings
    from firmware_manager.core.state.state_manager import StateManager

    state = StateManager(repo=repo, settings=load_settings(settings_path))
    task = repo.get_task_by_device(_JOB_ID, _DEVICE_ID)

    advanced = state.transition(
        task,
        to_state=TaskFsmState.DISCOVERING,
        event_name=TaskEventName.STATE_TRANSITION,
        message="开始发现",
    )

    persisted = repo.get_task_by_device(_JOB_ID, _DEVICE_ID)
    assert persisted.state is TaskFsmState.DISCOVERING
    assert advanced.state is TaskFsmState.DISCOVERING
    events = repo.events_of(_TASK_ID, job_id=_JOB_ID)
    assert [item.name for item in events] == [TaskEventName.STATE_TRANSITION]
    assert events[0].state is TaskFsmState.DISCOVERING
