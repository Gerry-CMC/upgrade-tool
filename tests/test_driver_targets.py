"""驱动目标矩阵（``config/driver_targets/*.yaml``）：解析 / 隐式矩阵 / 点名版本校对。"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.drivers.repository import DriverRepository, write_driver_index
from firmware_manager.drivers.targets import (
    LATEST,
    DriverTargetsError,
    build_scope,
    discover_matrices,
    implicit_matrix,
    load_matrix,
    resolve_matrix_file,
    validate_matrix,
)
from firmware_manager.hashing import sha256_bytes

_GOOD_MATRIX = """
schema_version: 1
name: prod-mix
drivers:
  - vendor: linkdata
    module: ps3stor
    default: latest
    targets:
      el8-x86_64: "2.0.0.90"
      ubuntu22.04-x86_64: latest
  - vendor: broadcom
    module: mpt3sas
"""


def _pkg(root: Path, vendor: str, module: str, os_key: str, version: str) -> None:
    folder = root / vendor / module / os_key / version
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{module}-{version}.rpm"
    payload = f"PKG-{vendor}-{module}-{os_key}-{version}".encode()
    (folder / name).write_bytes(payload)
    (folder / "driver.yaml").write_text(
        "schema_version: 1\n"
        f"id: {vendor}-{module}-{os_key}-{version}\n"
        f"vendor: {vendor}\n"
        f"module: {module}\n"
        f"version: {version}\n"
        f"os_key: {os_key}\n"
        "arch: x86_64\n"
        "package:\n"
        "  format: rpm\n"
        f"  name: {module}\n"
        f"  file: {name}\n"
        f"  sha256: {sha256_bytes(payload)}\n",
        encoding="utf-8",
        newline="",
    )


@pytest.fixture
def repo_root(tmp_path: Path) -> Path:
    root = tmp_path / "drivers"
    _pkg(root, "linkdata", "ps3stor", "el8-x86_64", "2.0.0.90")
    _pkg(root, "linkdata", "ps3stor", "el8-x86_64", "2.0.0.105")
    _pkg(root, "linkdata", "ps3stor", "ubuntu22.04-x86_64", "2.0.0.105")
    _pkg(root, "broadcom", "mpt3sas", "el8-x86_64", "45.0.0.1")
    write_driver_index(root)
    return root


def _write_matrix(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8", newline="")
    return path


def test_load_matrix_reads_targets_and_default(tmp_path: Path) -> None:
    path = _write_matrix(tmp_path / "prod-mix.yaml", _GOOD_MATRIX)
    matrix = load_matrix(path)
    assert matrix.name == "prod-mix"
    assert [spec.driver_key for spec in matrix.specs] == ["linkdata/ps3stor", "broadcom/mpt3sas"]
    first = matrix.specs[0]
    assert first.version_for("el8-x86_64") == "2.0.0.90"
    assert first.version_for("ubuntu22.04-x86_64") is None  # latest → planner 去仓库挑最高版
    assert first.version_for("debian12-x86_64") is None  # 没写 → default=latest
    assert matrix.specs[1].default == LATEST


def test_load_matrix_rejects_forbidden_command_key(tmp_path: Path) -> None:
    body = (
        "schema_version: 1\ndrivers:\n  - vendor: linkdata\n"
        "    module: ps3stor\n    postinst: rm -rf /\n"
    )
    path = _write_matrix(tmp_path / "bad.yaml", body)
    with pytest.raises(DriverTargetsError) as excinfo:
        load_matrix(path)
    assert "禁用键" in str(excinfo.value)


def test_load_matrix_rejects_duplicate_driver(tmp_path: Path) -> None:
    body = (
        "schema_version: 1\ndrivers:\n"
        "  - vendor: linkdata\n    module: ps3stor\n"
        "  - vendor: linkdata\n    module: ps3stor\n"
    )
    path = _write_matrix(tmp_path / "dup.yaml", body)
    with pytest.raises(DriverTargetsError) as excinfo:
        load_matrix(path)
    assert "重复" in str(excinfo.value)


def test_load_matrix_rejects_unknown_schema_version(tmp_path: Path) -> None:
    path = _write_matrix(
        tmp_path / "v2.yaml", "schema_version: 2\ndrivers:\n  - {vendor: a, module: b}\n"
    )
    with pytest.raises(DriverTargetsError) as excinfo:
        load_matrix(path)
    assert "schema_version" in str(excinfo.value)


def test_load_matrix_rejects_missing_file(tmp_path: Path) -> None:
    with pytest.raises(DriverTargetsError) as excinfo:
        load_matrix(tmp_path / "nope.yaml")
    assert "不存在" in str(excinfo.value)


def test_resolve_matrix_file_accepts_name_or_path(tmp_path: Path) -> None:
    targets_dir = tmp_path / "config" / "driver_targets"
    assert resolve_matrix_file("prod-mix", targets_dir=targets_dir) == targets_dir / "prod-mix.yaml"
    assert resolve_matrix_file("a/b/my.yaml", targets_dir=targets_dir) == Path("a/b/my.yaml")
    assert resolve_matrix_file("C:/tmp/x.yml", targets_dir=targets_dir) == Path("C:/tmp/x.yml")


def test_discover_matrices_sorted_and_missing_dir_is_empty(tmp_path: Path) -> None:
    targets_dir = tmp_path / "targets"
    assert discover_matrices(targets_dir) == ()
    targets_dir.mkdir(parents=True)
    (targets_dir / "b.yaml").write_text("schema_version: 1\n", encoding="utf-8", newline="")
    (targets_dir / "a.yml").write_text("schema_version: 1\n", encoding="utf-8", newline="")
    assert [p.name for p in discover_matrices(targets_dir)] == ["a.yml", "b.yaml"]


def test_implicit_matrix_covers_every_repository_driver(repo_root: Path) -> None:
    matrix = implicit_matrix(DriverRepository(repo_root))
    assert [spec.driver_key for spec in matrix.specs] == ["broadcom/mpt3sas", "linkdata/ps3stor"]
    assert all(spec.default == LATEST for spec in matrix.specs)
    assert matrix.source is None


def test_validate_matrix_rejects_missing_pinned_version(repo_root: Path) -> None:
    body = (
        "schema_version: 1\ndrivers:\n  - vendor: linkdata\n    module: ps3stor\n"
        '    targets:\n      el8-x86_64: "9.9.9"\n'
    )
    matrix = load_matrix(_write_matrix(repo_root.parent / "pin.yaml", body))
    with pytest.raises(DriverTargetsError) as excinfo:
        validate_matrix(matrix, DriverRepository(repo_root))
    assert "没有这个版本" in str(excinfo.value)


def test_validate_matrix_rejects_driver_absent_from_repository(repo_root: Path) -> None:
    body = "schema_version: 1\ndrivers:\n  - vendor: linkdata\n    module: ngbe\n"
    matrix = load_matrix(_write_matrix(repo_root.parent / "absent.yaml", body))
    with pytest.raises(DriverTargetsError) as excinfo:
        validate_matrix(matrix, DriverRepository(repo_root))
    assert "不存在" in str(excinfo.value)


def test_build_scope_filters_by_vendor_and_errors_when_empty(repo_root: Path) -> None:
    repo = DriverRepository(repo_root)
    matrix_path = _write_matrix(repo_root.parent / "prod-mix.yaml", _GOOD_MATRIX)
    scoped = build_scope(repo, matrix_ref=str(matrix_path), vendors=("Broadcom",))
    assert [spec.driver_key for spec in scoped.specs] == ["broadcom/mpt3sas"]
    with pytest.raises(DriverTargetsError) as excinfo:
        build_scope(repo, matrix_ref=str(matrix_path), vendors=("nosuch",))
    assert "没有厂商" in str(excinfo.value)


def test_build_scope_without_matrix_uses_implicit_latest(repo_root: Path) -> None:
    scoped = build_scope(DriverRepository(repo_root))
    assert [spec.driver_key for spec in scoped.specs] == ["broadcom/mpt3sas", "linkdata/ps3stor"]


# ---------------------------------------------------------------------- #
# 选中产品型号范围（升级配置里选的产品型号 → 只跑这些型号所属厂商的驱动）
# ---------------------------------------------------------------------- #
def _scope(*products: tuple[str, str, str, tuple[str, ...]]):
    from types import SimpleNamespace

    from firmware_manager.drivers.products import ProductScope

    return ProductScope.from_products(
        [
            SimpleNamespace(key=key, label=label, model=label, vendor=vendor, pci_ids=pci_ids)
            for key, label, vendor, pci_ids in products
        ]
    )


def test_build_scope_narrows_to_selected_product_vendors(repo_root: Path) -> None:
    scope = _scope(("linkdata::2120-16i", "2120-16i", "Linkdata", ("1000:10e2",)))
    scoped = build_scope(DriverRepository(repo_root), product_scope=scope)
    assert [spec.driver_key for spec in scoped.specs] == ["linkdata/ps3stor"]


def test_build_scope_selected_products_and_vendor_filter_intersect(repo_root: Path) -> None:
    repo = DriverRepository(repo_root)
    matrix_path = _write_matrix(repo_root.parent / "prod-mix.yaml", _GOOD_MATRIX)
    scope = _scope(
        ("linkdata::2120-16i", "2120-16i", "Linkdata", ()),
        ("broadcom::9500-16i", "9500-16i", "Broadcom", ()),
    )
    scoped = build_scope(
        repo, matrix_ref=str(matrix_path), vendors=("broadcom",), product_scope=scope
    )
    assert [spec.driver_key for spec in scoped.specs] == ["broadcom/mpt3sas"]


def test_build_scope_selected_products_without_vendor_overlap_errors(repo_root: Path) -> None:
    scope = _scope(("linkdata::2120-16i", "2120-16i", "Linkdata", ()))
    with pytest.raises(DriverTargetsError) as excinfo:
        build_scope(DriverRepository(repo_root), vendors=("broadcom",), product_scope=scope)
    assert "没有交集" in str(excinfo.value)
    assert "2120-16i" in str(excinfo.value)


def test_build_scope_selected_products_without_driver_in_matrix_errors(repo_root: Path) -> None:
    scope = _scope(("stars::C82 PSW 63104", "C82 PSW 63104", "Stars", ("1eb6:6011:1eb6:6011",)))
    with pytest.raises(DriverTargetsError) as excinfo:
        build_scope(DriverRepository(repo_root), product_scope=scope)
    assert "没有对应驱动" in str(excinfo.value)
    assert "C82 PSW 63104" in str(excinfo.value)


def test_build_scope_empty_product_scope_keeps_every_driver(repo_root: Path) -> None:
    from firmware_manager.drivers.products import ProductScope

    scoped = build_scope(DriverRepository(repo_root), product_scope=ProductScope())
    assert [spec.driver_key for spec in scoped.specs] == ["broadcom/mpt3sas", "linkdata/ps3stor"]
