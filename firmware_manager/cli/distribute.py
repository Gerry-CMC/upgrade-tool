"""``fwmanager distribute`` —— 把固件与工具**分发**到目标机的指定目录（"铺料"）。

**为什么它不是一个 Task**：分发只发生文件传输，设备一个字节都没被写 ——
没有 FLASH_BOUNDARY、没有预检、没有计数守恒，失败了也不该回滚。
把它塞进升级链路会让它变成一个"随时会失败、失败还要不要回滚"的任务，
而它与"刷哪张卡"其实毫无关系。

**它解决的两个现场问题**：

1. 目标机上没有厂商 CLI（``storcli64`` / ``arcconf`` / ``ps3cli``…）——
   先把工具送上去；
2. 固件镜像几百 MB —— 在正式刷写窗口之前先铺好料，别让升级卡在传输上。

**与 GUI 第 ③ 步（「固件及工具传送」）同一份实现**（2026-10-09 对齐）：

* 待传内容由**点名的产品 + 目标版本**决定（``--product`` / ``--product-version``），
  工具默认从**主控工具库**（``<固件仓库>/tools/``）取 —— 不再是逐个 ``--tool`` 找路径；
* 按主机拆范围（:func:`~firmware_manager.distribution_plan.scoped_distribution`）：
  只把固件送给"机上有这款卡"的主机，厂商 CLI 跟着它的卡走；
* 本次**连不上**的主机在范围判定之前就剔掉（与 GUI 同一理由：库内那张"机上有这款卡"
  的账是上次扫描的残留，连不上的机器既送不进去也刷不了）。

旧的"整批广播"口径仍可用：不给 ``--product`` 时按 ``--manifest-id``（或全量仓库）
+ ``--tool`` 显式路径分发，与改动前逐字一致。

退出码：``0`` 全部主机成功；``1`` 有主机失败（与 §21.1 的通用失败一致）；
``2`` 参数误用（如目录不是绝对路径）。
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path

import click

from ..bandwidth import recorder
from ..constants import DEFAULT_TCP_PROBE_TIMEOUT_SECONDS, EXIT_ERROR, EXIT_OK
from ..distribute import (
    Distributor,
    collect_firmware_pairs,
    collect_tool_items,
    resolve_remote_dir,
)
from ..distribution_plan import (
    firmware_distribution_items,
    product_tool_items,
    scoped_distribution,
)
from ..product_scope import (
    build_vendor_log_mask,
    manifest_of_product,
    mask_vendor_names,
)
from .common import (
    format_option,
    host_file_option,
    hosts_option,
    inventory_option,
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

__all__ = ["collect_bundle", "distribute", "drop_unreachable_hosts"]


@dataclass(frozen=True, slots=True)
class DistributionBundle:
    """一次传送的待发内容（固件对子 / 工具项 / 工具归属 / 取件问题）。

    ``firmware_pairs`` 是 ``((manifest, item), ...)`` —— 固件项与它自己的 Manifest
    必须成对携带，调用方再不能按位置 ``zip``（缺件时会错配，见
    :func:`~firmware_manager.distribution_plan.firmware_distribution_items`）。
    ``firmware_items`` 只是"清单 / 报告"用的投影。
    """

    firmware_pairs: tuple = ()
    #: 解析到的**全量** Manifest（工具取件与归属判定用；可与 firmware_pairs 不等长，
    #: 缺镜像的 manifest 仍在这里，只是没有对应的 item）。
    manifests: tuple = ()
    tool_items: tuple = ()
    tool_owners: dict = field(default_factory=dict)
    problems: tuple[str, ...] = ()

    @property
    def firmware_items(self) -> tuple:
        return tuple(item for _manifest, item in self.firmware_pairs)


def collect_bundle(
    *,
    repo,
    root: Path | None,
    version_plan: tuple = (),
    manifest_ids: tuple[str, ...] = (),
    all_firmware: bool = False,
    explicit_tools: tuple[Path, ...] = (),
    use_library: bool = True,
) -> DistributionBundle:
    """组装待传内容。两条口径并存，由调用方选：

    * **点名口径**（``version_plan`` 非空，= GUI 第 ③ 步）—— 固件按"产品 + 目标版本"
      取，工具按这些固件的 ``upgrade.tool`` 从主控工具库取；
    * **显式口径**（``manifest_ids`` / ``all_firmware`` / ``explicit_tools``）——
      改动前的 CLI 行为，逐项点名，不做任何推断。

    两条可叠加（例如点名产品 + 额外补一个工具文件）。
    """
    problems: list[str] = []
    firmware_pairs: tuple = ()
    manifests: tuple = ()

    if version_plan:
        firmware_pairs, manifests, fw_problems = firmware_distribution_items(
            repo,
            version_plan,
            lambda product, version: manifest_of_product(repo, root, product, version),
        )
        problems.extend(fw_problems)
    elif repo is not None and (manifest_ids or all_firmware):
        loaded = list(repo.load_all())
        if manifest_ids:
            wanted = set(manifest_ids)
            loaded = [item for item in loaded if item.id in wanted]
            missing = wanted - {item.id for item in loaded}
            if missing:
                raise click.ClickException(
                    f"仓库里找不到这些 manifest id：{'、'.join(sorted(missing))}"
                )
        manifests = tuple(loaded)
        firmware_pairs = collect_firmware_pairs(repo, manifests)

    tool_items: tuple = ()
    tool_owners: dict = {}
    if use_library and manifests:
        tool_items, tool_problems, tool_owners = product_tool_items(root, manifests)
        problems.extend(tool_problems)
    if explicit_tools:
        tool_items = (*tool_items, *collect_tool_items(explicit_tools))

    return DistributionBundle(
        firmware_pairs=tuple(firmware_pairs),
        manifests=tuple(manifests),
        tool_items=tuple(tool_items),
        tool_owners=dict(tool_owners),
        problems=tuple(problems),
    )


def drop_unreachable_hosts(hosts: list, *, workers: int = 10) -> tuple[list, list[str]]:
    """剔除**当前 TCP 压根不通**的主机，返回 ``(保留的主机, 被剔除的 host_id)``。

    GUI 用的是"最近一次扫描的 SSH 结论"（它手里有那份状态）；CLI 的 ``distribute``
    是独立进程，没有那次扫描的结果，于是**现探一次 TCP**（同一份
    :mod:`firmware_manager.transport.reachability`）。

    判据是安全的：SSH 跑在 TCP 上，TCP 都握不上手就不可能建立会话。
    这么做是为了对齐 GUI 的意图 —— 那几台机器 ② 早就排除在计划外、④ 也刷不了它们，
    让它们把第 ③ 步拖成"未全部成功"，只会把整批卡在一台本来就刷不了的机器上。
    """
    from ..transport.reachability import probe_hosts

    if not hosts:
        return list(hosts), []
    unreachable = probe_hosts(
        hosts, timeout=DEFAULT_TCP_PROBE_TIMEOUT_SECONDS, workers=max(1, min(workers, len(hosts)))
    )
    if not unreachable:
        return list(hosts), []
    kept = [host for host in hosts if host.id not in unreachable]
    return kept, sorted(unreachable)


@click.command(
    name="distribute",
    help="固件与工具分发：把镜像/厂商工具送到目标机的指定目录（不触碰设备）。",
)
@inventory_option
@host_file_option
@hosts_option
@product_option
@product_version_option
@click.option(
    "--firmware",
    "firmware_root",
    type=click.Path(file_okay=False, path_type=Path),
    help="固件仓库根目录（含 MANIFESTS.sha256）；给了 --product 时按点名版本取件，"
    "否则按 --manifest-id 或全量分发镜像",
)
@click.option(
    "--manifest-id",
    "manifest_ids",
    multiple=True,
    help="只分发指定的 manifest id（可重复）；不传则分发仓库里全部已入库固件",
)
@click.option(
    "--tool",
    "tool_paths",
    multiple=True,
    type=click.Path(dir_okay=False, exists=True, path_type=Path),
    help="额外分发的厂商工具文件（可重复）。**默认不必给**：工具会自动从主控工具库取",
)
@click.option(
    "--no-library-tools",
    "no_library_tools",
    is_flag=True,
    help="不从主控工具库自动取工具（只发 --tool 显式给出的那些）",
)
@click.option(
    "--remote-dir",
    "remote_dir",
    default=None,
    help="目标机上的目录（绝对路径）。默认取配置里的 execution.distribute_dir",
)
@click.option("--dry-run", is_flag=True, help="只列出将要传送的文件与主机，不做任何传输")
@format_option
@workspace_option
@settings_option
def distribute(
    inventory: Path | None,
    host_file: Path | None,
    hosts: tuple[str, ...],
    product_keys: tuple[str, ...],
    product_versions: tuple[str, ...],
    firmware_root: Path | None,
    manifest_ids: tuple[str, ...],
    tool_paths: tuple[Path, ...],
    no_library_tools: bool,
    remote_dir: str | None,
    dry_run: bool,
    output_format: str,
    workspace: Path | None,
    settings_file: Path,
) -> None:
    """解析参数 → 组装待分发项 → 按主机拆范围 → 交给 :class:`Distributor`。"""
    if inventory is None:
        raise click.UsageError("-i/--inventory 为必填")
    reject_mutually_exclusive(hosts=hosts, host_file=host_file)

    ctx = build_context(settings_file, workspace=workspace)
    document = ctx.inventory(inventory)

    selected = [item.strip() for chunk in hosts for item in chunk.split(",") if item.strip()]
    if host_file is not None:
        path = Path(host_file)
        if not path.is_file():
            msg = f"--host-file 不存在：{path}"
            raise click.UsageError(msg)
        for raw in path.read_text(encoding="utf-8").splitlines():
            line = raw.split("#", 1)[0].strip()
            if line:
                selected.append(line)

    target_hosts = ctx.hosts_of(document, selected=selected)
    if not target_hosts:
        msg = "没有启用且被选中的主机可分发（检查清单 enabled 与 --hosts）"
        raise click.ClickException(msg)

    try:
        target_dir = resolve_remote_dir(remote_dir or ctx.settings.execution.distribute_dir)
    except ValueError as exc:
        raise click.UsageError(str(exc)) from exc

    # 点名口径（对齐界面第 2 步）：产品 → 目标版本 → 该版本的 Manifest。
    version_plan: tuple = ()
    if product_keys:
        if firmware_root is None:
            raise click.UsageError("按产品分发需要 --firmware 指定固件仓库根")
        catalog = catalog_of(ctx)
        products = resolve_products(catalog, product_keys)
        version_plan = resolve_version_plan(
            products,
            parse_pairs(product_versions, flag="--product-version"),
            root=Path(firmware_root),
        )

    repo = ctx.firmware_repo_at(Path(firmware_root)) if firmware_root is not None else None
    bundle = collect_bundle(
        repo=repo,
        root=Path(firmware_root) if firmware_root is not None else None,
        version_plan=version_plan,
        manifest_ids=manifest_ids,
        all_firmware=firmware_root is not None and not product_keys and not manifest_ids,
        explicit_tools=tool_paths,
        # 工具默认从主控工具库取 —— 但**只在点名口径下**（对齐 GUI 第 ③ 步）。
        # 显式口径（``--manifest-id`` / 全量 / ``--tool``）保持"你说什么就送什么"，
        # 免得老脚本突然多收到几个没点名的工具文件。
        use_library=bool(product_keys) and not no_library_tools,
    )

    for problem in bundle.problems:
        click.echo(f"⚠ {problem}", err=True)

    items = (*bundle.firmware_items, *bundle.tool_items)
    if not items:
        msg = (
            "没有要分发的文件：用 --product + --firmware 按产品/版本取件，"
            "或用 --firmware 配 --manifest-id，或用 --tool 指定工具文件"
        )
        raise click.ClickException(msg)

    # 范围判定之前先剔掉 TCP 不通的主机（对齐 GUI 第 ③ 步）。
    # ``--dry-run`` 是"不做任何传输"的承诺，**不碰网络** —— 演练时列出全部目标主机，
    # 不因为探测不到就少列几台（那会让演练结果与实际要连的机器对不上）。
    unreachable: list[str] = []
    if dry_run:
        reachable_hosts = list(target_hosts)
    else:
        reachable_hosts, unreachable = drop_unreachable_hosts(
            target_hosts, workers=int(ctx.settings.execution.max_hosts or 10)
        )
        if unreachable:
            click.echo(
                f"跳过 {len(unreachable)} 台 TCP 不可达的主机（不再各等一次建连超时）："
                + "、".join(unreachable),
                err=True,
            )
        if not reachable_hosts:
            msg = "启用的主机全部 TCP 不可达，没有可传送的目标"
            raise click.ClickException(msg)

    # 按主机拆范围：机上有哪款卡就送哪款固件，厂商 CLI 跟着它的卡走。
    known_devices: dict[str, list] = {}
    for host in reachable_hosts:
        try:
            known_devices[host.id] = list(ctx.repo.devices_of(host.id))
        except Exception:
            known_devices[host.id] = []
    _all, items_by_host, skipped = scoped_distribution(
        hosts=reachable_hosts,
        known_devices=known_devices,
        firmware_pairs=bundle.firmware_pairs,
        manifests=bundle.manifests,
        tool_items=bundle.tool_items,
        tool_owners=bundle.tool_owners,
    )

    receivers = [host for host in reachable_hosts if items_by_host.get(host.id)]
    for host in reachable_hosts:
        if host.id in skipped:
            # 走 stderr：`--format json` 时 stdout 必须是**纯 JSON**，
            # 这些说明性文字混进去会让下游解析失败（现场脚本正是这么用的）。
            click.echo(f"  · {host.display_name}：机上没有本次选中的型号，跳过（不建连）", err=True)

    if dry_run:
        payload = {
            "dry_run": True,
            "remote_dir": target_dir,
            "hosts": [host.id for host in receivers],
            "skipped_hosts": list(skipped),
            "unreachable_hosts": list(unreachable),
            "files": [
                {
                    "kind": item.kind,
                    "local_path": str(item.local_path),
                    "remote_name": item.remote_name,
                    "size": item.size,
                }
                for item in items
            ],
            "total_bytes": sum(item.size for item in items),
        }
        _emit(payload, as_json=output_format == "json", remote_dir=target_dir)
        raise SystemExit(EXIT_OK)

    # 顺手留档真实吞吐：这批字节本来就要送过去，记下来之后的"传输窗口"就不用猜了。
    report = Distributor(settings=ctx.settings, sample_sink=recorder(ctx.layout.root)).distribute(
        hosts=reachable_hosts,
        items=items,
        remote_dir=target_dir,
        progress=click.echo,
        items_by_host=items_by_host,
    )
    if output_format == "json":
        click.echo(
            json.dumps(
                {
                    "remote_dir": report.remote_dir,
                    "verdict": report.verdict,
                    "cancelled": report.cancelled,
                    "skipped_hosts": list(skipped),
                    "unreachable_hosts": list(unreachable),
                    "hosts": [
                        {
                            "host_id": item.host_id,
                            "address": item.address,
                            "ok": item.ok,
                            "uploaded": list(item.uploaded),
                            "skipped": list(item.skipped),
                            "errors": list(item.errors),
                            "seconds": round(item.seconds, 2),
                        }
                        for item in report.results
                    ],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        # 人类可读回显里固件项的 ``display``（``<真实厂商> <型号>``）会带出厂商名，
        # 与界面 / ``scan`` 同一口径按 ``display_vendor`` 洗掉。**机器接口**（上面的
        # ``--format json`` 与 ``remote_name`` 落盘文件名）不洗 —— 那是下游解析与目标机上
        # 真实文件的名。掩码按**全表**建（与界面总按全表洗一致），不受 ``--product`` 收窄影响。
        vendor_mask = build_vendor_log_mask(
            catalog_of(ctx).products, extra=global_vendor_map_of(ctx)
        )
        click.echo(mask_vendor_names(report.render(), vendor_mask))

    raise SystemExit(EXIT_OK if not report.failed_hosts else EXIT_ERROR)


def _emit(payload: dict, *, as_json: bool, remote_dir: str) -> None:
    """``--dry-run`` 的输出（文本与 JSON 两种口径）。"""
    if as_json:
        click.echo(json.dumps(payload, ensure_ascii=False, indent=2))
        return
    click.echo(f"【演练】目标目录：{remote_dir}（不会做任何传输）")
    for host in payload["hosts"]:
        click.echo(f"  接收主机 {host}")
    for host in payload.get("skipped_hosts") or ():
        click.echo(f"  跳过主机 {host}（机上没有本次选中的型号）")
    for host in payload.get("unreachable_hosts") or ():
        click.echo(f"  不可达   {host}（TCP 不通，不做无谓建连）")
    for item in payload["files"]:
        click.echo(f"  [{item['kind']}] {item['remote_name']}　{item['size']} 字节")
    click.echo(f"  合计 {len(payload['files'])} 个文件，{payload['total_bytes']} 字节")
