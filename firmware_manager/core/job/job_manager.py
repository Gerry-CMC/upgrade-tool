"""``JobManager`` —— Job 创建、聚合态派生、取消（PRD §13.1）。

* **Job ID 唯一性（R46）**：``JOB-<UTCyyyymmddTHHMMSS>-<主控主机名短>-<seq>``，
  含主控标识与时分秒并在 SQLite 建 UNIQUE 约束；冲突时序号自动进位而非覆盖；
* **多主控前提**：SQLite 是主控本地文件，两台主控互不可见对方 Job。平台**不承诺跨主控的
  Job 级互斥**，改由**目标机侧设备锁**兜底（§16.1）；``created_by`` / ``controller_host``
  用于事后定位"谁刷的"；
* ``Job.status`` 是**聚合态**，由 Task 结果汇总派生，与 Task 级状态机分离存储与计算；
* ``CANCELLED`` 仅在 **Task 边界**生效：固件刷写进行中无法安全中止，
  进行中的升级必须完成或走回滚链路，禁止中途 kill 命令导致设备处于未知中间态。
"""

from __future__ import annotations

from datetime import datetime, timezone
from getpass import getuser
from socket import gethostname
from typing import Final

from ...config import Settings
from ...constants import JobStatus, TaskFsmState
from ...core.executor.fsm import can_transition
from ...core.models.job import ForceOverride, UpgradeJob
from ...core.models.task import UpgradeTask
from ...database.repository import Repository
from ...errors import FwManagerError
from ...identity import build_job_id, next_job_seq, short_controller_host

__all__ = ["JobManager"]

#: Task 级终态（无出边）—— Job 聚合判定只看这些状态，非终态一律视为"进行中"。
_TERMINAL_TASK_STATES: Final[frozenset[TaskFsmState]] = frozenset(
    {
        TaskFsmState.SUCCESS,
        TaskFsmState.ROLLBACK_SUCCESS,
        TaskFsmState.FAILED,
        TaskFsmState.ROLLBACK_FAILED,
        TaskFsmState.ABORTED,
        TaskFsmState.BLOCKED,
        TaskFsmState.NO_MATCH,
        TaskFsmState.UNSUPPORTED,
        TaskFsmState.STALE_PLAN,
        TaskFsmState.FAILED_CONNECT,
        TaskFsmState.FAILED_DISCOVERY,
        TaskFsmState.DEVICE_LOST,
        TaskFsmState.HOST_UNREACHABLE,
        TaskFsmState.CANCELLED,
    }
)

#: 属于"回滚链路正在跑"的 Task 状态：聚合态须体现为 ROLLBACK_IN_PROGRESS，
#: 而不是含混的 RUNNING —— 运维看到回滚在跑与看到升级在跑，处置动作完全不同。
_ROLLBACK_ACTIVE_STATES: Final[frozenset[TaskFsmState]] = frozenset(
    {
        TaskFsmState.ROLLBACK_DECISION,
        TaskFsmState.ROLLBACK_PRECHECK,
        TaskFsmState.ROLLBACK_UPLOADING,
        TaskFsmState.ROLLBACK_EXECUTING,
        TaskFsmState.ROLLBACK_VERIFYING,
    }
)

#: 回滚链路终态（成功/失败）—— 用于"必须回滚但已有 Task 回滚失败"的降级判定。
_ROLLBACK_TERMINAL_STATES: Final[frozenset[TaskFsmState]] = frozenset(
    {TaskFsmState.ROLLBACK_SUCCESS, TaskFsmState.ROLLBACK_FAILED}
)

#: 全部设备都成功时才算成功的终态集合（CANCELLED 不算成功也不算失败）。
_SUCCESS_TERMINAL_STATES: Final[frozenset[TaskFsmState]] = frozenset({TaskFsmState.SUCCESS})

