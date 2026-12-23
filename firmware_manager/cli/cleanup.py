"""``fwmanager cleanup`` —— 保留策略清理（PRD §12 / §19.1）。

**默认 dry-run**（不 ``--apply`` 就只回显计划）：清理是不可逆动作，而它与
"人工回滚所需的转储镜像"共用同一个 workspace。默认只读让运维有机会先看一眼
"到底要删哪些 Job"，而这一步的成本几乎为零。

**豁免无开关**（§12 R33）：存在未闭环 Task 的 Job 一律保留，``exempt_unclosed_jobs``
在配置层被 ``model_validator`` 锁死为 ``True``，本命令也无法覆盖 ——
无脑按时间清理会在人工处置完成前销毁唯一的回滚依据。

**二次核验**（``RetentionPolicy.apply``）：计划生成到执行之间可能有新 Task 落入
某 Job，故执行前对每个目录重新做一次豁免判定。"计划是快照，豁免是当下事实"。
"""

from __future__ import annotations

import json
from pathlib import Path

import click

from ..constants import EXIT_ERROR, EXIT_OK
from .common import format_option, settings_option
from .context import build_context, workspace_option

__all__ = ["cleanup"]


def _policy(ctx, *, state):
    from ..logstore.retention import RetentionPolicy

    return RetentionPolicy(
        settings=ctx.settings.retention, state=state, workspace_root=ctx.layout.root
    )


def _payload(plan, *, applied: bool) -> dict:
    return {
        "applied": applied,
        "delete_count": plan.delete_count,
        "exempt_count": plan.exempt_count,
        "to_delete": [str(path) for path in plan.to_delete],
        "exempt": [{"path": str(path), "reason": reason} for path, reason in plan.exempt],
    }


@click.command(name="cleanup", help="按保留策略清理产物（默认只读预演；豁免 Job 永不删除）。")
@click.option("--apply", "apply_changes", is_flag=True, help="真正执行删除（缺省仅预演）")
@click.option("--keep-jobs", "keep_jobs", type=click.IntRange(min=1), help="保留最近 N 个 Job")
@click.option(
    "--keep-days", "keep_days", type=click.IntRange(min=1), help="保留最近 N 天内有活动的 Job"
)
@click.option("--yes", is_flag=True, help="执行删除时跳过二次确认（不豁免任何 Job）")
@format_option
@workspace_option
@settings_option
def cleanup(
    apply_changes: bool,
    keep_jobs: int | None,
    keep_days: int | None,
    yes: bool,
    output_format: str,
    workspace: Path | None,
    settings_file: Path,
) -> None:
    """圈定候选 → 逐 Job 豁免判定 → （可选）执行删除。"""
    ctx = build_context(settings_file, workspace=workspace)
    policy = _policy(ctx, state=ctx.state())

    try:
        plan = policy.build_plan(keep_jobs=keep_jobs, keep_days=keep_days)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc

    if output_format == "json":
        click.echo(json.dumps(_payload(plan, applied=False), ensure_ascii=False, indent=2))
    else:
        click.echo(
            f"保留策略：最近 {keep_jobs or ctx.settings.retention.keep_jobs} 个 Job，"
            f"最近 {keep_days or ctx.settings.retention.keep_days} 天内有活动"
        )
        click.echo("")
        click.echo(plan.render())

    if not apply_changes:
        click.echo("")
        click.echo("（预演模式：未删除任何内容；确认无误后加 --apply 执行）")
        if plan.exempt_count:
            click.echo(
                f"  注意：{plan.exempt_count} 项因豁免保留 —— 未闭环 Job 的转储镜像与配置快照不可清理"
            )
        raise SystemExit(EXIT_OK)

    if plan.delete_count == 0:
        click.echo("")
        click.echo("没有可删除的项（全部在保留窗口内或已豁免）")
        raise SystemExit(EXIT_OK)

    if not yes:
        click.confirm(
            f"即将永久删除 {plan.delete_count} 个产物目录（不可恢复）。继续？", abort=True
        )

    result = policy.apply(plan, dry_run=False)

    if output_format == "json":
        click.echo(json.dumps(_payload(result, applied=True), ensure_ascii=False, indent=2))
    else:
        click.echo("")
        click.echo(f"已删除 {result.delete_count} 项 / 因豁免保留 {result.exempt_count} 项")
        for path in result.to_delete:
            click.echo(f"  已删除      {path}")
    raise SystemExit(EXIT_OK if result.delete_count else EXIT_ERROR)
