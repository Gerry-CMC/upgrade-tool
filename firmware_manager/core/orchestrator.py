"""执行编排 —— Job 级"发现 → 计划 → 执行 → 报告"的中立实现。

**为什么需要这一层**（§6：GUI / CLI 共用同一个 Firmware Core）：

CLI 的 ``upgrade`` 与 Windows GUI 的"执行升级"按钮要做的是**同一件事**，
差别只在"确认弹窗长什么样"与"进度往哪里显示"。如果把这套编排写进 CLI 命令体，
GUI 就必须照抄一遍 —— 两份实现必然漂移，而漂移的那一份会以"GUI 刷了 CLI 不刷的卡"
这种最危险的形式暴露。

因此本模块承接三件事，其余一概不管：

1. **装配**（:func:`prepare_job`）：从计划文件 + 清单 + 仓库，产出可执行的 Job 与 Task；
2. **推进**（:class:`JobOrchestrator.run`）：按主机独立流水驱动 :class:`TaskRunner`
   （§3.1 改造：主机内串行/组内并发不变，批间硬屏障取消）；
3. **收尾**（:func:`finalize_job`）：聚合态、``force`` 留痕、守恒校验、报告产出。

**不做的事**：不解析命令行、不 ``click.echo``、不 ``SystemExit``、不弹确认框。
"要不要继续"是调用方的决策 —— CLI 用 ``click.confirm``，GUI 用对话框，
本模块只提供 :class:`ExecutionOutcome` 让它们各自判断。
"""

from __future__ import annotations

import contextlib
import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Final

from ..constants import ErrorCode, JobStatus, TaskFsmState
from .executor.upload_cache import UploadCache
from .models.job import ForceOverride, UpgradeJob
from .models.task import UpgradeTask
from .models.task_event import TaskEventName

__all__ = [
    "ExecutionOutcome",
    "JobOrchestrator",
    "OrchestrationPlan",
    "finalize_job",
    "prepare_job",
]


#: 聚合态里代表"有设备需要人工介入"的取值。
#:
#: **已停用（2026-10-03）**：它只认 ``JobStatus.ROLLBACK_FAILED``，而回滚链路自
#: 2026-09-29 停用后该聚合态**恒不可达** —— 留着它等于让"是否需要人工介入"永远
#: 由另一半判据（``Reporter.critical_items``）决定，而那半边当时还漏掉 ``FAILED``。
#: 现在判定统一走 :func:`~firmware_manager.core.state.progress.needs_manual_intervention`
#: （见 :attr:`JobOrchestrator.needs_manual`），按"停用不删"约定保留常量定义备查。
# MANUAL_STATUSES = frozenset({JobStatus.ROLLBACK_FAILED})


#: 主机级重启的**并发上限**（不是串行度）。
#:
#: 重启以"等"为主（下发 → 等回环 → 重连 → 逐卡校验），线程本身很轻，且下发节奏
#: 天然被刷写阶段的 ``execution.max_hosts`` 卡住 —— 所以正常情况下同时重启的主机数
#: 就是"刚刷完的那几台"。设这个上限只为防极端规模（几百台）把主控的线程与 SSH
#: 会话压垮：**≤ 64 台时等于完全并行**（互不等待），更多时也只是排到队尾，
#: 而不是"一台接一台地等前一台重启完"。
_MAX_CONCURRENT_HOST_REBOOTS: Final[int] = 64


@dataclass(frozen=True, slots=True)
class OrchestrationPlan:
    """一次执行的全部输入（装配结果，不再回头读参数）。"""

    document: Any
    job: UpgradeJob
    tasks: list[UpgradeTask]
    host_map: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class ExecutionOutcome:
    """一次执行的完整结果（执行结果 + 聚合态 + 报告产物）。"""

    job: UpgradeJob
    results: list[UpgradeTask]
    conservation: Any
    reports: tuple[Path, ...] = ()
    warnings: tuple[str, ...] = ()
    forced_overrides: int = 0

    @property
    def status(self) -> JobStatus:
        return self.job.status

    @property
    def needs_manual(self) -> bool:
        """是否存在需人工介入项（§20 / §29）—— **唯一判据**见 ``needs_manual_intervention``。

        2026-10-03 修复：此前是
        ``self.job.status in MANUAL_STATUSES or bool(Reporter.critical_items(...))``，
        而 ``MANUAL_STATUSES`` 只认回滚失败态（已恒不可达）、``critical_items`` 当时
        又漏掉 ``FAILED`` —— 两个半边都够不着"设备已被写过、版本未知"这一最危险的情形，
        于是 GUI 执行结束时**不提示**需要人工介入，而 Dashboard 卡片却显示有。
        现在改为逐台委托统一判据，与报告 / 进度快照 / 保留策略逐条一致。
        """
        from .state.progress import needs_manual_intervention

        return any(
            needs_manual_intervention(final_state=task.final_state, error_code=task.error_code)
            for task in self.results
        )

    @property
    def failed(self) -> list[UpgradeTask]:
        return [task for task in self.results if task.final_state is not None and task.error_code]


