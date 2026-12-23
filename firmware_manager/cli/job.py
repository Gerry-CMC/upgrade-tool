"""``fwmanager job`` —— Job 查询 / 控制（PRD §21.1 / §29）。

``job show`` 的**真相源是 SQLite**（Task 明细、版本列都从库里取）；
``progress.json`` 只用于「快照统计」与 ``--follow`` 的变化检测。

``job cancel`` 仅在 Task 边界生效：进行中的 flash 不可中断（§13.1）。

**``--follow`` 为什么不逐帧读全库**：它每轮只读一次 ``progress.json`` 并算文件指纹，
内容没变就直接跳过、不重绘；只有快照真的更新时才取一次 Task 明细重画。
执行期的 TaskRunner 正在高频写库，每轮都全量读会与写事务争 WAL 锁。
``progress.json`` 由写侧原子替换（``tmp + os.replace``），读侧永远看不到半截文件。
"""

from __future__ import annotations

import contextlib
import json
import time
from pathlib import Path
from typing import TYPE_CHECKING

import click

from ..constants import EXIT_ERROR, EXIT_OK, JobStatus, TaskFsmState
from ..core.models.task_event import TaskEventName
from ..core.state.orphans import DEFAULT_NOTE, DEFAULT_STALE_MINUTES, close_orphans, find_orphans
from ..errors import FwManagerError, IllegalStateTransition
from .common import failure_detail_lines, format_option, inventory_option, settings_option
from .context import build_context, workspace_option

if TYPE_CHECKING:  # 仅类型引用：这些模块在函数内按需 import（CLI 冷启动成本）
    from ..adapters.base import DeviceAdapter
    from ..config import Settings
    from ..core.models.host import Host
    from ..transport.executor import RemoteExecutor
    from ..transport.ssh import SSHManager

__all__ = ["job"]

#: ``--follow`` 的默认轮询间隔（秒）。与 §15.3 的提交-轮询节奏同量级，
#: 既能让人看到推进，又不至于把磁盘刷成瓶颈。
_FOLLOW_INTERVAL = 2.0


def _job_of(ctx, job_id: str):
    job = ctx.repo.get_job(job_id)
    if job is None:
        msg = f"Job 不存在：{job_id}"
        raise click.ClickException(msg)
    return job


def _snapshot_of(ctx, job_id: str) -> dict:
    """读 Job 级进度快照（``progress.json``）；缺文件返回空字典。"""
    from ..core.state.progress import ProgressWriter

    return ProgressWriter(ctx.layout).read_job(job_id)


def _render_show(job, tasks, snapshot: dict) -> str:
    lines = [
        f"Job {job.job_id}",
        f"  名称        {job.name}",
        f"  聚合态      {job.status.value}",
        f"  主控        {job.controller_host}",
        f"  发起人      {job.created_by}",
        f"  创建时间    {job.created_at.isoformat()}",
        f"  主机        {', '.join(job.host_ids) or '(无)'}",
        f"  并发上限    {job.concurrency}",
        f"  演练模式    {'是（dry-run）' if job.dry_run else '否'}",
    ]
    if job.plan_file:
        lines.append(f"  计划文件    {job.plan_file}")
        lines.append(f"  计划指纹    {job.plan_snapshot_hash or '-'} / {job.plan_repo_hash or '-'}")

    lines.append("")
    lines.append(f"  Task 总数   {len(tasks)}")
    if snapshot:
        lines.append(
            f"  快照统计    完成 {snapshot.get('finished', 0)} / "
            f"进行中 {snapshot.get('in_progress', 0)} / "
            f"合计 {snapshot.get('devices_total', 0)}"
        )
        lines.append(f"  快照时间    {snapshot.get('generated_at', '-')}")
    else:
        lines.append("  快照统计    （尚未生成 progress.json：Job 可能未开始执行）")

    counts: dict[str, int] = {}
    for task in tasks:
        key = task.final_state.value if task.final_state else task.state.value
        counts[key] = counts.get(key, 0) + 1
    if counts:
        lines.append("")
        lines.append("  状态分布")
        for key in sorted(counts):
            lines.append(f"    {key:<22} {counts[key]}")

    if tasks:
        lines.append("")
        lines.append("  设备明细")
        for task in sorted(tasks, key=lambda item: (item.host_id, item.device_id)):
            final = task.final_state.value if task.final_state else "-"
            error = task.error_code.value if task.error_code else "-"
            lines.append(
                f"    {task.task_id:<10} {task.host_id:<12} {task.device_id:<28} "
                f"{task.state.value:<16} {final:<18} {error}"
            )
        # 失败详情（原因 + 下一步命令）：上面那行只有错误码，
        # "为什么失败"与"接下来敲什么"必须在这里给出（用户口径 2026-10-03）。
        #
        # **不再单独渲染快照里的 ``manual_actions``**：它的判据与这里**同源**
        # （都走 ``needs_manual_intervention``），并列两段会把同一台设备打两遍；
        # 而这里直接读库里的 Task（真相源），不依赖 ``progress.json`` 是否写得成，
        # 磁盘满 / 权限错时仍然给得出清单。
        lines.extend(failure_detail_lines(tasks, job_id=job.job_id))
    return "\n".join(lines)


