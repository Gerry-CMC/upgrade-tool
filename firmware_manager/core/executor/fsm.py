"""§14 全流程状态机（含回滚链路、失败出口、设备丢失与重启保护）——表驱动实现。

**关键约束**：

1. **回滚触发前置条件（§14 关键约束 1，约束 5）**：仅当 Task 已越过 ``FLASH_BOUNDARY``
   （flash 命令已下发）之后的失败，才允许进入 ``ROLLBACK_DECISION``。此前任一阶段失败
   一律终态 ``ABORTED`` 或 ``BLOCKED`` —— 设备没有被写操作触碰过，
   **绝不能为了"恢复"而再刷它一次**（多一次无谓刷写 = 多一次真实风险）。
2. **每个状态都必须有失败出边**：不允许存在"只有成功出口"的中间态；
   本表由 §28 全转移测试覆盖，**非法转移必须被拒绝**（:func:`assert_transition`）。
3. ``CANCELLED`` 仅在 **Task 边界**生效（未下发 flash 前），进行中的 flash 不可中断（§13.1）。
4. 高风险终态（``ROLLBACK_FAILED`` / ``DEVICE_LOST`` / ``HOST_UNREACHABLE``）标 CRITICAL，必须人工介入。
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

from ...constants import POST_FLASH_STATES, TaskFsmState
from ...errors import IllegalStateTransition

__all__ = [
    "TASK_FSM_TRANSITIONS",
    "TERMINAL_TASK_STATES",
    "assert_transition",
    "can_transition",
    "may_enter_rollback",
    "next_states",
]

_S = TaskFsmState

#: ``{源状态: 允许的目标状态}`` —— §14 图的逐边转录。
TASK_FSM_TRANSITIONS: Final[Mapping[TaskFsmState, frozenset[TaskFsmState]]] = {
    _S.PENDING: frozenset({_S.CONNECTING, _S.CANCELLED}),
    _S.CONNECTING: frozenset({_S.DISCOVERING, _S.FAILED_CONNECT}),
    _S.DISCOVERING: frozenset({_S.MATCHING, _S.FAILED_DISCOVERY}),
    _S.MATCHING: frozenset({_S.PLAN_GUARD, _S.NO_MATCH, _S.BLOCKED, _S.UNSUPPORTED}),
    _S.PLAN_GUARD: frozenset({_S.PREFLIGHT, _S.STALE_PLAN}),
    _S.PREFLIGHT: frozenset({_S.DEVICE_LOCK_ACQUIRE, _S.BLOCKED}),
    _S.DEVICE_LOCK_ACQUIRE: frozenset({_S.BACKUP, _S.BLOCKED}),
    _S.BACKUP: frozenset({_S.UPLOADING, _S.BLOCKED}),
    # ``BLOCKED`` 的入边**必须包含 UPLOADING**：dry-run 在 ``_backup`` 之后收束
    # （§21 的分界点就是 Backup），而 ``_backup`` 正常收尾已把状态推到 ``UPLOADING``。
    # 少了这条边，演练路径会抛 IllegalStateTransition（真机症状："执行升级"直接报
    # 非法状态转移）。
    #
    # 与 ``ABORTED`` 的分工：``UPLOADING`` 阶段的上传**失败**一律走 ``ABORTED``
    # （设备未被写操作触碰，§14 约束 5）；``BLOCKED`` 只用于"按演练范围主动不执行"。
    # 两者都属 flash 前收束，差别在**原因**（主动不执行 vs 失败），报告里分别归入
    # ``Blocked`` 与 ``Aborted(pre-flash)`` 两个计数桶，与 §13.3 的映射一致。
    _S.UPLOADING: frozenset({_S.UPLOAD_VERIFY, _S.ABORTED, _S.BLOCKED}),
    _S.UPLOAD_VERIFY: frozenset({_S.FLASH_BOUNDARY, _S.ABORTED}),
    # 分界：下发 flash 命令的唯一入口
    _S.FLASH_BOUNDARY: frozenset({_S.UPGRADING}),
    # ``UPGRADING`` 的失败出口**只有一条** ``→ UPGRADE_FAILED``。需要走主机级重启
    # （操作员选了"是"）的 Task 在 flash 成功后**挂起**在 ``REBOOT_PENDING``：本机
    # 其他设备还在刷，等它们全部收口后由编排层统一重启本机，再回到本状态重入验证。
    _S.UPGRADING: frozenset({_S.REBOOT_DECISION, _S.UPGRADE_FAILED, _S.REBOOT_PENDING}),
    # ``UPGRADE_FAILED`` 有两条出边，由**自动回滚是否开启**分流（``execution.
    # max_rollback_attempts``）：
    #   * 开启（> 0）→ ``ROLLBACK_DECISION``：走决策/预检/执行/验证；
    #   * 关闭（== 0，**默认**）→ ``FAILED``：直接落"升级失败、待人工处置"。
    #     用户口径（2026-09-24）：回滚次数为 0 即关闭回滚 —— 此时不得再做任何
    #     回滚相关的检查、判断与日志。旧实现只有第一条边，于是关闭回滚时也要
    #     进一次 ``ROLLBACK_DECISION`` 才能收口，既产出误导性的"进入回滚决策"
    #     日志，又把 ``ROLLBACK_NO_ARTIFACT`` 盖在**真正的失败原因**上
    #     （现场症状：升级失败原因显示为"未绑定 Manifest，无法回滚"）。
    #     ``FAILED`` 只能经 ``ROLLBACK_DECISION`` / ``UPGRADE_FAILED`` 到达，而
    #     后者只在越过 ``FLASH_BOUNDARY`` 之后出现 —— 故落 ``FAILED`` 恒等于
    #     "设备被写过、结果需人工核对"，与 §13.3 的 ``Upgrade Failed`` 一致。
    _S.UPGRADE_FAILED: frozenset({_S.ROLLBACK_DECISION, _S.FAILED}),
    # ``REBOOT_PENDING`` 是主机级重启的**挂起点**（非终态、非失败）：
    #   * → ``REBOOTING``：编排层确认本机全部设备已收口（无失败），下发主机重启；
    #   * → ``HOST_UNREACHABLE``：重启失败 / 主机重启后未恢复；
    #   * → ``DEVICE_PRESENCE_PROBE``：无需重启激活时的退化路径（不重启直接验证）。
    # ``UPGRADING`` **不在此列**：它是 flash 的唯一入口（由 test_fsm 的
    # "分界不可绕过"守住），挂起点绝不重新进入它 —— 重入等于把 flash 再走一遍。
    # 挂起中的设备不计入"完成"，进度也不给 100%（见 GUI ``_exec_percent``）。
    _S.REBOOT_PENDING: frozenset({_S.REBOOTING, _S.HOST_UNREACHABLE, _S.DEVICE_PRESENCE_PROBE}),
    # ``REBOOT_DECISION`` 只**分流**：需重启 → 挂起在 ``REBOOT_PENDING``（等本机
    # 全部设备升完再统一重启）；无需重启 → 直接存在性探测。``REBOOT_RISK_CONFIRM``
    # 是逐台就地重启的**旧路径**，保留其入边只为兼容库内历史 Task 的 FSM 回放。
    _S.REBOOT_DECISION: frozenset(
        {_S.DEVICE_PRESENCE_PROBE, _S.REBOOT_RISK_CONFIRM, _S.REBOOT_PENDING}
    ),
    _S.REBOOT_RISK_CONFIRM: frozenset({_S.REBOOTING, _S.AWAIT_MANUAL, _S.DEVICE_PRESENCE_PROBE}),
    # 遗留状态：逐台确认已移除（改为执行前一次性整体确认），新 Task 不再进入
    # AWAIT_MANUAL；保留入/出边只为兼容库内历史 Task 的 FSM 回放。
    _S.AWAIT_MANUAL: frozenset({_S.REBOOTING}),
    _S.REBOOTING: frozenset({_S.WAIT_REBOOT, _S.HOST_UNREACHABLE}),
    _S.WAIT_REBOOT: frozenset({_S.RECONNECT, _S.HOST_UNREACHABLE}),
    _S.RECONNECT: frozenset({_S.DEVICE_PRESENCE_PROBE, _S.HOST_UNREACHABLE}),
    _S.DEVICE_PRESENCE_PROBE: frozenset({_S.VERIFYING, _S.DEVICE_LOST_PROBE}),
    _S.DEVICE_LOST_PROBE: frozenset({_S.VERIFYING, _S.DEVICE_LOST}),
    _S.VERIFYING: frozenset({_S.SUCCESS, _S.UPGRADE_FAILED}),
    _S.ROLLBACK_DECISION: frozenset({_S.ROLLBACK_PRECHECK, _S.FAILED}),
    _S.ROLLBACK_PRECHECK: frozenset({_S.ROLLBACK_UPLOADING, _S.ROLLBACK_FAILED}),
    _S.ROLLBACK_UPLOADING: frozenset({_S.ROLLBACK_EXECUTING, _S.ROLLBACK_FAILED}),
    _S.ROLLBACK_EXECUTING: frozenset({_S.ROLLBACK_VERIFYING, _S.ROLLBACK_FAILED}),
    _S.ROLLBACK_VERIFYING: frozenset({_S.ROLLBACK_SUCCESS, _S.ROLLBACK_FAILED}),
    # ---- 终态（无出边）----
    _S.SUCCESS: frozenset(),
    _S.FAILED: frozenset(),
    _S.ABORTED: frozenset(),
    _S.BLOCKED: frozenset(),
    _S.NO_MATCH: frozenset(),
    _S.UNSUPPORTED: frozenset(),
    _S.STALE_PLAN: frozenset(),
    _S.FAILED_CONNECT: frozenset(),
    _S.FAILED_DISCOVERY: frozenset(),
    _S.DEVICE_LOST: frozenset(),
    _S.HOST_UNREACHABLE: frozenset(),
    _S.ROLLBACK_SUCCESS: frozenset(),
    _S.ROLLBACK_FAILED: frozenset(),
    _S.CANCELLED: frozenset(),
}

#: 无出边的状态集合（由转移表推导，不重复列举以免漂移）。
TERMINAL_TASK_STATES: Final[frozenset[TaskFsmState]] = frozenset(
    state for state, targets in TASK_FSM_TRANSITIONS.items() if not targets
)


def next_states(state: TaskFsmState) -> frozenset[TaskFsmState]:
    """该状态的全部合法出边（含失败出口）。"""
    return TASK_FSM_TRANSITIONS.get(state, frozenset())


def can_transition(source: TaskFsmState, target: TaskFsmState) -> bool:
    """转移是否合法。自环一律拒绝（重复写同一状态属实现缺陷）。"""
    if source is target:
        return False
    return target in next_states(source)


def assert_transition(source: TaskFsmState, target: TaskFsmState) -> None:
    """非法转移即 :class:`IllegalStateTransition`（§14 关键约束 2 / §28 全转移测试）。"""
    if not can_transition(source, target):
        msg = f"非法状态转移 {source.value} → {target.value}；合法目标：{sorted(s.value for s in next_states(source))}"
        raise IllegalStateTransition(msg)


def may_enter_rollback(state: TaskFsmState, *, flash_boundary_crossed: bool = False) -> bool:
    """**约束 5 的唯一判定入口**：只有越过 FLASH_BOUNDARY 后才允许进回滚决策。"""
    return flash_boundary_crossed or state in POST_FLASH_STATES