#: "确实坏了"的终态 —— 判定是否还能说 PARTIAL_SUCCESS / CANCELLED 时必须排除它们。
#: 注意：``BLOCKED`` / ``ABORTED`` / ``NO_MATCH`` / ``UNSUPPORTED`` / ``SKIPPED`` /
#: ``STALE_PLAN`` 是**计划准入阶段**的未执行终态（设备未被写操作触碰），属于"没升"
#: 而非"升坏"，故不计入硬失败；它们的数量差异已由 FINAL_STATE_REPORT_CATEGORY
#: 在报告层逐一区分（§20 守恒），聚合态无需再替报告做细分。
_HARD_FAILURE_STATES: Final[frozenset[TaskFsmState]] = frozenset(
    {
        TaskFsmState.FAILED,
        TaskFsmState.FAILED_CONNECT,
        TaskFsmState.FAILED_DISCOVERY,
        TaskFsmState.DEVICE_LOST,
        TaskFsmState.HOST_UNREACHABLE,
        TaskFsmState.ROLLBACK_FAILED,
    }
)


def _has_hard_failure(tasks: list[UpgradeTask]) -> bool:
    """是否存在"设备可能已被写坏"的终态 Task。"""
    return any(task.state in _HARD_FAILURE_STATES for task in tasks)


