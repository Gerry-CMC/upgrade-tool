"""``fwmanager driver`` —— 产品卡内核驱动的**安装/升级**（主机级，每主机 × 每驱动一条）。

与固件命令刻意不共用任何执行件：

* 不进固件 Job / FSM / SQLite 任务表；产物只落 ``<workspace>/logs/DRV-<时间>-<主控>-<seq>/``
  （``summary.csv`` / ``result.json`` / 每主机一份 ``<host_id>.log``）；
* 只做「安装/升级 + 安装后版本校验」，**不含卸载 / 降级 / 回滚**；**默认不自动重启**
  （``--reboot`` 显式开启：主机有驱动装成则重启一次，回环后复验运行版本）；
* 卡下系统（操作系统所在盘挂在受管卡下）一律阻断，不做 ``.ko`` 拷贝 / initramfs 重建。

三个子命令：

* ``driver scan``：只读探针 + 按仓库给的结论（什么都不会装）；
* ``driver install``：同样的探针与决策表，``--dry-run`` 只出计划，不加则真装；
* ``driver upload``：把本地 rpm/deb 入库（建目录 / 写 driver.yaml / 重建 DRIVERS.sha256）。

范围由**驱动目标矩阵**决定（``--matrix``，缺省 = 仓库全量 latest）：矩阵里每个
``vendor/module`` 在各 OS 键上钉哪个版本，计划就按它走；``-v`` 只是过滤。
``--product``（可多次）把范围再收窄到「升级配置里选中的产品型号」：只保留这些型号所属
厂商的驱动，且主机上必须真有选中型号的卡（按 PCI 身份比，否则阻断 ``CARD_NOT_SELECTED``）；
不给 ``--product`` = 不过滤（与旧行为一致）。
"""

from __future__ import annotations

import json
from collections.abc import Sequence
from pathlib import Path
from socket import gethostname

import click

from ..constants import EXIT_ERROR, EXIT_OK
from ..drivers.models import DRIVER_CODE_LABELS
from ..drivers.planner import DriverPlanEntry, narrow_hosts, plan_matrix, prescreen_hosts
from ..drivers.products import ProductScope
from ..drivers.repository import DriverRepository
from ..drivers.service import (
    modules_for_specs,
    new_driver_job_id,
    package_names_for_specs,
    pci_by_host,
    pci_ids_by_host,
    probe_hosts,
)
from ..drivers.targets import DEFAULT_TARGETS_DIR, DriverTargetsError, build_scope
from .common import (
    format_option,
    host_file_option,
    hosts_option,
    inventory_option,
    load_selected_hosts,
    pad_display,
    reject_mutually_exclusive,
    settings_option,
)
from .context import build_context, workspace_option
from .products import catalog_of, product_option, resolve_products

_COLUMNS: tuple[str, ...] = (
    "主机",
    "厂商",
    "模块",
    "OS 键",
    "包管理器",
    "已装版本",
    "目标版本",
    "动作",
    "说明",
)

drivers_option = click.option(
    "--drivers",
    "drivers_root",
    type=click.Path(exists=False, file_okay=False, path_type=Path),
    default=Path("drivers"),
    show_default=True,
    help="驱动包仓库根目录（含 DRIVERS.sha256）",
)

matrix_option = click.option(
    "--matrix",
    "matrix_ref",
    default="",
    show_default=False,
    help="驱动目标矩阵（名字=config/driver_targets/<名>.yaml，或直接给路径）；缺省=仓库全量 latest",
)


def _product_scope(ctx, keys: tuple[str, ...]) -> ProductScope:
    """``--product`` → :class:`ProductScope`（空 = 不过滤；未知/停用键直接报错，与固件侧同口径）。"""
    if not tuple(key for key in keys if str(key or "").strip()):
        return ProductScope()
    return ProductScope.from_products(resolve_products(catalog_of(ctx), keys, flag="--product"))


def _echo_scope_note(
    scope: ProductScope, *, dropped: Sequence[str] = (), output_format: str = "table"
) -> None:
    """把本次「选中产品型号范围」先说清（没选型号时不打，输出与旧版一致）。

    被排除的主机（没有选中型号的卡）也点名 —— 否则「怎么少了几台主机」没法对账。
    ``--format json`` 时走 stderr —— stdout 只能是 JSON。
    """
    if not scope.active:
        return
    note = scope.describe()
    if dropped:
        note += f"；已排除 {len(dropped)} 台没有该型号卡的主机（{'、'.join(dropped)}）"
    click.echo(f"范围：{note}", err=output_format.lower() == "json")