def _render_list(jobs: list) -> str:
    if not jobs:
        return "（无 Job）"
    lines = [f"{'JOB_ID':<44} {'STATUS':<22} {'CREATED_AT':<26} NAME"]
    lines.append("-" * 120)
    for job in jobs:
        lines.append(
            f"{job.job_id:<44} {job.status.value:<22} "
            f"{job.created_at.astimezone().strftime('%Y-%m-%d %H:%M:%S %z'):<26} {job.name}"
        )
    return "\n".join(lines)


@click.group(name="job", help="Job 查询 / 控制。")
@workspace_option
@settings_option
@click.pass_context
def job(ctx: click.Context, workspace: Path | None, settings_file: Path) -> None:
    """把装配参数存进 ``ctx.obj``，供子命令复用（子命令不再各自声明 --settings）。"""
    ctx.ensure_object(dict)
    ctx.obj["settings_file"] = settings_file
    ctx.obj["workspace"] = workspace


def _sub_context(ctx: click.Context):
    return build_context(ctx.obj["settings_file"], workspace=ctx.obj["workspace"])


@job.command(name="show", help="查看 Job 详情与实时进度（读 progress.json）。")
@click.argument("job_id")
@click.option("--follow", is_flag=True, help="轮询刷新（只读快照文件，不打库）")
@click.option(
    "--interval",
    type=click.FloatRange(min=0.2),
    default=_FOLLOW_INTERVAL,
    show_default=True,
    help="--follow 的轮询间隔（秒）",
)
@click.option("--format", "output_format", type=click.Choice(["text", "json"]), default="text")
@click.pass_context
def job_show(
    ctx: click.Context, job_id: str, follow: bool, interval: float, output_format: str
) -> None:
    app = _sub_context(ctx)
    _job_of(app, job_id)

    if not follow:
        _print_show(app, job_id, output_format)
        return

    # 轮询演示：文件内容不变时不重复刷屏，只在快照更新时打印一帧。
    last: str | None = None
    try:
        while True:
            payload = _snapshot_of(app, job_id)
            fingerprint = json.dumps(payload.get("devices", []), ensure_ascii=False, sort_keys=True)
            if fingerprint != last:
                last = fingerprint
                click.clear()
                _print_show(app, job_id, output_format)
            if payload and payload.get("in_progress") == 0 and payload.get("devices"):
                click.echo("")
                click.echo("全部设备已到终态，--follow 结束")
                return
            time.sleep(interval)
    except KeyboardInterrupt:
        click.echo("")
        click.echo("已停止跟随（Job 仍在后台执行）")
        return


