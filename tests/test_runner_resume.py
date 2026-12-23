"""``TaskRunner.run`` 的**入口分流**：传入态决定从哪一步接着走。

为什么单独一份：``run()`` 收到的不一定是从 ``PENDING`` 起步的全新 Task。Core 的故障
注入测试会直接拿一个处在 ``BACKUP`` / ``UPLOADING`` 的行进来（模拟"断点已过"），
而 ``run()`` 若仍无条件从头调 ``_connect``，第一跳就是非法的
``BACKUP → CONNECTING`` —— 整条链路在自己的入口处炸掉，收口只能把它记成
``BLOCKED``：一个"什么都没做错"的任务被判阻断，且看不出真因。

本文件钉两件事：

1. :data:`TaskRunner._STEP_ENTRY` 与 :data:`TASK_FSM_TRANSITIONS` **一致** ——
   每个入口态都必须能合法走到本步的目标态，否则分流会把 Task 送进非法转移；
2. 从 ``PENDING`` 起步时，``connect`` 那一步**必须真的跑**（它建连）；
   写成"PENDING 续在 discover"就会跳过建连，真机上表现为收口成 ``CANCELLED``。
"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import (
    ControllerMode,
    DeviceType,
    HealthStatus,
    TaskFsmState,
)
from firmware_manager.core.executor.fsm import assert_transition
from firmware_manager.core.executor.runner import TaskRunner
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.paths import Layout

pytestmark = pytest.mark.fsm

_JOB_ID = "JOB-20260923T100000-GERRY-PC-001"


@pytest.fixture
def runner(tmp_path: Path) -> TaskRunner:
    """不接库的 Runner：本文件只验"哪一步被跑到"，不验落库。"""
    job = UpgradeJob(
        job_id=_JOB_ID,
        name="resume",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=("srv001",),
    )
    device = Device(
        device_id="d-0000_3b_00_0",
        host_id="srv001",
        device_type=DeviceType.RAID,
        vendor="broadcom",
        model="9440-8i",
        pci_address="0000:3b:00.0",
        controller_mode=ControllerMode.RAID,
        firmware_version="6.14",
        health=HealthStatus.OPTIMAL,
        adapter="MockAdapter",
    )
    return TaskRunner(
        job=job,
        host=Host(id="srv001", hostname="srv001", address="10.0.0.11", username="root"),
        device=device,
        settings=Settings(),
        state=None,
        repo=None,
        layout=Layout(root=tmp_path),
    )


def test_every_entry_state_walks_forward_legally(runner: TaskRunner) -> None:
    """从**任意**入口态分流之后，剩下那条链的每一跳都必须合法。

    这条防的是"分流表独立于转移表演化"—— 转移表删掉/改掉某条边之后，分流仍把
    Task 往那条边上送；``assert_transition`` 当场抛，而抛出的位置在 ``run()`` 里，
    看起来像"某一跳莫名坏了"，与真因（分流表过期）隔得很远。

    校验方式：把推进链按步骤拆成"入口态 → 目标态"的序列，从分流起点开始逐跳
    ``assert_transition``。链内自环（某步的目标态正是下一步的入口态，如
    ``CONNECTING`` 既是 ``connect`` 的入口也是它的目标）要跳过：跳过的是"本步不必
    再跑"，不是"跳过了校验"。
    """
    steps = TaskRunner._FORWARD_STEPS
    targets = TaskRunner._STEP_TARGET
    # ``connect`` 是唯一一个**两跳**的步骤：``PENDING → CONNECTING → DISCOVERING``
    # （建连本身要先落 ``CONNECTING``，那是转移表里单独的一跳）。其余各步一跳到位。
    # 逐跳校验，而不是"入口态直连目标态"—— 后者会误报 ``PENDING → DISCOVERING``。
    assert_transition(TaskFsmState.PENDING, TaskFsmState.CONNECTING)
    assert_transition(TaskFsmState.CONNECTING, targets["connect"])

    for index, step in enumerate(steps):
        if step == "connect":
            continue
        target = targets[step]
        entry = targets[steps[index - 1]]
        if entry == target:
            continue  # 上一步与本步同态：本步会被跳过，无转移可校验
        assert_transition(entry, target)


def test_forward_steps_and_targets_are_the_same_length(runner: TaskRunner) -> None:
    """``_FORWARD_STEPS`` 与 ``_STEP_TARGET`` 必须一一对应（漏一个就整段错位）。"""
    assert set(TaskRunner._FORWARD_STEPS) == set(TaskRunner._STEP_TARGET)


def test_pending_resumes_at_connect_not_discover(runner: TaskRunner) -> None:
    """``PENDING`` 必须从 ``connect`` 起步 —— 它负责建连，跳过它整条链路没有通道。

    真机症状（曾经出现过）：``PENDING`` 续在 ``discover``，``_ensure_ssh`` 从未被
    调用，``self._ssh`` 仍是 ``None``，后面的远端调用要么抛要么收口成 ``CANCELLED``。
    """
    assert runner._resume_step(TaskFsmState.PENDING) == "connect"
    assert runner._resume_step(TaskFsmState.CONNECTING) == "connect"


def test_mid_flight_states_resume_at_their_own_step(runner: TaskRunner) -> None:
    """步骤内部的入口态（``BACKUP`` 等）续在**本步**，不跳步。

    ``BACKUP`` 表示"上一步已收尾、备份还没做完"：续在 ``backup`` 是幂等的重采快照；
    续在它之后的步骤则会让备份整个消失 —— 而"无快照禁刷"是 §18 的硬条件。
    """
    assert runner._resume_step(TaskFsmState.BACKUP) == "backup"
    assert runner._resume_step(TaskFsmState.DEVICE_LOCK_ACQUIRE) == "lock"
    assert runner._resume_step(TaskFsmState.PREFLIGHT) == "preflight"


def test_past_boundary_states_resume_at_upload(runner: TaskRunner) -> None:
    """越过分界后的态不再重做上传/预检：重做上传会再传一遍固件，与"断点已过"不符。"""
    for state in (
        TaskFsmState.UPLOADING,
        TaskFsmState.UPGRADING,
        TaskFsmState.VERIFYING,
        TaskFsmState.ROLLBACK_EXECUTING,
    ):
        assert runner._resume_step(state) == "upload", state


def test_terminal_and_unknown_states_fall_back_without_skipping(runner: TaskRunner) -> None:
    """未登记的态退回最后一档：宁可把剩下该做的做完，也不凭空跳过一个步骤。"""
    assert runner._resume_step(TaskFsmState.SUCCESS) == "upload"
