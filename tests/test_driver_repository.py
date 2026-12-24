"""驱动子系统 · 仓库（drivers/ 目录 + DRIVERS.sha256 索引）与选包。"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.drivers.repository import (
    DRIVERS_INDEX_NAME,
    MANIFEST_FILE_NAME,
    DriverRepository,
    DriverRepositoryError,
    build_index_text,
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
) -> Path:
    """在 ``root`` 下造一份 driver.yaml + 包文件（内容确定、哈希随之固定）。"""
    arch = os_key.rsplit("-", 1)[1]
    folder = root / vendor.lower() / module / os_key / version
    folder.mkdir(parents=True, exist_ok=True)
    suffix = "rpm" if fmt == "rpm" else "deb"
    package_name = f"{module}-{version}.{suffix}"
    package_bytes = f"FAKE-{vendor}-{os_key}-{version}-{fmt}".encode()
    (folder / package_name).write_bytes(package_bytes)
    (folder / "driver.yaml").write_text(
        "\n".join(
            [
                "schema_version: 1",
                f"id: {vendor.lower()}-{module}",
                f"vendor: {vendor}",
                f"module: {module}",
                f"version: {version}",
                f"os_key: {os_key}",
                f"arch: {arch}",
                "package:",
                f"  format: {fmt}",
                f"  name: {module}",
                f"  file: {package_name}",
                f"  sha256: {sha256_bytes(package_bytes)}",
                "",
            ]
        ),
        encoding="utf-8",
        newline="",
    )
    return folder


@pytest.fixture
def repo_root(tmp_path: Path) -> Path:
    root = tmp_path / "drivers"
    root.mkdir()
    return root


def test_load_all_accepts_registered_packages(repo_root: Path) -> None:
    _add_package(repo_root, version="2.0.0.105")
    assert write_driver_index(repo_root) == 2  # driver.yaml + 包文件

    candidates = DriverRepository(repo_root).load_all()
    assert len(candidates) == 1
    candidate = candidates[0]
    assert candidate.manifest.module == "ps3stor"
    assert candidate.manifest.version == "2.0.0.105"
    assert candidate.package_path.is_file()
    assert candidate.package_path.name == "ps3stor-2.0.0.105.rpm"


def test_missing_index_is_rejected(repo_root: Path) -> None:
    _add_package(repo_root)
    with pytest.raises(DriverRepositoryError) as excinfo:
        DriverRepository(repo_root).load_all()
    assert DRIVERS_INDEX_NAME in str(excinfo.value)


def test_unregistered_driver_yaml_is_rejected(repo_root: Path) -> None:
    _add_package(repo_root, version="2.0.0.90")
    write_driver_index(repo_root)
    _add_package(repo_root, version="2.0.0.105")  # 没重建索引

    with pytest.raises(DriverRepositoryError) as excinfo:
        DriverRepository(repo_root).load_all()
    assert "未登记" in str(excinfo.value)


def test_tampered_package_is_rejected(repo_root: Path) -> None:
    folder = _add_package(repo_root)
    write_driver_index(repo_root)
    (folder / "ps3stor-2.0.0.105.rpm").write_bytes(b"TAMPERED")

    with pytest.raises(DriverRepositoryError) as excinfo:
        DriverRepository(repo_root).load_all()
    assert "哈希" in str(excinfo.value)


def test_select_picks_highest_version_semantically(repo_root: Path) -> None:
    _add_package(repo_root, version="2.9.0.1")
    _add_package(repo_root, version="2.10.0.6")
    write_driver_index(repo_root)

    chosen = DriverRepository(repo_root).select(vendor="linkdata", module="ps3stor", os_key="el8-x86_64")
    assert chosen is not None
    assert chosen.manifest.version == "2.10.0.6"


def test_select_is_case_insensitive_on_vendor(repo_root: Path) -> None:
    _add_package(repo_root, vendor="Linkdata")
    write_driver_index(repo_root)
    repo = DriverRepository(repo_root)
    assert repo.select(vendor="Linkdata", module="ps3stor", os_key="el8-x86_64") is not None
    assert repo.select(vendor="linkdata", module="ps3stor", os_key="el8-x86_64") is not None
    assert repo.select(vendor="LINKDATA", module="ps3stor", os_key="el8-x86_64") is not None


def test_select_can_pin_an_explicit_version(repo_root: Path) -> None:
    _add_package(repo_root, version="2.0.0.90")
    _add_package(repo_root, version="2.0.0.105")
    write_driver_index(repo_root)
    repo = DriverRepository(repo_root)

    pinned = repo.select(vendor="linkdata", module="ps3stor", os_key="el8-x86_64", version="2.0.0.90")
    assert pinned is not None
    assert pinned.manifest.version == "2.0.0.90"
    assert repo.select(vendor="linkdata", module="ps3stor", os_key="el8-x86_64", version="9.9.9") is None


def test_select_returns_none_when_os_key_missing(repo_root: Path) -> None:
    _add_package(repo_root, os_key="el8-x86_64")
    write_driver_index(repo_root)
    assert DriverRepository(repo_root).select(vendor="linkdata", module="ps3stor", os_key="ubuntu22.04-x86_64") is None


def test_vendors_lists_lowercased_vendor_keys(repo_root: Path) -> None:
    _add_package(repo_root, vendor="Linkdata")
    _add_package(repo_root, vendor="broadcom", module="mpt3sas", os_key="el9-x86_64")
    write_driver_index(repo_root)
    assert DriverRepository(repo_root).vendors() == ("broadcom", "linkdata")


def test_verify_reports_a_missing_index(repo_root: Path) -> None:
    _add_package(repo_root)
    problems = DriverRepository(repo_root).verify()
    assert problems and DRIVERS_INDEX_NAME in problems[0]
    write_driver_index(repo_root)
    assert DriverRepository(repo_root).verify() == ()


def test_build_index_text_uses_relative_paths_without_dot_prefix(repo_root: Path) -> None:
    _add_package(repo_root)
    text = build_index_text(repo_root)
    lines = text.splitlines()
    assert len(lines) == 2
    for line in lines:
        _digest, relative = line.split("  ")
        assert not relative.startswith("./")
        assert not relative.startswith("/")
    assert any(line.endswith("linkdata/ps3stor/el8-x86_64/2.0.0.105/driver.yaml") for line in lines)


def test_select_filters_by_module(repo_root: Path) -> None:
    _add_package(repo_root, vendor="linkdata", module="ps3stor")
    _add_package(repo_root, vendor="linkdata", module="ngbe", version="1.0.0")
    write_driver_index(repo_root)
    repo = DriverRepository(repo_root)
    picked = repo.select(vendor="linkdata", module="ps3stor", os_key="el8-x86_64")
    assert picked is not None and picked.manifest.module == "ps3stor"
    other = repo.select(vendor="linkdata", module="ngbe", os_key="el8-x86_64")
    assert other is not None and other.manifest.version == "1.0.0"
    assert repo.select(vendor="linkdata", module="nosuch", os_key="el8-x86_64") is None


def test_drivers_lists_sorted_vendor_module_pairs(repo_root: Path) -> None:
    _add_package(repo_root, vendor="linkdata", module="ps3stor")
    _add_package(repo_root, vendor="broadcom", module="mpt3sas", version="45.0.0.1")
    write_driver_index(repo_root)
    assert DriverRepository(repo_root).drivers() == (
        ("broadcom", "mpt3sas"),
        ("linkdata", "ps3stor"),
    )


def test_verify_reports_legacy_three_level_layout(repo_root: Path) -> None:
    legacy = repo_root / "linkdata" / "el8-x86_64" / "2.0.0.105"
    legacy.mkdir(parents=True, exist_ok=True)
    (legacy / MANIFEST_FILE_NAME).write_text(
        "schema_version: 1\n", encoding="utf-8", newline=""
    )
    problems = DriverRepository(repo_root).verify()
    assert any("旧版三层布局" in item for item in problems)
