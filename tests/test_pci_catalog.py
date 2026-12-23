"""PCI ID → 型号 / 设备类型 目录（用户建议的 "vendor id / device id → models"）。

**现场症状**（2026-09-22 实测）：

* srv-002 上那两张 RAID 卡，目标机没有 ``ps3cli``、``lspci`` 也没有 pci.ids，
  输出只有 ``Class [0104]: Device [1ff2:30a2]`` —— 既没有类名也没有卡名，
  旧实现把型号填成 "Device"；
* srv-001 上的三模 HBA 9500-8i 被 ``storcli64``（RAID 侧的 Adapter）报成
  ``device_type=raid``，而固件仓库里那份 Manifest 声明的是 ``controller_modes: [HBA]``
  → 匹配阶段因 ``RAID != HBA`` 直接 BLOCK：**卡看得见、固件也在，就是匹配不上**。

两条成因的公共解法是把固件仓库自己的 ``identity.pci`` 当成权威身份表：
``vendor:device → 型号 / 设备类型 / 控制器模式 / Adapter / 工具``。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from firmware_manager.config import Settings
from firmware_manager.core.discovery.engine import DiscoveryEngine, _filter_pci_rows
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.pci_catalog import (
    BUILTIN_PCI_ENTRIES,
    PciCatalog,
    PciEntry,
    default_firmware_root,
    is_virtual_pci_vendor,
    normalize_pci_id,
)

pytestmark = pytest.mark.failure_scenario


# ---------------------------------------------------------------------- #
# 1) 归一化与虚拟设备识别
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("raw", "expected"),
    [("0xE6", "00e6"), ("E6", "00e6"), ("00e6", "00e6"), ("10E2", "10e2"), ("", ""), (None, "")],
)
def test_normalize_pci_id(raw: str | None, expected: str) -> None:
    assert normalize_pci_id(raw) == expected


@pytest.mark.parametrize("vendor", ["1af4", "1b36", "15ad", "1234"])
def test_virtual_vendors_are_recognized(vendor: str) -> None:
    assert is_virtual_pci_vendor(vendor)


def test_real_vendors_are_not_virtual() -> None:
    assert not is_virtual_pci_vendor("1000")
    assert not is_virtual_pci_vendor("1ff2")


# ---------------------------------------------------------------------- #
# 2) 从 Manifest 建表 + 逐级收窄
# ---------------------------------------------------------------------- #
def _manifest(**overrides: object) -> SimpleNamespace:
    base: dict[str, object] = {
        "id": "broadcom-9500-8i-39.00.00.00",
        "vendor": "broadcom",
        "device_type": SimpleNamespace(value="hba"),
        "adapter": "BroadcomHBAAdapter",
        "identity": SimpleNamespace(
            pci=(SimpleNamespace(vendor="1000", device="00E6", subvendor=None, subdevice=None),),
            models=("9500-8i",),
            controller_modes=(SimpleNamespace(value="HBA"),),
        ),
        "upgrade": SimpleNamespace(tool="storcli64"),
    }
    base.update(overrides)
    return SimpleNamespace(**base)


def test_catalog_from_manifests_reads_identity_and_management_fields() -> None:
    catalog = PciCatalog.from_manifests([_manifest()])
    match = catalog.resolve("0x1000", "0xe6")

    assert match is not None
    entry = match.entry
    assert entry.model == "9500-8i"
    assert entry.device_type == "hba"
    assert entry.controller_modes == ("HBA",)
    assert entry.adapter == "BroadcomHBAAdapter"
    assert entry.tool == "storcli64"
    assert entry.source == "manifest"
    assert match.is_authoritative


def test_catalog_prefers_the_most_specific_subsystem_match() -> None:
    catalog = PciCatalog(
        [
            PciEntry("1000", "10e2", model="通用", device_type="raid"),
            PciEntry(
                "1000",
                "10e2",
                subvendor_id="1000",
                subdevice_id="4010",
                model="专用",
                device_type="raid",
            ),
        ]
    )

    exact = catalog.resolve("1000", "10e2", subvendor_id="1000", subdevice_id="4010")
    loose = catalog.resolve("1000", "10e2")

    assert exact is not None and exact.entry.model == "专用"
    assert exact.level == "vendor+device+subsystem"
    assert loose is not None and loose.entry.model == "通用"


def test_catalog_returns_none_for_unknown_ids_instead_of_guessing() -> None:
    assert PciCatalog.from_manifests([_manifest()]).resolve("8086", "1521") is None
    assert PciCatalog.builtin().resolve("ffff", "ffff") is None
    assert PciCatalog.builtin().resolve("", "") is None


def test_manifest_entries_win_over_builtin_ones() -> None:
    """仓库里那份 Manifest 是"这张卡该怎么管"的权威声明，内置表只是兜底。"""
    catalog = PciCatalog.from_manifests([_manifest()]).merged(PciCatalog.builtin())
    match = catalog.resolve("1000", "00e6")

    assert match is not None
    assert match.entry.source == "manifest"
    assert match.entry.model == "9500-8i"


def test_builtin_never_claims_a_specific_model() -> None:
    """内置表只给"有把握的字段"：同一颗芯片会做成 8i/16i/24i，凭 ID 猜型号只会猜错。"""
    for entry in BUILTIN_PCI_ENTRIES:
        assert entry.model is None, entry
        assert entry.family, entry
        assert entry.device_type in {"raid", "hba", "nic", "ib"}, entry


def test_catalog_from_missing_repository_falls_back_to_builtin(tmp_path: Path) -> None:
    catalog = PciCatalog.from_repository(tmp_path / "does-not-exist")

    assert catalog.resolve("1000", "00e6") is not None, "仓库读不了也必须能用内置表工作"


def test_catalog_reads_pci_ids_from_the_product_table(tmp_path: Path) -> None:
    """``products.yaml`` 的 ``pci_ids`` 也是发现输入（型号表的字段文档就是这么写的）。"""
    from firmware_manager.catalog import ProductModel, save_catalog

    path = tmp_path / "config" / "products.yaml"
    path.parent.mkdir(parents=True)
    save_catalog(
        path,
        [
            ProductModel(
                model="3260-10i",
                vendor="Linkdata",
                device_type="raid",
                firmware_dir="raid/Linkdata/3260-10i",
                tool="ps3cli",
                adapter="LinkdataRAIDAdapter",
                pci_ids=("1ff2:30a2",),
            )
        ],
    )

    catalog = PciCatalog.from_catalog_file(path)
    match = catalog.resolve("1ff2", "30a2")

    assert match is not None
    assert match.entry.model == "3260-10i"
    assert match.entry.source == "products"
    assert match.entry.tool == "ps3cli"
    assert match.is_authoritative, "手填/回填过的 ID 是现场声明，不该被当成兜底表"


def test_catalog_file_that_does_not_exist_is_empty_not_fatal() -> None:
    assert len(PciCatalog.from_catalog_file(Path("/definitely/not/here.yaml"))) == 0
    assert len(PciCatalog.from_catalog_file(None)) == 0


def test_manifest_beats_product_table_on_conflict(tmp_path: Path) -> None:
    from firmware_manager.catalog import ProductModel, save_catalog

    path = tmp_path / "config" / "products.yaml"
    path.parent.mkdir(parents=True)
    save_catalog(
        path,
        [
            ProductModel(
                model="旧名字",
                vendor="broadcom",
                device_type="raid",
                firmware_dir="raid/broadcom/x",
                pci_ids=("1000:00e6",),
            )
        ],
    )

    catalog = PciCatalog.from_manifests([_manifest()]).merged(PciCatalog.from_catalog_file(path))

    assert catalog.resolve("1000", "00e6").entry.model == "9500-8i"


def test_default_firmware_root_finds_a_directory_with_manifest_index(
    tmp_path: Path, monkeypatch
) -> None:
    (tmp_path / "firmware").mkdir()
    (tmp_path / "firmware" / "MANIFESTS.sha256").write_text("", encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    assert default_firmware_root() == tmp_path / "firmware"


# ---------------------------------------------------------------------- #
# 3) lspci 只读兜底：型号来自 PCI ID，不是"从卡名里猜"
# ---------------------------------------------------------------------- #
def _engine(tmp_path: Path, catalog: PciCatalog) -> DiscoveryEngine:
    return DiscoveryEngine(
        host=Host(id="srv-002", address="10.0.0.2", username="root", password="x"),
        settings=Settings(),
        pci_catalog=catalog,
    )


def _lspci_row(
    bdf: str, vendor: str, device: str, *, cls: str = "0104", desc: str = ""
) -> dict[str, str]:
    return {
        "bdf": bdf,
        "device_type": "raid" if cls == "0104" else "hba",
        "pci_vendor_id": vendor,
        "pci_device_id": device,
        "subsystem_vendor_id": "",
        "subsystem_device_id": "",
        "description": desc,
        "class_code": cls,
        "class_label": "",
    }


def test_lspci_fallback_names_a_card_from_the_firmware_repository(tmp_path: Path) -> None:
    """目标机没装 pci.ids、也没装厂商工具时，型号只能来自仓库的 PCI 声明。"""
    catalog = PciCatalog.from_manifests(
        [
            _manifest(
                id="Linkdata-3260-10i-2.10.0.6",
                vendor="Linkdata",
                device_type=SimpleNamespace(value="raid"),
                adapter="LinkdataRAIDAdapter",
                identity=SimpleNamespace(
                    pci=(
                        SimpleNamespace(
                            vendor="1ff2", device="30a2", subvendor=None, subdevice=None
                        ),
                    ),
                    models=("3260-10i",),
                    controller_modes=(SimpleNamespace(value="RAID"),),
                ),
                upgrade=SimpleNamespace(tool="ps3cli"),
            )
        ]
    )
    engine = _engine(tmp_path, catalog)

    devices = engine._lspci_devices([_lspci_row("0000:c1:00.0", "1ff2", "30a2")])

    assert len(devices) == 1
    assert devices[0].model == "3260-10i"
    assert devices[0].vendor == "Linkdata"
    assert devices[0].device_type.value == "raid"
    assert devices[0].metadata["pci_catalog"] == "manifest"
    assert devices[0].metadata["manifest_id"] == "Linkdata-3260-10i-2.10.0.6"


def test_lspci_fallback_falls_back_to_the_description_then_to_the_pci_id(tmp_path: Path) -> None:
    engine = _engine(tmp_path, PciCatalog())

    named = engine._lspci_devices(
        [_lspci_row("0000:41:00.0", "8086", "1521", cls="0200", desc="Intel I350 Gigabit Network")]
    )
    assert named[0].model == "Intel I350 Gigabit Network"

    unnamed = engine._lspci_devices(
        [_lspci_row("0000:c1:00.0", "ffff", "0001")]
    )
    # 没有任何线索时**不编卡名**，型号留空（界面按 PCI ID 显示）
    assert unnamed[0].model is None
    assert unnamed[0].metadata["pci_id"] == "ffff:0001"


def test_filter_drops_virtual_and_onboard_controllers(tmp_path: Path) -> None:
    catalog = PciCatalog.from_manifests([_manifest()])
    rows = [
        _lspci_row("0000:01:01.0", "1af4", "1004", cls="0100", desc="Virtio SCSI"),  # 虚机
        _lspci_row("0000:03:00.0", "1b21", "0622", cls="0106", desc="ASMedia SATA"),  # 板载 SATA
        _lspci_row("0000:41:00.0", "1000", "00e6", cls="0107", desc=""),  # 真卡
    ]

    kept = _filter_pci_rows(rows, catalog)

    assert [row["bdf"] for row in kept] == ["0000:41:00.0"]


def test_filter_keeps_an_onboard_class_device_that_the_repository_knows() -> None:
    """仓库里登记过这个 PCI ID → 说明它确实被厂商工具接管，不能因为 class 是 SATA 就丢掉。"""
    catalog = PciCatalog([PciEntry("1b21", "0622", model="X", device_type="hba")])
    rows = [_lspci_row("0000:03:00.0", "1b21", "0622", cls="0106", desc="")]

    assert len(_filter_pci_rows(rows, catalog)) == 1


# ---------------------------------------------------------------------- #
# 4) 用仓库声明纠正 Adapter 报错的设备类型（"看得见却匹配不上"的根治点）
# ---------------------------------------------------------------------- #
def _device(**overrides: object) -> Device:
    payload: dict[str, object] = {
        "device_id": "d-0000_41_00_0",
        "host_id": "srv-001",
        "device_type": "raid",
        "vendor": "Broadcom",
        "model": "HBA 9500-8i",
        "pci_address": "0000:41:00.0",
        "pci_vendor_id": "1000",
        "pci_device_id": "00e6",
        "controller_mode": "RAID",
        "controller_index_raw": "c0",
        "adapter": "BroadcomRAIDAdapter",
        "firmware_version": "39.00.00.00",
    }
    payload.update(overrides)
    return Device(**payload)  # type: ignore[arg-type]


def test_reconcile_corrects_type_mode_and_adapter_together(tmp_path: Path) -> None:
    engine = _engine(tmp_path, PciCatalog.from_manifests([_manifest()]))

    corrected = engine._reconcile_with_catalog([_device()])[0]

    assert corrected.device_type.value == "hba"
    assert corrected.controller_mode.value == "HBA"
    assert corrected.adapter == "BroadcomHBAAdapter", "要交给管这张卡的那个 Adapter"
    assert "raid→hba" in corrected.metadata["catalog_corrected"]
    assert corrected.metadata["reported_adapter"] == "BroadcomRAIDAdapter"


def test_reconcile_never_touches_mode_when_the_type_agrees(tmp_path: Path) -> None:
    """类型一致时不能动 ``controller_mode``：IT / RAID 是同一张卡的真实工作模式。

    "实测 IT、仓库只有 RAID 固件"的正确结论是**不匹配**（BLOCK），
    而不是把模式改成 RAID 去凑一份固件包 —— 那等于刷错固件（§2.2 R38）。
    """
    engine = _engine(tmp_path, PciCatalog.from_manifests([_manifest()]))
    device = _device(
        device_type="hba",
        controller_mode="IT",
        adapter="BroadcomHBAAdapter",
        pci_vendor_id="1000",
        pci_device_id="00e6",
    )

    unchanged = engine._reconcile_with_catalog([device])[0]

    assert unchanged.controller_mode.value == "IT"
    assert "catalog_corrected" not in unchanged.metadata


def test_reconcile_leaves_devices_without_pci_ids_alone(tmp_path: Path) -> None:
    """拿不到 PCI ID 的设备（如 Mock / 只报卡名的 Adapter）一律不碰。"""
    engine = _engine(tmp_path, PciCatalog.from_manifests([_manifest()]))
    device = _device(pci_vendor_id=None, pci_device_id=None, device_type="raid")

    unchanged = engine._reconcile_with_catalog([device])[0]

    assert unchanged.device_type.value == "raid"
    assert "catalog_corrected" not in unchanged.metadata
