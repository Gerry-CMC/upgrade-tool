"""NIC/IB 的发现结果与 RAID/HBA 对齐：报不出 PCI 身份时用 BDF 从 lspci 补齐。

**背景**：RAID/HBA 的工具（ps3cli / storcli / sas4ircu）会把 ``Product Name`` /
``Vendor ID`` / ``Device ID`` 一起打出来，于是 PCI 目录能命名、匹配阶段能命中固件；
而 NIC/IB 的工具（sxe2cli / sxecli / shcacli）只给一张端口级表格（BDF/MAC/网卡名/版本），
``parse_devices`` 里根本没有 vendor:device 可填 —— 设备表"厂商/型号"列空成 "—"，
且因缺 PCI 身份而匹配不上任何固件、永远不进计划。

**修复**：``DiscoveryEngine._enrich_pci_identity`` 拿设备已知的 BDF 到只读 ``lspci``
探测结果里唯一命中一行，补齐 ``pci_vendor_id``/``pci_device_id``（及子系统），
再按 PCI 目录定 vendor/model —— 与 RAID/HBA 走完全相同的命名链路。红线：
* 已有 PCI 身份（纯 RAID/HBA 主机）**不触发 lspci**，行为逐字不变；
* 目录认不出该 ID 时只填 PCI 两段、**不编型号**（宁可显示 PCI ID）；
* 只补身份、**不改 adapter/firmware_version** —— 仍是厂商工具读到版本的可刷目标。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import DeviceType
from firmware_manager.core.discovery.engine import DiscoveryEngine
from firmware_manager.core.models.host import Host
from firmware_manager.pci_catalog import PciCatalog

pytestmark = pytest.mark.failure_scenario

#: products.yaml：1ff2:10b1（子系统 1ff2:0c21）声明成 Linkdata 1260-2A（NIC）。
_PRODUCTS_NIC = """\
version: 1
products:
- model: 1260-2A
  vendor: Linkdata
  device_type: nic
  firmware_dir: nic/Linkdata/1260-2A
  tool: sxe2cli
  pci_ids:
  - 1ff2:10b1:1ff2:0c21
