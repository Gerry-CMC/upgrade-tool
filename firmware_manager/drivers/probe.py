"""一台主机的「驱动面」只读探针：OS 身份 / 包管理器 / 已装驱动版本 / 启动盘 BDF。

只读：**不发任何写命令**，只依赖一个「有 ``run(command, timeout=…)`` 的对象」
（生产是 ``transport.executor.RemoteExecutor``，测试是 ``_FakeExecutor``）。
单条命令失败不会抛异常 —— 对应字段留空 / 记 ``None``，由 planner 按 fail-closed 判阻断。

``boot_state_known`` 是启动盘归属判定的前提：``lsblk`` 跑失败**或一条 BDF 都没解析出来**
都记 ``False``（planner 见到 ``False`` 一律阻断 ``BOOT_STATE_UNKNOWN`` —— 空集既可能
"真没装盘"也可能"输出没解析出来"，分不开时不猜，与整个项目的口径一致）。
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from typing import Any

from ..adapters.base import _parse_bdf_tokens
from . import commands
from .osinfo import os_key, parse_os_release
from .pci import parse_pci_inventory


@dataclass(frozen=True, slots=True)
class HostProbe:
    """探针结论（全部字段都是"读到的"，不含任何判断）。"""

    host_id: str
    os_id: str = ""
    os_version: str = ""
    arch: str = ""
    kernel: str = ""
    pkg_manager: str = ""
    module_versions: dict[str, str | None] = field(default_factory=dict)
    module_loaded: dict[str, bool] = field(default_factory=dict)
    #: 包管理器（rpm/dpkg）确认已安装的包名集合；查询失败 / 未查询时为空集（不猜已装）。
    installed_packages: frozenset[str] = frozenset()
    #: 各模块用于查询包管理器的包名候选（来自仓库 ``package.name``，缺省退模块名）。
    package_names: dict[str, tuple[str, ...]] = field(default_factory=dict)
    #: ``/sys/module/<m>/version``：内核里正在运行的模块版本（未加载 / 未上报为 None）。
    running_versions: dict[str, str | None] = field(default_factory=dict)
    boot_bdfs: tuple[str, ...] = ()
    boot_state_known: bool = False
    pci_ids: tuple[str, ...] = ()
    pci_state_known: bool = False

    @property
    def os_key(self) -> str:
        return os_key(self.os_id, self.os_version, self.arch)

    def version_of(self, module: str) -> str | None:
        return self.module_versions.get(module)

    def running_version_of(self, module: str) -> str | None:
        """内核里正在生效的模块版本（``/sys/module/<m>/version``）；读不到返回 ``None``。"""
        return self.running_versions.get(module) or None

    def package_installed(self, module: str, package_name: str = "") -> bool:
        """该模块对应的驱动包是否在包管理器里已安装（任一候选包名命中即算）。"""
        candidates = (
            self.package_names.get(module)
            or ((package_name,) if package_name else ())
            or (module,)
        )
        return any(name in self.installed_packages for name in candidates)


def parse_package_query(pkg_manager: str, text: str) -> frozenset[str]:
    """解析 :func:`commands.render_package_query` 的 stdout（stderr 已在命令里丢弃）。"""
    found: set[str] = set()
    for line in text.splitlines():
        row = line.strip()
        if not row:
            continue
        if pkg_manager == "rpm":
            if all(ch not in row for ch in (" ", "\t")) and row != "package":
                found.add(row)
        elif pkg_manager == "deb":
            name, _, status = row.partition(" ")
            if name and status.strip() == "install ok installed":
                found.add(name)
    return frozenset(found)


def _package_candidates(
    modules: Iterable[str], package_names: Mapping[str, Iterable[str]] | None
) -> dict[str, tuple[str, ...]]:
    out: dict[str, tuple[str, ...]] = {}
    for module in modules:
        raw = (package_names or {}).get(module) or ()
        names = tuple(dict.fromkeys(str(n).strip() for n in raw if str(n).strip()))
        out[module] = names or (module,)
    return out


def _query_installed_packages(
    executor: Any, pkg_manager: str, candidates: dict[str, tuple[str, ...]], timeout: int
) -> frozenset[str]:
    all_names = sorted({name for names in candidates.values() for name in names})
    if pkg_manager not in ("rpm", "deb") or not all_names:
        return frozenset()
    command = commands.render_package_query(pkg_manager, all_names)
    try:
        result = executor.run(command, timeout=timeout)
    except Exception:
        return frozenset()
    # rpm -q 部分包未装时整体 rc=1，但 stdout 仍列出已安装包 → 这里故意不看 return_code
    return parse_package_query(pkg_manager, result.stdout or "")


def _text(executor: Any, command: str, timeout: int) -> str:
    """跑一条只读命令；失败返回空串（不抛）。"""
    try:
        result = executor.run(command, timeout=timeout)
    except Exception:
        return ""
    if result.return_code != 0:
        return ""
    return (result.stdout or "").strip()


def _first_line(text: str) -> str:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def probe_host(
    executor: Any,
    *,
    host_id: str,
    modules: Iterable[str],
    timeout: int,
    package_names: Mapping[str, Iterable[str]] | None = None,
) -> HostProbe:
    """顺序跑只读命令，拼出 :class:`HostProbe`。

    每个模块查磁盘 ``modinfo`` 版本、``lsmod`` 是否加载、``/sys/module`` 运行版本；
    再按 ``pkg_manager`` 用 ``package_names``（module → 包名候选，缺省用模块名）查一次包管理器。
    """
    os_id, os_version = "", ""
    os_release = _text(executor, commands.OS_RELEASE, timeout)
    if os_release:
        os_id, os_version = parse_os_release(os_release)

    arch = _first_line(_text(executor, commands.UNAME_ARCH, timeout))
    kernel = _first_line(_text(executor, commands.UNAME_RELEASE, timeout))
    pkg_manager = _first_line(_text(executor, commands.PKG_MANAGER, timeout))

    boot_text = _text(executor, commands.BOOT_DEVICE_BDFS, timeout)
    boot_bdfs = tuple(sorted(_parse_bdf_tokens(boot_text)))
    boot_state_known = bool(boot_bdfs)

    pci_ids = parse_pci_inventory(_text(executor, commands.PCI_INVENTORY, timeout))
    pci_state_known = bool(pci_ids)

    module_list = tuple(dict.fromkeys(modules))
    module_versions: dict[str, str | None] = {}
    module_loaded: dict[str, bool] = {}
    running_versions: dict[str, str | None] = {}
    for module in module_list:
        raw_version = _text(executor, commands.render_module_version(module), timeout)
        version = _first_line(raw_version)
        module_versions[module] = version or None
        loaded_text = _text(executor, commands.render_module_loaded(module), timeout)
        module_loaded[module] = bool(loaded_text)
        running = _first_line(_text(executor, commands.render_running_module_version(module), timeout))
        running_versions[module] = running or None

    candidates = _package_candidates(module_list, package_names)
    installed_packages = _query_installed_packages(executor, pkg_manager, candidates, timeout)

    return HostProbe(
        host_id=host_id,
        os_id=os_id,
        os_version=os_version,
        arch=arch,
        kernel=kernel,
        pkg_manager=pkg_manager,
        module_versions=module_versions,
        module_loaded=module_loaded,
        installed_packages=installed_packages,
        package_names=candidates,
        running_versions=running_versions,
        boot_bdfs=boot_bdfs,
        boot_state_known=boot_state_known,
        pci_ids=pci_ids,
        pci_state_known=pci_state_known,
    )
