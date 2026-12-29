"""``fwmanager upgrade`` —— 执行升级（PRD §11.3 / §17 / §21.1）。

* 推荐 ``--plan`` 计划驱动：**仅执行 action=UPGRADE 的 Task**，执行前强制计划一致性五项校验；
* ``--dry-run``：Discover → Match → Plan → Preflight → Backup(只读)，跳过 Upload/Upgrade/Reboot；
* ``--force`` 只覆盖软阻断且必须配 ``--reason``；硬阻断任何参数下不可覆盖（约束 7）；
* 高风险设备的确认收敛为**执行前一次整体弹窗**（含高风险台数统计）；
  ``--confirm-reboot`` 仅为兼容旧脚本保留，传入与否都不再影响执行。

编排策略（为什么是"分批 + 批内并行"而不是"一次全放出去"）：

* **主机内串行、主机间并行**（§16.1）：同机多卡并发 flash 会互相拖垮 IO 并让故障归因
  不可能；跨主机并行才有吞吐收益。这由 :meth:`TaskScheduler.host_batches` 的轮次语义保证。
* **高风险设备不再逐台征询**（§16.2）：逐台放行会让批量升级退化为人工串联，
  确认已前移到执行前的一次性整体弹窗；执行中高风险设备直接推进，
  风险因子仍会采集留痕并在报告中高亮。
* **``--keep-going`` 默认开**（§16.3）：同主机某台失败不应让整批停摆 —— 灰度正是
  为了"用一台的失败换取其余台的判断时间"。``--fail-fast`` 才是显式选择严格串行。

**本命令只负责"解析参数 + 确认 + 打印"**：编排实体在
:class:`~firmware_manager.core.orchestrator.JobOrchestrator`，与 GUI 共用一份实现
（§6：GUI / CLI 同一个 Core）。两者唯一的差异是"确认弹窗长什么样"——
CLI 用 ``click.confirm``，GUI 用对话框，且都只在执行前确认一次。
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import TYPE_CHECKING

import click

from ..constants import (
    EXIT_CONSERVATION_BROKEN,
    EXIT_ERROR,
    EXIT_MANUAL_INTERVENTION,
    EXIT_OK,
    Component,
    PlanAction,
)
from .builders import operator_name, repo_hash_of, snapshot_of
from .common import (
    FORCE_CODE,
    ensure_reason_for_force,
    exclude_option,
    failure_detail_lines,
    firmware_repo_option,
    format_option,
    host_file_option,
    hosts_option,
    include_option,
    inventory_option,
    load_selected_hosts,
    parse_force_codes,
    parse_scope,
    reject_mutually_exclusive,
    settings_option,
)
from .context import build_context, workspace_option
from .products import (
    catalog_of,
    parse_bool_pairs,
    parse_pairs,
    product_option,
    product_version_option,
    reboot_for_option,
)

if TYPE_CHECKING:
    from ..core.models.task import UpgradeTask

__all__ = ["upgrade"]

#: 聚合态里代表"有设备需要人工介入"的取值。
#:
#: **已停用（2026-10-03）**：它只认 ``ROLLBACK_FAILED``，而回滚链路自 2026-09-29
#: 停用后该状态**恒不可达** —— 于是"需人工介入"实际上完全落在
#: ``Reporter.critical_items`` 上，而那个判据当时还漏掉 ``FAILED``
#: （"设备已被写过、版本未知"最危险的一类）。现在统一走
#: :func:`~firmware_manager.core.state.progress.needs_manual_intervention`，
#: 与报告 / GUI / 进度快照同一口径。按"停用不删"约定保留定义备查。
# _MANUAL_STATUSES = frozenset({"ROLLBACK_FAILED"})


def _scope_devices(devices: list, *, include: tuple[str, ...], exclude: tuple[str, ...]) -> list:
    from .plan import _in_scope, _keys_of

    included = _keys_of(include)
    excluded = _keys_of(exclude)
    return [d for d in devices if _in_scope(d, included=included, excluded=excluded)]


def _build_adhoc_plan(ctx, *, hosts, manifests, repo, include, exclude, reboot_after: bool = False):
    """不传 ``--plan`` 时即时生成范围计划（不落盘，仅供本次执行消费）。

    不落盘的原因：``upgrade`` 的关注点是"把这次刷完"，而计划文件是**可传递的决策产物**
    （要归档、要评审、要被另一台主控读取）。临时造一份再悄悄写到 cwd，
    会让运维以为"我规划过了"，而实际上没有评审过它。

    ``reboot_after`` 由 ``--reboot/--no-reboot`` 给出并盖章到每条条目上：
    执行期的重启与否**只看这个字段**（TaskRunner 不再读 Manifest 的同名字段），
    所以不在这里盖章就等于"永远不重启"。
    """
    from ..core.matcher.matcher import Matcher
    from ..core.planner.planner import UpgradePlanner

    snapshot = snapshot_of(ctx, hosts=hosts)
    devices = _scope_devices(snapshot.devices, include=include, exclude=exclude)
    matcher = Matcher(tuple(manifests))
    planner = UpgradePlanner(settings=ctx.settings, firmware_repo_hash=repo_hash_of(repo))

    grouped: dict[str, list] = {}
    for device in devices:
        grouped.setdefault(device.host_id, []).append(device)

    from .builders import stamp_reboot_choice

    entries = []
    for host in hosts:
        for device in grouped.get(host.id, []):
            match = matcher.match(device)
            entries.append(
                planner.build_entry(
                    host=host,
                    device=device,
                    manifest=match.manifest,
                    matched_count=len(match.candidates),
                )
            )
    return planner.build_document(
        entries=stamp_reboot_choice(entries, reboot_after=reboot_after),
        snapshot_hash=planner.snapshot_hash(devices),
        scope_include=include,
        scope_exclude=exclude,
        scope_hosts=tuple(host.id for host in hosts),
    )


def _exit_code_for(status, conservation, results: list) -> int:
    """退出码（§21.1）：不守恒（报告缺陷）> 需人工介入 > 通用失败 > 成功。

    不等价于"执行成功"的三种情况必须区分开：不守恒说明**报告本身不可信**，
    CI 不能用它判通过；需人工介入（设备已被写操作触碰、实际固件版本未知）说明
    机器此刻状态可疑，必须有人去看；通用失败可重试。合并成一个非零码会让自动化无法分流。

    判据**委托** :func:`~firmware_manager.core.state.progress.needs_manual_intervention`
    （2026-10-03 修复）—— 此前用 ``Reporter.critical_items``，而它当时漏掉 ``FAILED``，
    于是"设备已被写过、版本未知"的 Job 被判成通用失败（退出码 1），
    与 GUI「待人工处置」计数（含 ``FAILED``）互相矛盾。
    """
    from ..core.state.progress import needs_manual_intervention

    if not conservation.ok:
        return EXIT_CONSERVATION_BROKEN
    if any(
        needs_manual_intervention(final_state=task.final_state, error_code=task.error_code)
        for task in results
    ):
        return EXIT_MANUAL_INTERVENTION
    if str(getattr(status, "value", status)) in {"FAILED", "PARTIAL_SUCCESS"}:
        return EXIT_ERROR
    return EXIT_OK


#: 计划动作 → 「为什么没被执行」+ 可执行的下一步（空计划时逐动作给归因）。
#:
#: 只说"action=UPGRADE 为 0"是不够的：现场需要知道**是没匹配上、没适配器，
#: 还是被阻断 / 被自己点了跳过** —— 四种情形的处置动作完全不同。
_UNPLANNED_HINTS: dict[PlanAction, str] = {
    PlanAction.SKIP: "计划里被置为跳过（人工选择）—— 如需执行，在「设备」页把动作改回 UPGRADE 后重新生成计划",
    PlanAction.BLOCK: "被预检阻断 —— 见计划条目的 reason；软阻断可用 --force 配 --reason 放行（硬阻断不可覆盖）",
    PlanAction.NO_MATCH: "固件仓库里没有匹配的固件包 —— 补包后重新生成计划",
    PlanAction.UNSUPPORTED: "没有对应厂商的 Adapter —— 先确认目标机上装了厂商 CLI（可先跑 distribute 传送）",
}

#: 动作分布与归因的打印顺序（与 ``plan`` 的「动作分布」同序，便于两处对照）。
_UNPLANNED_ORDER: tuple[PlanAction, ...] = (
    PlanAction.SKIP,
    PlanAction.BLOCK,
    PlanAction.NO_MATCH,
    PlanAction.UNSUPPORTED,
)


def _echo_unplanned_reasons(document, plan_path: Path | None) -> None:
    """空计划时逐动作说明"为什么没有可执行条目"（2026-10-03）。

    用户口径：CLI 遇到"什么都刷不了"时，必须**当次就把原因说清楚**，
    而不是丢一句"详见计划文件"让人自己去翻几百行 YAML。
    """
    counts: dict[PlanAction, int] = {}
    for entry in document.plans:
        counts[entry.action] = counts.get(entry.action, 0) + 1

    if not counts:
        click.echo("  计划里一条条目都没有：检查主机清单 enabled 与 --hosts / --include 范围")
        return

    click.echo("  计划条目动作分布与原因：")
    for action in _UNPLANNED_ORDER:
        count = counts.get(action, 0)
        if not count:
            continue
        click.echo(f"    {action.value:<12} {count:<4} {_UNPLANNED_HINTS.get(action, '')}")
    if plan_path is not None:
        click.echo(f"  逐条明细见计划文件：{plan_path}")


def _switch_risk_gate(document, manifests, *, assume_yes: bool, accept_switch_risk: bool) -> None:
    """PCIe Switch 的**强制**确认：``--yes`` 不能替操作员点头，必须显式 ``--accept-switch-risk``。

    为什么单列一个开关：Switch 固件里带拓扑配置，刷错型号/版本会把 PCIe 拓扑恢复
    出厂默认（lane 拆分 / 端口配置改变）—— 属于"一次误操作就要现场重配链路"的后果。
    脚本里写死的 ``--yes`` 一旦被沿用就等于永久关掉这道门，所以承担这份风险要用
    另一个更"响"的开关显式表态；``--yes`` 单独出现时**直接报错**（不静默放行）。
    """
    from ..core.switch_guard import (
        SWITCH_TOPOLOGY_WARNING,
        switch_entry_line,
        switch_upgrade_entries,
    )

    entries = switch_upgrade_entries(document, manifests)
    if not entries:
        return
    click.echo(f"⚠ 本次计划包含 {len(entries)} 台 PCIe Switch —— {SWITCH_TOPOLOGY_WARNING}")
    for entry in entries:
        click.echo(f"  · {switch_entry_line(entry, manifests)}")
    if accept_switch_risk:
        click.echo("  已按 --accept-switch-risk 显式承担上述风险，继续执行。")
        return
    if assume_yes:
        raise click.ClickException(
            "--yes 不会跳过 PCIe Switch 的强制确认：请逐台核对上面列出的型号与版本，"
            "确认无误后追加 --accept-switch-risk（或去掉 --yes 走交互确认）"
        )
    click.confirm(
        "请逐台核对上面列出的「型号 / 当前版本 → 目标版本 / 固件包」；"
        "确认刷写 PCIe Switch（刷错会把 PCIe 拓扑恢复默认）？",
        abort=True,
    )


def _capacity_gate(
    ctx, *, document, target_hosts: list, repo, manifests: list, assume_yes: bool
) -> None:
    """执行前的**批量能力预检**（对齐界面第 ④ 步的「能力预检」）。

    界面在 ``_on_upgrade`` 里先跑一次 ``preflight_capacity``：有硬性问题时弹
    "仍要继续执行吗？"（默认否）。CLI 复现同一动作 —— 有硬性问题时要求显式确认，
    ``--yes`` 与执行前的一次性确认共用同一个"我不看提示"开关。

    只报**硬性问题**与告警：13 项体检的完整报告在 ``report.render()`` 里，
    全倒出来会把终端冲掉，而现场此刻需要的是"要不要按下去"。
    """
    from ..capacity import preflight_capacity

    upgrade_entries = [entry for entry in document.plans if entry.action is PlanAction.UPGRADE]
    counts = [
        sum(1 for entry in upgrade_entries if entry.host_id == host.id) for host in target_hosts
    ]
    by_id = {str(getattr(manifest, "id", "")): manifest for manifest in manifests}
    biggest = 0
    for entry in upgrade_entries:
        # 一条条目可能有多个组件（CPLD + 固件同升）：按**每一个**组件各算一次，取最大的
        # 那份包。旧单值 ``entry.firmware_id`` 在多组件下会**抛**，且只够表达主体那一份。
        for item in entry.components:
            manifest = by_id.get(str(item.manifest_id or ""))
            if manifest is None:
                continue
            try:
                biggest = max(biggest, repo.locate(manifest).stat().st_size)
            except Exception:
                continue

    report = preflight_capacity(
        host_count=len(target_hosts),
        per_host_device_counts=counts,
        settings=ctx.settings,
        workspace_root=ctx.layout.root,
        firmware_bytes=biggest,
        reboot_required=any(bool(entry.reboot_after_upgrade) for entry in upgrade_entries),
        device_count=len(upgrade_entries),
    )
    click.echo(f"批量能力预检：{report.verdict}")
    click.echo(f"  预检建议：{report.batch_line}")
    for item in report.failures:
        click.echo(f"  ✗ {item.name}：{item.message}", err=True)
        if item.advice:
            click.echo(f"      → {item.advice}", err=True)
    for item in report.warnings:
        click.echo(f"  ! {item.name}：{item.message}")
    if report.failures and not assume_yes:
        click.confirm(
            f"批量能力预检发现 {len(report.failures)} 项硬性问题，执行中途可能失败。仍要继续？",
            abort=True,
        )


@click.command(
    name="upgrade", help="执行升级（推荐 --plan 计划驱动；执行前强制 plan 一致性校验）。"
)
@click.option(
    "--plan",
    "plan_path",
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="指定计划文件执行（推荐）",
)
@inventory_option
@firmware_repo_option
@include_option
@exclude_option
@product_option
@product_version_option
@reboot_for_option
@hosts_option
@host_file_option
@click.option(
    "--dry-run",
    "dry_run",
    is_flag=True,
    help="只读演练，跳过 Upload/Upgrade/Reboot，并校验 Manifest",
)
@click.option(
    "--force",
    "force",
    multiple=True,
    type=FORCE_CODE,
    metavar="CODE[,CODE]",
    help="仅覆盖【软阻断】错误码；硬阻断永不可覆盖；必须同时给 --reason",
)
@click.option("--reason", "reason", help="--force 时必填，写入 Job.force_overrides 与设备日志")
@click.option(
    "--confirm-reboot",
    "confirm_reboot",
    multiple=True,
    metavar="TASK_ID",
    help="已废弃：高风险设备改为执行前一次整体确认，此参数仅为兼容旧脚本保留，不再影响执行",
)
@click.option("--yes", is_flag=True, help="跳过执行前的一次性确认（含高风险设备的整体确认）")
@click.option(
    "--accept-switch-risk",
    "accept_switch_risk",
    is_flag=True,
    help="显式承担 PCIe Switch 刷写风险（刷错固件会把 PCIe 拓扑恢复默认）；"
    "计划含 Switch 时 --yes 不够，必须给这个开关",
)
@click.option(
    "--reboot/--no-reboot",
    "reboot_after",
    default=False,
    show_default=True,
    help="升级完成后是否统一重启主机以激活新固件；仅在不传 --plan 时生效"
    "（计划驱动时以计划条目上的 reboot_after_upgrade 为准）",
)
@click.option(
    "--keep-going/--fail-fast",
    default=True,
    show_default=True,
    help="同主机后续 Task 是否继续（§16.3）",
)
@format_option
@workspace_option
@settings_option
def upgrade(
    plan_path: Path | None,
    inventory: Path | None,
    firmware_repo: Path | None,
    include: tuple[str, ...],
    exclude: tuple[str, ...],
    product_keys: tuple[str, ...],
    product_versions: tuple[str, ...],
    reboot_for: tuple[str, ...],
    hosts: tuple[str, ...],
    host_file: Path | None,
    dry_run: bool,
    force: tuple[str, ...],
    reason: str | None,
    confirm_reboot: tuple[str, ...],
    yes: bool,
    accept_switch_risk: bool,
    reboot_after: bool,
    keep_going: bool,
    output_format: str,
    workspace: Path | None,
    settings_file: Path,
) -> None:
    """范围与边界校验在此完成；执行编排在 Core（JobOrchestrator / TaskRunner）。"""
    # ``--confirm-reboot`` 已废弃：仅为兼容旧脚本而保留，不再参与任何放行判定。
    del confirm_reboot
    reject_mutually_exclusive(hosts=hosts, host_file=host_file)
    ensure_reason_for_force(force, reason)

    if plan_path is None and (inventory is None or firmware_repo is None):
        # 不传 --plan 时按 --include/--exclude/--hosts 即时生成范围，仍需仓库与清单
        raise click.UsageError("不传 --plan 时，-i/--inventory 与 --firmware 为必填")
    if (include or exclude) and plan_path is not None:
        raise click.UsageError("--include/--exclude 仅在不传 --plan 时生效（计划即依据）")
    if plan_path is not None:
        if inventory is None:
            # 计划不含凭据与连接信息，执行仍需清单（计划只记内容指纹，不记路径也不记账号）。
            raise click.UsageError("计划驱动执行仍需 -i/--inventory 以解析主机连接信息")
        if firmware_repo is None:
            raise click.UsageError(
                "--plan 仍需 --firmware 指定固件仓库根（计划只记录内容指纹，不记录路径）"
            )

    forced = parse_force_codes(tuple(force))
    scope_include = parse_scope(include, flag="--include")
    scope_exclude = parse_scope(exclude, flag="--exclude")

    ctx = build_context(settings_file, workspace=workspace)
    selected = load_selected_hosts(host_file, hosts)

    document = None
    if plan_path is not None:
        from ..core.planner.document import load_plan

        try:
            document = load_plan(Path(plan_path))
        except Exception as exc:
            msg = f"计划文件不可用，拒绝执行：{exc}"
            raise click.ClickException(msg) from exc
        if not yes and not dry_run:
            from ..constants import RiskLevel

            high_risk = sum(
                1
                for entry in document.plans
                if entry.action is PlanAction.UPGRADE and entry.risk_level is RiskLevel.HIGH
            )
            risk_note = (
                f"其中 {high_risk} 台为高风险设备（需重启 / 启动盘等），本次确认后不再逐台征询。"
                if high_risk
                else ""
            )
            click.confirm(
                f"即将按计划 {plan_path} 执行升级，其中 {document.summary.upgrade_planned} "
                f"台设备将被刷写。{risk_note}继续？",
                abort=True,
            )

    document_inventory = ctx.inventory(inventory)
    target_hosts = ctx.hosts_of(document_inventory, selected=selected)
    if document is not None:
        plan_hosts = {item.host_id for item in document.plans}
        target_hosts = [host for host in target_hosts if host.id in plan_hosts]
    if not target_hosts:
        msg = "没有启用且被选中的主机可执行（检查清单 enabled、--hosts 与计划 host_ids）"
        raise click.ClickException(msg)

    repo = ctx.firmware_repo_at(firmware_repo)
    try:
        manifests = list(repo.load_all())
    except Exception as exc:
        prefix = "--dry-run 的 Manifest 校验未通过" if dry_run else "固件仓库校验失败"
        msg = f"{prefix}：{exc}"
        raise click.ClickException(msg) from exc
    ctx.repo.upsert_firmware_packages(manifests)

    from ..core.orchestrator import JobOrchestrator, finalize_job, prepare_job

    if document is None:
        if product_keys:
            # 点名口径（对齐界面第 2 步）：目标取"产品 + 目标版本"，逐产品盖重启。
            from ..core.planner.planner import UpgradePlanner
            from .plan import _plan_by_products

            document, _notes = _plan_by_products(
                planner=UpgradePlanner(
                    settings=ctx.settings, firmware_repo_hash=repo_hash_of(repo)
                ),
                catalog=catalog_of(ctx),
                product_keys=product_keys,
                product_versions=parse_pairs(product_versions, flag="--product-version"),
                reboot_for=parse_bool_pairs(reboot_for, flag="--reboot-for"),
                default_reboot=reboot_after,
                root=Path(firmware_repo),
                repo=repo,
                devices=_scope_devices(
                    snapshot_of(ctx, hosts=target_hosts).devices,
                    include=scope_include,
                    exclude=scope_exclude,
                ),
                hosts=target_hosts,
                scope_exclude=scope_exclude,
            )
        else:
            document = _build_adhoc_plan(
                ctx,
                hosts=target_hosts,
                manifests=manifests,
                repo=repo,
                include=scope_include,
                exclude=scope_exclude,
                reboot_after=reboot_after,
            )

    # 执行前的批量能力预检（对齐界面第 ④ 步）：硬性问题必须显式确认才继续。
    if not dry_run:
        _switch_risk_gate(
            document,
            manifests,
            assume_yes=yes,
            accept_switch_risk=accept_switch_risk,
        )
        _capacity_gate(
            ctx,
            document=document,
            target_hosts=target_hosts,
            repo=repo,
            manifests=manifests,
            assume_yes=yes,
        )

    # 计划副本挂载动作必须在 Job 落库之后（``logs/<job_id>/`` 目录依赖 job_id）。
    def _attach(job) -> None:
        if plan_path is None:
            return
        from ..logstore.log_manager import LogManager

        LogManager(layout=ctx.layout, settings=ctx.settings).attach_plan_copy(
            job.job_id, Path(plan_path)
        )

    plan = prepare_job(
        ctx,
        document=document,
        hosts=target_hosts,
        devices=list(ctx.repo.all_devices()),
        operator=_operator(),
        name=f"upgrade-{Path(plan_path).stem if plan_path else 'adhoc'}",
        plan_file=str(Path(plan_path)) if plan_path else None,
        dry_run=dry_run,
        # ``--force`` 必须在**执行前**变成 job.force_overrides —— 执行期
        # TaskRunner 只认那个字段；写在 finalize_job（执行后）等于没 force 过。
        force_codes=forced,
        force_reason=(reason.strip() if forced else None),
        post_context=_attach,
    )
    job, tasks = plan.job, plan.tasks

    if not tasks:
        click.echo(f"计划内没有需要执行的设备（action=UPGRADE 为 0）：job={job.job_id}")
        _echo_unplanned_reasons(document, plan_path)
        raise SystemExit(EXIT_OK)

    click.echo(
        f"job={job.job_id}  目标主机={len(target_hosts)}  待执行 Task={len(tasks)}"
        f"{'  [dry-run]' if dry_run else ''}"
    )

    orchestrator = JobOrchestrator(ctx, plan=plan)
    results = orchestrator.run(keep_going=keep_going)

    outcome = finalize_job(
        ctx,
        job=job,
        results=results,
        # ``--force`` 的留痕已在 prepare_job（执行前）落过，这里**不再重复登记**：
        # 重复登记会让 force_overrides 出现同一设备的重复项，且"执行后才登记"
        # 曾掩盖了"--force 根本没生效"这一事实。
        hostnames={host.id: host.display_name for host in document_inventory.hosts},
        render_reports=not dry_run,
    )
    job = outcome.job
    for warning in outcome.warnings:
        click.echo(f"警告：{warning}", err=True)

    # 「需人工处置」的判定与报告 / GUI / 保留策略同源（见 needs_manual_intervention）。
    from ..core.state.progress import needs_manual_intervention

    if output_format == "json":
        click.echo(
            json.dumps(
                {
                    "job_id": job.job_id,
                    "status": job.status.value,
                    "dry_run": dry_run,
                    "tasks_total": len(results),
                    "needs_manual": any(
                        needs_manual_intervention(
                            final_state=task.final_state, error_code=task.error_code
                        )
                        for task in results
                    ),
                    "conservation": {
                        "ok": outcome.conservation.ok,
                        "counted": outcome.conservation.counted,
                        "total": outcome.conservation.total,
                    },
                    "forced_overrides": outcome.forced_overrides,
                    "reports": [str(path) for path in outcome.reports],
                    "tasks": [
                        {
                            "task_id": task.task_id,
                            "host_id": task.host_id,
                            "device_id": task.device_id,
                            "state": task.state.value,
                            "final_state": task.final_state.value if task.final_state else None,
                            "error_code": task.error_code.value if task.error_code else None,
                            # 失败原因是排障第一入口，机器接口必须带上（此前只有错误码，
                            # 下游只能回查 SQLite 才知道"为什么失败"）。
                            "error_message": task.error_message,
                            "rollback_path": task.rollback_path.value,
                            "rollback_attempt_manual": task.rollback_attempt_manual,
                        }
                        for task in sorted(results, key=lambda item: (item.host_id, item.device_id))
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        click.echo("")
        click.echo(f"执行完成：{job.status.value}（Job 聚合态）")
        for task in sorted(results, key=lambda item: (item.host_id, item.device_id)):
            for line in _task_table_lines(task):
                click.echo(line)
        # 失败详情：**执行结束最该被看到的东西**。上面那行定宽表只给"哪台、什么码"，
        # 现场还需要"为什么"与"下一步敲什么"（用户口径 2026-10-03）。
        for line in failure_detail_lines(results, job_id=job.job_id):
            click.echo(line)
        click.echo(
            f"  守恒：counted={outcome.conservation.counted} total={outcome.conservation.total}"
        )
        for path in outcome.reports:
            click.echo(f"  报告：{path}")

    if not outcome.conservation.ok:
        raise SystemExit(EXIT_CONSERVATION_BROKEN)
    raise SystemExit(_exit_code_for(job.status, outcome.conservation, results))


def _task_table_lines(task: UpgradeTask) -> list[str]:
    """任务表的一行（同升 Task 再多一行逐组件明细）。

    **单组件输出与从前逐字一致** —— 现场和既有用例读的就是那行定宽表。多组件上
    ``task.current_version`` 会抛（见 ``UpgradeTask._sole_component``）：主列改为读
    **固件主体**（这两列的历史语义本就是固件），CPLD 等其余组件另起一行把真值列全，
    否则"同升"的主行会静默隐藏 CPLD 走到了哪一步。
    """
    from ..core.report.reporter import component_summary  # 本地导入：--help 不该拉起报告层

    final = task.final_state.value if task.final_state else "-"
    error = task.error_code.value if task.error_code else "-"
    if len(task.components) <= 1:
        current, target = task.current_version, task.target_version
    else:
        subject = next(
            (item for item in task.components if item.component is Component.FIRMWARE),
            task.components[0],
        )
        current, target = subject.current_version, subject.target_version
    lines = [
        f"  {task.host_id:<16} {task.device_id:<28} {current or '?':<12} → "
        f"{target or '?':<12} {task.state.value:<24} {final:<18} {error}"
    ]
    if len(task.components) > 1:
        lines.append(f"      └ 组件：{component_summary(task)}")
    return lines


def _operator() -> str:
    """操作系统账号 + 主控主机名（§13.1 审计：多主控并存时定位"谁刷的"）。"""
    return operator_name()