def prepare_job(
    ctx,
    *,
    document,
    hosts: list,
    devices: list,
    operator: str,
    name: str,
    plan_file: str | None = None,
    dry_run: bool = False,
    force_codes: frozenset[ErrorCode] = frozenset(),
    force_reason: str | None = None,
    post_context: Callable[[UpgradeJob], None] | None = None,
    host_reboot_after: bool | None = None,
) -> OrchestrationPlan:
    """计划 + 主机 + 设备 → 落库的 Job 与 Task（唯一装配入口）。

    顺序不可颠倒：``upgrade_tasks`` 的主键是 ``(job_id, device_id)``，
    Job 不先落库则外键不成立，Task 会被静默丢弃（SQLite 默认不强制外键，
    所以这里错序不会报错，只会让报告少行 —— 更难查）。

    ``post_context`` 是 Job 落库后的回调（CLI 用它挂计划文件副本），
    放在此处是为了**保证"Job 已存在"这一前提**，而不是让调用方自己记得顺序。

    ``host_reboot_after`` 只是操作员选择的**审计汇总**（落 ``job.host_reboot_after``）。
    **执行路径的唯一口径是计划条目上的 ``reboot_after_upgrade``**：
    ``build_tasks_from_plan`` 把它翻成每个 Task 的 ``reboot_required``，
    Task 据此在 flash 后挂到 ``REBOOT_PENDING``，再由
    :meth:`JobOrchestrator._reboot_hosts_after_upgrade` 逐主机统一重启。
    **执行期不再读 Manifest 的 ``reboot_required``** —— 那会让"选不重启"被静默推翻。

    ``force_codes`` / ``force_reason`` 是**执行前**的 ``--force`` 意图：
    这里就把它们落成 ``job.force_overrides``，因为 :class:`TaskRunner` 在执行期
    只从 ``job.force_overrides`` 读取（见 :meth:`TaskRunner._forced_codes`）。
    早先只有 :func:`finalize_job` 会写这个字段 —— 那是执行**之后**，于是
    ``--force`` 对预检毫无作用（软阻断照样拦），却仍把 Task 标成"已放行"。
    """
    from ..cli.builders import build_tasks_from_plan
    from .job.job_manager import JobManager

    manager = JobManager(repo=ctx.repo, settings=ctx.settings)
    job = manager.create(
        name=name,
        host_ids=tuple(host.id for host in hosts),
        plan_file=plan_file,
        plan_snapshot_hash=getattr(document, "snapshot_hash", None),
        plan_repo_hash=getattr(document, "firmware_repo_hash", None),
        dry_run=dry_run,
        host_reboot_after=bool(host_reboot_after),
    )
    _setup_job_logs(ctx, job, plan_file=plan_file)
    if post_context is not None:
        post_context(job)

    tasks = build_tasks_from_plan(
        ctx,
        job=job,
        document=document,
        devices=devices,
        operator=operator,
        force_reason=force_reason,
        force_operator=operator,
    )
    job = _record_force_intent(ctx, job=job, tasks=tasks, codes=force_codes, reason=force_reason)
    # 重新读回：``save_task`` 可能补写了派生字段，执行必须以库内为准。
    job = ctx.repo.get_job(job.job_id) or job
    host_map = {host.id: host for host in hosts}
    return OrchestrationPlan(document=document, job=job, tasks=tasks, host_map=host_map)


def _record_force_intent(
    ctx,
    *,
    job: UpgradeJob,
    tasks: list[UpgradeTask],
    codes: frozenset[ErrorCode],
    reason: str | None,
) -> UpgradeJob:
    """把 ``--force CODE`` 的**意图**落成 ``job.force_overrides``（执行前）。

    **必须在 Task 造好之后调用**：``ForceOverride`` 的键是 ``(device_id, error_code)``
    —— ``JobManager.record_force_override`` 按 ``device_id`` 去重，同一个设备的多个
    error_code 会互相顶掉。而 ``build_tasks_from_plan`` 才是填 ``device_id`` 的地方，
    所以这里逐 Task 登记，任何写死在"任务之前"的实现都会丢掉全部覆盖项。

    没有 Task（计划里没有待执行设备）时**不登记**：``device_id`` 是必填的目录键
    （§12 R25），没有设备就没有能挂载覆盖项的地方。

    **语义是"预先授权"，不是"实际命中"。** 因为必须在执行**前**登记（执行期只读
    ``job.force_overrides``），此时还不知道哪台设备真的会撞上被点名的软阻断，
    所以覆盖项按"计划内每台设备 × 每个放行码"生成，是一个**上界**。
    这是刻意的取舍：放行必须在预检**之前**就位，否则 ``--force`` 永远无效；
    代价是 ``force_overrides`` 会比"实际被放行的那几条"多 —— 报告里它表示
    "本次执行获准越过哪些软阻断"，而不是"哪几条真的触发了"。
    要精确到"实际触发"需要执行期回写，但那会让预检读到半份清单（更糟）。

    **硬阻断在这里就被拒**：``ForceOverride`` 的校验器只放行
    ``FORCEABLE_ERROR_CODES``（约束 7）。因此 ``--force FW_MISSING`` 会在装配期
    抛错，而不是像修复前那样被静默忽略 —— 静默忽略会让运维以为已经放行过。
    """
    if not codes or not reason:
        return job
    reason_text = reason.strip()
    for task in tasks:
        per_device = tuple(
            ForceOverride(
                device_id=task.device_id,
                host_id=task.host_id,
                error_code=code,
                reason=reason_text,
                operator=job.created_by,
                ts=datetime.now(timezone.utc),
            )
            for code in sorted(codes, key=lambda item: item.value)
        )
        job = _merge_force_overrides(ctx, job, per_device)
    return job


def _merge_force_overrides(
    ctx, job: UpgradeJob, overrides: tuple[ForceOverride, ...]
) -> UpgradeJob:
    """一次落齐同一设备的多条覆盖。

    为什么不用 :meth:`JobManager.record_force_override` 逐条写：它按 ``device_id``
    去重（``existing = [item for item in job.force_overrides if item.device_id != ...]``），
    于是 `--force A --force B` 作用在同一台设备上时，第二条会把第一条顶掉 ——
    放行清单静默少一项。
    """
    replaced = {override.device_id for override in overrides}
    kept = [item for item in job.force_overrides if item.device_id not in replaced]
    updated = job.model_copy(update={"force_overrides": (*kept, *overrides)})
    ctx.repo.save_job(updated)
    return updated


