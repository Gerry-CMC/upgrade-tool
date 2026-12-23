"""回滚功能停用（2026-09-29）后，本文件只保留**不依赖回滚链路**的护栏。

原「§14 关键约束 5：自动回滚默认关闭」的用例已随功能停用而调整：
``max_rollback_attempts`` 仍是配置项（数据结构刻意保留），但**执行期不再有任何效果**
—— flash 失败一律直接落 ``FAILED`` 并转人工处置。

仍在钉的两件事：

1. ``constants.DEFAULT_MAX_ROLLBACK_ATTEMPTS`` 与 ``Settings.execution`` 的默认值
   仍须为 0（配置结构未变，改了要同步 ``database/orm.py`` 的列默认值）；
2. flash 失败后**真因**必须活着走到 ``FAILED``（不能被任何收口层的兜底值顶替）。
"""

from __future__ import annotations

import pytest

from firmware_manager.constants import ErrorCode, FinalState, RollbackResult, TaskFsmState

pytestmark = pytest.mark.failure_scenario


def test_auto_rollback_is_off_by_default() -> None:
    """代码默认值 = 0，且 `Settings()` 的默认实例也必须是 0。"""
    from firmware_manager.config import Settings
    from firmware_manager.constants import DEFAULT_MAX_ROLLBACK_ATTEMPTS

    assert DEFAULT_MAX_ROLLBACK_ATTEMPTS == 0
    assert Settings().execution.max_rollback_attempts == 0


def test_orm_column_default_matches_the_constant() -> None:
    """ORM 列默认值是兜底值，必须与常量一致 —— 不一致会让"默认关闭"在某条写入路径上失效。"""
    from firmware_manager.constants import DEFAULT_MAX_ROLLBACK_ATTEMPTS
    from firmware_manager.database.orm import UpgradeJobRow

    column = UpgradeJobRow.__table__.c.max_rollback_attempts
    assert column.default.arg == DEFAULT_MAX_ROLLBACK_ATTEMPTS


def test_rollback_budget_uses_the_effective_limit() -> None:
    """预算必须按传入的**生效上限**算，而不是回落到常量默认值。

    这条是"配置改了不生效"的根因检查：Task 不持有 Settings，
    若预算在 Task 内部按常量算，用户在配置里调大的上限会被静默忽略。
    """
    from firmware_manager.core.models.task import UpgradeTask

    task = UpgradeTask(
        task_id="TASK-001",
        job_id="JOB-20260920T120000-test-001",
        host_id="srv-a",
        device_id="d-0000_3b_00_0",
    )

    assert task.auto_rollback_budget_left(0) == 0  # 默认：不给自动回滚预算
    assert task.auto_rollback_budget_left(1) == 1  # 用户显式调大后要给足
    assert task.auto_rollback_budget_left(3) == 3

    used = task.model_copy(update={"rollback_attempt": 1})
    assert used.auto_rollback_budget_left(1) == 0
    assert used.auto_rollback_budget_left(3) == 2


# 回滚功能已停用（2026-09-29）：`RollbackManager` 已随 `core/rollback/` 一并注释，
# 这条针对 `decide` 预算闸门的用例不再可运行（闸门本身也已不在执行链路上）。
# def test_decide_refuses_auto_rollback_when_the_budget_is_zero(...)


# ---------------------------------------------------------------------- #
# 2026-09-24 现场口径：回滚次数为 0 = 关闭回滚 → **整条回滚链路都不进**
#
# 现场 JOB-20260924T090739-GERRY-PC-001：两条 Task 的失败原因是
# ``ROLLBACK_NO_ARTIFACT / 未绑定 Manifest，无法回滚（不尝试）`` —— 真因
# （重启后续跑的版本校验没跑起来）被回滚链路整条盖掉，且日志里凭空多出
# 一条"进入回滚决策"。用户口径：关闭回滚时不做任何回滚相关的检查、判断与日志。
# ---------------------------------------------------------------------- #
def _gate_context(tmp_path, *, max_rollback_attempts: int):
    """带指定回滚上限的上下文（上限必须走 settings，不能塞给 Task）。"""
    from firmware_manager.cli.context import build_context

    tmp_path.mkdir(parents=True, exist_ok=True)
    settings = tmp_path / "settings.yaml"
    settings.write_text(
        f"execution:\n  max_hosts: 2\n  max_rollback_attempts: {max_rollback_attempts}\n",
        encoding="utf-8",
    )
    ctx = build_context(settings, workspace=tmp_path / "ws")
    ctx.repo.ensure_schema()
    return ctx


