"""``fwmanager plan`` —— 生成升级计划（PRD §11 / §21）。

覆盖率不足（``matched/devices_total < plan.min_match_ratio``）时以
:data:`~firmware_manager.constants.EXIT_COVERAGE_BELOW_THRESHOLD` 非零退出（§11.2）。

**计划是决策产物，不是执行依据的替代品**：本命令把"该刷什么、能不能刷、失败了靠什么回"
固化成 ``plan.yaml``，执行时（``upgrade --plan``）仍须重跑 §11.3 五项一致性校验。
"""

from __future__ import annotations

import json
from pathlib import Path

import click

from ..constants import (
    COMPONENT_LABELS,
    EXIT_COVERAGE_BELOW_THRESHOLD,
    EXIT_OK,
    PAIR_SELECTION,
    Activation,
    Component,
    PlanAction,
)
from ..core.activation import (
    ac_power_off_notice,
    needs_ac_power_cycle,
    needs_power_cycle,
    power_cycle_notice,
)
from ..core.models.task import component_versions_text
from ..identity import controller_index_number
from .builders import repo_hash_of, snapshot_of
from .common import (
    exclude_option,
    firmware_repo_option,
    format_option,
    host_file_option,
    hosts_option,
    include_option,
    inventory_option,
    load_selected_hosts,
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
    reboot_choices,
    reboot_for_option,
    resolve_products,
    resolve_version_plan,
)

__all__ = ["plan"]


#: 展示时各动作的固定顺序（与枚举定义顺序解耦，保证输出稳定可比）。
_ACTION_ORDER = (
    PlanAction.UPGRADE,
    PlanAction.SKIP,
    PlanAction.BLOCK,
    PlanAction.NO_MATCH,
    PlanAction.UNSUPPORTED,
)

#: 明细区最多打印的条目数（计划动辄数百条，刷屏会让真正的 CRITICAL 被埋掉）。
_DETAIL_LIMIT = 20


def _keys_of(items: tuple[str, ...]) -> dict[str, set[str]]:
    parsed: dict[str, set[str]] = {}
    for item in items:
        key, _, value = item.partition("=")
        bucket = parsed.setdefault(key.strip().lower(), set())
        bucket.update(part.strip().lower() for part in value.split(",") if part.strip())
    return parsed


def _in_scope(device, *, included: dict[str, set[str]], excluded: dict[str, set[str]]) -> bool:
    """运行时子集筛选（``--include`` / ``--exclude``）。**排除优先于入选**（§11.3）。

    只实现"运行时子集"这一层：纳管开关（``enabled``）不在这里判断 ——
    两类范围选择混在一起会让"被排除的设备"与"未纳管的设备"在报告里无法区分。

    ``controller`` 键比对设备上报的原始索引与别名原样值；把它规范化成 BDF 的职责
    在 Matcher（§11.3 要求"别名展开为 BDF"，而非反过来）。

    ⚠️ 设备侧的字段是 ``controller_index_raw``（``Device`` 上**没有** ``controller_alias``，
    那是 ``PlanEntry`` / ``UpgradeTask`` 上的展示字段）。写成 ``device.controller_alias``
    会让 ``plan`` 在**发现到任何设备之后**直接 ``AttributeError`` ——
    以前扫描从没成功过，所以这个错一直没暴露。
    """
    table: dict[str, set[str]] = {
        "host": {device.host_id.lower()},
        "device_type": {device.device_type.value.lower()},
        "vendor": {(device.vendor or "").lower()},
        "model": {(device.model or "").lower()},
        "controller": _controller_values(device),
        "pci_address": {(device.pci_address or "").lower()},
    }
    for key in table:
        table[key].discard("")

    for key, wanted in excluded.items():
        if table.get(key, set()) & wanted:
            return False
    if not included:
        return True
    return any(table.get(key, set()) & wanted for key, wanted in included.items())