def _setup_job_logs(ctx, job: UpgradeJob, *, plan_file: str | None) -> None:
    """Job 落库后立即建 ``logs/<job_id>/``：``job.log`` + 计划副本（§19.1）。

    logstore 的写侧此前从未接入：界面与文档都承诺"日志与计划副本在
    logs/<JOB_ID>/"，实际目录永远为空，设备被阻断后现场无从排查。
    产物落盘失败不否决执行：刷了一半的机器不能因为审计副本没存上就回滚。
    """
    from ..logstore.log_manager import LogManager

    try:
        log_manager = LogManager(layout=ctx.layout, settings=ctx.settings)
        log_manager.setup_job_logging(job.job_id)
        if plan_file:
            log_manager.attach_plan_copy(job.job_id, Path(plan_file))
    except Exception:
        pass


class JobOrchestrator:
    """按 §16 语义推进一个 Job 的 Task（主机内串行、主机间并行、批内并发）。

    **执行形态（§3.1 改造）**：每台主机一条独立流水（见 :mod:`.pipeline`），
    轮次间的"批间硬屏障"取消；跨主机并发度仍以 ``max_hosts`` 限制同时
    活跃主机数。

    **可取消**：``should_stop`` 在每个任务组边界求值 —— 取消只发生在 Task 边界
    （§13.1）。进行中的 flash 永不打断：半刷的固件比"刷完再回滚"危险得多。
    """

    def __init__(
        self,
        ctx,
        *,
        plan: OrchestrationPlan,
        on_task_done: Callable[[UpgradeTask], None] | None = None,
        on_state_change: Callable[[UpgradeTask, str], None] | None = None,
        on_remote_command: Callable[[object], None] | None = None,
        should_stop: Callable[[], bool] | None = None,
    ) -> None:
        self._ctx = ctx
        self._plan = plan
        self._on_task_done = on_task_done
        self._on_state_change = on_state_change
        self._on_remote_command = on_remote_command
        self._should_stop = should_stop or (lambda: False)
        #: 每台主机一份"已上传固件"缓存：同主机多张同型号卡共用同一份镜像，
        #: 第二张卡据此远端复用而不是重传（见 ``TaskRunner._reuse_candidates`` 与
        #: ``DeviceAdapter._try_reuse_remote_firmware``）。**按主机分桶**：远端目录
        #: 在各台机器上，跨主机不能共享。
        #:
        #: 值用 :class:`UploadCache`（内部带锁）而不是裸 ``set``：
        #: ``max_devices_per_host > 1`` 时同主机多张卡并发执行，一边 ``add``
        #: 一边取候选会抛 ``set changed size during iteration``。
        self._upload_cache_by_host: dict[str, UploadCache] = {}
        #: 每台主机一份**预检只读事实**缓存（本 Job 内共享，见
        #: ``PreflightEngine`` 的 ``host_facts``）：磁盘余量、工具探测的**成功**结论。
        #: 按主机分桶的原因与 ``_upload_cache_by_host`` 相同（远端状态属于各机器）。
        self._preflight_facts_by_host: dict[str, dict[str, object]] = {}
        #: 串行化"闭环通知"（``_notify`` → ``on_task_done`` + ``job.log`` 追加）。
        #:
        #: **必须有**：主机级重启自 2026-10-09 起在**后台线程**里跑（每台机器独立、
        #: 互不等待），于是 ``_notify`` 会同时被批次线程与多条重启线程调用 ——
        #: 没有这把锁，多个线程会并发写同一个 ``job.log`` 并交叉调用 GUI 回调。
        self._notify_lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # 对外
    # ------------------------------------------------------------------ #
    def run(self, *, keep_going: bool = True) -> list[UpgradeTask]:
        """推进全部 Task，返回**全部** Task 的最终快照（含被边界取消者）。

        返回全集而非"真正跑过的"：报告要与计划的 ``devices_total`` 对得上，
        少一行就破坏 §20 的计数守恒。

        高风险设备**不再逐台暂停征询**：确认已前移到执行前的一次性整体弹窗
        （调用方职责），批量升级不应被逐台放行打断；同主机前置失败的处置
        统一交给 ``keep_going`` 语义。

        **实时观察点挂在共享上下文上**（``ctx.on_transition`` / ``ctx.on_remote_command``）：
        ``ctx.state()`` 是每台设备各自新建的，而在共享上下文上挂一次即可覆盖全部
        Task —— 逐个 Runner 透传既啰嗦又容易漏（漏了就表现为"某台设备的事件流是空的"）。
        本方法结束时**必须卸掉**：调用方（GUI）的上下文比一次 Job 活得久，
        留着会让下一次执行收到上一轮的重复回调。
        """
        self._install_observers()
        try:
            return self._run_pipelines(keep_going=keep_going)
        finally:
            self._remove_observers()

    # ------------------------------------------------------------------ #
    # 观察点装配
    # ------------------------------------------------------------------ #
    def _install_observers(self) -> None:
        ctx = self._ctx
        ctx.on_transition = self._on_state_change
        ctx.on_remote_command = self._on_remote_command

    def _remove_observers(self) -> None:
        ctx = self._ctx
        ctx.on_transition = None
        ctx.on_remote_command = None

    def _install_device_labels(self, devices) -> None:
        """把设备对照表挂到 ``ctx.layout`` 上（失败忽略：这是展示层增强，不挡执行）。

        ``Layout`` 是不可变 dataclass，``with_device_labels`` 返回**新实例**，
        因此要写回 ``ctx.layout`` —— 而 ``TaskRunner`` 拿到的是同一个 ``ctx``，
        自然也就拿到新布局（不必逐台透传）。
        """
        layout = getattr(self._ctx, "layout", None)
        attach = getattr(layout, "with_device_labels", None)
        if attach is None:
            return
        # 目录名好看一点不值得中断整批升级。
        with contextlib.suppress(Exception):
            self._ctx.layout = attach(devices)

    def _run_pipelines(self, *, keep_going: bool) -> list[UpgradeTask]:
        """按"主机独立流水"驱动全部 Task（§3.1 改造；语义对齐见 :mod:`.pipeline`）。

        驱动、取消/挂起收口、主机级重启分发与结果并回都在
        :mod:`firmware_manager.core.executor.pipeline`（执行输入在这里装配）。
        ``queues`` 为空（本 Job 没有待执行 Task）时直接原样返回，与改造前
        ``_run_batches`` 的空批出口一致。
        """
        from .executor import pipeline
        from .executor.runner import TaskRunner
        from .executor.scheduler import TaskScheduler

        tasks = list(self._plan.tasks)
        # 每台主机一条串行流水队列（同主机内按 order_hint 顺序、组切片规则与旧
        # 批次同源）：执行的"主机并行、单机内串行"由此成立。
        queues = TaskScheduler(job=self._plan.job, settings=self._ctx.settings).host_queues(tasks)
        if not queues:
            return tasks

        document = self._plan.document
        by_device = {device.device_id: device for device in self._ctx.repo.all_devices()}
        # 产物目录名要认得人：把"设备 → 型号/BDF/cIndex"一次性灌进 Layout（§19.1）。
        # 执行期 ``TaskRunner`` 会再用**发现期实测值**覆盖本设备那一条
        # （见 :meth:`TaskRunner._bind_device_labels`）—— 计划期快照里没有 cIndex。
        # 引擎上挂一次即可覆盖本 Job 的**全部** Task：引擎与 TaskRunner 共享同一个
        # ``ctx``，而 ``ctx.layout`` 是唯一实例；逐个 Runner 透传既啰嗦又容易漏，
        # 漏了的表现是"某几台设备的目录名退回成 device_id"。
        self._install_device_labels(by_device.values())
        return pipeline.run_pipelines(
            self,
            tasks=tasks,
            queues=queues,
            keep_going=keep_going,
            runner_cls=TaskRunner,
            by_device=by_device,
            document=document,
        )

    def _cleanup_remote_work_dirs(
        self, completed: dict[tuple[str, str], UpgradeTask], *, by_device, document
    ) -> None:
        """Job 收尾：逐主机删除**升级成功**的 Task 留在目标机的传送文件（§18 / 用户口径）。

        只在所有 Task（含主机级重启的收尾校验）都已收口之后调用。**只删成功的 Task**：失败
        的目录要留给现场定位与人工处置（"半套文件比没有文件更难排查"的同一立场）。

        逐主机并行开短会话清理，纯尽力而为：连不上/删不掉只写一条审计事件，**绝不**抛异常、
        绝不改 Task 结果 —— 升级已经成功，善后失败不能反过来把结论改坏。
        """
        from .executor.runner import TaskRunner

        succeeded: dict[str, list[UpgradeTask]] = {}
        for task in completed.values():
            if task.state is TaskFsmState.SUCCESS:
                succeeded.setdefault(task.host_id, []).append(task)
        # 装配层没给出 Host（拿不到地址/凭据）→ 无从连起，直接放过（测试夹具常见于此）。
        targets = {host: tasks for host, tasks in succeeded.items() if host in self._plan.host_map}
        if not targets:
            return

        def _one_host(host_id: str, tasks: list[UpgradeTask]) -> None:
            runner = None
            try:
                runner = self._make_runner(tasks[0], TaskRunner, by_device, document)
                cleanup = getattr(runner, "cleanup_remote_work_dirs", None)
                if callable(cleanup):
                    cleanup(tasks)
            except Exception:
                pass
            finally:
                if runner is not None:
                    with contextlib.suppress(Exception):
                        runner.close()

        pool = ThreadPoolExecutor(
            max_workers=max(1, min(len(targets), _MAX_CONCURRENT_HOST_REBOOTS))
        )
        try:
            list(pool.map(lambda item: _one_host(*item), targets.items()))
        finally:
            pool.shutdown(wait=True)

    def _dispatch_ready_reboots(
        self,
        pool: ThreadPoolExecutor,
        futures: dict[object, str],
        completed: dict[tuple[str, str], UpgradeTask],
        *,
        host_keys: dict[str, set[tuple[str, str]]],
        rebooted: set[str],
        by_device,
        document,
    ) -> None:
        """把"本机全部 Task 已收口"的主机交给后台线程重启（每台一次、互不等待）。

        只做**调度**：判据是"该主机的全部 Task 都已进 ``completed``"。一台主机
        只会被提交一次（``rebooted`` 去重），本机没有挂起 Task 时直接跳过。

        ``completed`` 会被**浅拷贝**后传给后台线程：主线程在重启期间仍在往
        ``completed`` 里写其它主机的 Task，直接共享同一个 dict 会让后台线程
        遍历时撞上 ``dictionary changed size during iteration``。
        """
        for host_id, keys in host_keys.items():
            if host_id in rebooted:
                continue
            if not keys.issubset(completed):
                continue
            rebooted.add(host_id)
            if not any(completed[key].state is TaskFsmState.REBOOT_PENDING for key in keys):
                continue
            futures[
                pool.submit(
                    self._reboot_hosts_after_upgrade,
                    dict(completed),
                    by_device=by_device,
                    document=document,
                    host_id=host_id,
                )
            ] = host_id

    def _reboot_hosts_after_upgrade(
        self, completed: dict[tuple[str, str], UpgradeTask], *, by_device, document, host_id=None
    ) -> dict[tuple[str, str], UpgradeTask]:
        """主机级统一重启 + 逐设备收尾校验；返回**本次处理过的那部分**结果。

        * ``host_id`` 给定 → 只处理这一台主机（:meth:`_run_pipelines` 经
          :mod:`.pipeline` 的流水线程在**本机的任务全部闭环**时提交，
          实现"每台机器独立重启、互不等待"）；
        * ``host_id=None`` → 处理 ``completed`` 里**全部**有待重启 Task 的主机（顺序）。

        **为什么"有失败就跳过"**：把一台刚刷坏的机器重启，既激活不了坏固件，又让
        现场更难判断"到底哪一步出的问题"。所以本机只要有任一台设备失败/阻断，
        整台机器的重启取消 —— 设备会连同其失败原因一起留在结果里。

        **一台主机只重启一次**（§16 的本意）：重启 + 等回环 + 重连是主机级动作，
        在这里**做一次**；该主机每张卡剩下的"设备存在性探测 → 验证"由**各自**的
        Runner 走完（见 :meth:`_reboot_host`）。
        """
        if host_id is not None:
            host_ids = [host_id]
        else:
            host_ids = list(
                dict.fromkeys(
                    task.host_id
                    for task in completed.values()
                    if task.state is TaskFsmState.REBOOT_PENDING
                )
            )
        result: dict[tuple[str, str], UpgradeTask] = {}
        for target in host_ids:
            host_tasks = [task for task in completed.values() if task.host_id == target]
            result.update(
                self._reboot_host(host_tasks=host_tasks, by_device=by_device, document=document)
            )
        return result

    def _reboot_host(
        self, *, host_tasks: list[UpgradeTask], by_device, document
    ) -> dict[tuple[str, str], UpgradeTask]:
        """单台主机的"统一重启 → 逐设备收尾校验"（在后台线程里跑）。

        ⚠️ **每台设备各用一个 Runner**。重启是主机级动作（只做一次），但
        "存在性探测 + 版本校验"是**设备级**的：Runner 绑定了 ``device`` / ``entry`` /
        ``manifest`` / ``Adapter``，而 :meth:`TaskRunner._refresh_live_device` 读的
        正是 ``self._live_device or self._device``。拿第一条 Task 的 Runner 去验
        同一台机器上的第二张卡，会把**第一张卡**的版本读回来当结果 —— 现场
        ``JOB-20261009T015021``：srv-005 上 NIC（``d-0000_27_00_0``，目标 2.3.0.15）
        的校验读到了同机 RAID（``d-0000_38_00_0``，实测 2.10.0.6）的版本，
        以 ``VERIFY_VERSION_MISMATCH`` 把一个刷写成功的 NIC 判死。
        """
        from .executor.fsm import TERMINAL_TASK_STATES
        from .executor.runner import TaskRunner

        result: dict[tuple[str, str], UpgradeTask] = {_task_key(task): task for task in host_tasks}
        blocked = any(self._host_reboot_blocked(task) for task in host_tasks)
        pending = [task for task in host_tasks if task.state is TaskFsmState.REBOOT_PENDING]
        if not pending:
            return result

        first = pending[0]
        reboot_runner = self._make_runner(first, TaskRunner, by_device, document)
        try:
            if blocked:
                # 本机有失败设备：不重启，逐台建连后只做"存在性探测 + 当前固件状态校验"。
                for index, task in enumerate(pending):
                    runner = (
                        reboot_runner
                        if index == 0
                        else self._make_runner(task, TaskRunner, by_device, document)
                    )
                    try:
                        result[_task_key(task)] = self._reboot_one(runner, task, blocked=True)
                    finally:
                        if runner is not reboot_runner:
                            runner.close()
                    self._notify(result[_task_key(task)])
                return result

            # 连接失败 → 本机**全部**挂起设备一起如实收口（没连上就没法重启，
            # 也没法做升级后校验），不再继续推进。
            settled = self._settle_host_connection(reboot_runner, pending)
            if settled is not None:
                for task in pending:
                    result[_task_key(task)] = settled[_task_key(task)]
                    self._notify(settled[_task_key(task)])
                return result

            rebooted = self._reboot_first(reboot_runner, first)
            result[_task_key(first)] = rebooted
            self._notify(rebooted)
            if rebooted.state in TERMINAL_TASK_STATES:
                # 重启本身失败/超时（HOST_UNREACHABLE）：本机其余设备同样收口，
                # 不拿一个已经下线的机器去逐卡做存在性探测。
                for task in pending[1:]:
                    adopted = self._adopt_host_failure(reboot_runner, task, source=rebooted)
                    result[_task_key(task)] = adopted
                    self._notify(adopted)
                return result

            # 首条：复用刚重连成功的那条会话，直接进存在性探测与校验。
            result[_task_key(first)] = self._reboot_one(
                reboot_runner, first, blocked=False, connect=False
            )
            self._notify(result[_task_key(first)])
        finally:
            reboot_runner.close()

        # 其余设备：**各用自己的 Runner**（绑定自己的 device / entry / manifest /
        # Adapter），建连后继续校验 —— 不再复用首条的设备身份。
        for task in pending[1:]:
            runner = self._make_runner(task, TaskRunner, by_device, document)
            try:
                result[_task_key(task)] = self._reboot_one(runner, task, blocked=False)
            finally:
                runner.close()
            self._notify(result[_task_key(task)])
        return result

    @staticmethod
    def _reboot_first(runner, task: UpgradeTask) -> UpgradeTask:
        """执行本机**第一次（也是唯一一次）**重启；异常在此收口，绝不让整轮 Job 崩掉。

        **为什么必须包异常**：重启发生在 ``TaskRunner.run()`` 的推进循环**之外**
        （主机屏障，全部批次跑完之后），那条链路没有 ``run()`` 里的 ``_settle_crash``
        兜底。异常一旦穿透，``JobOrchestrator.run`` 会整体失败，而挂起在
        ``REBOOT_PENDING`` 的 Task **永远落不了 ``final_state``** —— 现场看到的正是
        "机器早就重启进系统了，界面上还停在等待重启/重启中"。

        真实事故：``TaskRunner._wait_until_reachable`` 把关键字写成 ``timeout=``
        （正确是 ``timeout_seconds=``），于是**每一次**主机级重启都抛 ``TypeError``：
        重启等待从未真正执行过，Job 直接崩在主机屏障，两条 Task 双双停在
        ``REBOOT_PENDING``，报告与守恒校验都拿不到终态。

        收口口径与 ``run()`` 一致：不假装成功，按 :meth:`TaskRunner.settle_crash`
        把 Task 沿逐跳合法的路径送到终态（异常文本写进 ``error_message``，
        供同机其余设备沿用）。
        """
        try:
            return runner.run_host_reboot(task)
        except Exception as exc:
            return runner.settle_crash(task, exc)

    def _settle_host_connection(self, runner, tasks: list[UpgradeTask]):
        """主机屏障前的建连：失败时把本机全部挂起 Task 一起收口；成功返回 ``None``。

        用首个 Task 探一次连接即可 —— 重启是主机级动作，同一台机器上没有"这张卡
        连得上、那张卡连不上"这种情况。
        """
        settled = runner.ensure_connected_for_host_reboot(tasks[0])
        if settled is None:
            return None
        # 首条已经拿到了真实失败原因；其余各条按同一原因收口（不重复探连接）。
        # 键用 ``_task_key`` 而非 ``task_id``：与 ``completed`` 同一口径，
        # 避免"两个 Job 内重名 Task"在这里再埋一次同样的坑。
        result = {_task_key(settled): settled}
        for task in tasks[1:]:
            result[_task_key(task)] = self._adopt_host_failure(runner, task, source=settled)
        return result

    def _adopt_host_failure(self, runner, task: UpgradeTask, *, source: UpgradeTask) -> UpgradeTask:
        """把"同一台主机已判失联"如实复制到本 Task（不重探、不假装成功）。

        重启是主机级失败：机器没起来时，本机每张卡的结果都应当一样，而不是有的
        报不可达、有的报成功。错误码沿用 ``source`` 的真实原因。
        """
        try:
            failed = self._ctx.state().transition(
                task,
                to_state=TaskFsmState.HOST_UNREACHABLE,
                event_name=TaskEventName.STATE_TRANSITION,
                message=f"同主机失败：{source.error_message or '主机不可达'}",
                error_code=source.error_code,
            )
            return runner.settle_final(failed)
        except Exception as exc:
            return runner.settle_crash(task, exc)

    def _reboot_one(
        self, runner, task: UpgradeTask, *, blocked: bool, connect: bool = True
    ) -> UpgradeTask:
        """对一条 ``REBOOT_PENDING`` Task 走"跳过 / 复用已重启的主机 + 继续验证"。

        抽成方法并把**重启链路整体**包进异常收口：重启发生在 :meth:`run` 的推进循环
        **之外**（在全部批次跑完之后），若这里抛异常就没有 ``TaskRunner.run`` 那层
        ``_settle_crash`` 兜底 —— 异常会穿透到线程池调用方，而挂起中的 Task
        永远落不了 ``final_state``，报告侧的守恒校验（§13.3 必居其一）随即失败。

        **重启本身不在这里**（见 :meth:`_reboot_host`）：本方法只负责让这条 Task
        挂到"设备存在性探测"继续走。``blocked``（本机有失败设备）时同样不碰设备，
        只做当前固件状态的校验。

        ``connect``：本方法拿到的 Runner 是否需要**先建连**。首条 Task 的 Runner
        刚走完 ``run_host_reboot``（会话已重连），传 ``False``；其余设备各自是一个
        **新建**的 Runner，必须传 ``True`` —— ``run()`` 的 ``finally`` 关掉过连接，
        不建连就探设备会一律判"不可见"。
        """
        try:
            if connect:
                settled = runner.ensure_connected_for_host_reboot(task)
                if settled is not None:
                    return settled
            if blocked:
                advanced = self._ctx.state().transition(
                    task,
                    to_state=TaskFsmState.DEVICE_PRESENCE_PROBE,
                    event_name=TaskEventName.STATE_TRANSITION,
                    message="本机存在失败设备，跳过重启（不重启刚刷坏的机器）；直接校验当前固件状态",
                )
            elif task.state is TaskFsmState.REBOOT_PENDING:
                # 走到这里说明本机重启已完成（首条走的 ``run_host_reboot``）。
                # 仍在 ``REBOOT_PENDING`` 的是**本机其余设备**：它们不必再重启，
                # 直接切探测态，用**自己**那条会话继续校验。
                advanced = self._ctx.state().transition(
                    task,
                    to_state=TaskFsmState.DEVICE_PRESENCE_PROBE,
                    event_name=TaskEventName.STATE_TRANSITION,
                    message="本机已统一重启完成，本设备直接进入存在性探测与校验",
                )
            else:
                advanced = task
            return runner.continue_after_reboot(advanced)
        except Exception as exc:
            return runner.settle_crash(task, exc)

    @staticmethod
    def _host_reboot_blocked(task: UpgradeTask) -> bool:
        """该 Task 是否属"失败"：本机有它就不再重启（见 :meth:`_reboot_host`）。

        ``REBOOT_PENDING`` 本身是"flash 成功、等着重启"的挂起态，**不算失败**；
        非终态也放过（例如同机设备因 ``--fail-fast`` 停在 ``PENDING``，不应连累
        已刷成功的机器）。只有落进"失败类"终态的才算 —— 口径与 GUI / 报告的失败一致：
        成功与安全回滚不算失败，其余终态（FAILED / ABORTED / BLOCKED / DEVICE_LOST /
        HOST_UNREACHABLE …）算。
        """
        from .executor.fsm import TERMINAL_TASK_STATES

        if task.state not in TERMINAL_TASK_STATES:
            return False
        return task.state not in (TaskFsmState.SUCCESS, TaskFsmState.ROLLBACK_SUCCESS)

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    def _make_runner(self, task, runner_cls, by_device, document):
        """为一条 Task 装配 :class:`TaskRunner`（**测试接缝**）。

        抽成方法而不是内联在 :meth:`_run_one` 里：Core 的故障注入测试要覆写
        ``runner_cls`` 的行为来替代真实 SSH（§28），若装配与执行挤在同一个
        表达式里，子类就没有干净的替换点。
        """
        from ..catalog import catalog_path_for

        entry = None
        if document is not None:
            entry = next(
                (
                    item
                    for item in document.plans
                    if item.host_id == task.host_id and item.device_id == task.device_id
                ),
                None,
            )
        return runner_cls(
            job=self._plan.job,
            host=self._plan.host_map[task.host_id],
            device=by_device.get(task.device_id),
            settings=self._ctx.settings,
            state=self._ctx.state(),
            repo=self._ctx.repo,
            layout=self._ctx.layout,
            firmware_repo=self._ctx._firmware_repo,
            entry=entry,
            # 产品表的命令模板要能覆盖内置 flash 命令，就得让 Runner 拿到表的位置；
            # 表与 settings.yaml 同目录，故由 settings_path 推导（不另设一个入口参数）。
            products_path=catalog_path_for(getattr(self._ctx, "settings_path", None)),
            # 同主机固件复用缓存：同一台机器的多条 Task 共享一个集合（见类 docstring）。
            upload_cache=self._upload_cache_by_host.setdefault(task.host_id, UploadCache()),
            # 同主机预检只读事实（磁盘余量 / 工具探测成功结论），同上按主机分桶共享。
            preflight_facts=self._preflight_facts_by_host.setdefault(task.host_id, {}),
        )

    def _run_one(self, task, runner_cls, by_device, document) -> UpgradeTask:
        runner = self._make_runner(task, runner_cls, by_device, document)
        return runner.run(task)

    def _notify(self, task: UpgradeTask) -> None:
        """闭环通知（``job.log`` 追加 + 调用方回调）。

        **串行化**：主机级重启在后台线程里跑（每台机器一条），于是这里会同时被
        批次线程与多条重启线程调用。锁保护的是"一次完整通知"这个临界区 ——
        它同时写 ``job.log`` 与调用 GUI 回调，交错执行会让日志与界面事件错位。
        """
        with self._notify_lock:
            self._append_job_log(task)
            if self._on_task_done is not None and task is not None:
                self._on_task_done(task)

    def _append_job_log(self, task: UpgradeTask) -> None:
        """每个 Task 闭环往 ``job.log`` 落一行：终态 + 错误码 + 原因。

        BLOCKED / ABORTED 的原因（``error_message``）此前只存在于 SQLite 事件流里，
        而现场人员没有数据库客户端 —— "状态已阻断、日志看不出原因"即源于此。
        写失败忽略：审计产物不能阻塞编排推进。
        """
        from datetime import datetime, timezone

        from ..constants import TaskStage
        from ..logstore.log_manager import LogManager, LogRecord

        if task is None:
            return
        try:
            record = LogRecord(
                timestamp=datetime.now(timezone.utc),
                job_id=task.job_id,
                task_id=task.task_id,
                host_id=task.host_id,
                device_id=task.device_id,
                stage=TaskStage.STATE,
                error_code=task.error_code,
                result=(
                    f"{task.state.value}/{task.final_state.value if task.final_state else '-'}"
                ),
                extra={"message": task.error_message or ""},
            )
            LogManager(layout=self._ctx.layout, settings=self._ctx.settings).write_job(record)
        except Exception:
            pass


