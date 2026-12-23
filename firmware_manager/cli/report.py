"""``fwmanager report`` —— 生成/重生成 Job 报告（PRD §20 / §21.1）。

**为什么要有独立的 ``report`` 命令**（执行结束时也会自动出报告）：

* **执行期报告可能失败**：报告生成被刻意设计为"失败不影响执行结果"（报告缺陷不该
  让一台已经刷好的机器被改写），于是存在"执行成功但没报告"的窗口，需要事后补出；
* **事后取证**：保存期内的历史 Job 需要按当时数据重新出报告（例如换主控后迁移工作区）；
* **格式重出**：现场只要 CSV，归档要 JSON，汇报要 HTML —— 同一份数据三种消费方。

**守恒是硬门槛**：报告始终产出（不通过时 ``CHECK`` 行标 ``MISMATCH`` / ``UNVERIFIED``），
但只要不守恒就以 :data:`~firmware_manager.constants.EXIT_CONSERVATION_BROKEN` 退出 ——
拒绝的是"把这份报告当成可信结论"，而不是"拒绝把数据给人看"。
"""

from __future__ import annotations

import json
from pathlib import Path

import click

from ..constants import (
    EXIT_CONSERVATION_BROKEN,
    EXIT_ERROR,
    EXIT_MANUAL_INTERVENTION,
    EXIT_OK,
    REPORT_SCHEMA_VERSION,
    REPORT_SUMMARY_JSON,
    JobStatus,
)
from ..core.report.reporter import ReportFormats
from ..errors import ConservationError
from .common import settings_option
from .context import build_context, workspace_option

__all__ = ["report"]

#: ``--format`` 取值 → ``ReportFormats``。
_FORMATS = {
    "json": ReportFormats.JSON,
    "csv": ReportFormats.CSV,
    "html": ReportFormats.HTML,
}

#: 聚合态中表示"这份报告无需人工介入"的取值（其余一律非零退出，供 CI 判据）。
_CLEAN_STATUSES = frozenset(
    {
        JobStatus.SUCCESS,
        JobStatus.CANCELLED,
        JobStatus.ROLLBACK_COMPLETED,
        JobStatus.PENDING,
        JobStatus.RUNNING,
    }
)


def _hostnames(ctx) -> dict[str, str]:
    """``host_id`` → 主机名映射（报告展示 ``srv021`` 而非 ``d-xxx``）。

    仅用于展示：报告的回退行为是"用 host_id 顶替"，不因缺名而失败 ——
    一份拿不到主机名的报告仍然能定位到设备，而一份生不出来的报告什么用都没有。
    """
    from sqlalchemy import select
    from sqlalchemy.exc import SQLAlchemyError

    from ..database.orm import HostRow

    try:
        # 用 with 收口：旧写法只 execute 不结束会话，连接会一直攥在手里（泄漏）。
        with ctx.db.session() as session:
            rows = session.execute(select(HostRow.host_id, HostRow.hostname)).all()
    except SQLAlchemyError:
        # 收窄到数据库异常：HostRow 上不存在的属性会抛 AttributeError，
        # 它必须穿透而不是变成“合法的空映射”（P0-1 的存活机制）。
        return {}
    return {host_id: hostname for host_id, hostname in rows if hostname}


