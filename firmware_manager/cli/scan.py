"""``fwmanager scan`` —— 设备发现（PRD §21 / §21.1）。

**只读发现，绝不写硬件**（discover-only）。输出遵循 §21"每个控制器单独打印，不合并行"。

**与 GUI 的「① 扫描设备」对齐**（2026-10-09）：给了 ``--product`` 就按所选产品
收窄发现范围（设备类型 + Adapter + 点名型号 + 固件仓库反查），与界面
``MainWindow._on_scan`` 走同一份 :func:`~firmware_manager.product_scope.scan_narrowing`；
不给就是全量搜索（与界面"不指定产品型号"一致）。

``--prime-tools`` 复现界面「★ 一键升级」里的**①′**：目标机上还没有厂商 CLI 时
扫描只能 lspci 只读发现（读不到当前固件版本、计划必然 0 台可刷），
此时先把工具铺过去再重扫一次。**默认关闭** —— 本命令的契约是"只读发现"，
把几百 MB 固件镜像搭在扫描里传是意外副作用；界面上的手动「① 扫描设备」同样不补铺
（只有一键升级链路才自动补），所以默认关闭才是与界面一致的口径。

文本表里的「厂商 / 型号」列也与界面设备页同源（:func:`~firmware_manager.product_scope.
product_label_of_row`）：原先那一列打的是 Adapter **实现类名**
（``BroadcomRAIDAdapter`` / ``PciFallback``），是内部细节，而只读兜底发现出来的设备
整列都是 ``PciFallback``，看不出机器上插的是什么卡。适配器名仍保留在
``--format json`` / ``-o`` 的发现结果里。

发现结果同时投影入库（``upsert_host`` / ``upsert_devices``），使后续 ``plan`` 与
``upgrade`` 不必重复扫全量；单个 Adapter 失败不整体失败（纯 RAID 机器必然无 sas4ircu），
但**全部**类型失败时以非零退出，让 CI 抓得住"整机连不上"。
"""

from __future__ import annotations

import json
from pathlib import Path

import click