class JobManager:
    def __init__(self, *, repo: Repository, settings: Settings) -> None:
        self._repo = repo
        self._settings = settings

    def create(
        self,
        *,
        name: str,
        host_ids: tuple[str, ...],
        plan_file: str | None = None,
        plan_snapshot_hash: str | None = None,
        plan_repo_hash: str | None = None,
        dry_run: bool = False,
        controller_host: str | None = None,
        created_at: datetime | None = None,
        host_reboot_after: bool = False,
    ) -> UpgradeJob:
        """生成唯一 Job ID 并落库（同秒冲突自动进位，§13.1）。"""
        when = created_at or datetime.now(timezone.utc)
        if when.tzinfo is None:
            when = when.replace(tzinfo=timezone.utc)

        host_label = controller_host or gethostname()
        # 先做形态校验：非法主控名若留到 build_job_id 才报错，错误信息会指向
        # "job_id 不合法"这一表象，掩盖真正的根因（主机名不可用）。
        short_controller_host(host_label)

        # 进位依据取库内已存在的 Job ID：同秒第二个 Job 拿不到 JOB-...-001，
        # 而是自动进位到 002，**不覆盖**既有记录（§13.1 R46）。
        existing = self._repo.existing_job_ids()
        job_id = self.next_job_id(host_label, existing=existing, when=when)

        job = UpgradeJob(
            job_id=job_id,
            name=name,
            created_at=when,
            created_by=self.default_operator(),
            controller_host=host_label,
            status=JobStatus.PENDING,
            host_ids=host_ids,
            concurrency=self._settings.execution.max_hosts,
            dry_run=dry_run,
            plan_file=plan_file,
            plan_snapshot_hash=plan_snapshot_hash,
            plan_repo_hash=plan_repo_hash,
            max_rollback_attempts=self._settings.execution.max_rollback_attempts,
            host_reboot_after=bool(host_reboot_after),
        )
        self._repo.save_job(job)
        return job

    def aggregate_status(self, job: UpgradeJob, tasks: list[UpgradeTask]) -> JobStatus:
        """由 Task 最终状态派生 Job 聚合态（不与 Task FSM 混用）。"""
        if not tasks:
            # 尚未生成任何 Task：仍是初始态，不得凭空判为 SUCCESS。
            return JobStatus.PENDING if job.status is JobStatus.PENDING else JobStatus.RUNNING

        mine = [task for task in tasks if task.job_id == job.job_id]
        if not mine:
            msg = f"传入的 Task 均不属于 {job.job_id}：聚合态派生不得跨 Job 汇总（§13.1）"
            raise FwManagerError(msg)

        pending_or_running = [t for t in mine if t.state not in _TERMINAL_TASK_STATES]
        finished = [t for t in mine if t.state in _TERMINAL_TASK_STATES]

        # 1) 有 Task 仍在回滚链路中 —— 优先级最高：这是最需要人立刻看到的态。
        if any(t.state in _ROLLBACK_ACTIVE_STATES for t in pending_or_running):
            return JobStatus.ROLLBACK_IN_PROGRESS

        # 2) 还有 Task 没跑完。
        if pending_or_running:
            # 已经出现回滚终态却还有 Task 在跑：回滚链路已启动，保持可见性。
            if any(t.state in _ROLLBACK_TERMINAL_STATES for t in finished):
                return JobStatus.ROLLBACK_IN_PROGRESS
            # 全部未开工（含被 request_cancel 标记但尚未执行）→ 仍是 PENDING。
            if all(t.state is TaskFsmState.PENDING for t in pending_or_running):
                return JobStatus.PENDING
            return JobStatus.RUNNING

        # 3) 全部 Task 已终态 —— 开始判定终局聚合态。
        cancelled = [t for t in finished if t.state is TaskFsmState.CANCELLED]
        effective = [t for t in finished if t.state is not TaskFsmState.CANCELLED]

        if not effective:
            # 整批都是被边界取消的 Task：CANCELLED 是仅有的忠实描述。
            return JobStatus.CANCELLED

        rollback_success = [t for t in effective if t.state is TaskFsmState.ROLLBACK_SUCCESS]
        rollback_failed = [t for t in effective if t.state is TaskFsmState.ROLLBACK_FAILED]
        succeeded = [t for t in effective if t.state in _SUCCESS_TERMINAL_STATES]

        # 4) 任何设备回滚失败 = 设备可能停在未知状态，必须压倒一切（§29 待人工处置）。
        if rollback_failed:
            return JobStatus.ROLLBACK_FAILED

        all_success = len(succeeded) == len(effective) and not rollback_success

        # 5) 计划内本该升级的设备全部走完回滚并成功，且没有别的失败：
        #    这是"整批退回原版"的明确终局，比含混的 FAILED 更有信息量。
        if rollback_success and not _has_hard_failure(effective):
            if len(rollback_success) == len(effective):
                return JobStatus.ROLLBACK_COMPLETED
            return JobStatus.PARTIAL_SUCCESS

        if all_success:
            return JobStatus.SUCCESS

        # 明确要求取消、且未被取消的 Task 全数成功 → 就报 CANCELLED，
        # 避免"人工取消"被计入失败而污染失败率口径。
        if cancelled and not _has_hard_failure(effective):
            return JobStatus.CANCELLED

        if succeeded:
            return JobStatus.PARTIAL_SUCCESS

        return JobStatus.FAILED

    def record_force_override(self, job: UpgradeJob, override: ForceOverride) -> UpgradeJob:
        """``--force --reason`` 留痕（约束 7：只可能来自软阻断，模型层已拒绝硬阻断码）。"""
        if not override.reason.strip():
            msg = "force 覆盖必须携带非空 --reason：空泛理由无法审计（§17.1）"
            raise FwManagerError(msg)
        if override.operator != self.default_operator() and not override.operator.strip():
            msg = "force 覆盖必须留痕 operator（OS 账号 + 主控主机名）"
            raise FwManagerError(msg)

        existing = [item for item in job.force_overrides if item.device_id != override.device_id]
        updated = job.model_copy(update={"force_overrides": (*existing, override)})
        self._repo.save_job(updated)
        return updated

    def request_cancel(self, job: UpgradeJob) -> list[UpgradeTask]:
        """标记取消请求；只在实际取消的 Task 上生效，进行中的 flash 不受影响。"""
        tasks = self._repo.tasks_of_job(job.job_id)
        # 进行中的 flash（已越过 FLASH_BOUNDARY）不在可取消集合内：kill 命令会让设备
        # 停在未知中间态，必须让它跑完或走回滚链路（§13.1 CANCELLED 语义）。
        return [task for task in tasks if can_transition(task.state, TaskFsmState.CANCELLED)]

    def list_jobs(self, *, limit: int = 50) -> list[UpgradeJob]:
        if limit <= 0:
            msg = f"limit 必须为正数：{limit!r}"
            raise ValueError(msg)
        return self._repo.list_jobs(limit=limit)

    @staticmethod
    def default_operator() -> str:
        """``<OS 账号>@<主控主机名>`` —— 审计字段统一形态。"""
        return f"{getuser()}@{gethostname()}"

    @staticmethod
    def next_job_id(controller_host: str, *, existing: list[str], when: datetime) -> str:
        """含主控标识的 Job ID 生成（冲突进位）。"""
        return build_job_id(
            controller_host,
            created_at=when,
            seq=next_job_seq(existing, controller_host=controller_host, created_at=when),
        )
