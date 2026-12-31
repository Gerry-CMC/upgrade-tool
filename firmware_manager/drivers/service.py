"""驱动子系统的**编排层**：扫描 → 计划（CLI 与 GUI 共用同一份，别各写一遍）。

纯函数层（``osinfo`` / ``planner`` / ``repository``）零 SSH、零 Qt；本模块是唯一
允许「连 SSH 采探针 + 读数据库取 PCI 地址」的胶水，且**只做编排不做判定**——
所有判定仍由 :func:`plan_entry` 给出，确保 ``--dry-run`` 与真跑走的是同一张决策表。

PCI 地址来源（判「卡下系统」要用）：固件 ``scan`` 已入库的设备表
（``Repository.devices_of(host_id)``）。数据库里没有该主机的设备发现记录时返回
``None``（≠ 空元组）—— :func:`plan_entry` 收到 ``None`` 会 fail-closed 阻断，
不允许「查不到卡就当没卡」。
"""

from __future__ import annotations

import contextlib
from collections.abc import Callable, Iterable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from typing import Final

from ..config import Settings
from ..core.models.device import Device
from ..core.models.host import Host
from ..identity import short_controller_host
from ..paths import Layout
from ..transport.executor import RemoteExecutor
from ..transport.ssh import SSHManager
from .pci import normalize_pci_id
from .probe import HostProbe, probe_host
from .repository import DriverRepository
from .targets import DriverTargetSpec

#: 驱动任务 ID 前缀（与固件 ``JOB-`` 分开：日志目录 ``logs/DRV-…`` 一眼看出是驱动任务）。
DRIVER_JOB_ID_PREFIX: Final[str] = "DRV"
JOB_ID_TIME_FORMAT: Final[str] = "%Y%m%dT%H%M%S"


def build_driver_job_id(
    controller_host: str, *, created_at: datetime | None = None, seq: int = 1
) -> str:
    """``DRV-<UTCyyyymmddTHHMMSS>-<主控主机名短>-<seq>``（形态与固件 ``JOB-`` 对齐）。"""
    when = created_at or datetime.now(timezone.utc)
    if when.tzinfo is None:
        when = when.replace(tzinfo=timezone.utc)
    return (
        f"{DRIVER_JOB_ID_PREFIX}-{when.astimezone(timezone.utc).strftime(JOB_ID_TIME_FORMAT)}"
        f"-{short_controller_host(controller_host)}-{seq:03d}"
    )


def next_driver_job_seq(
    existing: Iterable[str], *, controller_host: str, created_at: datetime
) -> int:
    """同一秒内重复调用时序号进位（与 :func:`~firmware_manager.identity.next_job_seq` 同口径）。"""
    prefix = (
        f"{DRIVER_JOB_ID_PREFIX}-"
        f"{created_at.astimezone(timezone.utc).strftime(JOB_ID_TIME_FORMAT)}"
        f"-{short_controller_host(controller_host)}-"
    )
    used = {
        int(job[len(prefix) :])
        for job in existing
        if job.startswith(prefix) and job[len(prefix) :].isdigit()
    }
    seq = 1
    while seq in used:
        seq += 1
    return seq


def new_driver_job_id(
    *, layout: Layout, controller_host: str, created_at: datetime | None = None
) -> str:
    """按 ``<workspace>/logs/`` 现有 ``DRV-*`` 目录算下一个任务 ID（同秒不撞号）。"""
    when = created_at or datetime.now(timezone.utc)
    logs = layout.root / "logs"
    existing = (
        [path.name for path in logs.glob(f"{DRIVER_JOB_ID_PREFIX}-*")] if logs.is_dir() else []
    )
    seq = next_driver_job_seq(existing, controller_host=controller_host, created_at=when)
    return build_driver_job_id(controller_host, created_at=when, seq=seq)


def vendor_pci_addresses(devices: Sequence[Device], vendor: str) -> tuple[str, ...] | None:
    """该厂商卡在这台主机上的 PCI 地址（小写、去重排序）；**取不到返回 ``None``**。

    * 有该厂商设备且带 ``pci_address`` → 元组；
    * 设备表里没有该厂商的设备（或设备没有 PCI 地址）→ ``None``（未知，fail-closed）。
    """
    key = (vendor or "").strip().lower()
    rows = [
        address
        for device in devices
        if (address := (device.pci_address or "").strip().lower())
        and (device.vendor or "").strip().lower() == key
    ]
    if not rows:
        return None
    return tuple(sorted(set(rows)))


def modules_for_specs(
    repository: DriverRepository, specs: Sequence[DriverTargetSpec]
) -> tuple[str, ...]:
    """本次要探测的模块名（矩阵里点名的那些；只问它们的版本/加载状态）。"""
    wanted = {(spec.vendor, spec.module) for spec in specs}
    modules = {
        candidate.manifest.module
        for candidate in repository.load_all()
        if (candidate.manifest.vendor_key, candidate.manifest.module) in wanted
    }
    return tuple(sorted(modules))