from ..constants import (
    DEFAULT_TCP_PROBE_TIMEOUT_SECONDS,
    EXIT_ERROR,
    EXIT_OK,
    AdapterStatus,
    ErrorCode,
)
from ..product_scope import (
    build_vendor_log_mask,
    device_scope_row,
    mask_vendor_names,
    product_label_of_row,
    scan_narrowing,
    tool_priming_needed,
)
from .common import (
    firmware_repo_option,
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
from .products import (
    catalog_of,
    global_vendor_map_of,
    parse_pairs,
    product_option,
    product_version_option,
    resolve_products,
    resolve_version_plan,
)

__all__ = ["scan"]

#: 文本表的列定义 ``(表头, 列宽)``。**列宽是显示列宽**（CJK 全角算 2 列），
#: 表头与数据行共用这一份 —— 分开写就会"改了列宽只改一边"。
#:
#: 「厂商 / 型号」列取代了原先的 ``ADAPTER`` 列（对齐界面设备页的同名列）：
#: Adapter 类名（``BroadcomRAIDAdapter`` / ``PciFallback``）是内部实现细节，
#: 现场照着念的是厂商清单上的名字（``Linkdata 2230-18i``）；只读兜底发现出来的
#: 设备原先一整列都是 ``PciFallback``，看不出是什么卡。适配器名仍完整保留在
#: ``--format json`` / ``-o`` 的发现结果里（排障不受影响）。
_COLUMNS: tuple[tuple[str, int], ...] = (
    ("HOST", 20),
    ("DEVICE_ID", 28),
    ("PCI(BDF)", 16),
    ("c#", 5),
    ("TYPE", 5),
    ("厂商/型号", 32),
    ("FW", 16),
    ("HEALTH", 8),
)


def _table_width() -> int:
    """文本表总显示列宽（含列间单个空格）。"""
    return sum(width for _name, width in _COLUMNS) + len(_COLUMNS) - 1


def _render_header() -> str:
    """表头行（与数据行共用 :data:`_COLUMNS` 与 :func:`pad_display`，必然对齐）。"""
    return " ".join(pad_display(name, width) for name, width in _COLUMNS).rstrip()


def _render_device(device: object, label: str = "") -> str:
    """单设备一行（§21：不合并行，BDF 为主、c0 仅括注）。

    ``label`` 是「厂商 / 型号」的展示名，由调用方按
    :func:`~firmware_manager.product_scope.product_label_of_row` 算好传入 ——
    口径与界面设备页同源（``matched_label or 设备自报的厂商 / 型号``）。
    """
    from ..core.models.device import Device

    assert isinstance(device, Device)
    values = (
        device.host_id,
        device.device_id,
        device.pci_address or "-",
        device.controller_index_raw or "-",
        device.device_type.value,
        label or "-",
        device.firmware_version or "?",
        device.health.value,
    )
    return " ".join(
        pad_display(value, width) for value, (_name, width) in zip(values, _COLUMNS, strict=True)
    ).rstrip()


def _discover_all(ctx, target_hosts: list, *, narrowing, firmware_root) -> dict[str, object]:
    """一次完整发现（含建连短路），返回 ``host_id → AdapterResult``。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed

    from ..core.discovery.engine import DiscoveryEngine
    from ..core.models.adapter_result import AdapterResult
    from ..transport.reachability import probe_hosts, unreachable_result

    def _discover(host):
        """单台发现：任何异常都收敛成一条失败结果，绝不让一台带走整批。"""
        try:
            return DiscoveryEngine(
                host=host,
                settings=ctx.settings,
                device_types=narrowing.device_types or None,
                adapter_names=narrowing.adapter_names or None,
                preferred_models=narrowing.preferred_models or None,
                firmware_root=firmware_root,
            ).discover()
        except Exception as exc:
            return AdapterResult.failed(
                ErrorCode.DEVICE_NOT_FOUND,
                f"发现主机 {host.id} 时异常：{exc}",
            )

    # 并发按 execution.max_hosts 上界：与「固件传送」同一并发口径（I/O 密集）。
    max_workers = min(len(target_hosts), max(int(ctx.settings.execution.max_hosts or 10), 1))

    # 建连短路：先把"TCP 端口压根不通"的主机剔掉，否则它们各占一个并发额度、
    # 把 connect_timeout（默认 15s）完整耗掉（见 ``transport/reachability.py``）。
    unreachable = probe_hosts(
        target_hosts, timeout=DEFAULT_TCP_PROBE_TIMEOUT_SECONDS, workers=max_workers
    )
    if unreachable:
        click.echo(
            f"跳过 {len(unreachable)} 台 TCP 不可达的主机（不再各等一次建连超时）："
            + "、".join(sorted(unreachable))
        )
    # 短路结果与 SSH 层同形（``SSH_CONNECT_FAILED`` + ``diagnosis=ssh_unreachable``），
    # 所以下面的聚合与输出**不需要为它加任何特例**。
    results: dict[str, object] = {
        host.id: unreachable_result(host, unreachable[host.id])
        for host in target_hosts
        if host.id in unreachable
    }
    remaining = [host for host in target_hosts if host.id not in unreachable]
    if remaining:
        with ThreadPoolExecutor(max_workers=min(max_workers, len(remaining))) as pool:
            futures = {pool.submit(_discover, host): host for host in remaining}
            for future in as_completed(futures):
                host = futures[future]
                results[host.id] = future.result()
    return results


def _aggregate(ctx, target_hosts: list, results: dict[str, object]):
    """按清单原始顺序聚合与入库，返回 ``(devices, per_host, failures)``。

    保持与串行扫描逐条一致的输出顺序（完成序只影响进度，不影响数据）。
    """
    all_devices: list[object] = []
    per_host: list[dict[str, object]] = []
    failures = 0
    for host in target_hosts:
        result = results[host.id]
        devices = list(result.payload.get("devices", []))
        all_devices.extend(devices)
        ok = result.status is AdapterStatus.SUCCESS
        if not ok:
            failures += 1
        per_host.append(
            {
                "host_id": host.id,
                "hostname": host.display_name,
                "status": result.status.value,
                "error_code": result.error_code.value if result.error_code else None,
                "message": result.message,
                "devices": len(devices),
                "adapter_errors": list(result.payload.get("adapter_errors", [])),
                "adapter_error_codes": [
                    str(detail.get("error_code") or "")
                    for detail in result.payload.get("adapter_errors", [])
                ],
            }
        )
        ctx.repo.upsert_host(host)
        if devices:
            ctx.repo.upsert_devices(devices)
    return all_devices, per_host, failures


def _prime_tools(ctx, *, target_hosts: list, firmware_root: Path, version_plan) -> bool:
    """①′：把固件与厂商工具铺到目标机（对齐界面一键升级的自动补铺）。

    返回 ``True`` = 铺成功（调用方据此重扫一次）。**只补一次**由调用方保证 ——
    "铺→扫→铺"的循环会让一次误判变成无限传送。
    """
    from ..distribute import Distributor
    from .distribute import collect_bundle, drop_unreachable_hosts

    repo = ctx.firmware_repo_at(firmware_root)
    bundle = collect_bundle(repo=repo, root=firmware_root, version_plan=version_plan)
    for problem in bundle.problems:
        click.echo(f"  ⚠ {problem}", err=True)
    items = (*bundle.firmware_items, *bundle.tool_items)
    if not items:
        click.echo("  ⚠ 没有可铺的固件/工具（检查固件仓库与主控工具库）", err=True)
        return False

    reachable, unreachable = drop_unreachable_hosts(target_hosts)
    if unreachable:
        click.echo(
            f"  跳过 {len(unreachable)} 台 TCP 不可达的主机：{'、'.join(unreachable)}", err=True
        )
    if not reachable:
        return False

    known: dict[str, list] = {}
    for host in reachable:
        try:
            known[host.id] = list(ctx.repo.devices_of(host.id))
        except Exception:
            known[host.id] = []
    from ..distribution_plan import scoped_distribution

    _all, items_by_host, skipped = scoped_distribution(
        hosts=reachable,
        known_devices=known,
        firmware_pairs=bundle.firmware_pairs,
        manifests=bundle.manifests,
        tool_items=bundle.tool_items,
        tool_owners=bundle.tool_owners,
    )
    for host in reachable:
        if host.id in skipped:
            click.echo(f"  · {host.display_name}：机上没有本次选中的型号，跳过（不建连）", err=True)
    if not any(items_by_host.values()):
        return False

    report = Distributor(settings=ctx.settings).distribute(
        hosts=reachable,
        items=items,
        remote_dir=ctx.settings.execution.distribute_dir,
        progress=click.echo,
        items_by_host=items_by_host,
    )
    return not report.failed_hosts


@click.command(name="scan", help="设备发现：SSH 登录目标机，按 Adapter 采集并输出标准化 Device。")
@inventory_option
@host_file_option
@hosts_option
@product_option
@product_version_option
@firmware_repo_option
@click.option(
    "--prime-tools",
    "prime_tools",
    is_flag=True,
    help="①′：扫描后若发现「只能只读发现」（目标机缺厂商 CLI），先铺工具再重扫一次"
    "（对齐界面「★ 一键升级」的自动补铺；需同时给 --firmware）",
)
@format_option
@workspace_option
@settings_option
@click.option(
    "-o",
    "--output",
    "output",
    type=click.Path(dir_okay=False, path_type=Path),
    help="发现结果输出路径",
)
def scan(
    inventory: Path | None,
    host_file: Path | None,
    hosts: tuple[str, ...],
    product_keys: tuple[str, ...],
    product_versions: tuple[str, ...],
    firmware_repo: Path | None,
    prime_tools: bool,
    output_format: str,
    workspace: Path | None,
    settings_file: Path,
    output: Path | None,
) -> None:
    """只解析参数并交给 Core（每个控制器单独打印，不合并行，§21）。"""
    if inventory is None:
        raise click.UsageError("-i/--inventory 为必填")
    reject_mutually_exclusive(hosts=hosts, host_file=host_file)

    ctx = build_context(settings_file, workspace=workspace)
    document = ctx.inventory(inventory)
    selected = load_selected_hosts(host_file, hosts)
    target_hosts = ctx.hosts_of(document, selected=selected)

    if not target_hosts:
        msg = "没有启用且被选中的主机可扫描（检查清单 enabled 与 --hosts）"
        raise click.ClickException(msg)

    # 按所选产品收窄（对齐界面「① 扫描设备」）。不点名 = 全量搜索。
    products = ()
    catalog = None
    if product_keys:
        catalog = catalog_of(ctx)
        products = resolve_products(catalog, product_keys)
    narrowing = scan_narrowing(products)
    if narrowing.active:
        labels = "、".join(sorted({item.value.upper() for item in narrowing.device_types}))
        click.echo(
            f"按产品收窄发现范围：{labels} 类设备"
            f"（Adapter：{'、'.join(narrowing.adapter_names) or '全部'}）",
            err=True,
        )

    firmware_root = Path(firmware_repo) if firmware_repo is not None else None
    results = _discover_all(ctx, target_hosts, narrowing=narrowing, firmware_root=firmware_root)
    all_devices, per_host, failures = _aggregate(ctx, target_hosts, results)

    # ---- ①′：目标机缺厂商 CLI 时，先铺工具再重扫一次（只补一次）----
    if prime_tools and products and firmware_root is not None:
        rows = [device_scope_row(device) for device in all_devices]
        adapter_failures = [
            {"host_id": item["host_id"], "adapter_error_codes": item["adapter_error_codes"]}
            for item in per_host
        ]
        if tool_priming_needed(
            scan_rows=rows,
            products=products,
            catalog=catalog,
            only=tuple(item.key for item in products),
            adapter_failures=adapter_failures,
        ):
            tools = "、".join(sorted({item.tool for item in products if item.tool}))
            click.echo(
                f"①′ 目标机上还没有厂商 CLI（{tools or '厂商工具'}）：本次只有 lspci 只读发现，"
                "读不到当前固件版本、也无法刷写。\n"
                "      先把工具铺过去，再自动重扫一次（本流程只补这一次）。",
                err=True,
            )
            try:
                version_plan = resolve_version_plan(
                    products,
                    parse_pairs(product_versions, flag="--product-version"),
                    root=firmware_root,
                )
            except click.UsageError as exc:
                click.echo(f"  ⚠ 无法确定要铺哪个版本：{exc}", err=True)
            else:
                if _prime_tools(
                    ctx,
                    target_hosts=target_hosts,
                    firmware_root=firmware_root,
                    version_plan=version_plan,
                ):
                    click.echo("①′ 工具已铺好，重新扫描（这次应当能读到固件版本）…", err=True)
                    results = _discover_all(
                        ctx, target_hosts, narrowing=narrowing, firmware_root=firmware_root
                    )
                    all_devices, per_host, failures = _aggregate(ctx, target_hosts, results)
                else:
                    click.echo("✗ 厂商 CLI 没能铺到目标机，本次仍以只读发现的结果为准。", err=True)
    elif prime_tools:
        # 前置参数不全时必须**开口**（P1-14）：静默忽略一条用户明确下达的指令，
        # 现场表现是“我加了 --prime-tools，工具照样没铺”，然后去查网络与权限，
        # 而真因只是漏了 --firmware / --product。
        missing = []
        if not products:
            missing.append("--product（用来确定要铺哪些厂商的工具）")
        if firmware_root is None:
            missing.append("--firmware（用来确定工具包从哪个仓库取）")
        click.echo(f"⚠ --prime-tools 未执行：缺少 {'、'.join(missing)}。", err=True)

    if output is not None:
        payload = {
            "hosts": per_host,
            "devices": [d.model_dump(mode="json") for d in all_devices],  # type: ignore[attr-defined]
        }
        target = Path(output)
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
            newline="",
        )

    if output_format == "json":
        click.echo(
            json.dumps(
                {
                    "hosts": per_host,
                    "devices": [d.model_dump(mode="json") for d in all_devices],  # type: ignore[attr-defined]
                    "devices_total": len(all_devices),
                    "products": [item.key for item in products],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        # 「厂商 / 型号」列与界面设备页同源：命中产品表且 PCI 身份对得上时用产品表的
        # 名字（权威），否则用设备自报的厂商 / 型号。没点名产品时 ``catalog`` 为
        # ``None``，退化成"设备自报"—— 与界面"没选型号"时的显示一致。
        keys = tuple(item.key for item in products)
        # 人类可读回显里的 **Adapter 类名**会带出真实厂商名（``SugonIBAdapter: 厂商工具…``），
        # 与界面日志出口同一口径按 ``display_vendor`` 洗掉。**机器接口**（上面的
        # ``--format json`` / ``-o`` 写盘）不洗：那是下游解析与发给厂商排障的原始数据。
        # 没点名产品时 ``catalog`` 为 ``None``，补读一次全表来建掩码（与界面总按全表洗一致）。
        _mask_source = catalog if catalog is not None else catalog_of(ctx)
        # 合并全局厂商脱敏表（config/vendor_mask.yaml）：型号被注释 / 未点名时，硬件驱动
        # 发现仍会回填真实厂商名，那张按厂商声明、独立存活的表才兜得住（与界面同一口径）。
        vendor_mask = build_vendor_log_mask(_mask_source.products, extra=global_vendor_map_of(ctx))
        click.echo(_render_header())
        click.echo("-" * _table_width())
        for device in all_devices:
            label = product_label_of_row(
                device_scope_row(device), catalog, only=keys, vendor_mask=vendor_mask
            )
            click.echo(_render_device(device, label))
        click.echo("-" * _table_width())
        click.echo(
            f"hosts={len(target_hosts)}  devices={len(all_devices)}  host_failures={failures}"
        )
        for item in per_host:
            errors = item["adapter_errors"]
            if not errors:
                continue
            click.echo(
                f"  注 {item['host_id']}：部分 Adapter 未成功（{len(errors)} 项），其余类型已继续"
            )
            for detail in errors:
                detail_line = mask_vendor_names(
                    f"{detail['adapter']}: {detail['message']}", vendor_mask
                )
                click.echo(f"      · {detail_line}")
            missing_tools = [
                mask_vendor_names(str(detail["adapter"]), vendor_mask)
                for detail in errors
                if str(detail.get("error_code") or "") == ErrorCode.TOOL_MISSING.value
            ]
            if not missing_tools:
                continue
            if item["devices"] == 0:
                # 最常见的现场成因：目标机干净，没有厂商 CLI，于是连一个设备都认不出来。
                # 这里直接给可执行的动作，而不是让用户对着"TOOL_MISSING"去猜。
                click.echo(
                    f"      → 该主机一个设备都没认出来，且缺厂商工具（{'、'.join(missing_tools)}）。"
                    "用 `fwmanager distribute`（或界面上的「固件及工具传送」）把工具送到目标机，"
                    "再重新扫描；已分发的工具会被 Adapter 自动优先使用。"
                    "（`fwmanager scan --prime-tools --firmware <仓库> --product <型号>` 可一步做掉。）"
                )
            else:
                # 有设备认出来时说"全部 Adapter 都缺工具"是错的（会让人以为整机没戏）：
                # 实际是"这几类 Adapter 跳过了"，只有那几类厂商的卡才受影响。
                click.echo(
                    f"      → 另有 {len(missing_tools)} 类 Adapter 因缺工具跳过"
                    f"（{'、'.join(missing_tools)}）。若这台机器上还有对应厂商的卡，"
                    "用 `fwmanager distribute` 送工具后重扫；已认出的设备不受影响。"
                )

    # 全部主机都失败 = 整批不可用，必须非零退出（部分失败仍算成功，见模块 docstring）
    if failures == len(target_hosts):
        raise SystemExit(EXIT_ERROR)
    raise SystemExit(EXIT_OK)
