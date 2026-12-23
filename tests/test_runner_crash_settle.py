"""崩溃收口：``run()`` 不得让异常穿透，更不得留下**永不闭环**的 Task。

现场依据（JOB-20260923T092642）：``_upload_and_verify`` 缺 ``UPLOAD_VERIFY`` 一跳，
``IllegalStateTransition`` 从 ``run()`` 穿透 ``ThreadPoolExecutor``，后果分两层——

1. 当场：整批主机一起中断、``finalize_job`` 不跑、**不出报告**；
2. 事后：库里那条 Task 停在 ``UPLOADING``、``final_state=None``，被
   :meth:`~firmware_manager.database.repository.Repository.conflicting_tasks`
   算成"运行中"，于是同一张卡**此后每个 Job 都硬阻断成 ``TASK_CONFLICT``**
   （硬阻断、``--force`` 绕不过，``job cancel`` 又只能取消 ``PENDING``）。
   设备一粒米没被碰过，却再也刷不了 —— 只能人工进数据库收拾。

本文件钉的是第 2 层的**通用**防线（第 1 层的那一跳在
``tests/test_runner_upload_stage.py``）。收口路径 :func:`crash_convergence_path`
由 §14 转移表推导，所以这里既测"每个状态都有合法出路"，也测"出路得诚实"。

``pytestmark`` 打 §28 的 ``failure_scenario`` 标记：用例从现场故障倒推。
"""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import FinalState, TaskFsmState
from firmware_manager.core.executor.fsm import (
    TERMINAL_TASK_STATES,
    assert_transition,
    next_states,
)
from firmware_manager.core.executor.runner import (
    _CRASH_FORBIDDEN_TERMINALS,
    TaskRunner,
    crash_convergence_path,
)
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.job import UpgradeJob
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.core.state.state_manager import StateManager

pytestmark = pytest.mark.failure_scenario

_JOB_ID = "JOB-20260923T100000-GERRY-PC-001"
_TASK_ID = "TASK-001"
_HOST_ID = "srv001"

#: flash 前各阶段的法定失败出口（收口**不得**跨过 ``FLASH_BOUNDARY`` 去写设备）。
_PRE_FLASH_EXITS: frozenset[TaskFsmState] = frozenset(
    {
        TaskFsmState.CANCELLED,
        TaskFsmState.FAILED_CONNECT,
        TaskFsmState.FAILED_DISCOVERY,
        TaskFsmState.BLOCKED,
        TaskFsmState.STALE_PLAN,
        TaskFsmState.NO_MATCH,
        TaskFsmState.UNSUPPORTED,
        TaskFsmState.ABORTED,
    }
)

#: 收口搜索的输入：全部非终态。
_NON_TERMINAL_STATES: list[TaskFsmState] = [
    state for state in TaskFsmState if state not in TERMINAL_TASK_STATES
]

#: flash 前的十个状态（转移表里它们各有直达的失败出口）。
_PRE_FLASH_STATES: list[TaskFsmState] = [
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
]


# ---------------------------------------------------------------------- #
# 1. 收口路径本身：逐跳合法 + 出路诚实（表推导，不手写白名单）
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("source", _NON_TERMINAL_STATES, ids=lambda state: state.value)
def test_every_non_terminal_state_reaches_an_honest_terminal(source: TaskFsmState) -> None:
    """每个非终态都必须有路可走，且终点不谎报战果。

    刻意不写死"从 X 只能到 Y"（那等于把转移表抄第二遍并随它漂移），钉的是三条不变量：
    逐跳合法、终点是终态、永不说"成功了"。
    """
    path = crash_convergence_path(source)

    assert path, f"从 {source.value} 找不到收口出路：崩溃后必留孤儿 Task"
    probe = source
    for hop in path:
        assert_transition(probe, hop)  # 任一跳非法 → 收口自己会抛，闸门形同虚设
        probe = hop
    assert path[-1] in TERMINAL_TASK_STATES
    assert path[-1] not in _CRASH_FORBIDDEN_TERMINALS, f"{source.value} 收成了 {path[-1]}"


