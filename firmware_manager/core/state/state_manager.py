"""``StateManager`` —— Job / Task 状态与事件持久化（PRD §15.2 / §23）。

* 每次状态转移写一条 :class:`TaskEvent`（``seq`` 单调递增，``(task_id, seq)`` 唯一）；
* 关键事件点必须落库：``UPGRADE_STARTED`` / ``UPGRADE_COMMAND_SENT`` / ``UPGRADE_FINISHED`` /
  ``ROLLBACK_STARTED`` / ``ROLLBACK_FINISHED``；
* 时间戳一律主控 UTC；
* 多主机并行写依赖 SQLite WAL + ``busy_timeout`` + 每线程独立连接 + 批量提交（§23）；
* **不依赖内存状态**：崩溃后一切判定以库中持久态 + 重新 Discovery 的真实硬件状态为准（约束 10）。
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable
from datetime import datetime, timezone
from typing import TYPE_CHECKING

from ...config import Settings
from ...constants import FINAL_STATE_REPORT_CATEGORY, FinalState, TaskFsmState
from ...core.executor.fsm import TERMINAL_TASK_STATES, assert_transition, may_enter_rollback
from ...core.models.task import UpgradeTask
from ...core.models.task_event import TaskEvent, TaskEventName
from ...errors import FwManagerError
from .progress import ProgressWriter

if TYPE_CHECKING:
    from ...database.repository import Repository
    from ...paths import Layout

__all__ = ["StateManager"]


class StateManager:
    """状态与事件的唯一写入口。所有推进都经 FSM 校验，禁止绕过。"""

    def __init__(
        self,
        *,
        repo: Repository,
        settings: Settings,
        layout: Layout | None = None,
        on_transition: Callable[[UpgradeTask], None] | None = None,
    ) -> None:
        self._repo = repo
        self._settings = settings
        #: 主控产物布局。给了就**每次推进后**原子写一份设备级快照
        #: （``logs/<job>/<host>/<device>/progress.json``），GUI 据此在整批执行期间
        #: 看到每台设备的实时状态 —— 不必去读正在被高频写入的 SQLite（§23）。
        #: 不给（纯逻辑单测 / CLI 的极简装配）时与从前完全一致。
        self._layout = layout
        #: 状态推进的旁路观察点（GUI 的实时事件流）。
        self._on_transition = on_transition
        #: 非 Terminal 态快照的**上次写入时刻**（``_publish_snapshot`` 的合频依据）。
        #: ``StateManager`` 每台设备新建一个 → 键只需 task_id；终态写入即清掉。
        self._last_snapshot_publish: dict[str, float] = {}
        #: 远端命令记录的接收点（GUI 注入；``None`` = 不收集）。
        #: 由 Adapter 通过 :meth:`on_remote_command` 调用 —— 它与状态观察点共用
        #: 同一条链路，保证命令输出与"任务走到哪一步"能对齐到同一条时间线。
        self.remote_recorder: Callable[[object], None] | None = None

    @property
    def repo(self) -> Repository:
        """只读入口：供保留策略、报告等**旁路消费者**列举 Job/Task。

        状态推进仍必须走本类的方法（FSM 校验在写路径上）；暴露 repo 仅为避免
        让 RetentionPolicy 之类的组件自己去拼一个 Repository，或去戳私有属性。
        """
        return self._repo

    def known_job_ids(self, *, limit: int = 1000) -> list[str]:
        """库内已知 Job ID（按创建时间倒序）—— 保留策略的遍历起点。"""
        return self._repo.existing_job_ids(limit=limit)

    # ==================================================================
    # 事件
    # ==================================================================
    def append_event(self, event: TaskEvent) -> int:
        """写入事件并返回其 ``seq``（``(task_id, seq)`` 冲突即报错，不静默覆盖）。"""
        return self._repo.append_event(event)

    def flush_events(self, events: list[TaskEvent]) -> list[int]:
        """批量提交（降低锁竞争，§23）。"""
        return self._repo.append_events(events)

    def next_seq(self, task_id: str) -> int:
        """下一个可用 ``seq``（Task 内单调递增，§23）。

        委托给 :meth:`Repository.next_seq`：水位缓存下沉到共享 Repository（全部
        TaskRunner 共用同一实例），同链的取号与回灌在同一处收口，跨线程一致。
        """
        return self._repo.next_seq(task_id)

    def build_event(
        self,
        task: UpgradeTask,
        *,
        name: TaskEventName,
        message: str = "",
        error_code=None,
        command: str | None = None,
        return_code: int | None = None,
        stdout: str | None = None,
        stderr: str | None = None,
        stage=None,
    ) -> TaskEvent:
        """按 Task 当前态组装事件（``seq`` 自动分配；文本已由调用方经脱敏出口处理）。"""
        return TaskEvent(
            task_id=task.task_id,
            job_id=task.job_id,
            host_id=task.host_id,
            device_id=task.device_id,
            seq=self.next_seq(task.task_id),
            name=name,
            state=task.state,
            stage=stage,
            timestamp=datetime.now(timezone.utc),
            attempt=task.upgrade_attempt,
            rollback_attempt=task.rollback_attempt,
            flash_boundary_crossed=task.flash_boundary_crossed,
            error_code=error_code,
            message=message,
            command=command,
            return_code=return_code,
            stdout=stdout,
            stderr=stderr,
        )

    # ==================================================================
    # 状态推进
    # ==================================================================
    def transition(
        self,
        task: UpgradeTask,
        *,
        to_state: TaskFsmState | str,
        event_name: TaskEventName,
        message: str = "",
        error_code=None,
        persist: bool = True,
    ) -> UpgradeTask:
        """经 FSM 校验后推进状态并落事件；返回**新** Task（模型不可变）。"""
        target = TaskFsmState(to_state)
        source = task.state
        assert_transition(source, target)

        updates: dict[str, object] = {"state": target}
        # 跨过 FLASH_BOUNDARY 与进入 UPGRADING 都意味着"flash 已下发"（约束 5 的分界）
        if target is TaskFsmState.UPGRADING or target is TaskFsmState.FLASH_BOUNDARY:
            updates["flash_boundary_crossed"] = True
        if target is TaskFsmState.UPGRADING:
            updates["upgrade_attempt"] = task.upgrade_attempt + 1
        if target is TaskFsmState.REBOOTING and task.started_at is None:
            updates["started_at"] = datetime.now(timezone.utc)
        if target in TERMINAL_TASK_STATES:
            updates["finished_at"] = datetime.now(timezone.utc)
            if error_code is not None:
                updates["error_code"] = error_code
            # 终态原因不再只挂在错误码上：dry-run 的 ``BLOCKED`` 没有错误码，
            # 但"为何停在这里"恰恰是使用方要查的信息（报告/日志的原因字段）。
            if message:
                updates["error_message"] = message
        elif error_code is not None:
            # **非终态的失败归因也必须随 Task 落库**（2026-09-26 修复）。
            #
            # ``UPGRADE_FAILED`` 是转移表里**唯一**带错误码的非终态：它之后还要经
            # :meth:`TaskRunner._settle_upgrade_failure` 二次分流（回滚 / 直接 ``FAILED``）。
            # 错误码若只进事件、不进 Task，那个分流口就只能拿到 ``None``，并用兜底值
            # ``VERIFY_VERSION_MISMATCH`` 顶替真因 —— 现场症状是"报告 / GUI / summary.csv 上
            # 所有 flash 后失败的原因都是版本校验不符"，而真因（如 ``CONTROLLER_INDEX_DRIFT``）
            # 只藏在 ``task_events`` 里，排障得下钻事件表才看得见。
            #
            # 错误码是排障入口，不能被"更贴切"的兜底值替换。只加 ``error_code`` 存在时的
            # 分支，是因为 ``message`` 在每次普通状态推进（"开始连接主机"等）都会传，
            # 无条件写入会把正常进度文案污染成 ``error_message``。
            updates["error_code"] = error_code
            if message:
                updates["error_message"] = message

        advanced = task.model_copy(update=updates)
        if target in TERMINAL_TASK_STATES:
            advanced = self._derive_final_state(advanced)

        if persist:
            # Task 行与事件必须**同一次事务**落库（缺陷 1）：分两次 commit 时，
            # 两次之间崩溃会留下"状态前进了、事件却缺失"的半条记录，而 §15.1 的
            # 崩溃恢复判据以事件为锚，据半条记录会得出错误结论。
            self._repo.save_task_with_event(
                advanced,
                self.build_event(
                    advanced,
                    name=event_name,
                    message=message,
                    error_code=error_code,
                ),
            )
            self._publish(advanced)
        return advanced

    def _publish(self, task: UpgradeTask) -> None:
        """落一份可观测性快照 + 通知观察点（都**不得**影响状态推进）。

        两件事都是"执行期可视化"的旁路：
        * 快照（``progress.json``）让 GUI 不必读正在被高频写的 SQLite（§23）；
        * 观察点让『任务执行』页能实时显示每一步，而不是等整批跑完。
          它拿到的说明文案由 GUI 从状态名推导 —— 展示层不该反过来要求
          Core 为界面准备措辞。
        """
        if self._layout is not None:
            self._publish_snapshot(task)
        if self._on_transition is None:
            return
        with contextlib.suppress(Exception):  # 观察点坏掉不得中断执行
            self._on_transition(task)

    #: 非终态快照的最小写入间隔（秒）：一次刷写里一台设备要推进几十步，每步
    #: 都原子写 + fsync 在 Windows 上是显著开销；快照是**可观测性产物**
    #: （``record_task`` 失败不上抛），不是恢复锚点，500ms 合批零信息损失。
    _SNAPSHOT_MIN_INTERVAL: float = 0.5

    def _publish_snapshot(self, task: UpgradeTask) -> None:
        """按需写设备级快照：终态**必写**，非终态按 :data:`_SNAPSHOT_MIN_INTERVAL` 合频。"""
        if task.state in TERMINAL_TASK_STATES:
            ProgressWriter(self._layout).record_task(task)
            self._last_snapshot_publish.pop(task.task_id, None)
            return
        import time as _time

        now = _time.monotonic()
        last = self._last_snapshot_publish.get(task.task_id)
        if last is not None and (now - last) < self._SNAPSHOT_MIN_INTERVAL:
            return  # 半秒内已写过：这个中间态不必再 fsync 一遍（可重建的产物）。
        ProgressWriter(self._layout).record_task(task)
        self._last_snapshot_publish[task.task_id] = now

    def mark_final_state(self, task: UpgradeTask) -> UpgradeTask:
        """按 §13.3 映射表落 ``final_state``（互斥且必居其一）。"""
        if task.state not in TERMINAL_TASK_STATES:
            msg = f"{task.task_id}: 状态 {task.state.value} 非终态，不得落 final_state（§13.3）"
            raise FwManagerError(msg)
        resolved = self._derive_final_state(task)
        # 同 :meth:`transition`：final_state 与锚定它的事件只能一次事务写入（缺陷 1）。
        self._repo.save_task_with_event(
            resolved,
            self.build_event(
                resolved,
                name=TaskEventName.FINAL_STATE_SET,
                message=f"最终状态 {resolved.final_state.value if resolved.final_state else 'UNSET'}",
                error_code=resolved.error_code,
            ),
        )
        return resolved

    def save_progress(self, task: UpgradeTask, *, persist: bool = True) -> UpgradeTask:
        """仅持久化当前态（不产生状态转移事件），用于尝试次数 / 回滚元数据更新。"""
        if persist:
            self._repo.save_task(task)
            self._publish(task)
        return task

    # ==================================================================
    # 远端命令记录（"这台机器上执行了什么、回了什么"）
    # ==================================================================
    def on_remote_command(self, record: object) -> None:
        """远端命令记录的挂载点（见 :class:`~firmware_manager.adapters.base.AdapterContext` 的说明）。

        转发给 :attr:`remote_recorder`（由 GUI 注入）。**不在此落盘** ——
        设备级 ``*.log`` 由 :class:`~firmware_manager.logstore.log_manager.LogManager`
        按 §19.1 版式写，两处都写会让同一段输出在日志里出现两遍。

        刻意与状态推进共用一条链路：命令输出与"任务走到了哪一步"必须能在同一条
        时间线上看 —— 分开两条链路时，"报了错但不知道当时在跑哪一步"无法避免。
        """
        callback = getattr(self, "remote_recorder", None)
        if callback is None:
            return
        with contextlib.suppress(Exception):  # 观察点坏掉不得中断执行
            callback(record)

    def _derive_final_state(self, task: UpgradeTask) -> UpgradeTask:
        """``TaskFsmState`` → ``FinalState``（§13.3 映射，反向由 :class:`FINAL_STATE_REPORT_CATEGORY` 保证守恒）。"""
        mapping = {
            TaskFsmState.SUCCESS: FinalState.SUCCESS,
            TaskFsmState.ROLLBACK_SUCCESS: FinalState.ROLLBACK_SUCCESS,
            TaskFsmState.ROLLBACK_FAILED: FinalState.ROLLBACK_FAILED,
            TaskFsmState.FAILED: FinalState.FAILED,
            TaskFsmState.FAILED_CONNECT: FinalState.BLOCKED,
            TaskFsmState.FAILED_DISCOVERY: FinalState.ABORTED,
            TaskFsmState.ABORTED: FinalState.ABORTED,
            TaskFsmState.BLOCKED: FinalState.BLOCKED,
            TaskFsmState.NO_MATCH: FinalState.NO_MATCH,
            TaskFsmState.UNSUPPORTED: FinalState.UNSUPPORTED,
            TaskFsmState.STALE_PLAN: FinalState.STALE_PLAN,
            TaskFsmState.DEVICE_LOST: FinalState.DEVICE_LOST,
            TaskFsmState.HOST_UNREACHABLE: FinalState.HOST_UNREACHABLE,
        }
        final_state = mapping.get(task.state)
        if final_state is None:
            # CANCELLED：未下发 flash 的取消 → SKIPPED（不计入成功/失败）
            if task.state is TaskFsmState.CANCELLED:
                final_state = FinalState.SKIPPED
            else:
                msg = f"{task.task_id}: 状态 {task.state.value} 无对应 FinalState 映射（§13.3）"
                raise FwManagerError(msg)
        if final_state not in FINAL_STATE_REPORT_CATEGORY:  # pragma: no cover - 防御
            msg = f"{task.task_id}: FinalState {final_state.value} 未在守恒映射表中登记"
            raise FwManagerError(msg)
        return task.model_copy(update={"final_state": final_state})

    # ==================================================================
    # 查询
    # ==================================================================
    def open_tasks(self, job_id: str) -> list[UpgradeTask]:
        """未闭环 Task（供崩溃恢复与保留豁免判定）。"""
        return [task for task in self._repo.tasks_of_job(job_id) if task.final_state is None]

    def command_sent_but_unfinished(self, job_id: str) -> list[UpgradeTask]:
        """``UPGRADE_COMMAND_SENT`` 且未 ``UPGRADE_FINISHED`` 的 Task —— "命令已发未回"集合。"""
        result: list[UpgradeTask] = []
        for task in self._repo.tasks_of_job(job_id):
            if task.final_state is not None:
                continue
            events = self._repo.events_of(task.task_id)
            names = [event.name for event in events]
            if (
                TaskEventName.UPGRADE_COMMAND_SENT in names
                and TaskEventName.UPGRADE_FINISHED not in names
            ):
                result.append(task)
        return result

    def job_is_closed(self, job_id: str) -> bool:
        """Job 内是否**不存在**需人工介入的 Task —— 保留清理豁免的判定入口（§12 R33）。

        判据**委托** :func:`~firmware_manager.core.state.progress.needs_manual_intervention`，
        不再自建状态/错误码集合（2026-10-03 修复）。

        旧实现的两个洞：

        * 自建集合不含 ``FAILED`` → 一台"越过刷写边界后失败、实际固件版本未知"的设备
          会让 Job 被判为**已闭环**，于是它的日志 / 报告 / 备份路径在超过保留期后
          被清理掉，排障证据随之消失 —— 而这恰恰是最需要留着证据的一类；
        * 集合里写的是 ``ErrorCode`` 的字面值，与 ``constants`` 里那份**平行维护**，
          任一边增删都会静默漂开。

        未闭环（``final_state is None``）一律返回 ``False``：崩溃恢复期还没有结论，
        此时清理产物等于把正在进行的 Job 半途定性掉。
        """
        from .progress import needs_manual_intervention

        for task in self._repo.tasks_of_job(job_id):
            if task.final_state is None:
                return False
            if needs_manual_intervention(final_state=task.final_state, error_code=task.error_code):
                return False
        return True

    def rollback_allowed(self, task: UpgradeTask) -> bool:
        """委托 FSM 的**唯一**回滚许可判定（约束 5）。"""
        return may_enter_rollback(task.state, flash_boundary_crossed=task.flash_boundary_crossed)

    def terminal_states(self) -> frozenset[TaskFsmState]:
        return TERMINAL_TASK_STATES