def _print_show(app, job_id: str, output_format: str) -> None:
    job_obj = _job_of(app, job_id)
    tasks = app.repo.tasks_of_job(job_id)
    snapshot = _snapshot_of(app, job_id)
    if output_format == "json":
        click.echo(
            json.dumps(
                {
                    "job": job_obj.model_dump(mode="json"),
                    "tasks": [task.model_dump(mode="json") for task in tasks],
                    "progress": snapshot,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
        return
    click.echo(_render_show(job_obj, tasks, snapshot))


@job.command(name="list", help="列出历史 Job。")
@click.option("--limit", default=50, show_default=True, type=click.IntRange(min=1))
@click.option(
    "--format",
    "output_format",
    type=click.Choice(["text", "json"]),
    default="text",
    show_default=True,
)
@click.pass_context
def job_list(ctx: click.Context, limit: int, output_format: str) -> None:
    app = _sub_context(ctx)
    jobs = app.repo.list_jobs(limit=limit)
    if output_format == "json":
        click.echo(
            json.dumps([job.model_dump(mode="json") for job in jobs], ensure_ascii=False, indent=2)
        )
        return
    click.echo(_render_list(jobs))


@job.command(name="cancel", help="取消 Job（仅 Task 边界生效，进行中的 flash 不受影响）。")
@click.option("--yes", is_flag=True, help="跳过二次确认")
@click.argument("job_id")
@click.pass_context
def job_cancel(ctx: click.Context, job_id: str, yes: bool) -> None:
    app = _sub_context(ctx)
    job_obj = _job_of(app, job_id)

    if job_obj.status in (JobStatus.SUCCESS, JobStatus.CANCELLED):
        click.echo(f"Job {job_id} 已是 {job_obj.status.value}，无待取消的 Task")
        raise SystemExit(EXIT_OK)

    from ..core.executor.scheduler import TaskScheduler

    tasks = app.repo.tasks_of_job(job_id)
    scheduler = TaskScheduler(job=job_obj, settings=app.settings)
    cancellable = scheduler.cancel_at_boundary(tasks)

    if not cancellable:
        click.echo(
            f"Job {job_id} 没有可在边界取消的 Task"
            f"（共 {len(tasks)} 个；进行中的 flash 不可中断，§13.1）"
        )
        raise SystemExit(EXIT_OK)

    if not yes:
        click.confirm(
            f"将取消 {len(cancellable)} 个尚未开始的 Task（进行中的 flash 不受影响）。继续？",
            abort=True,
        )

    state = app.state()
    cancelled = 0
    for task_id in cancel_ids(cancellable):
        task = app.repo.get_task(job_id, task_id)
        if task is None:  # pragma: no cover - 刚取出过
            continue
        from ..constants import TaskFsmState

        updated = state.transition(
            task,
            to_state=TaskFsmState.CANCELLED,
            # ``event_name`` 是必填的 keyword-only：漏了它这条命令一执行就 TypeError，
            # "取消 Job"在产品里其实是条死路（2026-09-29 修复，与 orphans 同批）。
            event_name=TaskEventName.STATE_TRANSITION,
            message="人工取消 Job（Task 边界，§13.1）",
        )
        state.mark_final_state(updated)
        state.append_event(
            state.build_event(
                updated,
                name=TaskEventName.STATE_TRANSITION,
                message="Job 取消：本 Task 在边界取消",
            )
        )
        cancelled += 1

    remaining = [task for task in app.repo.tasks_of_job(job_id) if task.state.value != "CANCELLED"]
    if not remaining:
        job_obj = job_obj.model_copy(update={"status": JobStatus.CANCELLED})
        app.repo.save_job(job_obj)

    click.echo(f"已取消 {cancelled} 个 Task（边界取消，未中断任何进行中的 flash）")
    if remaining:
        click.echo(f"  {len(remaining)} 个 Task 仍在执行或已到终态，Job 状态由执行器汇总")
    raise SystemExit(EXIT_OK if cancelled else EXIT_ERROR)


def cancel_ids(tasks: list) -> list[str]:
    """待取消的 Task ID 列表（``TaskScheduler.cancel_at_boundary`` 已按 FSM 出边筛选）。"""
    return [task.task_id for task in tasks]


@job.command(
    name="orphans",
    help="查看/闭环未闭环 Task（解开 TASK_CONFLICT 硬阻断，§15.2）。",
)
@click.option(
    "--stale-minutes",
    "stale_minutes",
    type=click.IntRange(min=0),
    default=DEFAULT_STALE_MINUTES,
    show_default=True,
    help="静默多久算孤儿（分钟）；调小会误伤正在慢执行的 Job，调大可跳过明显残迹",
)
@click.option("--job", "job_id", default="", help="只处理该 Job（缺省扫全库）")
@click.option("--apply", is_flag=True, help="真正闭环（缺省只列出，不写库）")
@click.option("--yes", is_flag=True, help="跳过二次确认（配 --apply）")
@click.option("--note", default="", help="自定义闭环说明（进事件与 error_message）")
@click.option("--format", "output_format", type=click.Choice(["text", "json"]), default="text")
@click.pass_context
def job_orphans(
    ctx: click.Context,
    stale_minutes: int,
    job_id: str,
    apply: bool,
    yes: bool,
    note: str,
    output_format: str,
) -> None:
    """列出（或闭环）库内停在运行态的残迹 Task。

    默认**只读**：``--apply`` 才写库。理由与 §17.1 的立场一致 —— 闭环动作会改变审计链
    上的 Task 终态，误伤一条正在执行的 Task 就等于把一台机器的升级半途定性掉；
    让"看一眼"和"动手"分成两次调用，代价只是一个旗标。
    """
    app = _sub_context(ctx)
    orphans = find_orphans(app.repo, stale_minutes=stale_minutes)
    scoped = [item for item in orphans if not job_id or item.job_id == job_id]

    if not scoped:
        if output_format == "json":
            click.echo("[]")
        else:
            click.echo(f"未发现静默超过 {stale_minutes} 分钟的未闭环 Task")
        raise SystemExit(EXIT_OK)

    if not apply:
        if output_format == "json":
            click.echo(
                json.dumps(
                    [
                        {
                            "job_id": item.job_id,
                            "task_id": item.task_id,
                            "host_id": item.host_id,
                            "device_id": item.device_id,
                            "state": item.state.value,
                            "pci_address": item.pci_address,
                            "flash_boundary_crossed": item.flash_boundary_crossed,
                            "age_minutes": item.age_minutes,
                        }
                        for item in scoped
                    ],
                    ensure_ascii=False,
                    indent=2,
                )
            )
        else:
            click.echo(f"发现 {len(scoped)} 条未闭环 Task（只列出，未改动）：")
            for item in scoped:
                click.echo(f"  {item.describe()}")
            click.echo("")
            click.echo("这些残迹会以 TASK_CONFLICT 硬阻断同一槽位上的后续升级（--force 绕不过）。")
            click.echo("确认要闭环请加 --apply；闭环只写库、不碰远端、绝不重发 flash。")
        raise SystemExit(EXIT_OK)

    if not yes:
        click.confirm(
            f"将沿 §14 转移表把 {len(scoped)} 条 Task 收到终态"
            "（不连目标机、不下发任何命令）。继续？",
            abort=True,
        )

    report = close_orphans(
        state=app.state(),
        repo=app.repo,
        settings=app.settings,
        orphans=scoped,
        note=note or DEFAULT_NOTE,
        job_id=job_id,
    )
    if output_format == "json":
        click.echo(
            json.dumps(
                {
                    "closed": report.closed,
                    "failed": report.failed,
                    "results": [
                        {
                            "job_id": item.orphan.job_id,
                            "task_id": item.orphan.task_id,
                            "ok": item.ok,
                            "from_state": item.from_state.value,
                            "to_state": item.to_state.value if item.to_state else None,
                            "message": item.message,
                        }
                        for item in report.results
                    ],
                    "job_status_updates": list(report.job_status_updates),
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        click.echo(report.describe())
        if not report.all_closed:
            click.echo("")
            click.echo(
                "存在未能闭环的 Task：它们仍会阻断该槽位，请人工核对库内记录（不要手改 SQL）。"
            )
    raise SystemExit(EXIT_OK if report.all_closed else EXIT_ERROR)


class _RecoverySessions:
    """恢复扫描期的按主机会话复用（SSH + Executor + Adapter）。

    扫描对**同一主机**会问多次（每个未闭环 Task 重 Discovery 一次）。每次新建会话都会把
    目标机 sshd 的 MaxSessions 打满，也会让"恢复"本身慢得多 —— 这里按 host_id 复用，
    由调用方在 finally 里 close()。
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._sessions: dict[str, tuple[SSHManager, RemoteExecutor]] = {}

    def _session(self, host: Host) -> tuple[SSHManager, RemoteExecutor]:
        cached = self._sessions.get(host.id)
        if cached is not None:
            return cached
        from ..transport.executor import RemoteExecutor
        from ..transport.ssh import SSHManager

        ssh = SSHManager(host, self._settings)
        connected = ssh.connect()
        if not connected.is_success:
            ssh.close()
            msg = f"{host.display_name} 建连失败，无法重 Discovery：{connected.message}"
            raise FwManagerError(msg)
        executor = RemoteExecutor(ssh, self._settings)
        self._sessions[host.id] = (ssh, executor)
        return ssh, executor

    def executor(self, host: Host) -> RemoteExecutor:
        """executor_factory：RecoveryRunner 用它读 / 删目标机上的陈旧锁。"""
        return self._session(host)[1]

    def adapter(self, host: Host, adapter_name: str) -> DeviceAdapter:
        """adapter_factory：RecoveryRunner 用它重新 Discovery 读硬件真实版本。"""
        from ..adapters.registry import get_adapter
        from ..transport.sftp import SFTPManager

        ssh, executor = self._session(host)
        sftp = SFTPManager(ssh, self._settings)
        return get_adapter(adapter_name)(
            ssh=ssh, sftp=sftp, executor=executor, settings=self._settings
        )

    def close(self) -> None:
        for ssh, _executor in self._sessions.values():
            with contextlib.suppress(Exception):  # 关闭异常不得掩盖恢复结论
                ssh.close()
        self._sessions.clear()


@job.command(
    name="recover",
    help="崩溃后断点恢复（§15.1）：重 Discovery 读真实版本 + 逐 Task 判定 + 接管陈旧锁。",
)
@inventory_option
@click.option(
    "--timeout",
    "timeout_seconds",
    type=click.IntRange(min=1),
    default=None,
    help="恢复判定的整体预算（秒）；缺省取 settings.timeout.overall_task_timeout",
)
@click.option(
    "--apply",
    "apply_plans",
    is_flag=True,
    help="把 MARK_SUCCESS / MARK_ABORTED 落库（缺省只报告，不改任何 Task 状态）",
)
@click.option("--yes", is_flag=True, help="跳过二次确认（配 --apply）")
@format_option
@click.argument("job_id")
@click.pass_context
def job_recover(
    ctx: click.Context,
    inventory: Path | None,
    timeout_seconds: int | None,
    apply_plans: bool,
    yes: bool,
    output_format: str,
    job_id: str,
) -> None:
    """§15.1 的 Recovery Scan —— 崩溃重启后**不依赖内存**重判每条 Task 的走向。

    为什么需要它（P0-7）：RecoveryRunner 此前全仓无调用点，于是"崩溃恢复"只是一份
    没有被执行的实现 —— 崩溃后重启，Task 停在运行态，执行器会拿 TASK_CONFLICT 把同一
    槽位上的后续升级硬阻断，而残锁又没人清。本命令把它接进 CLI。

    默认**只读**：扫描会连目标机（重 Discovery）并清理**本主控自己**遗留的陈旧设备锁
    （§15.1 第 5 条），但不改任何 Task 状态；--apply 才按判定落库。

    为什么 --apply 只落两种：它们正好是 §14 约束 5 的两端 —— 实测已达目标版本，或实测
    仍是原版本**且未越过 FLASH_BOUNDARY**（设备没被写过）。RESUME_ACTIVATE 要真实下发
    激活命令、NEED_MANUAL 要人工消歧，本命令一律只报告、不代劳。
    """
    if inventory is None:
        raise click.UsageError("-i/--inventory 为必填（Host 携带凭据、不入库，必须由调用方给出）")

    app = _sub_context(ctx)
    job_obj = _job_of(app, job_id)
    hosts = app.hosts_of(app.inventory(inventory), selected=[])
    if not hosts:
        msg = "清单里没有启用（enabled）的主机，无法重 Discovery"
        raise click.ClickException(msg)

    from ..core.state.recovery import RecoveryAction, RecoveryRunner

    budget = (
        app.settings.timeout.overall_task_timeout if timeout_seconds is None else timeout_seconds
    )
    sessions = _RecoverySessions(app.settings)
    try:
        scan = RecoveryRunner(
            state=app.state(),
            settings=app.settings,
            repo=app.repo,
            layout=app.layout,
            executor_factory=sessions.executor,
            adapter_factory=sessions.adapter,
            inventory=hosts,
            # 故意**不给** console_host：RecoveryRunner 缺省取本机 hostname。§16.1 只允许
            # 抢占"本主控"遗留的锁；若拿 Job 的 controller_host 顶替，在 B 机上恢复 A 机
            # 创建的 Job 时就会把 A 的活锁当成自己的 —— 两台主控同时刷同一张卡（不可逆）。
        ).scan(job_obj, deadline_seconds=budget)
    finally:
        sessions.close()

    applied: list[dict[str, str]] = []
    failed: list[str] = []
    if apply_plans:
        targets = {
            RecoveryAction.MARK_SUCCESS: TaskFsmState.SUCCESS,
            RecoveryAction.MARK_ABORTED: TaskFsmState.ABORTED,
        }
        planned = [plan for plan in scan.plans if plan.action in targets]
        if planned and not yes:
            click.confirm(
                f"将把 {len(planned)} 条 Task 按判定落库（不连目标机、不重发任何 flash）。继续？",
                abort=True,
            )
        state = app.state()
        for plan in planned:
            task = app.repo.get_task(job_id, plan.task_id)
            if task is None:  # pragma: no cover - 刚由 scan 读出过
                continue
            target = targets[plan.action]
            try:
                updated = state.transition(
                    task,
                    to_state=target,
                    event_name=TaskEventName.STATE_TRANSITION,
                    message=f"恢复扫描判定：{plan.reason}",
                )
                state.mark_final_state(updated)
            except IllegalStateTransition as exc:
                # 转移表不允许这条边 —— 这不是命令出错，而是"该由人工处置"的信号：
                # 崩溃点落在没有直达终态出边的中间态上，硬写就等于跳过 FSM 校验。
                failed.append(
                    f"{plan.task_id}：转移表不允许 {task.state.value} → {target.value}（{exc}）"
                )
                continue
            applied.append(
                {"task_id": plan.task_id, "action": plan.action.value, "to_state": target.value}
            )

    manual = [f"{plan.task_id}：{plan.reason}" for plan in scan.needs_manual()]
    manual.extend(failed)
    pending = [
        f"{plan.task_id}：{plan.reason}" for plan in scan.by_action(RecoveryAction.RESUME_ACTIVATE)
    ]

    if output_format == "json":
        click.echo(
            json.dumps(
                {
                    "job_id": job_id,
                    "summary": scan.summary(),
                    "stale_locks_taken": list(scan.stale_locks_taken),
                    "plans": [
                        {
                            "task_id": plan.task_id,
                            "action": plan.action.value,
                            "observed_version": plan.observed_version,
                            "reason": plan.reason,
                        }
                        for plan in scan.plans
                    ],
                    "applied": applied,
                    "needs_manual": manual,
                    "pending_activate": pending,
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        click.echo(scan.summary())
        if not scan.plans:
            click.echo("  该 Job 没有未闭环的 Task，无需恢复")
        for plan in scan.plans:
            observed = plan.observed_version or "-"
            click.echo(
                f"  {plan.task_id:<12} {plan.action.value:<14} 实测={observed:<16} {plan.reason}"
            )
        if scan.stale_locks_taken:
            click.echo("")
            click.echo(f"  已接管本主控遗留的陈旧设备锁 {len(scan.stale_locks_taken)} 把：")
            for lock_path in scan.stale_locks_taken:
                click.echo(f"    {lock_path}")
        if applied:
            click.echo("")
            click.echo(f"  已按判定落库 {len(applied)} 条：")
            for applied_row in applied:
                click.echo(
                    f"    {applied_row['task_id']} → {applied_row['to_state']}"
                    f"（{applied_row['action']}）"
                )
        if pending:
            click.echo("")
            click.echo("  待下发激活命令（本命令不代劳，需人工复核后执行）：")
            for pending_note in pending:
                click.echo(f"    {pending_note}")
        if manual:
            click.echo("")
            click.echo(f"  需人工介入 {len(manual)} 条：")
            for manual_note in manual:
                click.echo(f"    {manual_note}")
        if not apply_plans and scan.plans:
            click.echo("")
            click.echo(
                "只读模式：未改动任何 Task 状态。确认后加 --apply 落库 MARK_SUCCESS / MARK_ABORTED。"
            )

    raise SystemExit(EXIT_ERROR if (manual or pending) else EXIT_OK)
