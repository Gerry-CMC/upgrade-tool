"""「固件及工具传送」的范围装配（CLI 与 GUI 共用）。

GUI 的第 ③ 步（``gui/main.py::_wizard_distribute``）把三件事串起来：

1. 按**第 2 步点名的产品 + 目标版本**取出待传固件（:func:`firmware_distribution_items`）；
2. 按**本次要刷的固件**取出它们各自的管理工具，从主控工具库翻译成待传项
   （:func:`product_tool_items`）；
3. 把这两份按"**这台机器上现在有没有该型号的设备**"拆到各主机
   （:func:`scoped_distribution`），并让厂商 CLI **跟着它的卡走**。

CLI 的 ``distribute`` 走同一份实现 —— 两边各写一份时，"按主机分范围"这类
省带宽的关键一步迟早会在其中一边退化成整批广播（现场日志里正是"每台都收全部工具"）。

**范围判据取"现在有没有这台卡"，不是"计划里有没有这台主机"**：计划是上一次扫描的
产物，现场插拔之后它就不准了，按计划取会**漏送**。而漏送要到刷写窗口才暴露。

**判不出范围时一律"多送"**：一台主机要是连设备快照都没有（没扫过 / 扫描失败），
退回整批发给它 —— 多送只是白拷几百 MB，漏送会让执行期报"目标机上没有固件"。
"""

from __future__ import annotations

from .distribute import collect_firmware_pairs, plan_host_scope, scope_tools_to_host

__all__ = [
    "firmware_distribution_items",
    "product_tool_items",
    "scoped_distribution",
]


def firmware_distribution_items(repo, version_plan, resolve_manifest):
    """按"产品 + 目标版本"取出待分发固件项。

    返回 ``(pairs, manifests, problems)``：``pairs`` 是 ``((manifest, item), ...)``；
    ``manifests`` 是解析到的**全量**清单（工具取件用，缺镜像的也在内）。
    **资源项必须与它自己的 Manifest 成对出现在 ``pairs`` 里**：
    :func:`~firmware_manager.distribute.plan_host_scope` 靠 Manifest 逐主机判"这台机器上
    有没有该型号的设备"，再按**这个 item 自己的** manifest 决定发给谁。若两者拆成两份、
    由调用方按位置 ``zip``，镜像缺失（item 被整对跳过）就会让配对错位 ——
    某型号的固件会被发给另一型号的主机。

    ``problems`` 逐条给出**取不到的原因**（而不是静默少传一个文件）——
    "传了 3 个"和"应该传 4 个"在界面上长得一样，事后才发现就晚了。

    ``resolve_manifest(product, version)`` 由调用方给出：GUI 的那一份在"仓库索引
    损坏"时会弹框修复并重试（展示层职责），CLI 直接用
    :func:`~firmware_manager.product_scope.manifest_of_product`。
    """
    problems: list[str] = []
    manifests = []
    for product, version in version_plan or ():
        manifest = resolve_manifest(product, version)
        if manifest is None:
            problems.append(f"{product.label} 的 {version} 版在仓库里找不到 manifest，未纳入传送")
            continue
        manifests.append(manifest)
    if not manifests:
        return (), (), tuple(problems)
    try:
        pairs = collect_firmware_pairs(repo, manifests)
    except Exception as exc:
        return (), (), (*problems, f"固件仓库读取失败：{exc}")
    if len(pairs) < len(manifests):
        problems.append(
            f"{len(manifests) - len(pairs)} 个固件的镜像文件在仓库里缺失"
            "（manifest 指向的文件不存在）"
        )
    return pairs, tuple(manifests), tuple(problems)


