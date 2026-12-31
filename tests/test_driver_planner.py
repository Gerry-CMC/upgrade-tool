"""``drivers/planner.py``：探针 + 仓库 → 每条主机驱动任务的决策（纯函数，不连 SSH）。"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from firmware_manager.drivers.models import DriverCode
from firmware_manager.drivers.planner import DriverPlanEntry, plan_entry, plan_matrix
from firmware_manager.drivers.probe import HostProbe
from firmware_manager.drivers.repository import (
    DriverRepository,
    write_driver_index,
)
from firmware_manager.hashing import sha256_bytes


def _add_package(
    root: Path,
    *,
    vendor: str = "linkdata",
    os_key: str = "el8-x86_64",
    version: str = "2.0.0.105",
    fmt: str = "rpm",
    module: str = "ps3stor",
    arch: str = "x86_64",
    pci_ids: tuple[str, ...] = (),
) -> None:
    folder = root / vendor / module / os_key / version
    folder.mkdir(parents=True, exist_ok=True)
    package_name = f"{module}-{version}-1.{os_key.split('-')[0]}.{arch}.{fmt}"
    payload = f"PKG-{vendor}-{version}".encode()
    (folder / package_name).write_bytes(payload)
    pci_block = ("pci_ids:\n" + "".join(f"  - {item}\n" for item in pci_ids)) if pci_ids else ""
    (folder / "driver.yaml").write_text(
        "schema_version: 1\n"
        f"id: {vendor}-{module}\n"
        f"vendor: {vendor}\n"
        f"module: {module}\n"
        f"version: {version}\n"
        f"os_key: {os_key}\n"
        f"arch: {arch}\n"
        f"{pci_block}"
        "package:\n"
        f"  format: {fmt}\n"
        f"  name: {module}\n"
        f"  file: {package_name}\n"
        f"  sha256: {sha256_bytes(payload)}\n",
        encoding="utf-8",
        newline="",
    )


@pytest.fixture
def repo(tmp_path: Path) -> DriverRepository:
    root = tmp_path / "drivers"
    _add_package(root)
    write_driver_index(root)
    return DriverRepository(root)


def _probe(**overrides: object) -> HostProbe:
    base: dict[str, object] = {
        "host_id": "srv-001",
        "os_id": "rhel",
        "os_version": "8",  # 主版本（VERSION_ID=8）→ os_key el8-x86_64；次版本规则见 test_driver_osinfo
        "arch": "x86_64",
        "kernel": "4.18.0-477.el8.x86_64",
        "pkg_manager": "rpm",
        "module_versions": {"ps3stor": "2.0.0.90"},
        "module_loaded": {"ps3stor": False},
        "boot_bdfs": ("0000:00:1f.2",),
        "boot_state_known": True,
    }
    base.update(overrides)
    return HostProbe(**base)  # type: ignore[arg-type]


def _installed_probe(**overrides: object) -> HostProbe:
    """包在 + 模块已加载（= 已生效安装）；默认运行版本与磁盘 modinfo 版本一致。"""
    merged: dict[str, object] = {
        "module_loaded": {"ps3stor": True},
        "package_names": {"ps3stor": ("ps3stor",)},
        "installed_packages": frozenset({"ps3stor"}),
    }
    merged.update(overrides)
    if "running_versions" not in merged:
        versions = merged.get("module_versions") or {}
        merged["running_versions"] = {"ps3stor": versions.get("ps3stor")}
    return _probe(**merged)


def _plan(probe: HostProbe | None, repo: DriverRepository, **kwargs: object) -> DriverPlanEntry:
    return plan_entry(
        probe,
        host_id="srv-001",
        vendor="linkdata",
        module="ps3stor",
        repository=repo,
        host_pci=("0000:41:00.0",),
        **kwargs,  # type: ignore[arg-type]
    )


def test_probe_failure_blocks(repo: DriverRepository) -> None:
    entry = _plan(None, repo)
    assert (entry.action, entry.code) == ("SKIP", DriverCode.HOST_PROBE_FAILED)


def test_unknown_os_is_unsupported(repo: DriverRepository) -> None:
    entry = _plan(_probe(os_id="", os_version=""), repo)
    assert (entry.action, entry.code) == ("SKIP", DriverCode.OS_UNSUPPORTED)


def test_missing_package_for_os_key_blocks(repo: DriverRepository) -> None:
    entry = _plan(_probe(os_id="ubuntu", os_version="22.04"), repo)
    assert (entry.action, entry.code) == ("SKIP", DriverCode.PACKAGE_NOT_FOUND)
    assert entry.os_key == "ubuntu22.04-x86_64"


def test_format_must_match_package_manager(repo: DriverRepository) -> None:
    entry = _plan(_probe(pkg_manager="deb"), repo)
    assert (entry.action, entry.code) == ("SKIP", DriverCode.PACKAGE_FORMAT_MISMATCH)


def test_no_package_manager_blocks(repo: DriverRepository) -> None:
    entry = _plan(_probe(pkg_manager="none"), repo)
    assert (entry.action, entry.code) == ("SKIP", DriverCode.PACKAGE_FORMAT_MISMATCH)


def test_unknown_boot_state_blocks(repo: DriverRepository) -> None:
    entry = _plan(_probe(boot_bdfs=(), boot_state_known=False), repo)
    assert (entry.action, entry.code) == ("SKIP", DriverCode.BOOT_STATE_UNKNOWN)


def test_unknown_card_pci_blocks(repo: DriverRepository) -> None:
    """取不到该厂商卡的位置（DB 无设备发现记录）→ fail-closed 阻断，不当作「没有卡」。"""
    entry = plan_entry(
        _probe(),
        host_id="srv-001",
        vendor="linkdata",
        module="ps3stor",
        repository=repo,
        host_pci=None,
    )
    assert (entry.action, entry.code) == ("SKIP", DriverCode.BOOT_STATE_UNKNOWN)
    assert "scan" in entry.reason


def test_system_on_card_is_blocked(repo: DriverRepository) -> None:
    entry = plan_entry(
        _probe(boot_bdfs=("0000:41:00.0",)),
        host_id="srv-001",
        vendor="linkdata",
        module="ps3stor",
        repository=repo,
        host_pci=("0000:41:00.0", "0000:81:00.0"),
    )
    assert (entry.action, entry.code) == ("SKIP", DriverCode.SYSTEM_ON_CARD)
    assert entry.package_path is None


def test_same_version_is_up_to_date(repo: DriverRepository) -> None:
    entry = _plan(_installed_probe(module_versions={"ps3stor": "2.0.0.105"}), repo)
    assert (entry.action, entry.code) == ("UP_TO_DATE", None)
    assert entry.installed_version == "2.0.0.105"


def test_missing_installed_version_is_install(repo: DriverRepository) -> None:
    entry = _plan(_probe(module_versions={"ps3stor": None}), repo)
    assert (entry.action, entry.code) == ("INSTALL", None)
    assert entry.target_version == "2.0.0.105"
    assert entry.package_path is not None and entry.package_path.is_file()


def test_older_installed_is_upgrade_install(repo: DriverRepository) -> None:
    entry = _plan(_probe(module_versions={"ps3stor": "2.0.0.90"}), repo)
    assert (entry.action, entry.code) == ("INSTALL", None)


def test_newer_installed_is_downgrade_block(repo: DriverRepository) -> None:
    entry = _plan(_installed_probe(module_versions={"ps3stor": "2.0.0.200"}), repo)
    assert (entry.action, entry.code) == ("SKIP", DriverCode.DOWNGRADE_NOT_SUPPORTED)


def test_explicit_version_pins_the_package(tmp_path: Path) -> None:
    root = tmp_path / "drivers"
    _add_package(root, version="2.0.0.90")
    _add_package(root, version="2.0.0.105")
    write_driver_index(root)
    repo = DriverRepository(root)
    entry = _plan(
        _probe(module_versions={"ps3stor": "2.0.0.90"}), repo, explicit_version="2.0.0.105"
    )
    assert entry.action == "INSTALL" and entry.target_version == "2.0.0.105"

    missing = _plan(_probe(), repo, explicit_version="9.9.9")
    assert (missing.action, missing.code) == ("SKIP", DriverCode.PACKAGE_NOT_FOUND)


def test_install_entry_is_self_contained(repo: DriverRepository) -> None:
    """计划条目自带 module / format / sha256 —— 执行器不必回头读仓库。"""
    entry = _plan(_probe(module_versions={"ps3stor": "2.0.0.90"}), repo)
    assert entry.module == "ps3stor"
    assert entry.package_format == "rpm"
    assert entry.package_sha256 == sha256_bytes(b"PKG-linkdata-2.0.0.105")


def test_vendor_is_case_insensitive(repo: DriverRepository) -> None:
    entry = plan_entry(
        _probe(),
        host_id="srv-001",
        vendor="Linkdata",
        module="ps3stor",
        repository=repo,
        host_pci=("0000:41:00.0",),
    )
    assert entry.action == "INSTALL"


def test_plan_entry_records_module_and_task_key(repo: DriverRepository) -> None:
    entry = _plan(_probe(), repo)
    assert entry.module == "ps3stor"
    assert entry.task_key == ("srv-001", "linkdata", "ps3stor")


def test_plan_matrix_expands_specs_then_hosts(repo: DriverRepository) -> None:
    from firmware_manager.drivers.targets import DriverTargetSpec

    hosts = [SimpleNamespace(id="srv-001"), SimpleNamespace(id="srv-002")]
    specs = (
        DriverTargetSpec(vendor="linkdata", module="ps3stor"),
        DriverTargetSpec(vendor="linkdata", module="ps3stor", targets={"el8-x86_64": "2.0.0.105"}),
    )
    probe = _probe()
    entries = plan_matrix(
        hosts,
        specs=specs,
        repository=repo,
        probes={"srv-001": probe, "srv-002": probe},
        pci_by={
            ("srv-001", "linkdata"): ("0000:41:00.0",),
            ("srv-002", "linkdata"): ("0000:41:00.0",),
        },
    )
    assert [(e.host_id, e.module, e.target_version) for e in entries] == [
        ("srv-001", "ps3stor", "2.0.0.105"),
        ("srv-002", "ps3stor", "2.0.0.105"),
        ("srv-001", "ps3stor", "2.0.0.105"),
        ("srv-002", "ps3stor", "2.0.0.105"),
    ]


def test_card_present_proceeds_to_install(tmp_path: Path) -> None:
    root = tmp_path / "drivers"
    _add_package(root, pci_ids=("1000:10e2",))
    write_driver_index(root)
    probe = _probe(pci_ids=("1000:10e2:1000:4010", "8086:1234"), pci_state_known=True)
    entry = _plan(probe, DriverRepository(root))
    assert entry.action == "INSTALL"


def test_card_absent_skips(tmp_path: Path) -> None:
    root = tmp_path / "drivers"
    _add_package(root, pci_ids=("1000:10e2",))
    write_driver_index(root)
    probe = _probe(pci_ids=("8086:1234",), pci_state_known=True)
    entry = _plan(probe, DriverRepository(root))
    assert (entry.action, entry.code) == ("SKIP", DriverCode.CARD_NOT_PRESENT)


def test_card_state_unknown_blocks(tmp_path: Path) -> None:
    root = tmp_path / "drivers"
    _add_package(root, pci_ids=("1000:10e2",))
    write_driver_index(root)
    entry = _plan(_probe(pci_ids=(), pci_state_known=False), DriverRepository(root))
    assert (entry.action, entry.code) == ("SKIP", DriverCode.CARD_STATE_UNKNOWN)


def test_card_check_comes_before_boot_state(tmp_path: Path) -> None:
    """卡都不在就别拿「启动盘未知」当理由 —— 顺序是契约。"""
    root = tmp_path / "drivers"
    _add_package(root, pci_ids=("1000:10e2",))
    write_driver_index(root)
    probe = _probe(
        pci_ids=("8086:1234",), pci_state_known=True, boot_bdfs=(), boot_state_known=False
    )
    entry = _plan(probe, DriverRepository(root))
    assert entry.code == DriverCode.CARD_NOT_PRESENT


def test_manifest_without_pci_ids_matches_any_host(repo: DriverRepository) -> None:
    """旧清单（没写 pci_ids）行为不变：不按卡过滤。"""
    entry = _plan(_probe(pci_ids=(), pci_state_known=False), repo)
    assert entry.action == "INSTALL"


def test_leftover_ko_without_package_is_not_treated_as_installed(repo: DriverRepository) -> None:
    """用户现场：rpm 已卸、lsmod 无模块、磁盘残留 ps3stor.ko 读出 2.8.3.10（比目标 2.0.0.105 还高）。"""
    entry = _plan(
        _probe(module_versions={"ps3stor": "2.8.3.10"}, module_loaded={"ps3stor": False}),
        repo,
    )
    assert (entry.action, entry.code) == ("INSTALL", None)
    assert entry.installed_version is None
    assert "未在包管理器" in entry.reason and "残留" in entry.reason


def test_loaded_module_without_package_is_not_treated_as_installed(repo: DriverRepository) -> None:
    entry = _plan(
        _probe(module_versions={"ps3stor": "2.0.0.105"}, module_loaded={"ps3stor": True}),
        repo,
    )
    assert entry.action == "INSTALL"
    assert entry.installed_version is None


def test_package_installed_but_module_not_loaded_is_not_up_to_date(repo: DriverRepository) -> None:
    probe = _probe(
        module_versions={"ps3stor": "2.0.0.105"},
        module_loaded={"ps3stor": False},
        package_names={"ps3stor": ("ps3stor",)},
        installed_packages=frozenset({"ps3stor"}),
    )
    entry = _plan(probe, repo)
    assert (entry.action, entry.code) == ("INSTALL", None)
    assert "已加载" in entry.reason or "未加载" in entry.reason


def test_running_old_version_after_disk_upgrade_is_not_up_to_date(repo: DriverRepository) -> None:
    """磁盘 .ko 已是 2.0.0.105，但内核里跑的还是 2.0.0.90 → 显示运行版本并判升级（装后重载）。"""
    entry = _plan(
        _installed_probe(
            module_versions={"ps3stor": "2.0.0.105"},
            running_versions={"ps3stor": "2.0.0.90"},
        ),
        repo,
    )
    assert (entry.action, entry.code) == ("INSTALL", None)
    assert entry.installed_version == "2.0.0.90"
    assert "运行版本" in entry.reason


def test_running_version_used_even_when_disk_modinfo_missing(repo: DriverRepository) -> None:
    entry = _plan(
        _installed_probe(
            module_versions={"ps3stor": None}, running_versions={"ps3stor": "2.0.0.105"}
        ),
        repo,
    )
    assert (entry.action, entry.code) == ("UP_TO_DATE", None)
    assert entry.installed_version == "2.0.0.105"


def test_package_name_differs_from_module_uses_manifest_package_name(
    repo: DriverRepository,
) -> None:
    """manifest.package.name 与模块名不同时，以包管理器查 manifest.package.name 为准。"""
    entry = _plan(
        _probe(
            module_versions={"ps3stor": "2.0.0.105"},
            module_loaded={"ps3stor": True},
            package_names={"ps3stor": ("ps3stor",)},
            installed_packages=frozenset({"ps3stor"}),
        ),
        repo,
    )
    assert entry.action == "UP_TO_DATE"


# ---------------------------------------------------------------------- #
# 选中产品型号范围（升级配置里选的产品型号 → 驱动只处理选中的型号）
# ---------------------------------------------------------------------- #
def _scope(*products: tuple[str, str, str, tuple[str, ...]]):
    from firmware_manager.drivers.products import ProductScope

    return ProductScope.from_products(
        [
            SimpleNamespace(key=key, label=label, model=label, vendor=vendor, pci_ids=pci_ids)
            for key, label, vendor, pci_ids in products
        ]
    )


def test_selected_model_present_allows_install(tmp_path: Path) -> None:
    """清单没写 pci_ids（不限卡），选中型号声明了 PCI 且主机上真有 → 照常安装。"""
    root = tmp_path / "drivers"
    _add_package(root)
    write_driver_index(root)
    probe = _probe(pci_ids=("1000:10e2:1000:4010",), pci_state_known=True)
    scope = _scope(("linkdata::2120-16i", "2120-16i", "Linkdata", ("1000:10e2",)))
    entry = _plan(probe, DriverRepository(root), product_scope=scope)
    assert (entry.action, entry.code) == ("INSTALL", None)


def test_selected_model_absent_blocks_with_card_not_selected(tmp_path: Path) -> None:
    root = tmp_path / "drivers"
    _add_package(root)
    write_driver_index(root)
    probe = _probe(pci_ids=("8086:1234:8086:0001",), pci_state_known=True)
    scope = _scope(("linkdata::2120-16i", "2120-16i", "Linkdata", ("1000:10e2",)))
    entry = _plan(probe, DriverRepository(root), product_scope=scope)
    assert (entry.action, entry.code) == ("SKIP", DriverCode.CARD_NOT_SELECTED)
    assert "2120-16i" in entry.reason
    assert "1000:10e2" in entry.reason


def test_host_with_unselected_model_of_same_vendor_blocks(tmp_path: Path) -> None:
    """主机上是同厂的**另一个**型号（没被选中）→ 不能拿「选中型号的并集」放过它。"""
    root = tmp_path / "drivers"
    _add_package(root)
    write_driver_index(root)
    probe = _probe(pci_ids=("1000:10e2:1000:4010",), pci_state_known=True)
    scope = _scope(("linkdata::2120-8i", "2120-8i", "Linkdata", ("1000:10e2:1000:4012",)))
    entry = _plan(probe, DriverRepository(root), product_scope=scope)
    assert (entry.action, entry.code) == ("SKIP", DriverCode.CARD_NOT_SELECTED)


def test_selected_model_check_needs_pci_state_even_when_manifest_has_no_pci(tmp_path: Path) -> None:
    """清单不限卡，但选中型号要靠 PCI 判 → 读不到 PCI 表必须阻断（不能当通过）。"""
    root = tmp_path / "drivers"
    _add_package(root)
    write_driver_index(root)
    probe = _probe(pci_ids=(), pci_state_known=False)
    scope = _scope(("linkdata::2120-16i", "2120-16i", "Linkdata", ("1000:10e2",)))
    entry = _plan(probe, DriverRepository(root), product_scope=scope)
    assert (entry.action, entry.code) == ("SKIP", DriverCode.CARD_STATE_UNKNOWN)


def test_manifest_card_check_comes_before_selected_model_check(tmp_path: Path) -> None:
    """驱动自己都不支持这张卡 → 报 CARD_NOT_PRESENT（而不是「没选中」）。"""
    root = tmp_path / "drivers"
    _add_package(root, pci_ids=("1ff2:20a1",))
    write_driver_index(root)
    probe = _probe(pci_ids=("8086:1234:8086:0001",), pci_state_known=True)
    scope = _scope(("linkdata::2120-16i", "2120-16i", "Linkdata", ("1000:10e2",)))
    entry = _plan(probe, DriverRepository(root), product_scope=scope)
    assert (entry.action, entry.code) == ("SKIP", DriverCode.CARD_NOT_PRESENT)


def test_selected_model_without_pci_ids_falls_back_to_manifest_only(tmp_path: Path) -> None:
    """同一厂商的选中型号没登记 PCI 身份 → 只按厂商收窄，主机判卡仍按清单 pci_ids。"""
    root = tmp_path / "drivers"
    _add_package(root, pci_ids=("1ff2:20a1",))
    write_driver_index(root)
    repo = DriverRepository(root)
    scope = _scope(("linkdata::2120-16i", "2120-16i", "Linkdata", ()))

    present = _probe(pci_ids=("8086:1234:8086:0001",), pci_state_known=True)
    entry = _plan(present, repo, product_scope=scope)
    assert entry.code == DriverCode.CARD_NOT_PRESENT

    # 换到清单不声明 pci_ids 的驱动上：选中型号没 PCI 可判 → 不额外拦
    root2 = tmp_path / "drivers2"
    _add_package(root2)
    write_driver_index(root2)
    entry2 = _plan(
        _probe(pci_ids=(), pci_state_known=False), DriverRepository(root2), product_scope=scope
    )
    assert (entry2.action, entry2.code) == ("INSTALL", None)


def test_selected_models_of_other_vendor_do_not_gate_this_driver(tmp_path: Path) -> None:
    """选中型号全是别的厂商 → 对 linkdata 这条驱动不产生 PCI 判据（厂商收窄由 build_scope 做）。"""
    root = tmp_path / "drivers"
    _add_package(root)
    write_driver_index(root)
    probe = _probe(pci_ids=(), pci_state_known=False)
    scope = _scope(("stars::C82 PSW 63104", "C82 PSW 63104", "Stars", ("1eb6:6011:1eb6:6011",)))
    entry = _plan(probe, DriverRepository(root), product_scope=scope)
    assert (entry.action, entry.code) == ("INSTALL", None)


def test_plan_matrix_passes_product_scope_to_every_entry(tmp_path: Path) -> None:
    from firmware_manager.drivers.targets import DriverTargetSpec

    root = tmp_path / "drivers"
    _add_package(root)
    write_driver_index(root)
    hosts = [SimpleNamespace(id="srv-001"), SimpleNamespace(id="srv-002")]
    probe = _probe(pci_ids=("8086:1234:8086:0001",), pci_state_known=True)
    scope = _scope(("linkdata::2120-16i", "2120-16i", "Linkdata", ("1000:10e2",)))
    entries = plan_matrix(
        hosts,
        specs=(DriverTargetSpec(vendor="linkdata", module="ps3stor"),),
        repository=DriverRepository(root),
        probes={"srv-001": probe, "srv-002": probe},
        pci_by={
            ("srv-001", "linkdata"): ("0000:41:00.0",),
            ("srv-002", "linkdata"): ("0000:41:00.0",),
        },
        product_scope=scope,
    )
    assert [entry.code for entry in entries] == [DriverCode.CARD_NOT_SELECTED] * 2


# ---------------------------------------------------------------------- #
# narrow_hosts：选了产品型号时，没有该型号卡的主机整台不进表
# ---------------------------------------------------------------------- #
def test_narrow_hosts_drops_hosts_without_selected_card() -> None:
    from firmware_manager.drivers.planner import narrow_hosts

    hosts = [SimpleNamespace(id="srv-001"), SimpleNamespace(id="srv-002")]
    probes = {
        "srv-001": _probe(pci_ids=("1000:10e2:1000:4010",), pci_state_known=True),
        "srv-002": _probe(pci_ids=("8086:1234:8086:0001",), pci_state_known=True),
    }
    scope = _scope(("linkdata::2120-16i", "2120-16i", "Linkdata", ("1000:10e2",)))
    kept, dropped = narrow_hosts(hosts, probes, scope)
    assert [host.id for host in kept] == ["srv-001"]
    assert dropped == ["srv-002"]


def test_narrow_hosts_keeps_probe_failure_and_unknown_card_state() -> None:
    """探针失败 / 读不到 PCI 表的主机**保留** —— 否则 HOST_UNREACHABLE、CARD_STATE_UNKNOWN 会静默消失。"""
    from firmware_manager.drivers.planner import narrow_hosts

    hosts = [
        SimpleNamespace(id="srv-001"),
        SimpleNamespace(id="srv-002"),
        SimpleNamespace(id="srv-003"),
    ]
    probes = {
        "srv-001": None,
        "srv-002": _probe(pci_ids=(), pci_state_known=False),
        "srv-003": _probe(pci_ids=("8086:1234:8086:0001",), pci_state_known=True),
    }
    scope = _scope(("linkdata::2120-16i", "2120-16i", "Linkdata", ("1000:10e2",)))
    kept, dropped = narrow_hosts(hosts, probes, scope)
    assert [host.id for host in kept] == ["srv-001", "srv-002"]
    assert dropped == ["srv-003"]


def test_narrow_hosts_keeps_everything_without_scope_or_without_pci_identity() -> None:
    from firmware_manager.drivers.planner import narrow_hosts
    from firmware_manager.drivers.products import ProductScope

    hosts = [SimpleNamespace(id="srv-001"), SimpleNamespace(id="srv-002")]
    probes = {
        "srv-001": _probe(pci_ids=("1000:10e2:1000:4010",), pci_state_known=True),
        "srv-002": _probe(pci_ids=("8086:1234:8086:0001",), pci_state_known=True),
    }
    assert narrow_hosts(hosts, probes, None) == (hosts, [])
    assert narrow_hosts(hosts, probes, ProductScope()) == (hosts, [])
    # 选中的型号里有一个没登记 pci_ids → 判不了，一台都不排除
    mixed = _scope(
        ("linkdata::2120-16i", "2120-16i", "Linkdata", ("1000:10e2",)),
        ("stars::C82 PSW 63144", "C82 PSW 63144", "Stars", ()),
    )
    assert narrow_hosts(hosts, probes, mixed) == (hosts, [])


# ---------------------------------------------------------------------- #
# prescreen_hosts：探测前按设备台账预筛（台账里没有选中型号卡的主机连都不连）
# ---------------------------------------------------------------------- #
def test_prescreen_hosts_drops_host_whose_ledger_has_no_selected_card() -> None:
    from firmware_manager.drivers.planner import prescreen_hosts

    hosts = [SimpleNamespace(id="srv-001"), SimpleNamespace(id="srv-002")]
    ledger = {
        "srv-001": ("1000:10e2:1000:4010",),
        "srv-002": ("1ff2:30a2:1ff2:0b21",),
    }
    scope = _scope(("linkdata::2120-16i", "2120-16i", "Linkdata", ("1000:10e2",)))
    kept, dropped = prescreen_hosts(hosts, ledger, scope)
    assert [host.id for host in kept] == ["srv-001"]
    assert dropped == ["srv-002"]


def test_prescreen_hosts_keeps_hosts_without_ledger_or_without_scope() -> None:
    """台账为空 / 没选型号 / 选中型号缺 pci_ids → 判不了就保留（fail-open，交给探测后复核）。"""
    from firmware_manager.drivers.planner import prescreen_hosts
    from firmware_manager.drivers.products import ProductScope

    hosts = [SimpleNamespace(id="srv-001"), SimpleNamespace(id="srv-002")]
    ledger = {"srv-001": ("1ff2:30a2:1ff2:0b21",), "srv-002": ()}
    scope = _scope(("linkdata::2120-16i", "2120-16i", "Linkdata", ("1000:10e2",)))
    kept, dropped = prescreen_hosts(hosts, ledger, scope)
    assert [host.id for host in kept] == ["srv-002"]
    assert dropped == ["srv-001"]
    assert prescreen_hosts(hosts, ledger, None) == (hosts, [])
    assert prescreen_hosts(hosts, ledger, ProductScope()) == (hosts, [])
    mixed = _scope(
        ("linkdata::2120-16i", "2120-16i", "Linkdata", ("1000:10e2",)),
        ("stars::C82 PSW 63144", "C82 PSW 63144", "Stars", ()),
    )
    assert prescreen_hosts(hosts, ledger, mixed) == (hosts, [])
