"""未闭环 Task（"孤儿任务"）的扫描与**产品内**闭环出口（§15.2）。

**为什么需要这个模块**（2026-09-29 现场问题）：Task 若因主控崩溃、进程被杀或断电停在
运行态（``WAIT_REBOOT`` / ``REBOOT_PENDING`` 等），它的 ``final_state`` 会永远是 ``NULL``。
而预检的硬阻断 ``TASK_CONFLICT`` 判据正是"``final_state IS NULL`` 且处于运行态"
（:meth:`Repository.conflicting_tasks`，§17.1）。后果是：**那张卡此后每个 Job 都被一条
三天前的残迹阻断，且工具里没有任何一条路能把它解开** —— 唯一的"解法"是手改 SQLite，
而手改会绕过 §14 的 FSM 校验与 §23 的事件留痕，事后无法解释这条 Task 为何闭环。

本模块把闭环收进产品，三条硬边界：

1. **只走 FSM，不碰 SQL**：终态由 :func:`crash_convergence_path` 从转移表推导，逐跳经
   :meth:`StateManager.transition`（与 :meth:`TaskRunner._settle_crash` 同一口径），
   因此 §13.3 的 ``final_state`` 映射、§19.1 的事件留痕、§20 的守恒全部自动成立。
2. **绝不碰远端**：本模块不建 SSH、不下发任何命令、**更不重发 flash**。残迹 Task 的设备
   真实版本未知，为了"把它收尾"再刷一次是拿硬件赌（§14 关键约束 5）。收口后留给现场的
   是"待人工核对固件版本"的终态，不是一句假装成功。
3. **不碰正在执行的 Job**：判据是**最近活动时间**超阈值（默认 60 分钟），而非"非终态"。
   一次正常执行会在每个阶段落事件，活动新鲜即不是孤儿 —— 否则 GUI 启动扫描会把自己
   正在跑的 Task 误报成残迹，而用户一键"闭环"就会真把在跑的 Task 掐掉。

与 :class:`~firmware_manager.core.state.recovery.RecoveryRunner` 的分工：崩溃**恢复**要
重新发现硬件、判断能否续跑（可能重发 flash，风险由 §15.2 的重入规则约束）；本模块只做
**闭环**，即"确认无法恢复、把它落成待人工核对的终态"。故刻意不复用 RecoveryRunner —— 它
的 ``scan``/``decide`` 会对 flash 后的 Task 走 ``_reflash`` 链路，那正是本模块的红线。
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import TYPE_CHECKING, Final

from ...constants import POST_FLASH_STATES, ErrorCode, TaskFsmState
from ...core.executor.fsm import TERMINAL_TASK_STATES
from ...core.models.task import UpgradeTask
from ...core.models.task_event import TaskEventName
from ...errors import FwManagerError

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ...config import Settings
    from ...database.repository import Repository
    from .state_manager import StateManager

__all__ = [
    "DEFAULT_STALE_MINUTES",
    "CloseResult",
    "OrphanCloseReport",
    "OrphanTask",
    "close_orphans",
    "converge",
    "find_orphans",
]

#: 孤儿判定的默认静默阈值（分钟）。
#:
#: 取值依据：单个 Task 的最长**合法**停顿 —— 声明 AC 完全掉电的固件要等现场拔电
#: （``timeout.ac_power_off_timeout`` 默认 3600s = 60 分钟，这一整段可以**一条事件都没有**：
#: 工具只是在等一个人走到机器前），再加上确认离线后的回环（``timeout.reboot_timeout``
#: 默认 900s = 15 分钟）与若干次工具往返。120 分钟留了约一倍余量，既不会把慢执行
#: 误判成残迹，又不至于让现场等太久才能用界面出口解开阻断。
#:
#: 2026-10-27 由 60 提到 120：AC 等拔电的默认预算本身就是 60 分钟，旧阈值会把**正在等
#: 现场拔电的合法 Task** 判成孤儿并收口成 CANCELLED（另见 ``runner._down_gate_budget``）。
DEFAULT_STALE_MINUTES: Final[int] = 120

#: 收口终点 → 归因错误码。
#:
#: 只列**能从终态确定真因**的项。孤儿停在 ``WAIT_REBOOT``/``REBOOT_PENDING`` 时
#: "等主机回来超时"就是事实本身；但停在 ``UPGRADING`` 之类时，Task 行上**原本就记着的
#: ``error_code``**（那次崩溃前的真实失败原因）比任何推测都准，故这里留空、由
#: :meth:`StateManager.transition` 的"``error_code=None`` 不覆盖"语义保留原值。
_ERROR_CODE_FOR_TERMINAL: Final[dict[TaskFsmState, ErrorCode]] = {
    TaskFsmState.HOST_UNREACHABLE: ErrorCode.REBOOT_TIMEOUT,
    TaskFsmState.DEVICE_LOST: ErrorCode.DEVICE_LOST,
}

#: 默认闭环说明（进 ``error_message`` 与事件，是事后审计的第一行字）。
DEFAULT_NOTE: Final[str] = (
    "未闭环任务人工闭环：主控进程曾在本 Task 上中断且已确认无法恢复，"
    "本次沿 §14 转移表收口至终态；设备真实固件版本需现场核对后再决定是否重刷"
)


@dataclass(frozen=True, slots=True)
class OrphanTask:
    """一条判定为孤儿的 Task 快照（供展示；闭环时按 ``job_id``/``task_id`` 重新取库）。"""

    job_id: str
    task_id: str
    host_id: str
    device_id: str
    state: TaskFsmState
    pci_address: str
    flash_boundary_crossed: bool
    last_activity_at: datetime
    age_minutes: int

    @property
    def touched_device(self) -> bool:
        """设备是否已被写操作触碰（§14 约束 5 的分界）。

        判据与 :attr:`UpgradeTask.may_attempt_rollback` **同源**（同一个
        ``flash_boundary_crossed or state in POST_FLASH_STATES``）：两处若各写一份，
        会出现“同一个 Task 在一个入口算已越界、在另一个入口算未越界”，
        而它直接决定闭环文案里“要不要现场核对固件版本”。
        """
        return self.flash_boundary_crossed or self.state in POST_FLASH_STATES

    def describe(self) -> str:
        """一行人类可读描述（GUI 提示与 CLI 输出共用）。"""
        slot = self.pci_address or self.device_id
        written = "已越界（卡被写过）" if self.touched_device else "未越界（卡未被写）"
        return (
            f"{self.job_id}/{self.task_id} · 主机 {self.host_id} 槽位 {slot} · "
            f"停在 {self.state.value} · 已静默 {self.age_minutes} 分钟 · {written}"
        )


@dataclass(frozen=True, slots=True)
class CloseResult:
    """单条孤儿的闭环结论。"""

    orphan: OrphanTask
    ok: bool
    from_state: TaskFsmState
    to_state: TaskFsmState | None
    message: str

    def describe(self) -> str:
        mark = "已闭环" if self.ok else "未闭环"
        target = self.to_state.value if self.to_state else "—"
        return (
            f"{mark} {self.orphan.job_id}/{self.orphan.task_id}："
            f"{self.from_state.value} → {target}｜{self.message}"
        )


@dataclass(frozen=True, slots=True)
class OrphanCloseReport:
    """一次批量闭环的总报告。"""

    results: tuple[CloseResult, ...]
    job_status_updates: tuple[str, ...] = ()

    @property
    def closed(self) -> int:
        return sum(1 for item in self.results if item.ok)

    @property
    def failed(self) -> int:
        return len(self.results) - self.closed

    @property
    def all_closed(self) -> bool:
        return self.failed == 0

    def describe(self) -> str:
        lines = [item.describe() for item in self.results]
        lines.extend(f"Job 聚合态回写：{text}" for text in self.job_status_updates)
        lines.append(f"合计：闭环 {self.closed} 条，失败 {self.failed} 条")
        return "\n".join(lines)


# ======================================================================
# 扫描
# ======================================================================


def find_orphans(
    repo: Repository,
    *,
    stale_minutes: int = DEFAULT_STALE_MINUTES,
    now: datetime | None = None,
) -> list[OrphanTask]:
    """列出静默超过 ``stale_minutes`` 的未闭环 Task（按静默时长倒序）。

    ``now`` 可注入仅供测试；生产路径用主控 UTC 时钟（与 §23 的时间戳口径一致）。
    最近活动时间取"最后一条事件的时间"，无事件时退回 ``started_at``，再退回
    Job 创建时间 —— 退回链仍是必需的：刚进 ``CONNECTING`` 就崩溃的 Task 可能
    一条事件都没留下，若把"无事件"当成"刚刚活动"，这类残迹将永远判不出来。

    ``PENDING`` 的 Task **不参与判定**（见循环内注释）：它是尚未开工的排队任务，
    既无事件也无 ``started_at``，只会一路回落到 Job 创建时间而被整批误判。
    """
    current = now or datetime.now(timezone.utc)
    threshold = max(int(stale_minutes), 0)
    created_cache: dict[str, datetime | None] = {}
    orphans: list[OrphanTask] = []

    for task in repo.running_tasks():
        # PENDING 恒是"尚未开工"的排队任务，显式排除（不做隐式"非终态即候选"的判断）。
        #
        # 触发场景：``max_hosts``（默认 10）限制主机分批执行，第 11 台之后的 Task 会长期
        # 停在 PENDING。它们既没有事件也没有 ``started_at``，最近活动必然回落到 Job 的
        # ``created_at``；整个 Job 一旦跑过一个静默阈值，这些**还在等调度**的任务就整批
        # 满足孤儿判据，被 ``job orphans --apply`` / GUI 启动扫描收成 CANCELLED —— 而
        # 调度器手里那条 Task 仍在队列里，状态与实际执行脱节。
        #
        # 排除它不会漏掉真残迹：PENDING 从未开工、不占用任何远端锁，也不是 §15.2 要闭环
        # 的 TASK_CONFLICT 残迹（真正下水过的 Task 必然已沿 FSM 离开 PENDING，停在
        # CONNECTING/DISCOVERING/PREFLIGHT 等状态，仍会被下面的逻辑正常报出）。
        if task.state is TaskFsmState.PENDING:
            continue
        last_activity = _last_activity_at(repo, task, created_cache)
        if last_activity is None:
            continue  # 时间无从判定（既无事件也无 Job 记录）：宁可不报，不误关
        age_minutes = int((current - last_activity).total_seconds() // 60)
        if age_minutes < threshold:
            continue
        orphans.append(
            OrphanTask(
                job_id=task.job_id,
                task_id=task.task_id,
                host_id=task.host_id,
                device_id=task.device_id,
                state=task.state,
                pci_address=task.pci_address or "",
                flash_boundary_crossed=task.flash_boundary_crossed,
                last_activity_at=last_activity,
                age_minutes=age_minutes,
            )
        )
    orphans.sort(key=lambda item: (-item.age_minutes, item.job_id, item.task_id))
    return orphans


def _last_activity_at(
    repo: Repository, task: UpgradeTask, created_cache: dict[str, datetime | None]
) -> datetime | None:
    """Task 的最近活动时间（事件 → started_at → Job 创建时间）。

    取事件时**必须按设备作用域**（``job_id`` + ``device_id``）：``task_id`` 只在 Job 内
    编号，而同一 Job 内两台设备还可能共用同一个 ``TASK-001``（本库实例）。不带过滤的
    “最后一条事件”会把其他 Job / 其他设备的新鲜事件当成本条的活动 —— 真机后果是：
    正主每次预检都在给一条几天前的残迹“续命”，孤儿永远判不出来。
    """
    event = repo.last_event(task.task_id, job_id=task.job_id, device_id=task.device_id)
    if event is not None:
        return event.timestamp
    if task.started_at is not None:
        return task.started_at
    if task.job_id not in created_cache:
        job = repo.get_job(task.job_id)
        created_cache[task.job_id] = job.created_at if job is not None else None
    return created_cache[task.job_id]


# ======================================================================
# 闭环
# ======================================================================


def converge(
    state: StateManager,
    task: UpgradeTask,
    *,
    note: str = DEFAULT_NOTE,
    error_code: ErrorCode | None = None,
) -> UpgradeTask:
    """把一条 Task 沿**逐跳合法**的路径送到终态并落 ``final_state``。

    起点取**库里当前态**而非传入的内存态（硬约束 10：崩溃时最先失信的正是内存），
    读不到库则退回传入对象尽力收口。已在终态时原样返回，不做 ``X → X`` 自环
    （转移表一律拒绝自环，见 :func:`can_transition`）。

    库里重取走 :meth:`Repository.get_task_by_device`（``(job_id, device_id)`` 才是真主键）
    而不是 ``get_task(job_id, task_id)``：后者在同号 Task 上会抛
    :class:`~sqlalchemy.exc.MultipleResultsFound`（本库实测踩过）。

    ``error_code=None`` 且终点在 :data:`_ERROR_CODE_FOR_TERMINAL` 里时按终点推导；
    推不出来就留 ``None`` —— :meth:`StateManager.transition` 对非给出的错误码
    **不覆盖** Task 上已有的值，崩溃前记录的真因因此得以保留。

    转移表里找不到出口（表缺陷）时上抛 :class:`FwManagerError` 而不是硬写一条终态：
    宁可让现场看到"关不掉"，也不能造出一条 FSM 不承认的闭环记录。
    """
    # 延迟导入：``core.executor.runner`` 反向依赖 ``core.state.state_manager``，
    # 顶层导入会成环；收口函数本身与 Runner 无关，取一个纯函数不必把整条执行链拉进来。
    from ..executor.runner import crash_convergence_path

    current = task
    persisted = state.repo.get_task_by_device(task.job_id, task.device_id)
    if persisted is not None:
        current = persisted
    if current.state in TERMINAL_TASK_STATES:
        return current

    path = crash_convergence_path(current.state)
    if not path:
        msg = (
            f"{current.job_id}/{current.task_id}：转移表从 {current.state.value} 无合法终态出口，"
            "本工具不做处理，须人工核对库内记录"
        )
        raise FwManagerError(msg)

    resolved_error_code = (
        error_code if error_code is not None else _ERROR_CODE_FOR_TERMINAL.get(path[-1])
    )
    for index, hop in enumerate(path, start=1):
        last = index == len(path)
        message = note if last else f"{note}（收口途经 {hop.value}）"
        current = state.transition(
            current,
            to_state=hop,
            event_name=TaskEventName.STATE_TRANSITION,
            message=message,
            error_code=resolved_error_code if last else None,
        )
    return current


def close_orphans(
    *,
    state: StateManager,
    repo: Repository,
    settings: Settings,
    orphans: Sequence[OrphanTask] | None = None,
    stale_minutes: int = DEFAULT_STALE_MINUTES,
    note: str = DEFAULT_NOTE,
    job_id: str = "",
) -> OrphanCloseReport:
    """批量闭环孤儿 Task，并把**全部终态化**的 Job 聚合态一并回写。

    ``job_id`` 非空时只处理该 Job（界面"就这一条碍事"的场景下不必全库扫荡）。
    单条失败不中断其余：一条关不掉是那条的数据问题，把可关的留在原地更糟。

    Job 聚合态回写是必需的收尾：残迹 Task 常常是 Job 里最后一条未闭环的 Task，
    闭环后该 Job 全部 Task 都已到终态，而 ``Job.status`` 仍停在 ``RUNNING``
    （当年没有执行到汇总那一步）。不回写，『任务列表』里就永远挂着一条"在跑"的僵尸 Job。
    """
    pending = (
        list(orphans) if orphans is not None else find_orphans(repo, stale_minutes=stale_minutes)
    )
    if job_id:
        pending = [item for item in pending if item.job_id == job_id]

    results: list[CloseResult] = []
    touched_jobs: set[str] = set()
    for orphan in pending:
        # 同样按真主键 ``(job_id, device_id)`` 取行，不用 ``get_task(job_id, task_id)``。
        task = repo.get_task_by_device(orphan.job_id, orphan.device_id)
        if task is None:
            results.append(
                CloseResult(
                    orphan=orphan,
                    ok=False,
                    from_state=orphan.state,
                    to_state=None,
                    message="库里已查不到该 Task（可能已被其他入口闭环）",
                )
            )
            continue
        if task.state in TERMINAL_TASK_STATES:
            touched_jobs.add(orphan.job_id)
            results.append(
                CloseResult(
                    orphan=orphan,
                    ok=True,
                    from_state=task.state,
                    to_state=task.state,
                    message=f"已在终态 {task.state.value}，未做改动",
                )
            )
            continue
        try:
            closed = converge(state, task, note=note)
        except FwManagerError as exc:
            results.append(
                CloseResult(
                    orphan=orphan,
                    ok=False,
                    from_state=task.state,
                    to_state=None,
                    message=str(exc),
                )
            )
            continue
        touched_jobs.add(orphan.job_id)
        results.append(
            CloseResult(
                orphan=orphan,
                ok=True,
                from_state=task.state,
                to_state=closed.state,
                message=closed.error_message or note,
            )
        )

    return OrphanCloseReport(
        results=tuple(results), job_status_updates=_sync_jobs(repo, settings, touched_jobs)
    )


def _sync_jobs(repo: Repository, settings: Settings, job_ids: set[str]) -> tuple[str, ...]:
    """对全部 Task 已终态的 Job 回写聚合态；仍带**执行器**口径，不自己发明规则。"""
    from ..job.job_manager import JobManager

    manager = JobManager(repo=repo, settings=settings)
    updates: list[str] = []
    for job_id in sorted(job_ids):
        job = repo.get_job(job_id)
        if job is None:
            continue
        tasks = repo.tasks_of_job(job_id)
        if not tasks or any(task.final_state is None for task in tasks):
            continue  # 还有未闭环的 Task：聚合态轮不到现在下结论
        resolved = manager.aggregate_status(job, tasks)
        if resolved is job.status:
            continue
        repo.save_job(job.model_copy(update={"status": resolved}))
        updates.append(f"{job_id}：{job.status.value} → {resolved.value}")
    return tuple(updates)