def _repository(root: Path) -> DriverRepository:
    """打开驱动仓库并体检；有问题直接报错退出（不带着坏仓库往下走）。"""
    repo = DriverRepository(root)
    problems = repo.verify()
    if problems:
        detail = "\n  ".join(problems)
        msg = f"驱动仓库校验未通过：{root}\n  {detail}"
        raise click.ClickException(msg)
    return repo


def _rows(entries: tuple[DriverPlanEntry, ...], probes: dict[str, object]) -> list[tuple[str, ...]]:
    rows: list[tuple[str, ...]] = []
    for entry in entries:
        probe = probes.get(entry.host_id)
        pkg_manager = getattr(probe, "pkg_manager", "") or "-"
        action = entry.action if entry.code is None else f"{entry.action}/{entry.code.value}"
        rows.append(
            (
                entry.host_id,
                entry.vendor,
                entry.module,
                entry.os_key or "-",
                pkg_manager,
                entry.installed_version or "-",
                entry.target_version or "-",
                action,
                entry.reason,
            )
        )
    return rows


def _print_plan(
    entries: tuple[DriverPlanEntry, ...], probes: dict[str, object], *, output_format: str
) -> None:
    if output_format.lower() == "json":
        payload = [
            {
                "host_id": entry.host_id,
                "vendor": entry.vendor,
                "module": entry.module,
                "os_key": entry.os_key,
                "installed_version": entry.installed_version,
                "target_version": entry.target_version,
                "action": entry.action,
                "code": entry.code.value if entry.code else None,
                "code_label": DRIVER_CODE_LABELS.get(entry.code) if entry.code else None,
                "reason": entry.reason,
            }
            for entry in entries
        ]
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return

    _echo_rows(_rows(entries, probes))


def _echo_rows(rows: list[tuple[str, ...]]) -> None:
    """按 ``_COLUMNS`` 打文本表（驱动仓库不可用时的降级输出也走这里）。"""
    widths = [
        max(len(_COLUMNS[i]), *(len(row[i]) for row in rows)) if rows else len(_COLUMNS[i])
        for i in range(len(_COLUMNS))
    ]
    header = "  ".join(pad_display(name, widths[i]) for i, name in enumerate(_COLUMNS))
    click.echo(header)
    for row in rows:
        click.echo("  ".join(pad_display(value, widths[i]) for i, value in enumerate(row)))


def _repo_unavailable_hint(problem: str, drivers_root: Path) -> str:
    """驱动仓库不可用时的可执行提示（两处共用一份文案：CLI 与 GUI）。"""
    return (
        f"驱动仓库不可用：{problem}。请把驱动包放到 "
        f"{drivers_root}/<厂商>/<模块>/<os_key>/<版本>/（driver.yaml + 包文件）后运行 "
        "python scripts/build_driver_index.py <驱动仓库>"
    )


def _print_summary(entries: tuple[DriverPlanEntry, ...], *, output_format: str) -> None:
    """一行汇总。``--format json`` 时走 stderr —— stdout 只能是 JSON。"""
    plan = sum(1 for e in entries if e.action == "INSTALL")
    blocked = sum(1 for e in entries if e.code is not None)
    text = f"计划：{len(entries)} 台主机，待安装/升级 {plan} 台，阻断/跳过 {blocked} 台"
    click.echo(text, err=output_format.lower() == "json")


@click.group(
    name="driver",
    help=(
        "产品卡内核驱动（rpm/deb）：主机级安装与升级"
        "（不含卸载/降级/回滚；默认不重启，--reboot 可选安装后重启并复验）。"
    ),
)
def driver() -> None:
    """驱动子命令组。"""


