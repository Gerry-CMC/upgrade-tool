"""``drivers/pci.py``：产品卡 PCI 身份归一 / 匹配 / 探针输出解析（纯函数）。"""

from __future__ import annotations

import pytest

from firmware_manager.drivers.pci import normalize_pci_id, parse_pci_inventory, pci_matches


def test_normalize_accepts_hex_prefix_and_case() -> None:
    assert normalize_pci_id("0x1000:0x10E2") == "1000:10e2"
    assert normalize_pci_id(" 1FF2:30A2:1FF2:4010 ") == "1ff2:30a2:1ff2:4010"


def test_normalize_drops_empty_subsystem_segment() -> None:
    assert normalize_pci_id("1000:10e2::") == "1000:10e2"


def test_normalize_rejects_garbage() -> None:
    with pytest.raises(ValueError):
        normalize_pci_id("1000")
    with pytest.raises(ValueError):
        normalize_pci_id("1000:10e2:1000")


def test_two_part_declaration_matches_any_subsystem() -> None:
    assert pci_matches(("1000:10e2",), ("1000:10e2:1000:4010",)) is True


def test_four_part_declaration_requires_exact_subsystem() -> None:
    assert pci_matches(("1000:10e2:1000:4010",), ("1000:10e2:1000:4010",)) is True
    assert pci_matches(("1000:10e2:1000:4020",), ("1000:10e2:1000:4010",)) is False


def test_four_part_declaration_does_not_match_when_host_has_no_subsystem() -> None:
    assert pci_matches(("1000:10e2:1000:4010",), ("1000:10e2",)) is False


def test_parse_inventory_skips_bad_lines_and_sorts() -> None:
    text = "0x1000:0x10e2:0x1000:0x4010\n\n0x1ff2:0x30a2::\nbogus\n"
    assert parse_pci_inventory(text) == ("1000:10e2:1000:4010", "1ff2:30a2")
