"""驱动的「产品型号范围」—— 把升级配置里选中的产品型号收敛成驱动侧可用的判据。

口径（与固件侧「选择产品型号」一致）：

* **空选择 = 不过滤**：驱动范围与现状完全一致（仓库/矩阵全量 × 全部主机）；
* **非空 = 只处理选中的产品型号**：
  1. 范围层（:func:`firmware_manager.drivers.targets.build_scope`）只保留这些型号所属
     厂商的驱动；
  2. 主机层（:func:`firmware_manager.drivers.planner.plan_entry`）额外要求该主机上
     **真有选中型号的卡**（按 PCI 身份比），否则阻断 ``CARD_NOT_SELECTED``。

驱动子系统刻意**不 import** ``catalog`` / ``gui``：这里只认鸭子类型
（带 ``key`` / ``label`` / ``vendor`` / ``pci_ids`` 的对象，:class:`~firmware_manager.catalog.ProductModel`
满足），要什么由调用方传进来 —— 与 ``models.py`` / ``planner.py`` 同一立场。

**选中型号没写 ``pci_ids``**（配置表里该型号未登记 PCI 身份，如部分 Stars 型号）时
无法做主机级 PCI 比对，只能退化成厂商级收窄（不阻断，照旧按驱动的
``pci_ids`` 判卡在位）—— 这是信息不足时的退化放行，不是漏判。
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from typing import Any, Final

from .pci import normalize_pci_id

#: 「未按产品型号收窄」时的统一说明文案（GUI 标签 / CLI 回显共用一份）。
ALL_PRODUCTS_NOTE: Final[str] = "未选产品型号（处理全部型号）"


@dataclass(frozen=True, slots=True)
class SelectedProduct:
    """一个被选中的产品型号在驱动侧需要的最小信息。"""

    key: str
    label: str
    vendor: str
    pci_ids: tuple[str, ...] = ()

    @property
    def declares_pci(self) -> bool:
        """该型号是否登记了 PCI 身份（没登记 = 无法按主机 PCI 收窄）。"""
        return bool(self.pci_ids)


def _pci_tuple(raw: Any) -> tuple[str, ...]:
    """归一化并去重（保序）；非法值 fail-fast（配置表一侧早已校验过，不静默吞）。"""
    items = raw if isinstance(raw, (list, tuple)) else (() if raw is None else (raw,))
    seen: dict[str, None] = {}
    for item in items:
        text = str(item or "").strip()
        if text:
            seen.setdefault(normalize_pci_id(text), None)
    return tuple(seen)


def selected_product_of(product: Any) -> SelectedProduct:
    """鸭子类型 → :class:`SelectedProduct`（``ProductModel`` 直接可用）。"""
    key = str(getattr(product, "key", "") or "").strip()
    vendor = str(getattr(product, "vendor", "") or "").strip().lower()
    model = str(getattr(product, "model", "") or "").strip()
    label = str(getattr(product, "label", "") or "").strip() or model or key
    return SelectedProduct(
        key=key,
        label=label,
        vendor=vendor,
        pci_ids=_pci_tuple(getattr(product, "pci_ids", ()) or ()),
    )


@dataclass(frozen=True, slots=True)
class ProductScope:
    """本次驱动操作的「选中产品型号」范围；空 = 不过滤。"""

    products: tuple[SelectedProduct, ...] = ()

    @classmethod
    def from_products(cls, products: Iterable[Any]) -> ProductScope:
        """按表内顺序收敛（同一个 key 只留一次）。"""
        seen: dict[str, SelectedProduct] = {}
        for product in products:
            item = selected_product_of(product)
            if item.key in seen:
                continue
            seen[item.key] = item
        return cls(tuple(seen.values()))

    @property
    def active(self) -> bool:
        return bool(self.products)

    def vendors(self) -> frozenset[str]:
        """选中型号涉及的厂商键（小写，非空）。"""
        return frozenset(item.vendor for item in self.products if item.vendor)

    def for_vendor(self, vendor: str) -> tuple[SelectedProduct, ...]:
        key = (vendor or "").strip().lower()
        return tuple(item for item in self.products if item.vendor == key)

    def pci_ids_for(self, vendor: str) -> tuple[str, ...]:
        """该厂商下选中型号声明的全部 PCI 身份（去重保序）。"""
        seen: dict[str, None] = {}
        for item in self.for_vendor(vendor):
            for pci_id in item.pci_ids:
                seen.setdefault(pci_id, None)
        return tuple(seen)

    def has_pci_for(self, vendor: str) -> bool:
        """该厂商的选中型号里是否**至少有一个**登记了 PCI 身份。"""
        return bool(self.pci_ids_for(vendor))

    def pci_ids(self) -> tuple[str, ...]:
        """全部选中型号声明的 PCI 身份（去重保序；空 = 一个都没登记）。"""
        seen: dict[str, None] = {}
        for item in self.products:
            for pci_id in item.pci_ids:
                seen.setdefault(pci_id, None)
        return tuple(seen)

    def all_declare_pci(self) -> bool:
        """是否**每个**选中型号都登记了 PCI 身份（有一个没登记就判不了主机侧，不收窄主机）。"""
        return bool(self.products) and all(item.declares_pci for item in self.products)

    def labels(self) -> tuple[str, ...]:
        return tuple(item.label for item in self.products)

    def describe(self) -> str:
        """一行说明（GUI 标签 / CLI 回显）：空范围给「未选产品型号」。"""
        if not self.products:
            return ALL_PRODUCTS_NOTE
        return f"已选产品型号：{'、'.join(self.labels())}"


__all__ = [
    "ALL_PRODUCTS_NOTE",
    "ProductScope",
    "SelectedProduct",
    "selected_product_of",
]