def _report_repo_unavailable(
    target_hosts, problems: tuple[str, ...], ctx, drivers_root: Path, *, output_format: str
) -> None:
    """驱动仓库不可用：**仍探测主机侧**（OS 键 / 包管理器），但不下任何结论。

    只读、无害：主机连不上就记 ``HOST_PROBE_FAILED`` 级别的事实，不抛异常。
    """
    problem = "；".join(problems[:2])
    probes = probe_hosts(target_hosts, modules=(), settings=ctx.settings)
    if output_format.lower() == "json":
        payload = [
            {
                "host_id": host.id,
                "os_key": (getattr(probes.get(host.id), "os_key", "") or None),
                "pkg_manager": (getattr(probes.get(host.id), "pkg_manager", "") or None),
                "action": None,
                "code": "DRIVER_REPO_UNAVAILABLE",
                "reason": _repo_unavailable_hint(problem, drivers_root),
            }
            for host in target_hosts
        ]
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
    else:
        rows = [
            (
                host.id,
                "-",
                "-",
                (getattr(probes.get(host.id), "os_key", "") or "-"),
                (getattr(probes.get(host.id), "pkg_manager", "") or "-"),
                "-",
                "-",
                "-",
                _repo_unavailable_hint(problem, drivers_root),
            )
            for host in target_hosts
        ]
        _echo_rows(rows)
    click.echo(_repo_unavailable_hint(problem, drivers_root), err=True)


@driver.command(
    name="scan",
    help="只读探测：每台主机的 OS 键、已装驱动版本、启动盘归属，并按仓库给出结论。",
)
@inventory_option
@drivers_option
@hosts_option
@host_file_option
@matrix_option
@click.option(
    "-v", "--vendor", "vendors", multiple=True, help="只看这些厂商（缺省=仓库里全部厂商）"
)
@product_option
@format_option
@workspace_option
@settings_option
def driver_scan(
    inventory: Path | None,
    drivers_root: Path,
    hosts: tuple[str, ...],
    host_file: Path | None,
    matrix_ref: str,
    vendors: tuple[str, ...],
    product_keys: tuple[str, ...],
    output_format: str,
    workspace: Path | None,
    settings_file: Path,
) -> None:
    """只读探测（不装、不传、不写硬件）。"""
    if inventory is None:
        raise click.UsageError("-i/--inventory 为必填")
    reject_mutually_exclusive(hosts=hosts, host_file=host_file)

    ctx = build_context(settings_file, workspace=workspace)
    scope = _product_scope(ctx, product_keys)
    document = ctx.inventory(inventory)
    selected = load_selected_hosts(host_file, hosts)
    target_hosts = ctx.hosts_of(document, selected=selected)
    repo = DriverRepository(drivers_root)
    problems = repo.verify()
    if problems:
        _report_repo_unavailable(
            target_hosts, problems, ctx, drivers_root, output_format=output_format
        )
        raise SystemExit(EXIT_ERROR)
    if not repo.drivers():
        _report_repo_unavailable(
            target_hosts,
            ("驱动仓库是空的（没有任何 driver.yaml）",),
            ctx,
            drivers_root,
            output_format=output_format,
        )
        raise SystemExit(EXIT_ERROR)

    try:
        matrix = build_scope(
            repo,
            matrix_ref=matrix_ref,
            vendors=vendors,
            targets_dir=DEFAULT_TARGETS_DIR,
            product_scope=scope,
        )
    except DriverTargetsError as exc:
        raise click.ClickException(str(exc)) from exc
    modules = modules_for_specs(repo, matrix.specs)
    # 选了产品型号：先用设备台账预筛（台账里明明没有该型号卡的主机不再开 SSH），
    # 探不到的照旧探；探测完再由 narrow_hosts 用真机 PCI 表复核。
    device_pci = pci_ids_by_host(target_hosts, ctx.repo.devices_of) if scope.active else {}
    probe_targets, prescreened = prescreen_hosts(target_hosts, device_pci, scope)
    probes = probe_hosts(
        probe_targets,
        modules=modules,
        settings=ctx.settings,
        package_names=package_names_for_specs(repo, matrix.specs, modules),
    )
    in_scope, dropped_hosts = narrow_hosts(probe_targets, probes, scope)
    pci_by = pci_by_host(in_scope, matrix.vendors(), ctx.repo.devices_of)
    entries = plan_matrix(
        in_scope,
        specs=matrix.specs,
        repository=repo,
        probes=probes,
        pci_by=pci_by,
        product_scope=scope,
    )
    _echo_scope_note(scope, dropped=prescreened + dropped_hosts, output_format=output_format)
    _print_plan(entries, probes, output_format=output_format)
    _print_summary(entries, output_format=output_format)


