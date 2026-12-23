"""Adapter 注册表：``(工具, 设备类型)`` → Adapter 类。

**支持哪些型号由 ``config/products.yaml`` 决定**，不由本文件维护一份清单 ——
每个型号的 ``tool`` + ``device_type`` 经 :func:`~firmware_manager.adapters.families.resolve_adapter_name`
解析到这里的某个已注册类。加型号（已有工具家族）只改 products.yaml；
加**新工具**才需要新增解析器类，任何 YAML 都表达不了"怎么解析一个新 CLI 的输出"。

``manifest.yaml`` 的 ``adapter:`` 字段仍走同一条路径（§9 D1：Manifest 是纯数据）。
"""

from __future__ import annotations

from collections.abc import Iterator, Mapping
from typing import Any, Final

from ..errors import ManifestSchemaError
from .base import DeviceAdapter

__all__ = [
    "ADAPTER_REGISTRY",
    "PCI_FALLBACK_ADAPTER",
    "ensure_adapters_loaded",
    "get_adapter",
    "has_flashing_adapter",
    "iter_adapters",
    "register_adapter",
    "supported_device_types",
    "suggested_discovery_command",
]

ADAPTER_REGISTRY: dict[str, type[DeviceAdapter]] = {}

_LOADED = False


def ensure_adapters_loaded() -> None:
    """显式导入全部 Adapter 实现模块，触发装饰器注册。

    **为什么需要显式函数**：Adapter 通过 ``@register_adapter`` 在**模块导入时**注册。
    若调用方只 ``from .registry import ADAPTER_REGISTRY`` 而不曾导入
    ``adapters.broadcom`` 等实现模块，注册表里就**只有已被导入的那些** ——
    典型症状是"plan 阶段认为真实 Adapter 不支持 dump_firmware"，
    使本可刷写的设备被错误标记为无固件（§10.3 固件覆盖率统计失真）。

    延迟导入（函数内 import）而非模块级 import：模块级会让
    ``registry → linkdata.raid → base → registry`` 形成导入环。

    **新增厂商时必须把模块列进下面的导入**，否则``@register_adapter`` 永远不执行 ——
    症状是"文件生成了、类写对了，但扫描说没有 Adapter"。
    """
    global _LOADED
    if _LOADED:
        return
    _LOADED = True
    # 逐个导入：任一 Adapter 模块有导入错误时不应静默吞掉其他模块
    from . import (
        linkdata,  # noqa: F401
        mock,  # noqa: F401
        sugon,  # noqa: F401
        sxe,  # noqa: F401
    )
    from .broadcom import hba as _hba  # noqa: F401
    from .broadcom import raid as _raid  # noqa: F401
    from .linkdata import hba as _ld_hba  # noqa: F401
    from .linkdata import switch as _ld_switch  # noqa: F401


def register_adapter(cls: type[DeviceAdapter]) -> type[DeviceAdapter]:
    """类装饰器：以 :attr:`DeviceAdapter.name` 为键登记。"""
    if not cls.name:
        msg = f"{cls.__name__} 必须声明 name 才能注册"
        raise ManifestSchemaError(msg)
    ADAPTER_REGISTRY[cls.name] = cls
    return cls


def get_adapter(name: str) -> type[DeviceAdapter]:
    """按名称取 Adapter 类；未注册即 fail-fast（禁止"猜一个"继续）。

    ``name`` 可以是 ``@register_adapter`` 注册的类名，也可以是
    :data:`~firmware_manager.adapters.families.FAMILIES` 里的 ``(tool, device_type)``
    解析结果 —— 后者由 :func:`has_flashing_adapter` / 计划阶段写进 ``Device.adapter``。

    取用前先 :func:`ensure_adapters_loaded`，避免调用方忘了导入实现模块
    而拿到"未注册"的假阴性。
    """
    ensure_adapters_loaded()
    try:
        return ADAPTER_REGISTRY[name]
    except KeyError as exc:
        msg = (
            f"adapter={name!r} 未注册；已注册：{sorted(ADAPTER_REGISTRY)}"
            "\n（若这是 products.yaml 里某型号的 tool+device_type，"
            "说明该工具家族尚未实现 —— 需要在 adapters/families.py 与对应厂商模块里补上）"
        )
        raise ManifestSchemaError(msg) from exc


