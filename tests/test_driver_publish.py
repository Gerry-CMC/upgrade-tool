"""驱动子系统 · 入库（上传）：本地 rpm/deb → 仓库 + driver.yaml + DRIVERS.sha256。"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.drivers.publish import (
    DriverDraft,
    arch_of,
    guess_driver_fields,
    guess_os_key,
    publish_driver,
    publish_drivers,
)
from firmware_manager.drivers.repository import (
    MANIFEST_FILE_NAME,
    DriverRepository,
    DriverRepositoryError,
)
from firmware_manager.hashing import sha256_file


@pytest.fixture
def repo_root(tmp_path: Path) -> Path:
    return tmp_path / "drivers"


def _package(tmp_path: Path, name: str = "ps3stor-1.2.3-1.el8.x86_64.rpm") -> Path:
    path = tmp_path / name
    path.write_bytes(f"FAKE-PKG-{name}".encode())
    return path


def _draft(package: Path, **overrides: object) -> DriverDraft:
    fields: dict[str, object] = {
        "vendor": "Linkdata",
        "module": "ps3stor",
        "version": "1.2.3",
        "os_key": "el8-x86_64",
        "package_file": package,
    }
    fields.update(overrides)
    return DriverDraft(**fields)  # type: ignore[arg-type]


def test_guess_driver_fields_reads_rpm_and_deb_names() -> None:
    assert guess_driver_fields("ps3stor-1.2.3-1.el8.x86_64.rpm") == ("ps3stor", "1.2.3", "x86_64")
    assert guess_driver_fields("ps3stor_1.2.3-1_amd64.deb") == ("ps3stor", "1.2.3", "x86_64")
    assert guess_driver_fields("ps3stor_2.0.0_arm64.deb") == ("ps3stor", "2.0.0", "aarch64")
    assert guess_driver_fields("weird.rpm") == ("weird", "", "")


def test_arch_of_takes_last_segment() -> None:
    assert arch_of("el8-x86_64") == "x86_64"
    assert arch_of("ubuntu22.04-aarch64") == "aarch64"
    assert arch_of("el8") == ""


def test_publish_creates_layout_manifest_and_index(tmp_path: Path, repo_root: Path) -> None:
    package = _package(tmp_path)
    result = publish_driver(repo_root, _draft(package))

    assert result.manifest_path == (
        repo_root / "linkdata" / "ps3stor" / "el8-x86_64" / "1.2.3" / MANIFEST_FILE_NAME
    )
    assert result.package_path == result.manifest_path.parent / package.name
    assert result.package_path.is_file()
    assert result.index_path == repo_root / "DRIVERS.sha256"
    assert result.index_entries == 2  # driver.yaml + 包文件
    assert result.overwritten is False
    assert result.manifest.package.sha256 == sha256_file(package)
    assert result.manifest.arch == "x86_64"
    assert DriverRepository(repo_root).verify() == ()
    picked = DriverRepository(repo_root).select(vendor="linkdata", module="ps3stor", os_key="el8-x86_64")
    assert picked is not None
    assert picked.manifest.version == "1.2.3"
    assert picked.manifest.module == "ps3stor"


def test_publish_fills_package_name_from_file_name(tmp_path: Path, repo_root: Path) -> None:
    package = _package(tmp_path)
    result = publish_driver(repo_root, _draft(package))
    assert result.manifest.package.name == "ps3stor"
    assert result.manifest.package.file == package.name
    assert result.manifest.id == "linkdata-ps3stor-el8-x86_64-1.2.3"


def test_publish_overwrites_same_version_and_drops_old_package_file(
    tmp_path: Path, repo_root: Path
) -> None:
    publish_driver(repo_root, _draft(_package(tmp_path, "ps3stor-1.2.3-1.el8.x86_64.rpm")))
    second = _package(tmp_path, "ps3stor-1.2.3-2.el8.x86_64.rpm")
    result = publish_driver(repo_root, _draft(second))

    assert result.overwritten is True
    folder = repo_root / "linkdata" / "ps3stor" / "el8-x86_64" / "1.2.3"
    assert sorted(item.name for item in folder.iterdir()) == [
        "driver.yaml",
        "ps3stor-1.2.3-2.el8.x86_64.rpm",
    ]
    assert result.index_entries == 2
    assert DriverRepository(repo_root).verify() == ()


@pytest.mark.parametrize(
    ("overrides", "fragment"),
    [
        ({"version": "v1.2 beta"}, "校验未通过"),
        ({"os_key": "el8"}, "os_key 必须以"),
        ({"vendor": "../evil"}, "厂商键"),
        ({"module": "PS3Stor"}, "校验未通过"),
        ({"package_file": Path("no-such.rpm")}, "驱动包文件不存在"),
    ],
)
def test_publish_rejects_bad_input(
    tmp_path: Path, repo_root: Path, overrides: dict[str, object], fragment: str
) -> None:
    draft = _draft(_package(tmp_path), **overrides)
    with pytest.raises(DriverRepositoryError) as excinfo:
        publish_driver(repo_root, draft)
    assert fragment in str(excinfo.value)
    assert not (repo_root / "linkdata").exists(), "校验失败不许留下半成品目录"


def test_publish_rejects_unsupported_suffix(tmp_path: Path, repo_root: Path) -> None:
    package = _package(tmp_path, "ps3stor-1.2.3.tar.gz")
    with pytest.raises(DriverRepositoryError) as excinfo:
        publish_driver(repo_root, _draft(package))
    assert "只支持 .rpm / .deb" in str(excinfo.value)


def test_publish_rejects_format_suffix_mismatch(tmp_path: Path, repo_root: Path) -> None:
    package = _package(tmp_path)
    with pytest.raises(DriverRepositoryError) as excinfo:
        publish_driver(repo_root, _draft(package, package_format="deb"))
    assert "包格式与文件后缀不一致" in str(excinfo.value)


def test_publish_refuses_dirty_repo(repo_root: Path, tmp_path: Path) -> None:
    stray = repo_root / "linkdata" / "ps3stor" / "el8-x86_64" / "0.9.0"
    stray.mkdir(parents=True)
    (stray / MANIFEST_FILE_NAME).write_text("schema_version: 1\n", encoding="utf-8", newline="")
    (repo_root / "DRIVERS.sha256").write_text("", encoding="utf-8", newline="")

    with pytest.raises(DriverRepositoryError) as excinfo:
        publish_driver(repo_root, _draft(_package(tmp_path)))
    assert "体检未通过" in str(excinfo.value)
    assert not (repo_root / "linkdata" / "ps3stor" / "el8-x86_64" / "1.2.3").exists()


def test_guess_os_key_table() -> None:
    assert guess_os_key("ps3stor-1.2.3-1.el8.x86_64.rpm") == "el8-x86_64"
    assert guess_os_key("ps3stor-2.0.0.105-1.el9.x86_64.rpm") == "el9-x86_64"
    assert guess_os_key("ps3stor_1.2.3-1~ubuntu22.04_amd64.deb") == "ubuntu22.04-x86_64"
    assert guess_os_key("ps3stor_1.2.3-1~debian12_arm64.deb") == "debian12-aarch64"
    assert guess_os_key("ngbe-1.0.0-1.ky10.x86_64.rpm") == "kylinv10-x86_64"
    assert guess_os_key("ps3stor_1.2.3-1_amd64.deb") == ""


def test_publish_drivers_batch_writes_all_and_rebuilds_index_once(
    tmp_path: Path, repo_root: Path
) -> None:
    el8 = _package(tmp_path, "ps3stor-1.2.3-1.el8.x86_64.rpm")
    el9 = _package(tmp_path, "ps3stor-1.2.3-1.el9.x86_64.rpm")
    drafts = [
        _draft(el8, os_key="el8-x86_64"),
        _draft(el9, os_key="el9-x86_64"),
    ]
    results = publish_drivers(repo_root, drafts)
    assert len(results) == 2
    assert results[0].index_entries == 4  # 2 个 driver.yaml + 2 个包
    assert results[1].index_entries == 4
    assert DriverRepository(repo_root).verify() == ()
    base = repo_root / "linkdata" / "ps3stor"
    assert (base / "el8-x86_64" / "1.2.3" / MANIFEST_FILE_NAME).is_file()
    assert (base / "el9-x86_64" / "1.2.3" / MANIFEST_FILE_NAME).is_file()


def test_publish_drivers_rejects_duplicate_target_in_one_batch(
    tmp_path: Path, repo_root: Path
) -> None:
    package = _package(tmp_path)
    with pytest.raises(DriverRepositoryError, match="重复"):
        publish_drivers(repo_root, [_draft(package), _draft(package)])


def test_publish_drivers_validates_everything_before_writing(
    tmp_path: Path, repo_root: Path
) -> None:
    good = _package(tmp_path, "ps3stor-1.2.3-1.el8.x86_64.rpm")
    bad = _package(tmp_path, "ps3stor-1.2.3-1.el9.x86_64.rpm")
    drafts = [
        _draft(good, os_key="el8-x86_64"),
        _draft(bad, os_key="el9-x86_64", version="v1.2 beta"),  # 不可解析 → 整批拒
    ]
    with pytest.raises(DriverRepositoryError):
        publish_drivers(repo_root, drafts)
    assert not (repo_root / "DRIVERS.sha256").exists()
    assert not (repo_root / "linkdata").exists()


def test_publish_driver_records_pci_ids(tmp_path: Path, repo_root: Path) -> None:
    package = _package(tmp_path)
    result = publish_driver(repo_root, _draft(package, pci_ids=("1000:10e2",)))
    assert result.manifest.pci_ids == ("1000:10e2",)
    assert "pci_ids:" in result.manifest_path.read_text(encoding="utf-8")