@driver.command(
    name="install",
    help="安装/升级驱动：上传包 → 包管理器安装 → 模块版本校验（默认不重启；--reboot 安装后重启并复验）。",
)
@inventory_option
@drivers_option
@hosts_option
@host_file_option
@matrix_option
@click.option(
    "-v", "--vendor", "vendors", multiple=True, help="只处理这些厂商（缺省=矩阵里的全部厂商）"
)
@product_option
@click.option("--dry-run", is_flag=True, help="只出计划（探针 + 决策），不上传、不安装")
@click.option(
    "--reboot",
    is_flag=True,
    help="安装成功后重启主机并等回环，再复验运行版本（默认不重启；会断开该主机的所有会话）",
)
@click.option("--yes", is_flag=True, help="不询问确认")
@format_option
@workspace_option
@settings_option
def driver_install(
    inventory: Path | None,
    drivers_root: Path,
    hosts: tuple[str, ...],
    host_file: Path | None,
    matrix_ref: str,
    vendors: tuple[str, ...],
    product_keys: tuple[str, ...],
    dry_run: bool,
    reboot: bool,
    yes: bool,
    output_format: str,
    workspace: Path | None,
    settings_file: Path,
) -> None:
    """真装：上传 → 包管理器安装 → 版本校验；``--dry-run`` 只出计划。"""
    if inventory is None:
        raise click.UsageError("-i/--inventory 为必填")
    reject_mutually_exclusive(hosts=hosts, host_file=host_file)

    ctx = build_context(settings_file, workspace=workspace)
    scope = _product_scope(ctx, product_keys)
    document = ctx.inventory(inventory)
    selected = load_selected_hosts(host_file, hosts)
    target_hosts = ctx.hosts_of(document, selected=selected)
    repo = _repository(drivers_root)

    try:
        matrix = build_scope(
            repo,
            matrix_ref=matrix_ref,
            vendors=vendors,
            targets_dir=DEFAULT_TARGETS_DIR,
            product_scope=scope,
        )
    except DriverTargetsError as exc:
        raise click.ClickException(str(exc)) from exc
    modules = modules_for_specs(repo, matrix.specs)
    # 选了产品型号：先用设备台账预筛（台账里明明没有该型号卡的主机不再开 SSH），
    # 探不到的照旧探；探测完再由 narrow_hosts 用真机 PCI 表复核。
    device_pci = pci_ids_by_host(target_hosts, ctx.repo.devices_of) if scope.active else {}
    probe_targets, prescreened = prescreen_hosts(target_hosts, device_pci, scope)
    probes = probe_hosts(
        probe_targets,
        modules=modules,
        settings=ctx.settings,
        package_names=package_names_for_specs(repo, matrix.specs, modules),
    )
    in_scope, dropped_hosts = narrow_hosts(probe_targets, probes, scope)
    pci_by = pci_by_host(in_scope, matrix.vendors(), ctx.repo.devices_of)
    entries = plan_matrix(
        in_scope,
        specs=matrix.specs,
        repository=repo,
        probes=probes,
        pci_by=pci_by,
        product_scope=scope,
    )

    _echo_scope_note(scope, dropped=prescreened + dropped_hosts, output_format=output_format)
    _print_plan(entries, probes, output_format=output_format)
    _print_summary(entries, output_format=output_format)

    if dry_run:
        click.echo("（--dry-run：未上传、未安装）", err=True)
        return

    installable = tuple(e for e in entries if e.action == "INSTALL")
    if not installable:
        click.echo("没有需要安装/升级的主机。", err=True)
        return

    if not yes:
        drivers = ", ".join(spec.driver_key for spec in matrix.specs)
        host_count = len({e.host_id for e in installable})
        scope_note = f"，{scope.describe()}" if scope.active else ""
        reboot_note = "，安装成功后将重启主机并复验运行版本" if reboot else ""
        click.confirm(
            f"将在 {host_count} 台主机上执行 {len(installable)} 个驱动任务"
            f"（{drivers}{scope_note}{reboot_note}），继续？",
            abort=True,
        )

    job_id = new_driver_job_id(layout=ctx.layout, controller_host=gethostname())
    hosts_by_id = {host.id: host for host in target_hosts}
    from ..drivers.executor import render_result_line, run_driver_job

    job = run_driver_job(
        job_id=job_id,
        entries=entries,
        hosts=hosts_by_id,
        settings=ctx.settings,
        layout=ctx.layout,
        reboot=reboot,
    )
    for task in job.tasks:
        click.echo(render_result_line(task))
    click.echo(f"产物目录：{ctx.layout.job_dir(job.job_id)}")

    blocked = sum(1 for e in entries if e.code is not None)
    if job.failed or blocked:
        raise SystemExit(EXIT_ERROR)
    raise SystemExit(EXIT_OK)