@pytest.mark.parametrize("source", _PRE_FLASH_STATES, ids=lambda state: state.value)
def test_pre_flash_settle_stays_pre_flash(source: TaskFsmState) -> None:
    """flash 前崩溃：**一跳**收在法定失败出口，绝不途经 ``FLASH_BOUNDARY`` / ``UPGRADING``。

    "一跳"不是洁癖：途经 ``UPGRADING`` 会把 ``flash_boundary_crossed`` 置真、
    ``upgrade_attempt`` 加一（即"声称 flash 已下发"），而那正是回滚链路的准入凭据；
    多跳则会把没做过的环节（验证、回滚）写成一串事件，污染 §15.2 的判据。
    """
    path = crash_convergence_path(source)

    assert len(path) == 1, f"{source.value} 的收口绕了：{path}"
    assert not {TaskFsmState.FLASH_BOUNDARY, TaskFsmState.UPGRADING} & set(path)
    assert path[0] in _PRE_FLASH_EXITS


def test_post_flash_settle_does_not_roll_back_on_its_own() -> None:
    """flash 后崩溃不得自己把回滚链路走完，更不得宣称"已恢复原状"。

    此刻设备真实版本未知，凭一个异常再下发一次 flash 是拿硬件赌；回滚只由
    ``_rollback_chain`` 在有判据时执行，收口只负责"把结论写到库里"。
    """
    for source in (
        TaskFsmState.UPGRADING,
        TaskFsmState.VERIFYING,
        TaskFsmState.UPGRADE_FAILED,
        TaskFsmState.DEVICE_PRESENCE_PROBE,
    ):
        path = crash_convergence_path(source)
        assert TaskFsmState.ROLLBACK_PRECHECK not in path, f"{source.value} 的收口擅自回滚：{path}"
        assert path[-1] is not TaskFsmState.ROLLBACK_SUCCESS, f"{source.value} 谎报回滚成功：{path}"


def test_settle_path_is_derived_from_the_transition_table() -> None:
    """出路必须**只**由转移表推导：跑遍可达集，收口终点得在里面。

    这条防的是"实现里另写一份白名单"—— 白名单会在转移表改动后悄悄失效，
    而现场症状恰恰是"收口自己抛非法转移"。
    """
    for source in _NON_TERMINAL_STATES:
        reachable: set[TaskFsmState] = set()
        frontier = [source]
        while frontier:
            state = frontier.pop()
            for target in next_states(state):
                if target in reachable or target in _CRASH_FORBIDDEN_TERMINALS:
                    continue
                reachable.add(target)
                if target not in TERMINAL_TASK_STATES:
                    frontier.append(target)
        path = crash_convergence_path(source)
        assert path[-1] in reachable, f"{source.value} 收出了可达集：{path}"


# ---------------------------------------------------------------------- #
# 2. run() 的收口：真接库，验证"库里那行必须闭环"
# ---------------------------------------------------------------------- #
#: §14 主干（flash 前后逐跳），用例拿它把行**合法地**推进到事故现场态。
_FORWARD_CHAIN: list[TaskFsmState] = [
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
]