def _group_by_host(devices) -> dict[str, list]:
    grouped: dict[str, list] = {}
    for device in devices:
        grouped.setdefault(device.host_id, []).append(device)
    return grouped


def _controller_values(device) -> set[str]:
    """``controller`` 键的设备侧取值：厂商别名（``c0`` / ``psw0`` / ``p0`` / ``shca0``）+ 纯数字。

    前缀不写死成 ``c``（NIC/Switch/IB 的编号不是 c 开头），纯数字写法也接受
    —— 用户写 ``--include controller=0`` 时不该因为前缀不同而静默漏筛（§11.3）。
    """
    values: set[str] = set()
    for candidate in (device.metadata.get("logical_index"), device.controller_index_raw):
        if not candidate:
            continue
        alias = str(candidate).strip().lower()
        values.add(alias)
        number = controller_index_number(alias)
        if number is not None:
            values.add(str(number))
    values.discard("")
    return values


def _plan_by_products(
    *,
    planner,
    catalog,
    product_keys: tuple[str, ...],
    product_versions: dict[str, str],
    component=Component.FIRMWARE,
    cpld_versions: dict[str, str] | None = None,
    reboot_for: dict[str, bool],
    default_reboot: bool,
    root: Path,
    repo,
    devices: list,
    hosts: list,
    scope_exclude: tuple[str, ...],
):
    """点名口径：只规划**属于所选产品**的设备，目标取用户点名的版本。

    与界面第 2 步同一份实现 —— ``build_selected_entry``（目标从用户点名的
    "产品 + 版本"来）+ ``filter_rows_by_products``（范围收窄）+ 逐产品重启盖章。
    与匹配口径的区别**只在"目标从哪来"**：这里是用户点名，那里是 Matcher
    按硬件身份找唯一固件包。动作判定、risk_level、order_hint、执行期编排全部同源。

    "不可达主机"在这里不需要单独剔除：本路径的设备来自**本次实时发现**
    （``snapshot_of``），连不上的主机压根不会产出设备；界面之所以要剔，是因为
    它读的是**库内快照**（上次扫描的残留）。

    返回 ``(计划文档, 非热生效提示)``：提示供 :func:_render 打在摘要里 —— 顺手就有
    的 manifest 信息，不让渲染函数再为这一行读一遍固件仓库。
    """
    from ..product_scope import device_scope_row, filter_rows_by_products, manifest_of_product

    products = resolve_products(catalog, product_keys)
    version_plan = resolve_version_plan(products, product_versions, root=root)
    chosen: dict[str, object] = {}
    #: 非热生效产品的"普通重启够不够"（刷前提示）。manifest 已在手，就地算一次 ——
    #: 不让 _render 为了这一行再去读一遍固件仓库。
    notes: list[str] = []
    for product, version in version_plan:
        manifest = manifest_of_product(repo, root, product, version, component=component)
        if manifest is None:
            raise click.ClickException(
                f"{product.label} 的 {version} 版在仓库里找不到"
                f"「{COMPONENT_LABELS[component]}」组件的 manifest："
                f"{root / product.firmware_dir_display / version}\n"
                "（该目录里的 manifest.yaml 声明的可能是另一个组件）"
            )
        if cpld_versions is None:
            chosen[product.key] = (manifest,)
        else:
            # 同升：CPLD 与固件**各自**有目标版本，缺一个就没法生成计划（不猜）。
            cpld_version = cpld_versions.get(product.key)
            if not cpld_version:
                raise click.UsageError(
                    f"--component both：{product.label} 缺 --product-version-cpld ——"
                    "两个组件各自有目标版本，缺一个就没法生成同升计划"
                )
            cpld_manifest = manifest_of_product(
                repo, root, product, cpld_version, component=Component.CPLD
            )
            if cpld_manifest is None:
                raise click.ClickException(
                    f"{product.label} 的 {cpld_version} 版在仓库里找不到「CPLD」组件的"
                    f" manifest：{root / product.firmware_dir_display / cpld_version}"
                )
            chosen[product.key] = (manifest, cpld_manifest)
        for picked in chosen[product.key]:
            activation = picked.effective_activation
            if needs_ac_power_cycle(activation):
                notes.append(f"{product.label} {version}：{ac_power_off_notice()}")
            elif needs_power_cycle(activation):
                notes.append(f"{product.label} {version}：{power_cycle_notice()}")
            elif activation is Activation.REBOOT_REQUIRED:
                notes.append(f"{product.label} {version}：需主机重启后才生效（普通重启即可）")

    rows = filter_rows_by_products(
        [device_scope_row(device) for device in devices],
        catalog,
        only=tuple(item.key for item in products),
    )
    product_of = {row["device_id"]: row.get("product_key") for row in rows}
    choices = reboot_choices(products, reboot_for, default=default_reboot)
    host_by_id = {host.id: host for host in hosts}

    entries: list = []
    planned: list = []
    for device in devices:
        key = product_of.get(device.device_id)
        manifests = chosen.get(key) if key else None
        host = host_by_id.get(device.host_id)
        if not manifests or host is None:
            continue
        entry = (
            planner.build_pair_entry(host=host, device=device, manifests=manifests)
            if len(manifests) > 1
            else planner.build_selected_entry(host=host, device=device, manifest=manifests[0])
        )
        entries.append(
            entry.model_copy(update={"reboot_after_upgrade": bool(choices.get(key, False))})
        )
        planned.append(device)

    if not entries:
        raise click.ClickException(
            "没有属于所选产品的设备：请先扫描并确认选中的型号就是目标机上那些卡"
            "（PCI ID 相同的不同型号 —— 如 9560-8i / 9560-16i —— 只能按型号区分）"
        )

    # 同卡多控制器合并为一条（整卡一起刷、一起验版本），与界面同一步。
    entries = planner.merge_same_card_entries(entries, planned)
    document = planner.build_document(
        entries=entries,
        snapshot_hash=planner.snapshot_hash(planned),
        scope_include=tuple(
            f"product={product.key}@{version}" for product, version in version_plan
        ),
        scope_exclude=scope_exclude,
        scope_hosts=tuple(host.id for host in hosts),
    )
    return document, tuple(notes)