def product_tool_items(root, manifests):
    """按**本次要刷的固件**取出它们各自的管理工具，从主控工具库里翻译成待传项。

    工具名取自 Manifest 的 ``upgrade.tool``（入库时由产品的 ``tool`` 字段写入，
    两者同一个名字），而不是再从 ``products.yaml`` 现读一遍 ——
    这样"送哪份固件"与"送哪个工具"用的是**同一份依据**，不会出现
    "固件是 A 型号的、工具却是 B 型号的"。

    返回 ``(items, problems, tool_owners)``。``tool_owners`` 是
    ``工具名 → 需要它的 firmware_id 元组``，交给 :func:`scoped_distribution`
    做逐主机过滤：一台只插了 Broadcom 卡的机器不该收到 ``ps3cli``。

    取不到的**逐条报原因**：工具没上传时，"传了 3 个文件"和"应该传 4 个"
    在界面上长得一模一样，事后才发现就晚了。
    """
    from .tool_library import collect_library_tool_items, list_tools, tool_library_dir

    problems: list[str] = []
    owners: dict[str, list[str]] = {}
    for manifest in manifests or ():
        upgrade = getattr(manifest, "upgrade", None)
        tool = str(getattr(upgrade, "tool", "") or "").strip()
        if not tool:
            problems.append(
                f"{manifest.id} 未登记管理工具（manifest.upgrade.tool 为空），未纳入传送"
            )
            continue
        owners.setdefault(tool, []).append(str(manifest.id))

    if not owners:
        return (), tuple(problems), {}
    available = {entry.name for entry in list_tools(root)} if root is not None else set()
    names: list[str] = []
    for tool in sorted(owners):
        if tool not in available:
            problems.append(
                f"管理工具 {tool} 不在主控工具库里"
                f"（{tool_library_dir(root)}）—— 请先在「上传升级工具」里传它"
            )
            continue
        names.append(tool)
    if not names:
        return (), tuple(problems), {}
    items = collect_library_tool_items(root, names)
    return items, tuple(problems), {name: tuple(owners[name]) for name in names}


def scoped_distribution(
    *, hosts, known_devices, firmware_pairs, manifests, tool_items, tool_owners=None
):
    """把"待传固件/工具"按**机上有哪些型号**拆到各主机（省带宽的关键一步）。

    返回 ``(items, items_by_host, skipped_hosts)``：

    * ``items`` 全部待传项（只用于报告与总数统计）；
    * ``items_by_host`` ``host_id → 该主机自己那一份``，交给
      :class:`~firmware_manager.distribute.Distributor` 的 ``items_by_host``；
    * ``skipped_hosts`` 一台都不需要的主机（界面上要点名，否则用户会以为漏传了）。

    ``firmware_pairs`` 是 ``((manifest, item), ...)`` —— 范围判定**只认这个成对入参**：
    固件项与 manifest 不再分两份传递（缺件时按位置配对会错位，见
    :func:`firmware_distribution_items`）。``manifests`` 是工具归属判定用的全量清单，
    按 id 查表、不做位置配对。

    ``known_devices`` 是 ``host_id → 该主机已知设备``（库内快照或现场探测结果），
    由调用方给出 —— 本函数不读库，避免把"范围装配"与"数据来源"绑死。

    **厂商 CLI 跟着它的卡走**：一款卡的主控工具（``storcli64`` 管 9500 族、
    ``ps3cli`` 管 Linkdata 族）对**没有那款卡**的主机没有任何用处 ——
    送过去只是白占磁盘，还会让日志里多出一堆"工具已铺好"的噪声。
    执行期确需时 ``Adapter.upload`` 会为每台设备重新上传工具副本到任务目录，
    所以"这台机器上没铺工具"不会让刷写失败。

    **``tool_owners`` 缺省为空**时退回"有固件的机器都发全部工具"的旧口径
    （只为兼容直接调用本函数的旧路径）。
    """
    firmware_items = tuple(item for _manifest, item in firmware_pairs)
    by_host: dict[str, tuple] = {}
    skipped: list[str] = []
    known: dict[str, list] = {}
    for host in hosts or ():
        try:
            known[host.id] = list(known_devices.get(host.id) or ())
        except Exception:
            known[host.id] = []

    scopes = plan_host_scope(
        hosts=tuple(hosts or ()),
        devices_by_host=known,
        firmware_pairs=firmware_pairs,
    )
    for scope in scopes:
        host_id = scope.host.id
        devices = list(known.get(host_id) or ())
        if not devices:
            # 判不出范围 → 整批发（固件 + 全部工具）
            by_host[host_id] = (*firmware_items, *tool_items)
            continue
        if not scope.needed:
            by_host[host_id] = ()
            skipped.append(host_id)
            continue
        by_host[host_id] = (
            *scope.items,
            *scope_tools_to_host(
                tool_items=tool_items,
                tool_owners=tool_owners or {},
                manifests=manifests,
                devices=devices,
            ),
        )
    return (*firmware_items, *tool_items), by_host, tuple(skipped)
