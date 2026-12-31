"""``drivers/service.py``：编排层（探针并发 / PCI 地址取数 / 计划汇总 / 任务 ID）。"""

from __future__ import annotations

from datetime import datetime, timezone
from pathlib import Path

import pytest

from firmware_manager.constants import DeviceType, ErrorCode
from firmware_manager.core.models.adapter_result import AdapterResult
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.drivers import service
from firmware_manager.drivers.models import DriverCode
from firmware_manager.drivers.repository import DriverRepository, write_driver_index
from firmware_manager.drivers.service import (
    build_driver_job_id,
    modules_for_specs,
    next_driver_job_seq,
    pci_by_host,
    vendor_pci_addresses,
)
from firmware_manager.hashing import sha256_bytes


def _add_package(
    root: Path,
    *,
    vendor: str = "linkdata",
    os_key: str = "el8.8-x86_64",
    version: str = "2.0.0.105",
    fmt: str = "rpm",
    module: str = "ps3stor",
    arch: str = "x86_64",
) -> None:
    folder = root / vendor / module / os_key / version
    folder.mkdir(parents=True, exist_ok=True)
    package_name = f"{module}-{version}-1.{os_key.split('-')[0]}.{arch}.{fmt}"
    payload = f"PKG-{vendor}-{version}".encode()
    (folder / package_name).write_bytes(payload)
    (folder / "driver.yaml").write_text(
        "schema_version: 1\n"
        f"id: {vendor}-{module}\n"
        f"vendor: {vendor}\n"
        f"module: {module}\n"
        f"version: {version}\n"
        f"os_key: {os_key}\n"
        f"arch: {arch}\n"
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
    _add_package(root, vendor="broadcom", module="mpt3sas", version="45.0.0.1")
    write_driver_index(root)
    return DriverRepository(root)


def _host(host_id: str) -> Host:
    return Host(
        id=host_id,
        hostname=host_id,
        address="10.0.0.11",
        port=22,
        username="root",
        enabled=True,
    )


def _device(host_id: str, vendor: str, pci_address: str | None) -> Device:
    return Device(
        host_id=host_id,
        device_type=DeviceType.HBA,
        vendor=vendor,
        pci_address=pci_address,
    )


# ---------------- vendor_pci_addresses ---------------- #
def test_vendor_pci_returns_sorted_lowercase_addresses() -> None:
    devices = [
        _device("srv-001", "Linkdata", "0000:81:00.0"),
        _device("srv-001", "Linkdata", "0000:41:00.0"),
        _device("srv-001", "Broadcom", "0000:01:00.0"),
    ]
    assert vendor_pci_addresses(devices, "Linkdata") == ("0000:41:00.0", "0000:81:00.0")


def test_vendor_pci_is_none_when_no_device_of_that_vendor() -> None:
    devices = [_device("srv-001", "Broadcom", "0000:01:00.0")]
    assert vendor_pci_addresses(devices, "linkdata") is None


def test_vendor_pci_is_none_when_devices_have_no_address() -> None:
    devices = [
        Device(host_id="srv-001", device_type=DeviceType.HBA, vendor="Linkdata", serial="SN-1")
    ]
    assert devices[0].pci_address is None
    assert vendor_pci_addresses(devices, "linkdata") is None


# ---------------- modules_for_specs ---------------- #
def test_modules_for_specs_returns_only_matrix_modules(repo: DriverRepository) -> None:
    from firmware_manager.drivers.targets import DriverTargetSpec

    both = (
        DriverTargetSpec(vendor="linkdata", module="ps3stor"),
        DriverTargetSpec(vendor="broadcom", module="mpt3sas"),
    )
    assert modules_for_specs(repo, both) == ("mpt3sas", "ps3stor")
    only = (DriverTargetSpec(vendor="linkdata", module="ps3stor"),)
    assert modules_for_specs(repo, only) == ("ps3stor",)


# ---------------- plan_matrix ---------------- #
def test_plan_matrix_preserves_host_order_and_blocks_unknown(repo: DriverRepository) -> None:
    from firmware_manager.drivers.planner import plan_matrix
    from firmware_manager.drivers.targets import DriverTargetSpec

    hosts = [_host("srv-001"), _host("srv-002")]
    entries = plan_matrix(
        hosts,
        specs=(DriverTargetSpec(vendor="linkdata", module="ps3stor"),),
        repository=repo,
        probes={"srv-001": None},
        pci_by={("srv-001", "linkdata"): ("0000:41:00.0",)},
    )
    assert [e.host_id for e in entries] == ["srv-001", "srv-002"]
    assert entries[0].code is DriverCode.HOST_PROBE_FAILED
    # srv-002 既无探针也无 PCI → 仍是探针失败（决策顺序：探针在最前）
    assert entries[1].code is DriverCode.HOST_PROBE_FAILED


def test_plan_matrix_blocks_when_pci_unknown(repo: DriverRepository) -> None:
    from firmware_manager.drivers.planner import plan_matrix
    from firmware_manager.drivers.probe import HostProbe
    from firmware_manager.drivers.targets import DriverTargetSpec

    probe = HostProbe(
        host_id="srv-001",
        os_id="rhel",
        os_version="8.8",
        arch="x86_64",
        kernel="4.18.0",
        pkg_manager="rpm",
        module_versions={"ps3stor": "2.0.0.90"},
        module_loaded={"ps3stor": False},
        boot_bdfs=("0000:00:1f.2",),
        boot_state_known=True,
    )
    entries = plan_matrix(
        [_host("srv-001")],
        specs=(DriverTargetSpec(vendor="linkdata", module="ps3stor"),),
        repository=repo,
        probes={"srv-001": probe},
        pci_by={},
    )
    assert (entries[0].action, entries[0].code) == ("SKIP", DriverCode.BOOT_STATE_UNKNOWN)


def test_pci_by_host_keys_by_host_and_vendor() -> None:
    hosts = [_host("srv-001"), _host("srv-002")]
    devices = {
        "srv-001": [_device("srv-001", "Linkdata", "0000:41:00.0")],
        "srv-002": [],
    }
    pci = pci_by_host(hosts, ("Linkdata", "broadcom"), lambda host_id: devices[host_id])
    assert pci[("srv-001", "linkdata")] == ("0000:41:00.0",)
    assert pci[("srv-001", "broadcom")] is None
    assert pci[("srv-002", "linkdata")] is None


# ---------------- probe_hosts ---------------- #
class _FakeSSH:
    ok: bool = True
    closed: int = 0

    def __init__(self, host: Host, settings: object) -> None:
        self.host = host

    def connect(self) -> AdapterResult:
        if self.ok:
            return AdapterResult.ok(message="ok")
        return AdapterResult.blocked(ErrorCode.SSH_CONNECT_FAILED, "连不上")

    def close(self) -> None:
        type(self).closed += 1


class _FakeExecutor:
    def __init__(self, ssh: object, settings: object) -> None:
        pass

    def run(self, command: str, timeout: int | None = None) -> object:
        from firmware_manager.transport.executor import CommandResult

        if command.startswith("cat /etc/os-release"):
            return CommandResult(
                command=command, return_code=0, stdout='ID="rhel"\nVERSION_ID="8.8"\n'
            )
        if command.startswith("uname -m"):
            return CommandResult(command=command, return_code=0, stdout="x86_64\n")
        if command.startswith("uname -r"):
            return CommandResult(command=command, return_code=0, stdout="4.18.0\n")
        if command.startswith("command -v"):
            return CommandResult(command=command, return_code=0, stdout="rpm\n")
        if command.startswith("modinfo"):
            return CommandResult(command=command, return_code=0, stdout="2.0.0.90\n")
        return CommandResult(command=command, return_code=0, stdout="")


def test_probe_hosts_returns_probe_and_none_on_connect_failure(
    monkeypatch: pytest.MonkeyPatch, repo: DriverRepository
) -> None:
    from firmware_manager.config import Settings

    monkeypatch.setattr(service, "SSHManager", _FakeSSH)
    monkeypatch.setattr(service, "RemoteExecutor", _FakeExecutor)
    probes = service.probe_hosts([_host("srv-001")], modules=("ps3stor",), settings=Settings())
    probe = probes["srv-001"]
    assert probe is not None
    assert probe.os_key == "el8.8-x86_64"
    assert probe.version_of("ps3stor") == "2.0.0.90"

    _FakeSSH.ok = False
    try:
        probes = service.probe_hosts([_host("srv-002")], modules=("ps3stor",), settings=Settings())
    finally:
        _FakeSSH.ok = True
    assert probes["srv-002"] is None


# ---------------- 任务 ID ---------------- #
def test_build_driver_job_id_shape() -> None:
    when = datetime(2026, 12, 23, 4, 0, 0, tzinfo=timezone.utc)
    assert build_driver_job_id("tower-1", created_at=when) == "DRV-20261223T040000-tower-1-001"


def test_next_driver_job_seq_skips_used() -> None:
    when = datetime(2026, 12, 23, 4, 0, 0, tzinfo=timezone.utc)
    first = build_driver_job_id("tower-1", created_at=when)
    assert next_driver_job_seq([first], controller_host="tower-1", created_at=when) == 2
    assert next_driver_job_seq([], controller_host="tower-1", created_at=when) == 1


# ---------------- pci_ids_by_host ---------------- #
def test_pci_ids_by_host_builds_four_and_two_segment_ids() -> None:
    from firmware_manager.drivers.service import pci_ids_by_host

    devices = [
        Device(
            host_id="srv-001",
            device_type=DeviceType.SWITCH,
            serial="SN-1",
            pci_vendor_id="1eb6",
            pci_device_id="6011",
            subsystem_vendor_id="1eb6",
            subsystem_device_id="6011",
        ),
        Device(
            host_id="srv-001",
            device_type=DeviceType.HBA,
            serial="SN-2",
            pci_vendor_id="1FF2",
            pci_device_id="30A2",
        ),
        # 缺 PCI ID 的设备行不参与判据（否则会把「没登记」误当成「没有这张卡」）
        Device(host_id="srv-001", device_type=DeviceType.HBA, vendor="Linkdata", serial="SN-3"),
    ]
    hosts = [_host("srv-001"), _host("srv-002")]
    result = pci_ids_by_host(hosts, lambda hid: [d for d in devices if d.host_id == hid])
    assert result["srv-001"] == ("1eb6:6011:1eb6:6011", "1ff2:30a2")
    assert result["srv-002"] == ()
