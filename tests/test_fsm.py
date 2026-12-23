"""§28 Job & Task 全状态机 —— 全转移覆盖 + 非法转移拒绝 + FLASH_BOUNDARY 约束。

**门禁要求**（PRD §28 CI 第 4 条）：所有声明的状态转移至少被一条用例覆盖，
且无测试外的隐式转移。本文件用 ``TASK_FSM_TRANSITIONS`` 自身驱动遍历，
因此**新增一个状态或一条边就会自动获得覆盖要求** —— 手写清单会漂移，表驱动不会。
"""

from __future__ import annotations

import pytest

from firmware_manager.constants import TaskFsmState
from firmware_manager.core.executor.fsm import (
    TASK_FSM_TRANSITIONS,
    TERMINAL_TASK_STATES,
    assert_transition,
    can_transition,
    may_enter_rollback,
    next_states,
)

pytestmark = pytest.mark.fsm

_ALL_STATES = tuple(TaskFsmState)


# ---------------------------------------------------------------------- #
# 表结构不变量
# ---------------------------------------------------------------------- #
def test_transition_table_covers_every_state() -> None:
    """每个状态都有条目（显式空集表示终态）—— 漏登记会让 `next_states` 抛 KeyError。"""
    missing = sorted(s.name for s in _ALL_STATES if s not in TASK_FSM_TRANSITIONS)
    assert not missing, f"转移表缺少状态：{missing}"


def test_terminal_states_match_table_derivation() -> None:
    """终态集合必须与"无出边"完全一致（两处定义不得漂移）。"""
    derived = frozenset(s for s, outs in TASK_FSM_TRANSITIONS.items() if not outs)
    assert derived == TERMINAL_TASK_STATES


def test_no_transition_targets_unknown_state() -> None:
    """所有目标状态都必须是 `TaskFsmState` 成员。"""
    for source, targets in TASK_FSM_TRANSITIONS.items():
        for target in targets:
            assert isinstance(target, TaskFsmState), f"{source} → {target!r} 非枚举成员"


def test_reference_counts_are_consistent() -> None:
    """除 ``PENDING`` 外，所有状态都应能由某条边到达（无孤儿中间态）。"""
    reachable: set[TaskFsmState] = set()
    for targets in TASK_FSM_TRANSITIONS.values():
        reachable.update(targets)
    orphans = sorted(
        s.name for s in _ALL_STATES if s not in reachable and s is not TaskFsmState.PENDING
    )
    assert not orphans, f"存在不可达状态（无入边）：{orphans}"


# ---------------------------------------------------------------------- #
# 全转移覆盖（表驱动）
# ---------------------------------------------------------------------- #
def _all_edges() -> list[tuple[TaskFsmState, TaskFsmState]]:
    return [
        (source, target)
        for source, targets in TASK_FSM_TRANSITIONS.items()
        for target in sorted(targets, key=lambda s: s.name)
    ]


@pytest.mark.parametrize(
    ("source", "target"), _all_edges(), ids=lambda s: getattr(s, "name", str(s))
)
def test_declared_transition_is_allowed(source: TaskFsmState, target: TaskFsmState) -> None:
    """表内声明的每条边都必须被 `can_transition` 接受（否则表与实现不一致）。"""
    assert can_transition(source, target)
    assert target in next_states(source)
    assert_transition(source, target)  # 不抛即通过


def _all_forbidden_edges() -> list[tuple[TaskFsmState, TaskFsmState]]:
    """表中**未**声明的所有 (源, 目标) 组合 —— 必须全部被拒绝。"""
    return [
        (source, target)
        for source in _ALL_STATES
        for target in _ALL_STATES
        if target not in TASK_FSM_TRANSITIONS[source]
    ]


@pytest.mark.parametrize(
    ("source", "target"), _all_forbidden_edges(), ids=lambda s: getattr(s, "name", str(s))
)
def test_undeclared_transition_is_rejected(source: TaskFsmState, target: TaskFsmState) -> None:
    """任何未声明的转移都必须被拒绝（§28：非法转移必须被拒绝）。

    这是"设备不会被推进到未知中间态"的静态保证：漏拦一条边，
    就可能出现从 `BACKUP` 直接跳到 `SUCCESS` 这类"没刷却报成功"。
    """
    assert not can_transition(source, target)
    with pytest.raises(Exception):  # noqa: B017
        assert_transition(source, target)