def iter_adapters() -> Iterator[type[DeviceAdapter]]:
    ensure_adapters_loaded()
    return iter(ADAPTER_REGISTRY.values())


def supported_device_types() -> Mapping[str, tuple[str, ...]]:
    ensure_adapters_loaded()
    return {name: cls.supported_device_types for name, cls in ADAPTER_REGISTRY.items()}


#: 引擎的 lspci 只读兜底写进 ``Device.adapter`` 的名字。它**不是一个 Adapter**：
#: ``ADAPTER_REGISTRY`` 里查不到，能力恒为"只读发现"。
PCI_FALLBACK_ADAPTER: Final[str] = "PciFallback"


def has_flashing_adapter(device: Any) -> bool:
    """这台设备背后有没有**真能刷写**的 Adapter（§11.1）。

    **判据是"名字能在注册表里查到"，不是"名字非空"**。只读 PCI 兜底会把
    ``adapter="PciFallback"`` 写进 Device（见 ``DiscoveryEngine._lspci_devices``），
    旧判据 ``if not device.adapter`` 对它恒为假 —— 于是只有 lspci 级别信息的卡
    被一路当作可刷设备排进计划，执行期才以
    ``Adapter PciFallback 不可用或未注册`` 整批阻断。

    **这是唯一的归属地**：planner / matcher 都调它。两处各写一份判据的代价是
    "计划说能刷、匹配说不能刷"这种自相矛盾，而它只在真机上才暴露。
    """
    name = str(getattr(device, "adapter", "") or "").strip()
    if not name or name == PCI_FALLBACK_ADAPTER:
        return False
    ensure_adapters_loaded()
    return name in ADAPTER_REGISTRY


def suggested_discovery_command(tool: str) -> str:
    """给运维的一句「在目标机手跑一遍看原始输出」的命令 —— 取该工具**真实**的列设备命令。

    **单一来源**：命令驱动的厂商（sxecli/sxe2cli/shcacli）直接复用其 ``cmd_list`` ——
    sxecli/sxe2cli 的有效枚举是 ``show``（``show all`` 会回一页帮助，见 sxe/nic.py、
    sxe/nic2.py）；shcacli 的 IB 卡**无 BDF**，枚举改用系统级 ``ibstat``（逐台 Serial /
    型号再由 ``shcacli cmd -d shca_N productinfo`` 补齐，见 sugon/ib.py 的真机核对）。
    非命令驱动的存储族（storcli64/ps3cli）沿用 ``<工具> show all`` 口径（行为与从前一致）。

    **为什么要收在这里**：展示层曾自己拼 ``f"{tool} show all"``，给 shcacli 拼出了
    一个根本无效的手动命令（2026-10-12 现场）—— 与发现期实际下发的枚举命令
    对不上，运维照着跑看不到东西，反而以为工具没铺成功。
    """
    tool = str(tool or "").strip()
    if not tool:
        return "厂商工具 show"
    ensure_adapters_loaded()
    for cls in ADAPTER_REGISTRY.values():
        if getattr(cls, "tool_binary", "") != tool:
            continue
        list_command = getattr(cls, "cmd_list", None)
        if list_command is None:
            continue
        try:
            # 命令驱动 Adapter 的 ``cmd_list`` 是 classmethod（不依赖实例状态），
            # 这里刻意不建 SSH 连接、不实例化，只取那条常量命令。
            command = str(list_command())
        except TypeError:
            continue  # 非 classmethod 形态（如存储族）—— 退回通用口径
        if command:
            return command
    return f"{tool} show all"
