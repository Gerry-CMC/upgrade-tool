"""State Manager（PRD §15.2 / §23 / §29）——状态持久化、可观测性快照、断点恢复。"""

from __future__ import annotations

from .progress import ProgressSnapshot, ProgressWriter
from .recovery import RecoveryPlan, RecoveryScan
from .state_manager import StateManager

__all__ = ["ProgressSnapshot", "ProgressWriter", "RecoveryPlan", "RecoveryScan", "StateManager"]