class _CrashRunner(TaskRunner):
    """真实状态机 + 真库，"外部世界"整体缺席：``_advance`` 沿主干推到 ``walk_to`` 后抛异常。

    被测契约只有一条 —— **异常从阶段里冒出来之后 ``run()`` 做了什么**，所以这里自己
    把 Task 推到事故现场态（每一跳都过 ``_transition``，与真机同形），再抛出用例注入
    的异常。刻意不借 ``TaskRunner._advance`` 的分流：那是"哪一步该跑"的另一件事（由
    ``test_runner_e2e`` / ``test_fsm`` 钉），挂在上面只会让本文件跟着它的每次改动一起红。

    ``StateManager`` 必须是真的：桩掉它，``final_state`` 是否为空就无从验证，事故会原样复发。
    """

    def __init__(self, *, walk_to: TaskFsmState | None, boom: BaseException, **kwargs) -> None:
        super().__init__(**kwargs)
        #: 抛点所在的现场态；``None`` = 一步都不走就抛。
        self._walk_to = walk_to
        self._boom = boom
        self.released: list[str] = []

    def _advance(self, task: UpgradeTask) -> UpgradeTask:
        current = task
        start = (
            _FORWARD_CHAIN.index(task.state)
            if task.state in _FORWARD_CHAIN
            else len(_FORWARD_CHAIN)
        )
        if self._walk_to is not None and self._walk_to in _FORWARD_CHAIN:
            for hop in _FORWARD_CHAIN[start + 1 : _FORWARD_CHAIN.index(self._walk_to) + 1]:
                current = self._transition(
                    current, to_state=hop, message=f"stub 推进到 {hop.value}"
                )
                if hop is TaskFsmState.DEVICE_LOCK_ACQUIRE:
                    self._lock_acquired = True  # 过了拿锁这一步，finally 就该去释放
        raise self._boom

    def _release_lock(self, task: UpgradeTask) -> None:
        # 基类靠 ``self._executor is None`` 直接返回（没有真通道），这里只记录"走没走过"。
        self.released.append(task.state.value)
        super()._release_lock(task)

    def _close_transport(self) -> None:  # 没有真连接可关
        return None


def _job() -> UpgradeJob:
    return UpgradeJob(
        job_id=_JOB_ID,
        name="crash-settle",
        created_by="tester@GERRY-PC",
        controller_host="GERRY-PC",
        created_at=datetime.now(timezone.utc),
        host_ids=(_HOST_ID,),
    )


def _task(device_id: str, state: TaskFsmState = TaskFsmState.PENDING) -> UpgradeTask:
    """``device_id`` 由调用方传入：``upgrade_tasks.device_id`` 有外键，必须落在真实设备行上。"""
    return UpgradeTask(
        task_id=_TASK_ID,
        job_id=_JOB_ID,
        host_id=_HOST_ID,
        device_id=device_id,
        pci_address="0000:41:00.0",
        current_version="39.00.00.00",
        original_version="39.00.00.00",
        target_version="39.00.00.00",
        state=state,
    )


def _runner(
    ctx,
    device: Device,
    host: Host,
    *,
    walk_to: TaskFsmState | None,
    boom: BaseException | None = None,
    start_state: TaskFsmState = TaskFsmState.PENDING,
) -> _CrashRunner:
    """装配一个**接真库**的 Runner（外键要求 host / device / job / task 先落库）。"""
    settings: Settings = ctx.settings
    job = _job()
    ctx.repo.upsert_host(host)
    ctx.repo.upsert_devices([device])
    ctx.repo.save_job(job)
    ctx.repo.save_task(_task(device.device_id, start_state))
    return _CrashRunner(
        walk_to=walk_to,
        boom=boom or RuntimeError("模拟主控缺陷：上传阶段少了一跳"),
        job=job,
        host=host,
        device=device,
        settings=settings,
        state=StateManager(repo=ctx.repo, settings=settings),
        repo=ctx.repo,
        layout=ctx.layout,
    )


def test_run_never_escapes_and_closes_the_row(ctx, host, device) -> None:
    """**事故钉子**：阶段内抛异常 → ``run()`` 不上抛，且库里那行必须拿到 ``final_state``。

    ``final_state`` 为空正是真实现场留下的东西：它让 ``conflicting_tasks`` 把这张卡
    永久判成"运行中"，此后每个 Job 都 ``TASK_CONFLICT``。
    """
    runner = _runner(ctx, device, host, walk_to=TaskFsmState.CONNECTING)

    task = runner.run(_task(device.device_id))

    assert task.state in TERMINAL_TASK_STATES, f"收口后仍非终态：{task.state}"
    stored = ctx.repo.get_task(_JOB_ID, _TASK_ID)
    assert stored is not None
    assert stored.final_state is not None, "未闭环 = 会把该设备永久挡死的孤儿"
    assert stored.error_message and "模拟主控缺陷" in stored.error_message
    assert runner.released, "异常路径也必须走 finally 释放设备锁（§16.1 第 5 条）"