def _task_key(task: UpgradeTask) -> tuple[str, str]:
    """Task 在**一个 Job 内**的唯一键 —— ``(host_id, device_id)``。

    ⚠️ **不能用 ``task.task_id``**：它只在**主机内**唯一 —— ``build_tasks_from_plan``
    为让日志里 ``TASK-003`` 能直接读作"本机第 3 台"，每台主机都从 ``TASK-001`` 起编号。
    多主机 Job 用它当字典键时，**后完成的 Task 会覆盖先完成的**，于是
    ``run()`` 返回的结果里多台设备坍缩成同一台：现场表现正是
    "多台机器一起升级，开始时显示多台，跑完只剩一台"（2026-10-03 反馈）。

    设备级唯一键与 ``upgrade_tasks`` 的主键 ``(job_id, device_id)`` 同构：
    一个 Job 内同一台设备只有一条 Task（同卡多控制器已合并，见 §11.3）。
    """
    return (task.host_id, task.device_id)


def _cancel_at_boundary(ctx, *, task: UpgradeTask, reason: str) -> UpgradeTask:
    """在 Task 边界取消（仅 ``PENDING`` 能直达 ``CANCELLED``，§13.1）。

    ``can_transition`` 为假时**原样返回**而不是强改：已经在刷写的 Task 只能
    走完或走回滚，把它的状态硬改成 ``CANCELLED`` 等于谎报"什么都没发生"。

    ``transition`` 内部已对终态调用 ``_derive_final_state``，故不需要额外
    ``mark_final_state``（重复调用在非终态会抛错）。
    """
    from .executor.fsm import can_transition
    from .models.task_event import TaskEventName

    if not can_transition(task.state, TaskFsmState.CANCELLED):
        return task
    return ctx.state().transition(
        task,
        to_state=TaskFsmState.CANCELLED,
        event_name=TaskEventName.STATE_TRANSITION,
        message=reason,
    )


