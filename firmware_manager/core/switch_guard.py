"""PCIe Switch 刷写的**强制确认**依据 —— GUI 弹窗与 CLI 令牌共用同一套判定。

为什么要有这一道（2026-12-28 用户口径）：PCIe Switch 的固件包里带着**拓扑配置**
（lane 拆分、上游/下游端口分配）。刷错型号或版本的镜像后，Switch 会把 PCIe
拓扑**恢复为出厂默认** —— 整机链路可能降级甚至直接掉链，而且这不是"刷回旧版本"
就能立刻救回来的事。所以"本次计划里有 Switch"必须在执行前被**显式看见并逐台核对**，
不能藏在通用二次确认里被一行略过，也不能被脚本里写死的 ``--yes`` 永久关掉。

本模块只做**判定与文案**（纯函数：不弹窗、不读盘、不建连）：
* :func:`switch_upgrade_entries` —— 计划里**要刷写**的 Switch 条目（按 Manifest 的
  ``device_type`` 判；Manifest 查不到时按 ``psw`` 编号前缀保守兜底）；
* :func:`switch_entry_line` —— 每条一行「主机 · BDF · 编号 · 组件 当前→目标（型号·包 id）」，
  GUI 弹窗与 CLI 打印的是**同一行**（两处口径必须一致）；
* :func:`switch_warning_line` —— 计划生成后写进日志的提示（无 Switch 时返回 ``None``）。
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Any, Final

from ..constants import COMPONENT_LABELS, DeviceType, PlanAction

if TYPE_CHECKING:  # pragma: no cover - 仅类型引用
    from .models.plan import UpgradePlanDocument, UpgradePlanEntry

__all__ = [
    "SWITCH_ALIAS_PREFIX",
    "SWITCH_TOPOLOGY_WARNING",
    "switch_entry_line",
    "switch_upgrade_entries",
    "switch_warning_line",
]

#: Switch 的控制器编号前缀（``psw0`` / ``psw1``，见 ``Ps3SwitchAdapter.index_prefix``）。
#: 只在"Manifest 查不到"时当保守兜底用 —— 权威判据永远是 Manifest 的 ``device_type``。
SWITCH_ALIAS_PREFIX: Final[str] = "psw"

#: 强制确认里必须让操作员读到的后果说明（GUI 弹窗与 CLI 打印共用同一句）。
SWITCH_TOPOLOGY_WARNING: Final[str] = (
    "PCIe Switch 的固件里带拓扑配置：刷错型号或版本的镜像会把 PCIe 拓扑恢复为出厂默认"
    "（lane 拆分 / 端口配置改变），整机链路可能降级或掉链，且不是刷回旧版本就能立刻恢复的。"
    "请逐台核对下面的「型号 / 当前版本 → 目标版本 / 固件包」。"
)


def _manifests_by_id(manifests: Any) -> dict[str, Any]:
    """``{manifest.id: manifest}``；没有 ``id`` 的条目直接跳过（不猜）。"""
    mapping: dict[str, Any] = {}
    for manifest in manifests or ():
        key = getattr(manifest, "id", None)
        if key:
            mapping[str(key)] = manifest
    return mapping


def _is_switch_manifest(manifest: Any) -> bool:
    value = getattr(manifest, "device_type", "")
    token = str(getattr(value, "value", value) or "").strip().lower()
    return token == DeviceType.SWITCH.value


def _entry_is_switch(entry: Any, by_id: dict[str, Any]) -> bool:
    """条目是否属于 PCIe Switch：**先看 Manifest 的 device_type**，查不到才按编号前缀兜底。

    多组件条目（CPLD + 固件同升）按 ``components`` 逐个看 —— 单值视图
    ``entry.firmware_id`` 在多组件下会抛异常（见 ``models/plan.py`` 的 ``_sole_component``）。
    """
    for item in getattr(entry, "components", ()) or ():
        manifest = by_id.get(str(getattr(item, "manifest_id", "") or ""))
        if manifest is not None and _is_switch_manifest(manifest):
            return True
    alias = str(getattr(entry, "controller_alias", "") or "").strip().lower()
    return alias.startswith(SWITCH_ALIAS_PREFIX)


def switch_upgrade_entries(
    document: UpgradePlanDocument | None, manifests: Any
) -> tuple[UpgradePlanEntry, ...]:
    """计划里**要刷写**的 Switch 条目（``action`` 必须是 ``UPGRADE``）。

    SKIP / BLOCK / NO_MATCH / UNSUPPORTED 都不进执行、不产生 Task —— 让它们参与
    只会让"某台被跳过"也弹一遍强制确认，告警疲劳之后真正的确认会被随手点掉。
    """
    if document is None:
        return ()
    by_id = _manifests_by_id(manifests)
    entries = [
        entry
        for entry in getattr(document, "plans", ()) or ()
        if getattr(entry, "action", None) is PlanAction.UPGRADE and _entry_is_switch(entry, by_id)
    ]
    return tuple(entries)


def _component_label(component: Any) -> str:
    label = COMPONENT_LABELS.get(component)
    if label:
        return str(label)
    return str(getattr(component, "value", component) or "-")


def switch_entry_line(entry: Any, manifests: Any) -> str:
    """一条 Switch 计划条目 → 一行可核对文本（主机 · BDF · 编号 · 组件 当前→目标（型号·包 id））。"""
    by_id = _manifests_by_id(manifests)
    head = " · ".join(
        [
            str(getattr(entry, "host_id", "") or "-"),
            str(getattr(entry, "pci_address", "") or "-"),
            str(getattr(entry, "controller_alias", "") or "-"),
        ]
    )
    parts: list[str] = []
    for item in getattr(entry, "components", ()) or ():
        manifest = by_id.get(str(getattr(item, "manifest_id", "") or ""))
        model = "-"
        if manifest is not None:
            identity = getattr(manifest, "identity", None)
            models = tuple(getattr(identity, "models", ()) or ())
            if models:
                model = str(models[0])
        parts.append(
            f"{_component_label(getattr(item, 'component', None))} "
            f"{getattr(item, 'current_version', None) or '?'} → "
            f"{getattr(item, 'target_version', None) or '?'}"
            f"（{model} · {getattr(item, 'manifest_id', '') or '-'}）"
        )
    tail = "；".join(parts) if parts else "（无组件信息）"
    return f"{head} · {tail}"


def switch_warning_line(document: UpgradePlanDocument | None, manifests: Any) -> str | None:
    """计划期提示（写进日志/终端）：无 Switch 返回 ``None``（不制造噪音）。"""
    entries = switch_upgrade_entries(document, manifests)
    if not entries:
        return None
    by_id = _manifests_by_id(manifests)
    targets = "、".join(
        f"{getattr(entry, 'host_id', '')}:{getattr(entry, 'pci_address', '')}"
        f"({getattr(entry, 'controller_alias', '') or '?'})"
        for entry in entries
    )
    if not by_id:
        targets = targets or f"{len(entries)} 台"
    return (
        f"⚠ 本计划将刷写 {len(entries)} 台 PCIe Switch：{targets}。"
        "刷错固件会把 PCIe 拓扑恢复默认 —— 执行升级时会强制弹窗要求逐台核对。"
    )
