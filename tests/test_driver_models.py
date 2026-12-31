"""驱动子系统 · driver.yaml 数据模型（纯数据，拒绝可执行键）。"""

import pytest
from pydantic import ValidationError

from firmware_manager.drivers.models import DriverCode, DriverManifest

GOOD: dict = {
    "schema_version": 1,
    "id": "linkdata-ps3stor",
    "vendor": "linkdata",
    "module": "ps3stor",
    "version": "2.0.0.105",
    "os_key": "el8-x86_64",
    "arch": "x86_64",
    "package": {
        "format": "rpm",
        "name": "ps3stor",
        "file": "ps3stor-2.0.0.105-1.el8.x86_64.rpm",
        "sha256": "0" * 64,
    },
}


def _with(**changes: object) -> dict:
    return {**GOOD, **changes}


def test_good_manifest_loads() -> None:
    manifest = DriverManifest.model_validate(GOOD)
    assert manifest.vendor == "linkdata"
    assert manifest.module == "ps3stor"
    assert manifest.package.format == "rpm"
    assert manifest.is_deb is False


def test_deb_package_is_recognised() -> None:
    pkg = {**GOOD["package"], "format": "deb", "file": "ps3stor_2.0.0.105_amd64.deb"}
    manifest = DriverManifest.model_validate(_with(package=pkg))
    assert manifest.is_deb is True


def test_schema_version_must_be_supported() -> None:
    with pytest.raises(ValidationError):
        DriverManifest.model_validate(_with(schema_version=2))


def test_package_file_cannot_escape_its_directory() -> None:
    for bad in ("../evil.rpm", "a/b.rpm", "..\\evil.rpm", ".hidden.rpm"):
        pkg = {**GOOD["package"], "file": bad}
        with pytest.raises(ValidationError):
            DriverManifest.model_validate(_with(package=pkg))


def test_format_must_be_rpm_or_deb() -> None:
    pkg = {**GOOD["package"], "format": "msi"}
    with pytest.raises(ValidationError):
        DriverManifest.model_validate(_with(package=pkg))


def test_executable_keys_are_forbidden() -> None:
    with pytest.raises(ValidationError):
        DriverManifest.model_validate(_with(command="rm -rf /"))
    pkg = {**GOOD["package"], "postinst": "echo hi"}
    with pytest.raises(ValidationError):
        DriverManifest.model_validate(_with(package=pkg))


def test_os_key_must_agree_with_arch() -> None:
    with pytest.raises(ValidationError):
        DriverManifest.model_validate(_with(os_key="el8-aarch64", arch="x86_64"))


def test_version_must_be_parsable() -> None:
    """含非字母数字字符（这里是 ``/``）的版本串不可解析 → 拒绝加载（§2.3 fail-closed）。"""
    with pytest.raises(ValidationError):
        DriverManifest.model_validate(_with(version="2.0/105"))


def test_module_name_is_restricted() -> None:
    with pytest.raises(ValidationError):
        DriverManifest.model_validate(_with(module="ps3stor; rm -rf /"))


def test_module_must_be_lowercase() -> None:
    with pytest.raises(ValidationError):
        DriverManifest.model_validate(_with(module="PS3Stor"))


def test_driver_code_is_a_closed_set() -> None:
    names = {code.name for code in DriverCode}
    for expected in (
        "HOST_UNREACHABLE",
        "AUTH_FAILED",
        "HOST_PROBE_FAILED",
        "OS_UNSUPPORTED",
        "PACKAGE_NOT_FOUND",
        "PACKAGE_FORMAT_MISMATCH",
        "PACKAGE_SHA256_MISMATCH",
        "UPLOAD_FAILED",
        "BOOT_STATE_UNKNOWN",
        "SYSTEM_ON_CARD",
        "DOWNGRADE_NOT_SUPPORTED",
        "INSTALL_FAILED",
        "VERIFY_VERSION_MISMATCH",
        "PERM_DENIED",
        "CARD_STATE_UNKNOWN",
        "CARD_NOT_PRESENT",
        "CARD_NOT_SELECTED",
    ):
        assert expected in names


def test_manifest_pci_ids_are_optional_and_normalised() -> None:
    manifest = DriverManifest.model_validate(
        _with(pci_ids=["0x1000:0x10E2", "1ff2:30a2", "1000:10e2"])
    )
    assert manifest.pci_ids == ("1000:10e2", "1ff2:30a2")
    assert DriverManifest.model_validate(GOOD).pci_ids == ()


def test_manifest_pci_ids_reject_garbage() -> None:
    with pytest.raises(ValidationError):
        DriverManifest.model_validate(_with(pci_ids=["1000"]))
