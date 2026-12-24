"""一台主机的「驱动面」只读探针：OS 身份 / 包管理器 / 已装驱动版本 / 启动盘 BDF。

只读：**不发任何写命令**，只依赖一个「有 ``run(command, timeout=…)`` 的对象」
（生产是 ``transport.executor.RemoteExecutor``，测试是 ``_FakeExecutor``）。
单条命令失败不会抛异常 —— 对应字段留空 / 记 ``None``，由 planner 按 fail-closed 判阻断。

``boot_state_known`` 是启动盘归属判定的前提：``lsblk`` 跑失败**或一条 BDF 都没解析出来**
都记 ``False``（planner 见到 ``False`` 一律阻断 ``BOOT_STATE_UNKNOWN`` —— 空集既可能
"真没装盘"也可能"输出没解析出来"，分不开时不猜，与整个项目的口径一致）。
"""

from __future__ import annotations

from collections.abc import Iterable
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
    boot_bdfs: tuple[str, ...] = ()
    boot_state_known: bool = False
    pci_ids: tuple[str, ...] = ()
    pci_state_known: bool = False

    @property
    def os_key(self) -> str:
        return os_key(self.os_id, self.os_version, self.arch)

    def version_of(self, module: str) -> str | None:
        return self.module_versions.get(module)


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
    executor: Any, *, host_id: str, modules: Iterable[str], timeout: int
) -> HostProbe:
    """顺序跑只读命令，拼出 :class:`HostProbe`。``modules`` 里的每个模块各问两遍。"""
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

    module_versions: dict[str, str | None] = {}
    module_loaded: dict[str, bool] = {}
    for module in modules:
        raw_version = _text(executor, commands.render_module_version(module), timeout)
        version = _first_line(raw_version)
        module_versions[module] = version or None
        loaded_text = _text(executor, commands.render_module_loaded(module), timeout)
        module_loaded[module] = bool(loaded_text)

    return HostProbe(
        host_id=host_id,
        os_id=os_id,
        os_version=os_version,
        arch=arch,
        kernel=kernel,
        pkg_manager=pkg_manager,
        module_versions=module_versions,
        module_loaded=module_loaded,
        boot_bdfs=boot_bdfs,
        boot_state_known=boot_state_known,
        pci_ids=pci_ids,
        pci_state_known=pci_state_known,
    )