def test_settle_starts_from_persisted_state_not_memory(ctx, host, device) -> None:
    """收口起点取**库里当前态**（硬约束 10）：异常发生在 ``CONNECTING`` 已落库之后。

    ``_advance`` 先转 ``CONNECTING``（写库成功），紧接着抛异常 —— 此时 ``run()`` 里的
    局部 ``task`` 仍是 ``PENDING``（赋值没完成）。按内存态收口会写出 ``PENDING →
    CANCELLED``，与库里已有的 ``CONNECTING`` 自相矛盾；按库态收口才得到
    ``CONNECTING → FAILED_CONNECT``。
    """
    runner = _runner(ctx, device, host, walk_to=TaskFsmState.CONNECTING)

    task = runner.run(_task(device.device_id))

    assert task.state is TaskFsmState.FAILED_CONNECT
    stored = ctx.repo.get_task(_JOB_ID, _TASK_ID)
    assert stored is not None and stored.final_state is FinalState.BLOCKED
    states = {event.state for event in ctx.repo.events_of(_TASK_ID)}
    assert TaskFsmState.FAILED_CONNECT in states
    assert TaskFsmState.CANCELLED not in states, "收口按内存态写了库里没有的路径"


def test_upload_stage_crash_aborts_without_crossing_boundary(ctx, host, device) -> None:
    """上传阶段炸（现场位置：库内状态已落 ``UPLOADING``）→ 收 ``ABORTED``。

    钉三件事：收口**不代设备跨过** ``FLASH_BOUNDARY``（§14 约束 5）、不进回滚链路，
    且 ``final_state`` 落库。
    """
    runner = _runner(ctx, device, host, walk_to=TaskFsmState.UPLOADING)

    task = runner.run(_task(device.device_id))

    assert task.state is TaskFsmState.ABORTED
    assert task.flash_boundary_crossed is False, "收口不得替设备跨过 FLASH_BOUNDARY"
    stored = ctx.repo.get_task(_JOB_ID, _TASK_ID)
    assert stored is not None and stored.final_state is FinalState.ABORTED


def test_settle_records_diagnosis_without_leaking_credentials(ctx, host, device) -> None:
    """归因不因收口丢失：异常类型与消息进 ``error_message``，但凭据必须脱敏。"""
    runner = _runner(
        ctx,
        device,
        host,
        walk_to=TaskFsmState.CONNECTING,
        boom=RuntimeError("ssh 认证失败 -PSuperSecretP4ss"),
    )

    task = runner.run(_task(device.device_id))

    message = task.error_message or ""
    assert "RuntimeError" in message and "ssh 认证失败" in message
    assert "SuperSecretP4ss" not in message, f"收口消息泄漏了凭据：{message}"


def test_terminal_task_is_not_re_pushed(ctx, host, device) -> None:
    """已终态的 Task 只留痕不推进：``ABORTED → ABORTED`` 是自环，转移表一律拒绝。"""
    runner = _runner(ctx, device, host, walk_to=TaskFsmState.UPLOADING)

    first = runner.run(_task(device.device_id))
    assert first.state is TaskFsmState.ABORTED
    events_before = len(ctx.repo.events_of(_TASK_ID))

    # 再跑一次：从终态起步，收口应识别"已是终态"，只补一条留痕、不再推进。
    second = runner.run(first)

    assert second.state is TaskFsmState.ABORTED
    assert second.final_state is FinalState.ABORTED
    assert len(ctx.repo.events_of(_TASK_ID)) == events_before + 1, "终态上又多写了一串推进"
