"""主机级驱动任务规划（纯函数：探针 + 仓库 → 每条 (主机 × 驱动) 的动作/阻断码）。

**判定顺序即契约**（改顺序 = 改语义）：探针失败 → OS 无包 → 卡状态未知 / 卡不在位 →
包格式不符 → 启动盘未知 → 卡下系统 → 已达标 → 未安装 / 可升级 → 降级阻断。逐条理由：

* ``SYSTEM_ON_CARD`` 排在版本判定之前：OS 装在受管卡下的盘上时，装驱动等于动
  启动链，哪怕"只是同版本重装"也不做（用户口径：卡下系统直接阻断）；
* ``BOOT_STATE_UNKNOWN`` 也在版本判定之前：拿不到启动盘归属就不装（fail-closed，
  与 ``Device.is_boot_device == "unknown"`` 按 yes 处理的既有口径一致）；
* 「已安装」口径（防误判）：必须**同时**满足 ① 驱动包在包管理器里已安装（``rpm -q`` /
  ``dpkg-query``）② 内核模块已加载（``lsmod``）。只有其一或只有磁盘 ``.ko``（残留）一律按
  ``INSTALL``（未安装）处理，并在 ``reason`` 写明原因（残留版本只写进理由，不当已装版本）；
* 已生效时版本取 ``/sys/module/<m>/version``（运行版本）优先、磁盘 ``modinfo`` 版本兜底：
  刚 rpm 升级完还没重载/重启时磁盘已是新版但内核仍跑旧版，会如实按运行版本判升级；
* ``installed`` 读不到 / 不可解析 → 按 ``INSTALL`` 处理（驱动安装本来就要覆盖这种情况），
  但 ``message`` 里写明"读不到"，不假装它是升级。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

from ..versioning import version_compare
from .models import DRIVER_CODE_LABELS, DriverCode, DriverManifest
from .pci import pci_matches
from .probe import HostProbe
from .products import ProductScope
from .repository import DriverRepository

if TYPE_CHECKING:  # pragma: no cover - 仅类型
    from ..core.models.host import Host
    from .targets import DriverTargetSpec

#: 计划动作取值（与 ``DriverTaskResult`` 区分：这里只有计划期三态）。
ACTION_INSTALL: Final[str] = "INSTALL"
ACTION_UP_TO_DATE: Final[str] = "UP_TO_DATE"
ACTION_SKIP: Final[str] = "SKIP"


@dataclass(frozen=True, slots=True)
class DriverPlanEntry:
    """一条主机级驱动任务（每主机 × 每驱动一条）。"""

    host_id: str
    vendor: str
    action: str
    code: DriverCode | None
    reason: str
    os_key: str | None
    installed_version: str | None
    target_version: str | None
    package_path: Path | None
    driver_id: str | None
    #: 内核模块名（小写）—— 结果键 ``task_key`` 的一维，也是 ``modinfo`` 的参数。
    module: str
    #: 下面三个字段让计划条目**自包含**（``--dry-run`` 落盘的 plan.json 可直接回放）：
    #: 执行器不必回头再读一遍仓库，也不需要知道仓库路径。
    package_format: str | None = None
    package_sha256: str | None = None

    @property
    def blocked(self) -> bool:
        return self.code is not None and self.action == ACTION_SKIP

    @property
    def executable(self) -> bool:
        return self.action == ACTION_INSTALL

    @property
    def task_key(self) -> tuple[str, str, str]:
        """结果唯一键：一台主机上可能同时有多个驱动（不同厂商/模块），不能只用 host_id。"""
        return (self.host_id, self.vendor, self.module)


def _label(code: DriverCode) -> str:
    return DRIVER_CODE_LABELS.get(code, code.value)


def _skip(
    host_id: str,
    vendor: str,
    module: str,
    code: DriverCode,
    reason: str,
    *,
    os_key: str | None = None,
    installed: str | None = None,
    target: str | None = None,
) -> DriverPlanEntry:
    return DriverPlanEntry(
        host_id=host_id,
        vendor=vendor,
        module=module,
        action=ACTION_SKIP,
        code=code,
        reason=reason,
        os_key=os_key,
        installed_version=installed,
        target_version=target,
        package_path=None,
        driver_id=None,
    )


def _card_block(
    probe: HostProbe,
    manifest: DriverManifest,
    *,
    host_id: str,
    vendor_key: str,
    module: str,
    os_key: str,
    product_scope: ProductScope | None = None,
) -> DriverPlanEntry | None:
    """产品卡是否在位。

    两道独立判据（都按主机 PCI 设备表比，等价于取交集，且各自保留自己的声明精度）：

    1. 清单 ``pci_ids``（驱动自己支持哪些卡；空 = 不限卡，旧清单行为不变）→ ``CARD_NOT_PRESENT``；
    2. 选中产品型号的 ``pci_ids``（本次只处理哪些型号；空 = 未按型号收窄）→ ``CARD_NOT_SELECTED``。

    不能只拿「选中型号的并集」去比主机：那样会把只支持 X 型号的驱动装到同厂 Y 型号的主机上。
    选中型号没登记 ``pci_ids`` 时第 2 道判据缺席，退化成只按清单判（厂商级收窄仍生效）。
    """
    declared = tuple(manifest.pci_ids)
    selected = product_scope.pci_ids_for(vendor_key) if product_scope is not None else ()
    if not declared and not selected:
        return None
    if not probe.pci_state_known:
        return _skip(
            host_id,
            vendor_key,
            module,
            DriverCode.CARD_STATE_UNKNOWN,
            "读不到目标机 PCI 设备表（/sys/bus/pci/devices），无法确认产品卡是否在位",
            os_key=os_key,
        )
    if declared and not pci_matches(declared, probe.pci_ids):
        return _skip(
            host_id,
            vendor_key,
            module,
            DriverCode.CARD_NOT_PRESENT,
            f"该主机上没有 {vendor_key}/{manifest.module} 支持的卡"
            f"（声明 PCI：{', '.join(declared)}）",
            os_key=os_key,
        )
    if selected and not pci_matches(selected, probe.pci_ids):
        labels = "、".join(
            item.label for item in (product_scope.for_vendor(vendor_key) if product_scope else ())
        )
        return _skip(
            host_id,
            vendor_key,
            module,
            DriverCode.CARD_NOT_SELECTED,
            f"该主机上没有选中的产品型号（{labels}）的卡"
            f"（选中型号声明 PCI：{', '.join(selected)}）",
            os_key=os_key,
        )
    return None


def plan_entry(
    probe: HostProbe | None,
    *,
    host_id: str,
    vendor: str,
    module: str,
    repository: DriverRepository,
    explicit_version: str | None = None,
    host_pci: tuple[str, ...] | None = None,
    product_scope: ProductScope | None = None,
) -> DriverPlanEntry:
    """一台主机 × 一个驱动（vendor + module）→ 一条 :class:`DriverPlanEntry`。

    ``host_pci`` 是该厂商卡在这台主机上的 PCI 地址集合（``dddd:bb:dd.f`` 小写）；
    与 ``probe.boot_bdfs`` 有交集即判「卡下系统」。
    ``None`` 表示**取不到**该厂商卡的位置（数据库里没有该主机的设备发现记录），
    按 fail-closed 口径阻断 —— 不能因为查不到卡就把启动盘归属检查当成通过。
    ``product_scope`` 非空时额外要求主机上有选中产品型号的卡（见 :func:`_card_block`）。
    """
    vendor_key = (vendor or "").strip().lower()
    module_key = (module or "").strip().lower()
    if probe is None:
        return _skip(
            host_id,
            vendor_key,
            module_key,
            DriverCode.HOST_PROBE_FAILED,
            "主机探针失败（SSH 不可达或探测命令全部失败）",
        )

    os_key = probe.os_key
    if not os_key:
        return _skip(
            host_id,
            vendor_key,
            module_key,
            DriverCode.OS_UNSUPPORTED,
            "读不到目标机 OS 身份（/etc/os-release 或 uname 失败），无法确定驱动包",
        )

    candidate = repository.select(
        vendor=vendor_key, module=module_key, os_key=os_key, version=explicit_version
    )
    if candidate is None:
        # OS 键含次版本/内核 ABI（el9.1）：装上不同次版本的内核模块，厂商 rpm 会自检拒装、
        # 表现为「安装后版本不符」。所以这里精确匹配、不回退到主版本 —— 但要把话说全：
        # 主机内核是什么、仓库里该驱动只有哪些 OS 键（省得现场以为路径写错）。
        version_note = f"（点名版本 {explicit_version}）" if explicit_version else ""
        kernel_note = f"（主机内核 {probe.kernel}）" if probe.kernel else ""
        others = repository.os_keys(vendor=vendor_key, module=module_key)
        keys_note = ""
        if others:
            shown = "、".join(others[:8]) + ("…" if len(others) > 8 else "")
            keys_note = f"；仓库里该驱动只有这些 OS 键：{shown}"
        return _skip(
            host_id,
            vendor_key,
            module_key,
            DriverCode.PACKAGE_NOT_FOUND,
            f"驱动仓库没有 {vendor_key}/{module_key} 在 {os_key} 下的驱动包{version_note}"
            f"{kernel_note}；OS 键按次版本/内核 ABI 精确匹配，不退回主版本{keys_note}",
            os_key=os_key,
        )

    manifest = candidate.manifest
    disk_version = probe.version_of(manifest.module)
    running_version = probe.running_version_of(manifest.module)
    loaded = bool(probe.module_loaded.get(manifest.module, False))
    pkg_ok = probe.package_installed(manifest.module, manifest.package.name)

    card_blocked = _card_block(
        probe,
        manifest,
        host_id=host_id,
        vendor_key=vendor_key,
        module=module_key,
        os_key=os_key,
        product_scope=product_scope,
    )
    if card_blocked is not None:
        return card_blocked

    if manifest.package.format != probe.pkg_manager:
        return _skip(
            host_id,
            vendor_key,
            module_key,
            DriverCode.PACKAGE_FORMAT_MISMATCH,
            f"驱动包格式 {manifest.package.format} 与目标机包管理器"
            f"（{probe.pkg_manager or '未探测到'}）不符",
            os_key=os_key,
            installed=disk_version,
            target=manifest.version,
        )

    if not probe.boot_state_known:
        return _skip(
            host_id,
            vendor_key,
            module_key,
            DriverCode.BOOT_STATE_UNKNOWN,
            "读不到启动盘所属控制器（lsblk 失败或输出为空），无法排除卡下系统",
            os_key=os_key,
            installed=disk_version,
            target=manifest.version,
        )

    if host_pci is None:
        return _skip(
            host_id,
            vendor_key,
            module_key,
            DriverCode.BOOT_STATE_UNKNOWN,
            f"数据库里没有该主机 {vendor_key} 卡的 PCI 地址（请先执行 fwmanager scan 发现设备），"
            "无法排除卡下系统",
            os_key=os_key,
            installed=disk_version,
            target=manifest.version,
        )

    boot = {bdf.lower() for bdf in probe.boot_bdfs}
    cards = {bdf.lower() for bdf in host_pci}
    if boot & cards:
        return _skip(
            host_id,
            vendor_key,
            module_key,
            DriverCode.SYSTEM_ON_CARD,
            f"操作系统所在磁盘挂在受管卡下（启动盘 BDF：{', '.join(sorted(boot & cards))}），"
            "按安全口径阻断驱动安装",
            os_key=os_key,
            installed=disk_version,
            target=manifest.version,
        )

    active_version = running_version or disk_version
    if not pkg_ok:
        residue = f"磁盘残留 {manifest.module}.ko（版本 {disk_version}），" if disk_version else ""
        loaded_note = f"模块当前{'仍在内存加载' if loaded else '未加载'}，"
        return _install_plan(
            candidate,
            host_id=host_id,
            vendor=vendor_key,
            os_key=os_key,
            installed=None,
            target=manifest.version,
            reason=(
                f"包 {manifest.package.name} 未在包管理器安装记录中（{loaded_note}{residue}按未安装处理），"
                "按安装处理"
            ),
        )
    if not loaded:
        return _install_plan(
            candidate,
            host_id=host_id,
            vendor=vendor_key,
            os_key=os_key,
            installed=None,
            target=manifest.version,
            reason=(
                f"包 {manifest.package.name} 已安装但模块 {manifest.module} 未加载（未生效"
                + (f"，磁盘模块版本 {disk_version}" if disk_version else "")
                + "），按安装处理"
            ),
        )

    state_note = (
        f"包已安装、模块已加载（运行版本 {running_version or '未上报'}，"
        f"磁盘模块版本 {disk_version or '未知'}）"
    )
    if active_version and version_compare(active_version, manifest.version).order == 0:
        return DriverPlanEntry(
            host_id=host_id,
            vendor=vendor_key,
            action=ACTION_UP_TO_DATE,
            code=None,
            reason=f"{state_note}，当前生效版本 {active_version} 与目标版本一致",
            os_key=os_key,
            installed_version=active_version,
            target_version=manifest.version,
            package_path=None,
            driver_id=manifest.id,
            module=manifest.module,
            package_format=manifest.package.format,
            package_sha256=manifest.package.sha256,
        )

    if active_version:
        order = version_compare(manifest.version, active_version).order
        if order is None:
            # 已装版本不可解析：按需安装处理（覆盖安装目标版本），不猜大小。
            action_note = f"{state_note}；已装版本 {active_version} 不可解析，按覆盖安装处理"
        elif order < 0:
            return _skip(
                host_id,
                vendor_key,
                module_key,
                DriverCode.DOWNGRADE_NOT_SUPPORTED,
                f"{state_note}；已生效版本 {active_version} 高于目标版本 {manifest.version}（本功能不做降级）",
                os_key=os_key,
                installed=active_version,
                target=manifest.version,
            )
        else:
            action_note = f"{state_note}；升级 {active_version} → {manifest.version}"
    else:
        action_note = f"{state_note}；读不到模块版本，按覆盖安装处理"

    return _install_plan(
        candidate,
        host_id=host_id,
        vendor=vendor_key,
        os_key=os_key,
        installed=active_version,
        target=manifest.version,
        reason=action_note,
    )


def _install_plan(
    candidate: Any,
    *,
    host_id: str,
    vendor: str,
    os_key: str,
    installed: str | None,
    target: str,
    reason: str,
) -> DriverPlanEntry:
    manifest = candidate.manifest
    return DriverPlanEntry(
        host_id=host_id,
        vendor=vendor,
        action=ACTION_INSTALL,
        code=None,
        reason=reason,
        os_key=os_key,
        installed_version=installed,
        target_version=target,
        package_path=candidate.package_path,
        driver_id=manifest.id,
        module=manifest.module,
        package_format=manifest.package.format,
        package_sha256=manifest.package.sha256,
    )


def prescreen_hosts(
    hosts: Sequence[Host],
    device_pci: Mapping[str, Sequence[str]],
    product_scope: ProductScope | None = None,
) -> tuple[list[Host], list[str]]:
    """探测**之前**按「设备台账」（固件扫描入库的设备表）先筛掉明显没有选中型号卡的主机。

    选了产品型号时，:func:`narrow_hosts` 要在探测之后拿真机 PCI 表才能判定 —— 于是
    「①②」两轮都会对**全部已启用主机**开 SSH（用户看到「扫描 1 台，安装却探测 2 台」）。
    台账里已经有该主机设备的 PCI 身份，能提前判掉的就别连了。

    只在**能确定**时排除（fail-open，判不了照旧探测，交给 :func:`narrow_hosts` 用真机数据判）：

    * 没选型号 / 选中的型号里有没登记 ``pci_ids`` 的 → 一台都不排除；
    * 台账里没有这台主机的任何 PCI 身份（没扫过 / 设备行缺 ID）→ 保留；
    * 只有「台账有 PCI 身份 + 没有任何一条命中选中型号」才排除。
    """
    items = list(hosts)
    scope = product_scope if product_scope is not None and product_scope.active else None
    if scope is None or not scope.all_declare_pci():
        return items, []
    declared = scope.pci_ids()
    kept: list[Host] = []
    dropped: list[str] = []
    for host in items:
        ids = tuple(device_pci.get(host.id) or ())
        if not ids or pci_matches(declared, ids):
            kept.append(host)
        else:
            dropped.append(host.id)
    return kept, dropped


def narrow_hosts(
    hosts: Sequence[Host],
    probes: Mapping[str, HostProbe | None],
    product_scope: ProductScope | None = None,
) -> tuple[list[Host], list[str]]:
    """按选中产品型号的 PCI 身份**收窄主机**：确定没有选中型号卡的主机不进表。

    返回 ``(保留的主机, 被排除的 host_id 列表)``。保留口径（宁可留着让人看见阻断原因）：

    * 没选型号 / 选中的型号里有没登记 ``pci_ids`` 的 → 一台都不排除（判不了，不猜）；
    * 探针失败（``probe is None``）或读不到主机 PCI 表（``pci_state_known`` 为假）→ **保留**
      （否则 ``HOST_UNREACHABLE`` / ``CARD_STATE_UNKNOWN`` 会静默消失）；
    * 只有「探针成功 + PCI 表读到了 + 没有任何一张卡命中选中型号」才排除。

    逐驱动的判卡（``CARD_NOT_PRESENT`` / ``CARD_NOT_SELECTED``）仍在 :func:`_card_block` 里 ——
    这里只回答「这台主机压根不该出现在本次范围里」。
    """
    items = list(hosts)
    scope = product_scope if product_scope is not None and product_scope.active else None
    if scope is None or not scope.all_declare_pci():
        return items, []
    declared = scope.pci_ids()
    kept: list[Host] = []
    dropped: list[str] = []
    for host in items:
        probe = probes.get(host.id)
        if probe is None or not probe.pci_state_known or not probe.pci_ids:
            kept.append(host)
            continue
        if pci_matches(declared, probe.pci_ids):
            kept.append(host)
        else:
            dropped.append(host.id)
    return kept, dropped


def plan_matrix(
    hosts: Sequence[Host],
    *,
    specs: Sequence[DriverTargetSpec],
    repository: DriverRepository,
    probes: Mapping[str, HostProbe | None],
    pci_by: Mapping[tuple[str, str], tuple[str, ...] | None],
    product_scope: ProductScope | None = None,
) -> tuple[DriverPlanEntry, ...]:
    """外层按矩阵 ``specs`` 顺序、内层按 ``hosts`` 顺序展开计划条目。

    ``pci_by`` 的键是 ``(host_id, vendor)``（同一台主机上不同厂商的卡各自一组 PCI 地址）；
    探针缺失 / PCI 缺失一律按未知处理（fail-closed 在 :func:`plan_entry` 里）。
    ``product_scope`` 透传进 :func:`plan_entry`（选中型号范围，空 = 不过滤）。
    """
    entries: list[DriverPlanEntry] = []
    for spec in specs:
        for host in hosts:
            probe = probes.get(host.id)
            entries.append(
                plan_entry(
                    probe,
                    host_id=host.id,
                    vendor=spec.vendor,
                    module=spec.module,
                    repository=repository,
                    explicit_version=spec.version_for(probe.os_key) if probe is not None else None,
                    host_pci=pci_by.get((host.id, spec.vendor)),
                    product_scope=product_scope,
                )
            )
    return tuple(entries)


__all__ = [
    "ACTION_INSTALL",
    "ACTION_SKIP",
    "ACTION_UP_TO_DATE",
    "DriverPlanEntry",
    "narrow_hosts",
    "plan_entry",
    "plan_matrix",
    "prescreen_hosts",
]