@driver.command(
    name="upload",
    help="把本地 rpm/deb 驱动包批量入库（可一次多个 OS 版本）：建目录 → 写 driver.yaml → 重建 DRIVERS.sha256。",
)
@drivers_option
@click.option(
    "--package",
    "package_files",
    multiple=True,
    type=click.Path(exists=True, dir_okay=False, path_type=Path),
    help="要入库的 .rpm / .deb（可重复；版本 / OS 键缺省按每个包的文件名推断）",
)
@click.option(
    "--dir",
    "folder",
    type=click.Path(exists=True, file_okay=False, path_type=Path),
    default=None,
    help="厂商发布目录（递归找 .rpm/.deb，跳过 bootable/ disks/ windows/；模块 / OS 键按每包自动带出）",
)
@click.option("--vendor", "vendor", required=True, help="厂商（大小写随便，目录用小写）")
@click.option(
    "--module",
    "module",
    default="",
    help="内核模块名（modinfo 查的那个，如 ps3stor）；--dir 时留空 = 每包按包名各自推导",
)
@click.option("--os-key", "os_key", default="", help="统一指定 OS 键（缺省按每个包文件名推断）")
@click.option(
    "--version", "driver_version", default="", help="统一指定驱动版本（缺省按每个包文件名推断）"
)
@click.option(
    "--pci-id",
    "pci_ids",
    multiple=True,
    help="支持的产品卡 PCI 身份，可重复：1000:10e2 或 1000:10e2:1000:4010（缺省 = 不限卡）",
)
@click.option("--name", "package_name", default="", help="包名（缺省按每个包文件名推导）")
def driver_upload(
    drivers_root: Path,
    package_files: tuple[Path, ...],
    folder: Path | None,
    vendor: str,
    module: str,
    os_key: str,
    driver_version: str,
    pci_ids: tuple[str, ...],
    package_name: str,
) -> None:
    """本地包入库（纯文件操作，不需要 inventory / 主机 / SSH）。"""
    from ..drivers.importer import build_import_rows
    from ..drivers.publish import DriverDraft, guess_driver_fields, guess_os_key, publish_drivers

    if folder is not None and (os_key.strip() or driver_version.strip()):
        raise click.UsageError("--dir 时 OS 键 / 版本按每个包自动推，不要再给 --os-key / --version")

    drafts: list[DriverDraft] = []
    missing: list[str] = []
    skipped: list[str] = []
    if folder is not None:
        for row in build_import_rows(folder, module=module):
            if not row.keep:
                skipped.append(f"{row.package_file.name}（{row.note}）")
                continue
            drafts.append(
                DriverDraft(
                    vendor=vendor,
                    module=row.module,
                    version=row.version,
                    os_key=row.os_key,
                    package_file=row.package_file,
                    package_name=row.package_name,
                    pci_ids=tuple(pci_ids),
                )
            )
        if skipped:
            click.echo(f"跳过 {len(skipped)} 个包：", err=True)
            for line in skipped:
                click.echo(f"  - {line}", err=True)
        if not drafts:
            raise click.ClickException(f"目录里没有可入库的驱动包：{folder}")
    for path in package_files:
        _name, guessed_version, arch = guess_driver_fields(path.name)
        key = os_key.strip().lower() or guess_os_key(path.name, arch)
        version = driver_version.strip() or guessed_version
        guess_module = module.strip()
        if not guess_module:
            missing.append(f"{path.name}（缺 --module）")
            continue
        if not key or not version:
            missing.append(path.name)
            continue
        drafts.append(
            DriverDraft(
                vendor=vendor,
                module=guess_module,
                version=version,
                os_key=key,
                package_file=path,
                package_name=package_name,
                pci_ids=tuple(pci_ids),
            )
        )
    if not drafts and not package_files and folder is None:
        raise click.UsageError("至少给一个 --package 或 --dir")
    if missing:
        raise click.ClickException(
            "这些包推不出 OS 键或版本，请用 --os-key / --version 指定或改名：" + ", ".join(missing)
        )
    try:
        results = publish_drivers(drivers_root, drafts)
    except Exception as exc:
        raise click.ClickException(str(exc)) from exc
    for result in results:
        click.echo(f"已入库：{result.manifest_path}")
        click.echo(f"包：{result.package_path}")
        click.echo(f"索引：{result.index_path}（{result.index_entries} 条）")
        if result.overwritten:
            click.echo("（同名版本已覆盖）")


__all__ = ["driver"]