"""

#: 一条 lspci -nnDvmm 候选行（BDF 与 sxe2cli 的 Device 列一致，带域）。
_LSPCI_ROW = {
    "bdf": "0000:27:00.0",
    "device_type": "nic",
    "pci_vendor_id": "1ff2",
    "pci_device_id": "10b1",
    "subsystem_vendor_id": "1ff2",
    "subsystem_device_id": "0c21",
    "description": "",
    "class_code": "0200",
    "class_label": "Ethernet controller",
}


def _catalog(text: str, tmp_path: Path) -> PciCatalog:
    path = tmp_path / "products.yaml"
    path.write_text(text, encoding="utf-8", newline="")
    return PciCatalog.from_catalog_file(path)


def _engine(pci_catalog: PciCatalog) -> DiscoveryEngine:
    return DiscoveryEngine(
        host=Host(id="srv-005", address="172.17.234.149", username="root", password="pw"),
        settings=Settings(),
        device_types=(DeviceType.NIC,),
        pci_catalog=pci_catalog,
    )


def _nic_device(engine: DiscoveryEngine, *, with_pci_ids: bool = False):
    """经 to_devices 造一台设备，模拟 Sxe2NicAdapter 的 parse_devices 输出。"""
    raw: dict[str, object] = {
        "device_type": DeviceType.NIC.value,
        "pci_address": "0000:27:00.0",
        "controller_index_raw": "c0",
        "firmware_version": "2.3.0.12",
        "metadata": {"source": "sxe2cli"},
    }
    if with_pci_ids:
        raw["pci_vendor_id"] = "dead"
        raw["pci_device_id"] = "beef"
        raw["vendor"] = "ReportedVendor"
        raw["model"] = "ReportedModel"
    return engine.to_devices([raw], adapter_name="Sxe2NicAdapter")[0]


def test_missing_pci_identity_is_filled_and_named(tmp_path: Path) -> None:
    """**主用例**：NIC 缺 PCI 身份 → 用 BDF 补齐并据目录定名（与 RAID/HBA 一致）。"""
    engine = _engine(_catalog(_PRODUCTS_NIC, tmp_path))
    engine._lspci_probe = lambda: ([_LSPCI_ROW], True)  # type: ignore[method-assign]
    device = _nic_device(engine)
    assert device.pci_vendor_id is None
    assert device.vendor is None

    [enriched] = engine._enrich_pci_identity([device])

    assert enriched.pci_vendor_id == "1ff2"
    assert enriched.pci_device_id == "10b1"
    assert enriched.subsystem_vendor_id == "1ff2"
    assert enriched.subsystem_device_id == "0c21"
    # 目录命中 → 厂商/型号被补上（这正是设备表里从 "—" 变成真名的来源）。
    assert enriched.vendor == "Linkdata"
    assert enriched.model == "1260-2A"
    # 关键红线：可刷性不受影响 —— adapter 与版本原样保留。
    assert enriched.adapter == "Sxe2NicAdapter"
    assert enriched.firmware_version == "2.3.0.12"
    assert enriched.metadata.get("pci_identity_source") == "lspci"


def test_devices_that_already_have_identity_skip_the_lspci_probe(tmp_path: Path) -> None:
    """纯 RAID/HBA（已带 PCI 身份）→ **不触发一次 lspci**，行为与改前逐字一致。"""
    engine = _engine(_catalog(_PRODUCTS_NIC, tmp_path))

    def _boom():
        raise AssertionError("已有 PCI 身份时不该跑 lspci 补齐")

    engine._lspci_probe = _boom  # type: ignore[method-assign]
    device = _nic_device(engine, with_pci_ids=True)

    [same] = engine._enrich_pci_identity([device])

    assert same is device, "无需补齐时原样返回同一对象，不做无谓的 model_copy"


def test_reported_vendor_model_is_never_overwritten(tmp_path: Path) -> None:
    """工具自己报出的 vendor/model 优先，补齐只在字段为空时填空缺。"""
    engine = _engine(_catalog(_PRODUCTS_NIC, tmp_path))
    # 只给 vendor/device、不给型号名：目录里也没有这条裸 ID 的型号声明时留空。
    row = {**_LSPCI_ROW, "subsystem_vendor_id": "", "subsystem_device_id": ""}
    engine._lspci_probe = lambda: ([row], True)  # type: ignore[method-assign]
    device = _nic_device(engine, with_pci_ids=True)

    [enriched] = engine._enrich_pci_identity([device])

    assert enriched.vendor == "ReportedVendor"
    assert enriched.model == "ReportedModel"


def test_unknown_pci_id_fills_ids_but_does_not_invent_a_name(tmp_path: Path) -> None:
    """目录认不出该 PCI ID → 只填身份两段、**不编 vendor/model**（宁可显示 PCI ID）。"""
    # 一个不含 1ff2:10b1 的目录（换成别的 ID）。
    other = _PRODUCTS_NIC.replace("1ff2:10b1:1ff2:0c21", "8086:1572")
    engine = _engine(_catalog(other, tmp_path))
    unknown_row = {**_LSPCI_ROW, "pci_vendor_id": "abcd", "pci_device_id": "ef01"}
    engine._lspci_probe = lambda: ([unknown_row], True)  # type: ignore[method-assign]
    device = _nic_device(engine)

    [enriched] = engine._enrich_pci_identity([device])

    assert enriched.pci_vendor_id == "abcd"
    assert enriched.pci_device_id == "ef01"
    assert enriched.vendor is None, "认不出就不编厂商"
    assert enriched.model is None, "认不出就不型号名"


def test_no_lspci_rows_leaves_device_untouched(tmp_path: Path) -> None:
    """lspci 探测无候选行（SSH 不通 / 没卡）→ fail-open，原样返回不臆造。"""
    engine = _engine(_catalog(_PRODUCTS_NIC, tmp_path))
    engine._lspci_probe = lambda: ([], False)  # type: ignore[method-assign]
    device = _nic_device(engine)

    [same] = engine._enrich_pci_identity([device])

    assert same is device


def test_no_matching_bdf_row_leaves_device_untouched(tmp_path: Path) -> None:
    """lspci 里没有该 BDF 的行 → 该设备原样保留，不乱贴别的卡的身份。"""
    engine = _engine(_catalog(_PRODUCTS_NIC, tmp_path))
    far_row = {**_LSPCI_ROW, "bdf": "0000:99:00.0"}
    engine._lspci_probe = lambda: ([far_row], True)  # type: ignore[method-assign]
    device = _nic_device(engine)

    [same] = engine._enrich_pci_identity([device])

    assert same.pci_vendor_id is None
    assert same.model is None


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