def finalize_job(
    ctx,
    *,
    job: UpgradeJob,
    results: list[UpgradeTask],
    hostnames: dict[str, str] | None = None,
    render_reports: bool = True,
) -> ExecutionOutcome:
    """聚合态 + ``force`` 留痕统计 + 守恒校验 + 报告产出（执行之后的一切）。

    **报告失败不得掩盖执行结果**：捕获后降级为 ``warnings``。刷好的机器不会因为
    HTML 模板出错而变回旧固件，把异常抛上去只会让运维以为"升级失败了"。

    **守恒不通过也照样出报告**（2026-10-22 修复）：分类计数与**独立分母**（本 Job 已落库
    Task 数，走 repository 查询 —— 不再是 ``len(results)`` 那种同源恒真式）比对，不等时报告
    仍产出（``CHECK`` 行标 ``MISMATCH``），调用方据此把退出码落到
    ``EXIT_CONSERVATION_BROKEN``。校验自身无法完成（有 Task 未闭环）也在本函数内降级为
    ``UNVERIFIED``，绝不让 ``ConservationError`` 逃出去 —— 那会导致"报告不产出、退出码也不是 3"。

    ``force`` 的**登记**发生在执行前（:func:`prepare_job`）—— 执行期
    :class:`TaskRunner` 只从 ``job.force_overrides`` 读放行码，登记晚了等于没放行。
    这里只做**统计**：从 Job 里数出实际登记了几条覆盖，供 JSON 输出与报告使用。
    早先这里还有一个 ``force_codes``/``force_reason`` 入参并自行登记，
    结果它既是唯一的写入点（因此 ``--force`` 对执行毫无作用），
    又让 ``forced_overrides`` 在改用执行前登记后恒为 0（报告数字失真）。
    """
    from ..errors import ConservationError
    from .job.job_manager import JobManager
    from .report.conservation import check_conservation, conservation_unverified
    from .report.reporter import Reporter

    manager = JobManager(repo=ctx.repo, settings=ctx.settings)
    warnings: list[str] = []

    status = manager.aggregate_status(job, results)
    job = job.model_copy(update={"status": status})
    ctx.repo.save_job(job)

    # 守恒的**独立分母**：本 Job 已持久化的 Task 条数（走 repository 查询），
    # 而不是 len(results) —— 后者与分类计数同源，比对会退化成恒真式（修复前的缺陷：
    # 计划 100 台只落 99 条也打印 Sum=99 Total=99 OK，EXIT_CONSERVATION_BROKEN 成了死分支）。
    expected_total = len(ctx.repo.tasks_of_job(job.job_id))
    try:
        conservation = check_conservation(
            results,
            expected_total=expected_total,
            denominator="repository.tasks_of_job",
        )
    except ConservationError as exc:
        # 有 Task 未落 final_state（§13.3 必居其一）——校验无法完成。**不能让它逃出
        # finalize_job**：那会连报告都不产出、退出码也落不到 3。降级为「无法核对」，
        # 报告照出（带 UNVERIFIED 标记），由调用方以 EXIT_CONSERVATION_BROKEN 收口。
        warnings.append(f"守恒校验无法完成：{exc}")
        conservation = conservation_unverified(
            results,
            expected_total=expected_total,
            denominator="repository.tasks_of_job",
            reason=str(exc),
        )

    reports: tuple[Path, ...] = ()
    if render_reports:
        reporter = Reporter(layout=ctx.layout, settings=ctx.settings, hostnames=hostnames or {})
        try:
            reports = tuple(reporter.render(job=job, tasks=results, conservation=conservation))
        except Exception as exc:
            warnings.append(f"报告生成失败（执行结果仍然有效）：{exc}")

    # Job 级进度快照（``logs/<job_id>/progress.json``）—— ``job show`` 与 GUI 的
    # 「待人工处置」清单读它。
    #
    # **这是它唯一的写入点**（2026-10-03 接通）：此前 ``ProgressWriter.write_job``
    # 全仓无调用者，于是快照文件从不产生 —— ``job show`` 的「待人工处置」段与
    # 「快照统计」行恒为空、恒显示"尚未生成"，GUI 的 ``JobSnapshotWorker`` 也一直在
    # 轮询一个不存在的文件。功能"看起来有、实际永远空"比明说没有更坏。
    #
    # 与报告同样的立场：这是**可观测性产物**，写失败不得反噬执行结果，只降级为警告。
    try:
        from .state.progress import ProgressSnapshot, ProgressWriter, manual_items_of_tasks

        ProgressWriter(ctx.layout).write_job(
            job.job_id,
            [ProgressSnapshot.of_task(task) for task in results],
            manual_items_of_tasks(job.job_id, results),
        )
    except Exception as exc:
        warnings.append(f"进度快照写入失败（不影响执行结果）：{exc}")

    return ExecutionOutcome(
        job=job,
        results=results,
        conservation=conservation,
        reports=reports,
        warnings=tuple(warnings),
        # 计数取自 **Job 的登记结果**（执行前写入），而不是这里现算一遍：
        # 只有一个真相来源，报告与执行期读到的是同一份清单。
        forced_overrides=len(job.force_overrides),
    )