def _pair_entries_by_matching(*, planner, manifests, hosts, grouped):
    """匹配口径下的同升：**两个组件各自唯一命中**才算一条计划（规格 §4.2）。

    返回 ``(entries, unmatched)``。``unmatched`` 必须由调用方打印：一台设备"因为只
    找到一半包"而没进计划，跟"它本来就不需要升级"在摘要里长得一模一样 —— 不说出来
    就是静默漏规划。
    """
    from ..core.matcher.matcher import Matcher, MatchOutcome
    from ..core.models.plan import COMPONENT_ORDER

    matchers = {
        component: Matcher(tuple(manifests), component=component) for component in COMPONENT_ORDER
    }
    entries: list = []
    unmatched: list[tuple[str, str]] = []
    for host in hosts:
        for device in grouped.get(host.id, []):
            hits: dict = {}
            for component, matcher in matchers.items():
                result = matcher.match(device)
                if result.outcome is MatchOutcome.UNIQUE and result.manifest is not None:
                    hits[component] = result.manifest
            if len(hits) != len(COMPONENT_ORDER):
                lack = "、".join(
                    COMPONENT_LABELS[component]
                    for component in COMPONENT_ORDER
                    if component not in hits
                )
                unmatched.append((device.device_id, f"没找到唯一的「{lack}」固件包"))
                continue
            entries.append(
                planner.build_pair_entry(
                    host=host,
                    device=device,
                    manifests=tuple(hits[component] for component in COMPONENT_ORDER),
                )
            )
    return entries, unmatched