def test_terminal_states_have_no_outgoing_edges() -> None:
    for state in TERMINAL_TASK_STATES:
        assert next_states(state) == frozenset()
        # 终态不可去往任何状态
        for target in _ALL_STATES:
            assert not can_transition(state, target)


# ---------------------------------------------------------------------- #
# FLASH_BOUNDARY：回滚资格的唯一分界（PRD 约束 5）
# ---------------------------------------------------------------------- #
def test_flash_boundary_is_single_entry_to_upgrading() -> None:
    """`UPGRADING` 只能从 `FLASH_BOUNDARY` 进入 —— 分界不可绕过。"""
    entries = [s for s, outs in TASK_FSM_TRANSITIONS.items() if TaskFsmState.UPGRADING in outs]
    assert entries == [TaskFsmState.FLASH_BOUNDARY]


def test_upgrade_failed_only_reachable_from_flash_states() -> None:
    """`UPGRADE_FAILED` 的入边只允许来自越过分界之后的两个状态。"""
    entries = {s for s, outs in TASK_FSM_TRANSITIONS.items() if TaskFsmState.UPGRADE_FAILED in outs}
    assert entries == {TaskFsmState.UPGRADING, TaskFsmState.VERIFYING}


def test_upgrade_failed_may_settle_directly_when_rollback_is_off() -> None:
    """`UPGRADE_FAILED` 有两条出边：回滚开启走 `ROLLBACK_DECISION`，关闭直接 `FAILED`。

    用户口径（2026-09-24）：回滚次数为 0 = 关闭回滚 —— 此时不得再做任何回滚相关的
    检查、判断与日志。少了 `→ FAILED` 这条边，关闭回滚也要先进一次
    `ROLLBACK_DECISION` 才能收口：既多一条误导性日志，又用
    `ROLLBACK_NO_ARTIFACT` 盖掉**真正的失败原因**（现场 JOB-20260924T090739 的症状）。

    `FAILED` 的入边仍然只有 flash 之后的状态 —— 落 `FAILED` 恒等于"设备被写过"。
    """
    assert next_states(TaskFsmState.UPGRADE_FAILED) == frozenset(
        {TaskFsmState.ROLLBACK_DECISION, TaskFsmState.FAILED}
    )
    failed_entries = {s for s, outs in TASK_FSM_TRANSITIONS.items() if TaskFsmState.FAILED in outs}
    assert failed_entries == {TaskFsmState.ROLLBACK_DECISION, TaskFsmState.UPGRADE_FAILED}, (
        "FAILED 只能由 flash 之后的态到达（否则它就不再等于「设备被写过」）"
    )


@pytest.mark.parametrize(
    "state",
    [
        TaskFsmState.PENDING,
        TaskFsmState.CONNECTING,
        TaskFsmState.DISCOVERING,
        TaskFsmState.MATCHING,
        TaskFsmState.PLAN_GUARD,
        TaskFsmState.PREFLIGHT,
        TaskFsmState.DEVICE_LOCK_ACQUIRE,
        TaskFsmState.BACKUP,
        TaskFsmState.UPLOADING,
        TaskFsmState.UPLOAD_VERIFY,
    ],
)
def test_pre_flash_states_are_not_rollback_eligible(state: TaskFsmState) -> None:
    """刷写前失败 → 永不回滚（`ABORTED`/`BLOCKED`），故这些状态无回滚资格。"""
    assert not may_enter_rollback(state)
    assert not may_enter_rollback(state, flash_boundary_crossed=False)


@pytest.mark.parametrize(
    "state",
    [
        TaskFsmState.UPGRADING,
        TaskFsmState.UPGRADE_FAILED,
        TaskFsmState.VERIFYING,
        TaskFsmState.REBOOT_DECISION,
        TaskFsmState.REBOOTING,
        TaskFsmState.WAIT_REBOOT,
        TaskFsmState.RECONNECT,
        TaskFsmState.DEVICE_PRESENCE_PROBE,
        TaskFsmState.DEVICE_LOST_PROBE,
    ],
)
def test_post_flash_states_allow_rollback_only_when_boundary_crossed(state: TaskFsmState) -> None:
    """越过分界后才可回滚 —— 分界标志是硬条件，不看当前状态名。"""
    assert may_enter_rollback(state, flash_boundary_crossed=True)