def _gate_runner(ctx, *, device_id: str = "d-0000_3b_00_0"):
    """接真库的 Runner：只有接真 ``StateManager`` 才能断言 ``error_code`` 真的落了库。"""
    from datetime import datetime, timezone

    from firmware_manager.constants import ControllerMode, DeviceType, HealthStatus, TaskFsmState
    from firmware_manager.core.executor.runner import TaskRunner
    from firmware_manager.core.models.device import Device
    from firmware_manager.core.models.host import Host
    from firmware_manager.core.models.job import UpgradeJob
    from firmware_manager.core.models.task import UpgradeTask
    from firmware_manager.core.state.state_manager import StateManager

    host = Host(id="srv-001", hostname="srv-001", address="10.0.0.1", username="root")
    job = UpgradeJob(
        job_id="JOB-20260924T120000-GERRY-PC-001",
        name="rollback-gate",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=(host.id,),
    )
    device = Device(
        device_id=device_id,
        host_id=host.id,
        device_type=DeviceType.RAID,
        vendor="broadcom",
        model="9440-8i",
        pci_address="0000:3b:00.0",
        controller_mode=ControllerMode.RAID,
        firmware_version="6.14",
        health=HealthStatus.OPTIMAL,
        adapter="MockAdapter",
    )
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])
    ctx.repo.save_job(job)

    class _GateRunner(TaskRunner):
        """记录"回滚链路有没有被碰过"；真进链路时按合法边落到 ``ROLLBACK_DECISION``。"""

        def __init__(self, **kwargs) -> None:
            super().__init__(**kwargs)
            self.rollback_calls = 0

        def _rollback_chain(self, task):
            self.rollback_calls += 1
            return self._transition(
                task, to_state=TaskFsmState.ROLLBACK_DECISION, message="（替身）进入回滚决策"
            )

    runner = _GateRunner(
        job=job,
        host=host,
        device=device,
        settings=ctx.settings,
        state=StateManager(repo=ctx.repo, settings=ctx.settings),
        repo=ctx.repo,
        layout=ctx.layout,
    )
    task = UpgradeTask(
        task_id="TASK-001",
        job_id=job.job_id,
        host_id=host.id,
        device_id=device.device_id,
        state=TaskFsmState.UPGRADE_FAILED,
        flash_boundary_crossed=True,
        error_code=ErrorCode.VERIFY_VERSION_MISMATCH,
        error_message="升级验证失败：实测版本与目标版本不一致",
    )
    ctx.repo.save_task(task)
    return runner, task


# 回滚功能已停用：`TaskRunner.rollback_enabled()` 已随之注释，本用例不再适用。


def test_disabled_rollback_settles_flash_failure_with_the_real_error_code(tmp_path) -> None:
    """**核心回归**：回滚关闭时失败原因必须是**升级本身的**错误码，不是回滚的。

    旧实现进 ``_rollback_chain`` 后被收成 ``ROLLBACK_NO_ARTIFACT`` +
    "未绑定 Manifest，无法回滚（不尝试）"，现场据此完全查不到真因。
    """
    runner, task = _gate_runner(_gate_context(tmp_path, max_rollback_attempts=0))

    settled = runner._settle_upgrade_failure(task)

    assert settled.state is TaskFsmState.FAILED
    assert settled.error_code is ErrorCode.VERIFY_VERSION_MISMATCH, "失败归因被回滚侧覆盖了"
    assert settled.rollback_result is RollbackResult.NOT_ATTEMPTED
    assert "设备需人工核对实际固件版本" in settled.error_message
    assert "未绑定 Manifest" not in settled.error_message, "回滚侧的原因不该出现在这里"

    # 真落库的那一行也要是真实归因（只在内存里改不算数）
    persisted = runner._repo.get_task(task.job_id, task.task_id)
    assert persisted.error_code is ErrorCode.VERIFY_VERSION_MISMATCH
    assert persisted.final_state is FinalState.FAILED


def test_disabled_rollback_never_enters_the_rollback_chain(tmp_path) -> None:
    """关闭回滚 = **整条链路都不进**：不决策、不预检、不写回滚日志（用户口径）。"""
    runner, task = _gate_runner(_gate_context(tmp_path, max_rollback_attempts=0))

    runner._settle_upgrade_failure(task)

    assert runner.rollback_calls == 0, "回滚关闭时不得进入回滚链路"


def test_rollback_chain_is_never_entered_even_when_the_limit_is_raised(tmp_path) -> None:
    """回滚功能已停用（2026-09-29）：即使上限 > 0，也不进回滚链路（对照组）。"""
    runner, task = _gate_runner(_gate_context(tmp_path, max_rollback_attempts=1))

    runner._settle_upgrade_failure(task)

    assert runner.rollback_calls == 0, "回滚功能已停用，调大上限也不得进回滚链路"


