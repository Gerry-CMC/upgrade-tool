"""``drivers/products.py``：升级配置选中的产品型号 → 驱动侧范围（空 = 不过滤）。"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from firmware_manager.drivers.products import (
    ALL_PRODUCTS_NOTE,
    ProductScope,
    selected_product_of,
)


def _product(key: str, label: str, vendor: str, pci_ids: tuple[str, ...] = ()) -> SimpleNamespace:
    return SimpleNamespace(key=key, label=label, model=label, vendor=vendor, pci_ids=pci_ids)


def test_empty_scope_is_inactive_and_does_not_filter() -> None:
    scope = ProductScope()
    assert scope.active is False
    assert scope.vendors() == frozenset()
    assert scope.pci_ids_for("linkdata") == ()
    assert scope.has_pci_for("linkdata") is False
    assert scope.labels() == ()
    assert scope.describe() == ALL_PRODUCTS_NOTE


def test_scope_reads_duck_typed_products() -> None:
    scope = ProductScope.from_products(
        [
            _product(
                "linkdata::2120-16i",
                "2120-16i",
                "Linkdata",
                ("1FF2:20A1:1FF2:0A11", "0x1000:0x10e2", "1000:10e2"),
            ),
            _product("stars::C82 PSW 63104", "C82 PSW 63104", "Stars", ("1eb6:6011:1eb6:6011",)),
        ]
    )
    assert scope.active is True
    assert scope.vendors() == frozenset({"linkdata", "stars"})
    assert scope.labels() == ("2120-16i", "C82 PSW 63104")
    assert scope.pci_ids_for("LINKdata") == ("1ff2:20a1:1ff2:0a11", "1000:10e2")
    assert scope.has_pci_for("stars") is True
    assert scope.pci_ids_for("broadcom") == ()
    assert scope.has_pci_for("broadcom") is False
    assert [item.label for item in scope.for_vendor("Stars")] == ["C82 PSW 63104"]
    assert scope.describe() == "已选产品型号：2120-16i、C82 PSW 63104"


def test_from_products_dedupes_by_key_and_keeps_order() -> None:
    scope = ProductScope.from_products(
        [
            _product("b", "B", "linkdata"),
            _product("a", "A", "linkdata"),
            _product("b", "B-dup", "linkdata"),
        ]
    )
    assert scope.labels() == ("B", "A")


def test_product_without_pci_ids_cannot_gate_by_pci() -> None:
    scope = ProductScope.from_products([_product("k", "C82 PSW 63144", "Stars")])
    assert scope.active is True
    assert scope.vendors() == frozenset({"stars"})
    assert scope.has_pci_for("stars") is False
    item = selected_product_of(_product("k", "C82 PSW 63144", "Stars"))
    assert item.declares_pci is False


def test_bad_pci_id_fails_fast() -> None:
    with pytest.raises(ValueError):
        ProductScope.from_products([_product("k", "X", "linkdata", ("1000",))])


def test_label_falls_back_to_model_then_key() -> None:
    item = selected_product_of(SimpleNamespace(key="k", model="M1", vendor="v", pci_ids=()))
    assert item.label == "M1"
    item = selected_product_of(SimpleNamespace(key="k", vendor="v"))
    assert item.label == "k"


def test_pci_ids_union_and_all_declare_pci() -> None:
    """``pci_ids()`` 跨型号并集（去重保序）；有一个型号没登记就判不了主机侧（all_declare_pci False）。"""
    scope = ProductScope.from_products(
        [
            _product("a", "A", "Linkdata", ("1000:10e2", "1ff2:20a1:1ff2:0a11")),
            _product("b", "B", "Linkdata", ("0x1000:0x10e2", "1ff2:20a3:1ff2:0a31")),
        ]
    )
    assert scope.pci_ids() == ("1000:10e2", "1ff2:20a1:1ff2:0a11", "1ff2:20a3:1ff2:0a31")
    assert scope.all_declare_pci() is True
    mixed = ProductScope.from_products(
        [_product("a", "A", "Linkdata", ("1000:10e2",)), _product("c", "C", "Stars")]
    )
    assert mixed.pci_ids() == ("1000:10e2",)
    assert mixed.all_declare_pci() is False
    assert ProductScope().pci_ids() == ()
    assert ProductScope().all_declare_pci() is False