def test_rollback_path_is_entered_only_from_rollback_decision() -> None:
    """回滚链路入口唯一：只能从 `ROLLBACK_DECISION` 进入 `ROLLBACK_PRECHECK`。"""
    entries = {
        s for s, outs in TASK_FSM_TRANSITIONS.items() if TaskFsmState.ROLLBACK_PRECHECK in outs
    }
    assert entries == {TaskFsmState.ROLLBACK_DECISION}


def test_aborted_and_blocked_are_pre_flash_terminals() -> None:
    """`ABORTED` / `BLOCKED` 是终态且**无任何入边的回滚路径**（约束 5）。"""
    for state in (TaskFsmState.ABORTED, TaskFsmState.BLOCKED):
        assert state in TERMINAL_TASK_STATES
        assert next_states(state) == frozenset()


# ---------------------------------------------------------------------- #
# 重启子流程（§17.3）
# ---------------------------------------------------------------------- #
def test_await_manual_only_exits_to_rebooting() -> None:
    """`AWAIT_MANUAL` 只能去 `REBOOTING`（即只有显式确认才放行，§17.3）。"""
    assert next_states(TaskFsmState.AWAIT_MANUAL) == frozenset({TaskFsmState.REBOOTING})


def test_reboot_failure_paths_lead_to_host_unreachable() -> None:
    """重启三个环节（REBOOTING / WAIT_REBOOT / RECONNECT）失联都判 `HOST_UNREACHABLE`。"""
    for state in (TaskFsmState.REBOOTING, TaskFsmState.WAIT_REBOOT, TaskFsmState.RECONNECT):
        assert TaskFsmState.HOST_UNREACHABLE in next_states(state)


def test_device_presence_probe_distinguishes_transient_and_lost() -> None:
    """总线消失须先经 `DEVICE_LOST_PROBE` 再区分：恢复→`VERIFYING`，确认→`DEVICE_LOST`。"""
    assert next_states(TaskFsmState.DEVICE_PRESENCE_PROBE) == frozenset(
        {TaskFsmState.VERIFYING, TaskFsmState.DEVICE_LOST_PROBE}
    )
    assert next_states(TaskFsmState.DEVICE_LOST_PROBE) == frozenset(
        {TaskFsmState.VERIFYING, TaskFsmState.DEVICE_LOST}
    )


def test_cancelled_reachable_only_from_pending() -> None:
    """取消只在 Task 边界生效 —— 只有 `PENDING` 能直达 `CANCELLED`（§13.1）。"""
    entries = {s for s, outs in TASK_FSM_TRANSITIONS.items() if TaskFsmState.CANCELLED in outs}
    assert entries == {TaskFsmState.PENDING}


def test_cancel_is_impossible_once_flashing() -> None:
    """一旦越过分界就再也无法取消（进行中的 flash 不可打断）。"""
    for state in _ALL_STATES:
        if state in (TaskFsmState.PENDING,):
            continue
        assert not can_transition(state, TaskFsmState.CANCELLED)


# ---------------------------------------------------------------------- #
# dry-run 收束（§21）：UPLOADING → BLOCKED
# ---------------------------------------------------------------------- #
def test_uploading_can_settle_to_blocked_for_dry_run() -> None:
    """dry-run 的唯一收束边：``UPLOADING → BLOCKED`` 必须合法。

    为什么由这条边承载：``_settle_dry_run`` 在 :meth:`TaskRunner._backup` 之后调用，
    而 ``_backup`` 正常收尾已把状态推到 ``UPLOADING``。缺这条边时演练会在真机上
    抛 ``IllegalStateTransition``（"执行升级"直接报非法状态转移）。
    这条边只为演练存在，**没有任何失败路径**（上传失败走 ``ABORTED``），
    故用一条显式用例把它钉住，避免将来清理转移表时被误删。
    """
    assert can_transition(TaskFsmState.UPLOADING, TaskFsmState.BLOCKED)
    assert TaskFsmState.BLOCKED in next_states(TaskFsmState.UPLOADING)


def test_upload_failures_still_go_to_aborted_not_blocked() -> None:
    """``UPLOAD_VERIFY`` 之后（更靠近分界）不得再有 ``BLOCKED`` 出边。"""
    assert TaskFsmState.BLOCKED not in next_states(TaskFsmState.UPLOAD_VERIFY)
    assert not can_transition(TaskFsmState.UPLOAD_VERIFY, TaskFsmState.BLOCKED)
