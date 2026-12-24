"""产品卡 PCI 身份：归一 / 匹配 / 探针输出解析 —— 纯函数，零 SSH / 零 Qt。

口径与 ``config/products.yaml`` 的 ``pci_ids`` 一致：``vvvv:dddd`` 或
``vvvv:dddd:svvv:sddd``（小写十六进制）。匹配精度两级：

* 声明只有 ``vvvv:dddd`` → 主机卡的 vendor:device 相同即命中（不看子系统）；
* 声明四段 → 四个字段都必须相同；主机侧读不到子系统时**不算命中**（宁可不装）。
"""

from __future__ import annotations

import re
from collections.abc import Iterable
from typing import Final

_HEX4_RE: Final[re.Pattern[str]] = re.compile(r"^(?:0x)?([0-9a-f]{1,4})$")


def normalize_pci_id(raw: str) -> str:
    """归一成小写 ``vvvv:dddd[:svvv:sddd]``；空的子系统段丢掉；不合法抛 ``ValueError``。"""
    parts = [part for part in (raw or "").strip().lower().split(":") if part != ""]
    if len(parts) not in (2, 4):
        msg = f"PCI 身份格式不合法：{raw!r}（要 vvvv:dddd 或 vvvv:dddd:svvv:sddd）"
        raise ValueError(msg)
    hexes: list[str] = []
    for part in parts:
        match = _HEX4_RE.match(part)
        if match is None:
            msg = f"PCI 身份里的字段不是 4 位十六进制：{raw!r}"
            raise ValueError(msg)
        hexes.append(match.group(1).zfill(4))
    return ":".join(hexes)


def parse_pci_inventory(text: str) -> tuple[str, ...]:
    """探针输出（每行一个 ``vvvv:dddd:svvv:sddd``，子系统段可空）→ 归一去重排序；坏行跳过。"""
    found: set[str] = set()
    for line in (text or "").splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            found.add(normalize_pci_id(stripped))
        except ValueError:
            continue
    return tuple(sorted(found))


def pci_matches(declared: Iterable[str], present: Iterable[str]) -> bool:
    """声明的任一 PCI 身份是否命中主机上已发现的卡（精度规则见模块 docstring）。"""
    vendor_device: set[str] = set()
    full: set[str] = set()
    for raw in present:
        key = normalize_pci_id(raw)
        fields = key.split(":")
        vendor_device.add(":".join(fields[:2]))
        if len(fields) == 4:
            full.add(key)
    for raw in declared:
        key = normalize_pci_id(raw)
        if len(key.split(":")) == 4:
            if key in full:
                return True
        elif key in vendor_device:
            return True
    return False


__all__ = ["normalize_pci_id", "parse_pci_inventory", "pci_matches"]