@click.command(name="report", help="生成 Job 报告（json/csv/html；不守恒时仍出报告，退出码 3）。")
@click.option("--job", "job_id", required=True, help="目标 Job")
@click.option(
    "--format",
    "formats",
    type=click.Choice(["json", "csv", "html"], case_sensitive=False),
    multiple=True,
    help="产出格式，可多次；缺省 = 三份全出（§21.1）",
)
@click.option(
    "--stdout-json", "to_stdout", is_flag=True, help="把 JSON 报告打到标准输出（供管道消费）"
)
@workspace_option
@settings_option
def report(
    job_id: str,
    formats: tuple[str, ...],
    to_stdout: bool,
    workspace: Path | None,
    settings_file: Path,
) -> None:
    """读取库内 Task 真相源 → 守恒校验 → 落盘产物（缺省三份全出）。"""
    ctx = build_context(settings_file, workspace=workspace)

    job = ctx.repo.get_job(job_id)
    if job is None:
        msg = f"Job 不存在：{job_id}"
        raise click.ClickException(msg)

    tasks = ctx.repo.tasks_of_job(job_id)
    if not tasks:
        msg = (
            f"Job {job_id} 下没有任何 Task：无可报告内容。"
            "报告必须基于实测的 Task 记录，不得凭空生成"
        )
        raise click.ClickException(msg)

    from ..core.report.conservation import check_conservation, conservation_unverified
    from ..core.report.reporter import Reporter

    # 守恒的**独立分母**：本 Job 已持久化的 Task 条数。tasks 按行读回（tasks_of_job），
    # 这里再走一条独立投影（去重 device_id 计数；Task 主键就是 (job_id, device_id)），
    # 两边同源时 sum(counts) == len(tasks) 是恒真式（修复前的缺陷）。
    expected_total = len(ctx.repo.device_ids_in_job(job_id))
    try:
        conservation = check_conservation(
            tasks,
            expected_total=expected_total,
            denominator="repository.device_ids_in_job",
        )
    except ConservationError as exc:
        # 有 Task 未落 final_state（§13.3 必居其一）：校验无法完成也不能退化成恒真。
        # 报告照出（带 UNVERIFIED 标记），退出码落到 EXIT_CONSERVATION_BROKEN。
        click.echo(f"守恒校验无法完成：{exc}", err=True)
        conservation = conservation_unverified(
            tasks,
            expected_total=expected_total,
            denominator="repository.device_ids_in_job",
            reason=str(exc),
        )
    reporter = Reporter(layout=ctx.layout, settings=ctx.settings, hostnames=_hostnames(ctx))
    wanted = tuple(_FORMATS[item.lower()] for item in formats)

    try:
        produced = reporter.render(job=job, tasks=tasks, conservation=conservation, formats=wanted)
    except Exception as exc:
        click.echo(f"报告生成失败：{exc}", err=True)
        raise SystemExit(EXIT_CONSERVATION_BROKEN) from exc

    click.echo(f"Job {job_id}  聚合态={job.status.value}  Task={len(tasks)}")
    click.echo(
        f"  守恒校验    Sum={conservation.counted}  Total={conservation.total}  "
        f"{'OK' if conservation.ok else 'BROKEN'}"
    )
    for path in produced:
        click.echo(f"  产物        {path}")

    if to_stdout:
        json_path = next((p for p in produced if Path(p).name == REPORT_SUMMARY_JSON), None)
        if json_path is not None:
            click.echo(Path(json_path).read_text(encoding="utf-8"))
        else:
            # 未请求 json 时也允许管道消费：现算一份，不额外落盘。
            click.echo(
                json.dumps(_inline_payload(job, tasks, conservation), ensure_ascii=False, indent=2)
            )

    # 守恒优先级高于「需人工处置」（与 ``upgrade._exit_code_for`` 同序）：
    # 报告本身不可信时，连"需人工处置"都不能作为 CI 判据。
    if not conservation.ok:
        raise SystemExit(EXIT_CONSERVATION_BROKEN)

    critical = reporter.critical_items(tasks)
    if critical:
        click.echo("")
        click.echo(f"待人工处置（{len(critical)} 项，请优先处理）")
        for task in critical:
            suffix = ""  # 该输出位已停用，不再显示备用镜像
            final = task.final_state.value if task.final_state else "-"
            error = task.error_code.value if task.error_code else "-"
            click.echo(
                f"  {task.host_id}/{task.device_id}  {task.display_label}  {final}  {error}{suffix}"
            )
        raise SystemExit(EXIT_MANUAL_INTERVENTION)

    raise SystemExit(EXIT_OK if job.status in _CLEAN_STATUSES else EXIT_ERROR)


def _inline_payload(job, tasks, conservation) -> dict:
    return {
        "schema_version": REPORT_SCHEMA_VERSION,
        "job": {"job_id": job.job_id, "status": job.status.value, "name": job.name},
        "conservation": {
            "ok": conservation.ok,
            "counted": conservation.counted,
            "total": conservation.total,
        },
        "tasks": [task.model_dump(mode="json") for task in tasks],
    }