def _render(
    hosts: list[str],
    document,
    plan_path: Path,
    *,
    activation_notes: tuple[str, ...] = (),
) -> str:
    """人类可读摘要：汇总 + 动作分布 + 生效方式 + 待处置项（不打印全部设备，避免刷屏）。"""
    summary = document.summary
    scope = document.scope
    scope_bits = [f"hosts=[{', '.join(hosts)}]"]
    if scope.include:
        scope_bits.append(f"include={list(scope.include)}")
    if scope.exclude:
        scope_bits.append(f"exclude={list(scope.exclude)}")

    lines = [
        f"计划已生成：{plan_path}",
        f"  生成时间      {document.generated_at.isoformat()}",
        f"  生成器        {document.generator}",
        f"  固件仓库指纹  {document.firmware_repo_hash}",
        f"  发现快照指纹  {document.snapshot_hash}",
        f"  范围          {'  '.join(scope_bits)}",
        "",
        f"  设备总数      {summary.devices_total}",
        f"  已匹配        {summary.matched}（覆盖率 {summary.match_ratio:.1%}）",
        f"    待升级      {summary.upgrade_planned}",
        "    升后重启    "
        + (
            f"{summary.reboot_after_upgrade}（升级完成后重启，逐机器判定）"
            if summary.reboot_after_upgrade
            else f"{summary.reboot_after_upgrade}（--reboot 可改为升级完成后重启）"
        ),
        f"  无匹配        {summary.no_match}",
        f"  无适配器      {summary.unsupported}",
    ]

    # 非热生效产品必须在**刷之前**点名（2026-10-13）：声明 power_cycle_required 的卡
    # 普通重启不生效，只给一句"升后重启 N"会让操作员以为重启一次就完事了。
    # 声明的来源是**固件**，而执行期是否重启仍只认操作员的选择（--reboot/--reboot-for）
    # —— 两者不一致时以操作员为准，所以标题必须把这层关系写出来。
    if activation_notes:
        lines.append("")
        lines.append("  生效方式（固件声明；执行期是否重启仍只认 --reboot/--reboot-for）")
        for note in activation_notes:
            lines.append(f"    {note}")

    # 回滚功能已停用（2026-09-29）：不再输出回滚固件覆盖率告警。
    counts: dict[PlanAction, int] = {}
    for entry in document.plans:
        counts[entry.action] = counts.get(entry.action, 0) + 1
    if counts:
        lines.append("")
        lines.append("  动作分布")
        for action in _ACTION_ORDER:
            if counts.get(action):
                lines.append(f"    {action.value:<12} {counts[action]}")
        # 同版本 / 降级重刷不再被拦（V1.14），但必须在摘要里说出来 ——
        # 否则运维看到的只是一片 UPGRADE，意识不到"其中有几条是在重刷同一版"。
        forced = [entry for entry in document.plans if entry.force_override]
        if forced:
            lines.append(
                f"    （其中 {len(forced)} 条目标不高于现版本，属重刷 / 降级，"
                f"计划内已记 force_override={forced[0].force_override}）"
            )

    # 需要人工关注的动作逐个给明细（2026-10-03）：只给计数时，现场看到
    # "无匹配 5 台"却不知道**是哪 5 台、为什么**，还得自己去翻几百行的 plan.yaml。
    #
    # ``SKIP`` **刻意不列** —— 它是人工在计划里置的"这台不升"，是结论而不是问题
    # （§11.2「计划即依据」）；把它混进来会让"需人工关注"里全是自己刚点过的设备。
    attention: tuple[tuple[PlanAction, str], ...] = (
        (PlanAction.BLOCK, "已阻断"),
        (PlanAction.NO_MATCH, "无匹配固件"),
        (PlanAction.UNSUPPORTED, "无适配器"),
    )
    for action, title in attention:
        items = [entry for entry in document.plans if entry.action is action]
        if not items:
            continue
        lines.append("")
        lines.append(f"  {title}（{len(items)} 项，需人工关注）")
        for entry in items[:_DETAIL_LIMIT]:
            reason = entry.reason.value if entry.reason else "-"
            # 版本按**组件**拼接：同升条目有两个组件，单值视图 ``entry.current_version``
            # 会**抛**（见 ``_sole_component``），而这一格要同时容得下两个版本号。
            # 单组件（及历史 0 组件行的空串退化成 ``-``）与旧输出逐字一致。
            current = component_versions_text(entry.components, "current_version") or "-"
            target = component_versions_text(entry.components, "target_version") or "-"
            lines.append(
                f"    {action.value:<12} {entry.host_id}/{entry.device_id} "
                f"{entry.pci_address or '-'} "
                f"{current}→{target} {reason}"
            )
        hidden = max(len(items) - _DETAIL_LIMIT, 0)
        if hidden:
            lines.append(f"    …… 另有 {hidden} 项，详见计划文件")
    return "\n".join(lines)