def test_post_flash_failure_still_counts_as_manual_intervention() -> None:
    """刷写后失败（``FAILED``）仍须进「待人工处置」清单。

    ``FAILED`` 的唯一入边是 ``ROLLBACK_DECISION`` / ``UPGRADE_FAILED``，两者都只在
    越过 ``FLASH_BOUNDARY`` 之后可达 —— 即"设备被写过、实际版本未知"，
    正是最需要人工核对的一类。旧实现能列出它靠的是回滚错误码；回滚关闭后不再有
    那个错误码，故语义**显式**写进口径（2026-09-24 用户确认）。
    """
    from firmware_manager.core.state.progress import needs_manual_intervention, next_command_for

    assert needs_manual_intervention(final_state="FAILED", error_code="VERIFY_VERSION_MISMATCH")
    assert needs_manual_intervention(final_state="FAILED", error_code=None)
    # 口径没有被无限放大：刷写前的阻断仍不算
    assert not needs_manual_intervention(final_state="BLOCKED", error_code="PRECHECK_FAILED")
    assert not needs_manual_intervention(final_state="SUCCESS", error_code=None)
    # 并给得出"敲哪条命令"
    assert next_command_for("JOB-1", "d-1", "VERIFY_VERSION_MISMATCH").startswith("fwmanager ")


# ---------------------------------------------------------------------- #
# 2026-09-26：**flash 失败的真因必须活着走到分流口**
#
# 上面那条 `test_disabled_rollback_settles_flash_failure_with_the_real_error_code`
# 是**假绿灯**：它的夹具（`_gate_runner`）直接把 `error_code=VERIFY_VERSION_MISMATCH`
# 塞进了 Task，而该值恰好就是 `_settle_upgrade_failure` 的兜底值 —— 于是"真因被保留"
# 与"真因被兜底顶替"两种实现都能让它变绿，照不出真正的洞。
#
# 真正的洞在 `_fail_post_flash`：它把真因交给 `StateManager.transition`，而
# `transition` 当时**只在终态**写 `error_code`，`UPGRADE_FAILED` 是非终态 →
# 真因写不进 Task → 分流口只能拿 `None` 兜底成 `VERIFY_VERSION_MISMATCH`。
# 下面这条从 `UPGRADING` 出发走**真链路**，不预置任何错误码。
# ---------------------------------------------------------------------- #
def test_real_flash_failure_cause_survives_into_the_task_and_the_report(tmp_path) -> None:
    """``UPGRADING --(flash 失败)--> UPGRADE_FAILED --> FAILED`` 全程保留真因。

    断言三处都必须拿到**升级本身的**错误码与消息，而不是兜底值：
    ``_fail_post_flash`` 的返回值、``_settle_upgrade_failure`` 的返回值、以及真落库的那一行。
    """
    from firmware_manager.core.models.task import UpgradeTask

    runner, _ = _gate_runner(_gate_context(tmp_path, max_rollback_attempts=0))

    real_code = ErrorCode.CONTROLLER_INDEX_DRIFT
    real_msg = "控制器编号复校失败：PCI 00:41:00:00 未定位到控制器编号"
    task = UpgradeTask(
        task_id="TASK-002",
        job_id=runner._job.job_id,
        host_id=runner._host.id,
        device_id=runner._device.device_id,
        state=TaskFsmState.UPGRADING,
        flash_boundary_crossed=True,
        target_version="7.20",
    )
    runner._repo.save_task(task)

    failed = runner._fail_post_flash(task, real_code, real_msg)

    assert failed.state is TaskFsmState.UPGRADE_FAILED
    assert failed.error_code is real_code, "真因没写进非终态 Task —— 分流口只能拿兜底值"
    assert real_msg in (failed.error_message or "")

    settled = runner._settle_upgrade_failure(failed)

    assert settled.state is TaskFsmState.FAILED
    assert settled.error_code is real_code, "失败归因被兜底值 VERIFY_VERSION_MISMATCH 顶替了"
    assert real_msg in (settled.error_message or "")
    assert "工具未附带原因说明" not in (settled.error_message or "")

    persisted = runner._repo.get_task(task.job_id, task.task_id)
    assert persisted.error_code is real_code
    assert real_msg in (persisted.error_message or "")


def test_non_terminal_transition_does_not_pollute_error_message(tmp_path) -> None:
    """反向护栏：普通状态推进（无错误码）**不得**把进度文案写进 ``error_message``。

    上面那条修复只在 ``error_code is not None`` 时落字段。若有人图省事去掉这个条件，
    每次 ``_transition(message="开始连接主机")`` 都会污染 ``error_message``，
    报告里会到处出现"失败原因：开始连接主机"。这条用例专门钉住它。
    """
    runner, task = _gate_runner(_gate_context(tmp_path, max_rollback_attempts=0))
    # 夹具自带的 Task 预置了失败态与失败文案，这里先清干净再推进。
    runner._repo.save_task(
        task.model_copy(
            update={
                "state": TaskFsmState.DISCOVERING,
                "error_code": None,
                "error_message": None,
            }
        )
    )
    fresh = runner._repo.get_task(task.job_id, task.task_id)

    advanced = runner._transition(fresh, to_state=TaskFsmState.MATCHING, message="开始匹配固件")

    assert advanced.error_code is None
    assert advanced.error_message is None, "无错误码的普通推进不得写 error_message"