def package_names_for_specs(
    repository: DriverRepository, specs: Sequence[DriverTargetSpec], modules: Sequence[str]
) -> dict[str, tuple[str, ...]]:
    """本次探测模块 → 去重排序的包名候选（取自仓库 ``package.name``，供 rpm/dpkg 查询）。"""
    wanted = {(spec.vendor, spec.module) for spec in specs}
    collected: dict[str, set[str]] = {module: set() for module in modules}
    for candidate in repository.load_all():
        key = (candidate.manifest.vendor_key, candidate.manifest.module)
        if key in wanted and candidate.manifest.module in collected:
            collected[candidate.manifest.module].add(candidate.manifest.package.name)
    return {module: tuple(sorted(names)) for module, names in collected.items() if names}


def _probe_one(
    host: Host,
    *,
    modules: Sequence[str],
    settings: Settings,
    package_names: Mapping[str, Sequence[str]] | None = None,
) -> HostProbe | None:
    """一台主机的探针；连不上 / 异常一律返回 ``None``（由 planner 落 ``HOST_PROBE_FAILED``）。"""
    ssh = SSHManager(host, settings)
    try:
        connected = ssh.connect()
        if not connected.is_success:
            return None
        executor = RemoteExecutor(ssh, settings)
        return probe_host(
            executor,
            host_id=host.id,
            modules=modules,
            timeout=settings.timeout.discovery_timeout,
            package_names=package_names,
        )
    except Exception:
        return None
    finally:
        with contextlib.suppress(Exception):
            ssh.close()


def probe_hosts(
    hosts: Sequence[Host],
    *,
    modules: Sequence[str],
    settings: Settings,
    package_names: Mapping[str, Sequence[str]] | None = None,
) -> dict[str, HostProbe | None]:
    """并发探针（池大小 ``settings.execution.max_hosts``），返回 ``host_id → 探针或 None``。

    ``package_names``：模块 → 包名候选（由 :func:`package_names_for_specs` 给出）；
    不给时按模块名查包（模块名与包名一致的常规情形）。
    """
    if not hosts:
        return {}
    workers = max(1, min(settings.execution.max_hosts, len(hosts)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(
                _probe_one,
                host,
                modules=modules,
                settings=settings,
                package_names=package_names,
            ): host.id
            for host in hosts
        }
        return {host_id: future.result() for future, host_id in futures.items()}


def pci_by_host(
    hosts: Sequence[Host],
    vendors: Sequence[str],
    devices_of: Callable[[str], Sequence[Device]],
) -> dict[tuple[str, str], tuple[str, ...] | None]:
    """``(host_id, vendor) → 该厂商卡的 PCI 地址``；CLI scan / CLI install / GUI worker 三处共用。"""
    keys = sorted({vendor.strip().lower() for vendor in vendors if vendor and vendor.strip()})
    return {
        (host.id, vendor): vendor_pci_addresses(devices_of(host.id), vendor)
        for host in hosts
        for vendor in keys
    }


def pci_ids_by_host(
    hosts: Sequence[Host],
    devices_of: Callable[[str], Sequence[Device]],
) -> dict[str, tuple[str, ...]]:
    """设备台账 → ``host_id → 该主机所有设备的 PCI 身份串``（探测前按型号预筛用）。

    每台设备拼成 ``vvvv:dddd``（缺子系统）或 ``vvvv:dddd:svvv:sddd``（齐备）再归一；
    缺 ``pci_vendor_id`` / ``pci_device_id`` 的设备跳过（判不了就不拿它当依据）。
    没台账的主机返回空元组 —— 调用方据此 fail-open（照旧探测）。
    """
    result: dict[str, tuple[str, ...]] = {}
    for host in hosts:
        ids: list[str] = []
        for device in devices_of(host.id) or ():
            vendor_id = str(getattr(device, "pci_vendor_id", "") or "").strip()
            device_id = str(getattr(device, "pci_device_id", "") or "").strip()
            if not vendor_id or not device_id:
                continue
            sub_vendor = str(getattr(device, "subsystem_vendor_id", "") or "").strip()
            sub_device = str(getattr(device, "subsystem_device_id", "") or "").strip()
            raw = (
                f"{vendor_id}:{device_id}:{sub_vendor}:{sub_device}"
                if sub_vendor and sub_device
                else f"{vendor_id}:{device_id}"
            )
            try:
                ids.append(normalize_pci_id(raw))
            except ValueError:
                continue
        result[host.id] = tuple(dict.fromkeys(ids))
    return result


__all__ = [
    "DRIVER_JOB_ID_PREFIX",
    "build_driver_job_id",
    "modules_for_specs",
    "package_names_for_specs",
    "new_driver_job_id",
    "next_driver_job_seq",
    "pci_by_host",
    "pci_ids_by_host",
    "probe_hosts",
    "vendor_pci_addresses",
]