@click.command(name="plan", help="生成升级规划（覆盖率低于阈值时非零退出）。")
@inventory_option
@firmware_repo_option
@click.option(
    "-o",
    "--plan",
    "plan_path",
    type=click.Path(dir_okay=False, path_type=Path),
    default=None,
    help="计划文件输出；缺省时取配置 plan.default_output（默认 plan.yaml）",
)
@include_option
@exclude_option
@click.option(
    "--component",
    type=click.Choice((Component.FIRMWARE.value, Component.CPLD.value, PAIR_SELECTION)),
    default=Component.FIRMWARE.value,
    show_default=True,
    help="要刷写的组件：firmware（主体固件，缺省）| cpld（CPLD 逻辑）| "
    "both（两者同升：先 CPLD、再固件，最后掉电冷启动激活）。"
    "单选时 --product-version 指向该组件自己的固件包目录。",
)
@product_option
@product_version_option
@click.option(
    "--product-version-cpld",
    "product_versions_cpld",
    multiple=True,
    metavar="KEY=VER",
    help="--component both 时 CPLD 的目标版本（KEY=VER，可重复）。"
    "此时 --product-version 仍指**固件**版本；缺哪个产品就报错，不猜。",
)
@reboot_for_option
@hosts_option
@host_file_option
@click.option(
    "--reboot/--no-reboot",
    "reboot_after",
    default=False,
    show_default=True,
    help="升级完成后是否重启主机以激活新固件（写入计划条目的 reboot_after_upgrade）；"
    "点名口径下可用 --reboot-for 逐产品覆盖",
)
@format_option
@workspace_option
@settings_option
def plan(
    inventory: Path | None,
    firmware_repo: Path | None,
    plan_path: Path | None,
    include: tuple[str, ...],
    exclude: tuple[str, ...],
    component: str,
    product_keys: tuple[str, ...],
    product_versions: tuple[str, ...],
    product_versions_cpld: tuple[str, ...],
    reboot_for: tuple[str, ...],
    hosts: tuple[str, ...],
    host_file: Path | None,
    reboot_after: bool,
    output_format: str,
    workspace: Path | None,
    settings_file: Path,
) -> None:
    """两级范围选择在这里固化进 plan（``controller`` 别名必须展开为 BDF，§11.3）。

    **两条口径**（与界面/脚本各自的用法对应）：

    * 给了 ``--product`` → **点名口径**：目标取"产品 + 目标版本"（界面第 2 步的做法），
      只规划属于所选产品的设备，``--reboot-for`` 可逐产品盖重启选择；
    * 不给 → **匹配口径**：走 Matcher 按硬件身份找固件包（脚本 / CI 的做法），
      重启由全局 ``--reboot/--no-reboot`` 决定。两条口径的**动作判定完全一致**
      （V1.14：同版本 / 降级一样刷）。
    """
    if inventory is None or firmware_repo is None:
        raise click.UsageError("plan 需要 -i/--inventory 与 --firmware 两项")
    reject_mutually_exclusive(hosts=hosts, host_file=host_file)
    scope_include = parse_scope(include, flag="--include")
    scope_exclude = parse_scope(exclude, flag="--exclude")
    # 组件化升级（2026-10-15 / 2026-10-16）：一次运行只出一份计划，组件口径统一。
    # ``both`` = 两个组件同升（先 CPLD、再固件，最后一次掉电冷启动激活）。
    pair_mode = component == PAIR_SELECTION
    selected_component = Component(Component.FIRMWARE.value if pair_mode else component)
    cpld_versions = parse_pairs(product_versions_cpld, flag="--product-version-cpld")
    if pair_mode and not cpld_versions:
        raise click.UsageError(
            "--component both 需要 --product-version-cpld KEY=VER（CPLD 的目标版本）——"
            "缺它就等于让工具替你猜 CPLD 该刷哪个版本"
        )
    if not pair_mode and cpld_versions:
        raise click.UsageError(
            f"--product-version-cpld 只在 --component both 时有效（当前 --component {component}）"
        )

    ctx = build_context(settings_file, workspace=workspace)
    # 未显式传 -o 时，输出文件名回落到配置项 plan.default_output —— 让这个字段
    # 真正被消费（此前它只在 config 里定义、无人读取，改了没有任何效果）。
    if plan_path is None:
        plan_path = Path(ctx.settings.plan.default_output)
    document_inventory = ctx.inventory(inventory)
    selected = load_selected_hosts(host_file, hosts)
    target_hosts = ctx.hosts_of(document_inventory, selected=selected)
    if not target_hosts:
        msg = "没有启用且被选中的主机可规划（检查清单 enabled 与 --hosts）"
        raise click.ClickException(msg)

    repo = ctx.firmware_repo_at(firmware_repo)
    try:
        manifests = repo.load_all()
    except Exception as exc:
        msg = f"固件仓库校验失败：{exc}"
        raise click.ClickException(msg) from exc
    ctx.repo.upsert_firmware_packages(list(manifests))

    # 发现 → 匹配 → 规划（三段都是 Core 的职责；CLI 只负责串起来）
    snapshot = snapshot_of(ctx, hosts=target_hosts)
    included = _keys_of(scope_include)
    excluded = _keys_of(scope_exclude)
    devices = [
        device
        for device in snapshot.devices
        if _in_scope(device, included=included, excluded=excluded)
    ]

    from ..core.planner.planner import UpgradePlanner

    planner = UpgradePlanner(settings=ctx.settings, firmware_repo_hash=repo_hash_of(repo))

    #: 非热生效产品的刷前提示。只有点名口径才有 —— 它知道"产品 + 版本"；
    #: 匹配口径是按硬件身份找包，摘要里的"升后重启 N"已够，不另列。
    activation_notes: tuple[str, ...] = ()
    if product_keys:
        # ---- 点名口径（对齐界面第 2 步）：产品 + 目标版本，逐产品盖重启 ----
        document, activation_notes = _plan_by_products(
            planner=planner,
            catalog=catalog_of(ctx),
            product_keys=product_keys,
            product_versions=parse_pairs(product_versions, flag="--product-version"),
            reboot_for=parse_bool_pairs(reboot_for, flag="--reboot-for"),
            default_reboot=reboot_after,
            root=Path(firmware_repo),
            repo=repo,
            devices=devices,
            hosts=target_hosts,
            scope_exclude=scope_exclude,
            component=selected_component,
            cpld_versions=cpld_versions if pair_mode else None,
        )
    else:
        # ---- 匹配口径（脚本 / CI）：按硬件身份找唯一固件包 ----
        from ..core.matcher.matcher import Matcher

        # ``reboot_after_upgrade`` **必须在这里盖章**：它是执行期唯一的重启口径
        # （TaskRunner 不再读 Manifest 的同名字段）。CLI 没有"第 2 步表格"，
        # 所以由 ``--reboot/--no-reboot`` 显式给出，缺省不重启。
        from .builders import stamp_reboot_choice

        grouped = _group_by_host(devices)
        if pair_mode:
            # 同升：**两个组件都必须唯一命中**（规格 §4.2）。只锁到一份却按同升
            # 执行，等于让工具替现场决定"另一个组件不刷了" —— 故缺一份就整台不规划，
            # 并把缺哪一份**打印出来**（静默少规划一台设备是本仓最忌讳的失败）。
            built, unmatched = _pair_entries_by_matching(
                planner=planner, manifests=manifests, hosts=target_hosts, grouped=grouped
            )
            for device_id, note in unmatched:
                click.echo(f"  同升不完整，未纳入计划：{device_id} —— {note}")
            entries = planner.merge_same_card_entries(
                stamp_reboot_choice(built, reboot_after=reboot_after), devices
            )
        else:
            # 按组件分区后再匹配：同卡固件包与 CPLD 包同时入库时，不分区会把
            # 两份包都算作候选 → 本来能升的固件被判 AMBIGUOUS_FIRMWARE_MATCH。
            matcher = Matcher(tuple(manifests), component=selected_component)
            matched = {device.device_id: matcher.match(device) for device in devices}
            entries = planner.merge_same_card_entries(
                stamp_reboot_choice(
                    [
                        planner.build_entry(
                            host=host,
                            device=device,
                            manifest=(
                                matched[device.device_id].manifest
                                if device.device_id in matched
                                else None
                            ),
                            matched_count=(
                                len(matched[device.device_id].candidates)
                                if device.device_id in matched
                                else 0
                            ),
                        )
                        for host in target_hosts
                        for device in grouped.get(host.id, [])
                    ],
                    reboot_after=reboot_after,
                ),
                devices,
            )

        document = planner.build_document(
            entries=entries,
            snapshot_hash=planner.snapshot_hash(devices),
            scope_include=scope_include,
            scope_exclude=scope_exclude,
            scope_hosts=tuple(host.id for host in target_hosts),
        )

    from ..core.planner.document import dump_plan

    dump_plan(document, plan_path)

    coverage_ok, ratio = planner.coverage_ok(document)
    threshold = ctx.settings.plan.min_match_ratio

    if output_format == "json":
        click.echo(
            json.dumps(
                {
                    "plan_file": str(plan_path),
                    "firmware_repo_hash": document.firmware_repo_hash,
                    "snapshot_hash": document.snapshot_hash,
                    "summary": document.summary.model_dump(mode="json"),
                    "reboot_after_upgrade": reboot_after,
                    "products": list(product_keys),
                    "match_ratio": ratio,
                    "min_match_ratio": threshold,
                    "coverage_ok": coverage_ok,
                    "hosts": [host.id for host in target_hosts],
                    "discovery_failures": [list(item) for item in snapshot.failures],
                },
                ensure_ascii=False,
                indent=2,
            )
        )
    else:
        click.echo(
            _render(
                [host.id for host in target_hosts],
                document,
                plan_path,
                activation_notes=activation_notes,
            )
        )
        if snapshot.failures:
            click.echo("")
            click.echo("  主机发现失败（未纳入计划）")
            for host_id, note in snapshot.failures:
                click.echo(f"    {host_id:<20} {note}")
        if not coverage_ok:
            click.echo("")
            click.echo(
                f"覆盖率不足：{ratio:.1%} < 阈值 {threshold:.1%}（§11.2）——"
                "先补齐固件包或不匹配设备的 Adapter，再执行升级"
            )

    # 覆盖率不足 → 非零退出，让 CI 抓得住"仓库还认不全这台机器"（§11.2）。
    # 计划文件仍然落盘：运维需要它来判断该补哪些固件包。
    if not coverage_ok:
        raise SystemExit(EXIT_COVERAGE_BELOW_THRESHOLD)
    raise SystemExit(EXIT_OK)
