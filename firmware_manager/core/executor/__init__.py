"""Upgrade Executor（PRD §14 / §15.3 / §16）——状态机驱动 + 并发调度 + 重启激活子流程。"""

from __future__ import annotations

from .fsm import (
    TASK_FSM_TRANSITIONS,
    TERMINAL_TASK_STATES,
    assert_transition,
    can_transition,
    may_enter_rollback,
    next_states,
)
from .runner import TaskRunner
from .scheduler import HostConcurrencyPolicy, TaskScheduler

__all__ = [
    "HostConcurrencyPolicy",
    "TASK_FSM_TRANSITIONS",
    "TERMINAL_TASK_STATES",
    "TaskRunner",
    "TaskScheduler",
    "assert_transition",
    "can_transition",
    "may_enter_rollback",
    "next_states",
]
