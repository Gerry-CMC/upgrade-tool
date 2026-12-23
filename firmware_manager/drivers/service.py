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
from collections.abc import Iterable, Mapping, Sequence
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
from .planner import DriverPlanEntry, plan_entry
from .probe import HostProbe, probe_host
from .repository import DriverRepository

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


def next_driver_job_seq(existing: Iterable[str], *, controller_host: str, created_at: datetime) -> int:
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
    existing = [path.name for path in logs.glob(f"{DRIVER_JOB_ID_PREFIX}-*")] if logs.is_dir() else []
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


def modules_for(repository: DriverRepository, vendors: Sequence[str] | None = None) -> tuple[str, ...]:
    """仓库里要探测的模块名（探针只问这些模块的版本/加载状态）。"""
    wanted = {v.strip().lower() for v in (vendors or ()) if v and v.strip()}
    modules = {
        candidate.manifest.module
        for candidate in repository.load_all()
        if not wanted or candidate.manifest.vendor_key in wanted
    }
    return tuple(sorted(modules))


def _probe_one(host: Host, *, modules: Sequence[str], settings: Settings) -> HostProbe | None:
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
        )
    except Exception:  # noqa: BLE001 - 单主机探针失败不得带走整轮
        return None
    finally:
        with contextlib.suppress(Exception):
            ssh.close()


def probe_hosts(
    hosts: Sequence[Host], *, modules: Sequence[str], settings: Settings
) -> dict[str, HostProbe | None]:
    """并发探针（池大小 ``settings.execution.max_hosts``），返回 ``host_id → 探针或 None``。"""
    if not hosts:
        return {}
    workers = max(1, min(settings.execution.max_hosts, len(hosts)))
    with ThreadPoolExecutor(max_workers=workers) as pool:
        futures = {
            pool.submit(_probe_one, host, modules=modules, settings=settings): host.id for host in hosts
        }
        return {host_id: future.result() for future, host_id in futures.items()}


def plan_hosts(
    hosts: Sequence[Host],
    *,
    vendor: str,
    repository: DriverRepository,
    probes: Mapping[str, HostProbe | None],
    pci_by_host: Mapping[str, tuple[str, ...] | None],
    explicit_version: str | None = None,
) -> tuple[DriverPlanEntry, ...]:
    """逐主机出计划条目（顺序与 ``hosts`` 一致；缺失的探针/PCI 一律按未知处理）。"""
    return tuple(
        plan_entry(
            probes.get(host.id),
            host_id=host.id,
            vendor=vendor,
            repository=repository,
            explicit_version=explicit_version,
            host_pci=pci_by_host.get(host.id),
        )
        for host in hosts
    )


__all__ = [
    "DRIVER_JOB_ID_PREFIX",
    "build_driver_job_id",
    "modules_for",
    "new_driver_job_id",
    "next_driver_job_seq",
    "plan_hosts",
    "probe_hosts",
    "vendor_pci_addresses",
]
