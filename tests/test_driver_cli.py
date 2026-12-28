"""``fwmanager driver`` CLI：命令注册、只读扫描、dry-run 不碰执行器、JSON 可解析。"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from click.testing import CliRunner

from firmware_manager.cli import driver as driver_cli
from firmware_manager.cli.main import cli
from firmware_manager.config import Settings
from firmware_manager.constants import DeviceType
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.drivers.probe import HostProbe
from firmware_manager.drivers.repository import DriverRepository, write_driver_index
from firmware_manager.hashing import sha256_bytes
from firmware_manager.paths import Layout


def _add_package(
    root: Path, *, vendor: str = "linkdata", version: str = "2.0.0.105", module: str = "ps3stor"
) -> None:
    folder = root / vendor / module / "el8-x86_64" / version
    folder.mkdir(parents=True, exist_ok=True)
    package_name = f"{module}-{version}-1.el8.x86_64.rpm"
    payload = f"PKG-{vendor}-{version}".encode()
    (folder / package_name).write_bytes(payload)
    (folder / "driver.yaml").write_text(
        "schema_version: 1\n"
        f"id: {vendor}-{module}\n"
        f"vendor: {vendor}\n"
        f"module: {module}\n"
        f"version: {version}\n"
        "os_key: el8-x86_64\n"
        "arch: x86_64\n"
        "package:\n"
        "  format: rpm\n"
        f"  name: {module}\n"
        f"  file: {package_name}\n"
        f"  sha256: {sha256_bytes(payload)}\n",
        encoding="utf-8",
        newline="",
    )


def _host(host_id: str = "srv-001") -> Host:
    return Host(
        id=host_id,
        hostname=host_id,
        address="10.0.0.11",
        port=22,
        username="root",
        enabled=True,
    )


def _probe(host_id: str = "srv-001", installed: str = "2.0.0.90") -> HostProbe:
    return HostProbe(
        host_id=host_id,
        os_id="rhel",
        os_version="8",  # 主版本 → os_key el8-x86_64（次版本规则见 test_driver_osinfo）
        arch="x86_64",
        kernel="4.18.0",
        pkg_manager="rpm",
        module_versions={"ps3stor": installed},
        module_loaded={"ps3stor": True},
        boot_bdfs=("0000:00:1f.2",),
        boot_state_known=True,
    )


class _FakeRepo:
    def __init__(self, devices: list[Device]) -> None:
        self._devices = devices

    def devices_of(self, host_id: str) -> list[Device]:
        return [d for d in self._devices if d.host_id == host_id]


class _FakeCtx:
    def __init__(self, hosts: list[Host], devices: list[Device], layout: Layout) -> None:
        self.settings = Settings()
        self.layout = layout
        self._hosts = hosts
        self.repo = _FakeRepo(devices)

    def inventory(self, path: Path) -> object:
        return object()

    def hosts_of(self, document: object, *, selected: list[str]) -> list[Host]:
        return list(self._hosts)


@pytest.fixture
def ctx_and_repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> tuple[_FakeCtx, Path]:
    drivers_root = tmp_path / "drivers"
    _add_package(drivers_root)
    write_driver_index(drivers_root)

    hosts = [_host("srv-001")]
    devices = [
        Device(
            host_id="srv-001",
            device_type=DeviceType.HBA,
            vendor="Linkdata",
            pci_address="0000:41:00.0",
        )
    ]
    layout = Layout(root=tmp_path / "workspace")
    ctx = _FakeCtx(hosts, devices, layout)

    monkeypatch.setattr(driver_cli, "build_context", lambda *a, **kw: ctx)
    monkeypatch.setattr(driver_cli, "probe_hosts", lambda *a, **kw: {"srv-001": _probe()})
    return ctx, drivers_root


def test_driver_group_is_registered_and_has_three_commands() -> None:
    assert "driver" in cli.commands
    group = cli.commands["driver"]
    assert set(group.commands) == {"scan", "install", "upload"}
    result = CliRunner().invoke(cli, ["driver", "--help"])
    assert result.exit_code == 0
    assert "scan" in result.output and "install" in result.output
    assert "upload" in result.output


def test_scan_reports_plan_without_installing(ctx_and_repo: tuple[_FakeCtx, Path]) -> None:
    _, drivers_root = ctx_and_repo
    result = CliRunner().invoke(
        cli,
        ["driver", "scan", "-i", "inventory.yaml", "--drivers", str(drivers_root)],
    )
    assert result.exit_code == 0, result.output
    assert "srv-001" in result.output
    assert "INSTALL" in result.output
    assert "计划：" in result.output


def test_scan_json_output_is_parsable(ctx_and_repo: tuple[_FakeCtx, Path]) -> None:
    _, drivers_root = ctx_and_repo
    result = CliRunner().invoke(
        cli,
        [
            "driver",
            "scan",
            "-i",
            "inventory.yaml",
            "--drivers",
            str(drivers_root),
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload[0]["host_id"] == "srv-001"
    assert payload[0]["action"] == "INSTALL"
    assert payload[0]["target_version"] == "2.0.0.105"


def test_scan_without_driver_repo_still_probes_hosts(
    ctx_and_repo: tuple[_FakeCtx, Path], tmp_path: Path
) -> None:
    """驱动仓库缺失：不抛 traceback，**仍探测主机侧**（OS 键 / 包管理器）并给出修复提示。"""
    result = CliRunner().invoke(
        cli,
        [
            "driver",
            "scan",
            "-i",
            "inventory.yaml",
            "--drivers",
            str(tmp_path / "no-such-drivers"),
        ],
    )
    assert result.exit_code == 1, result.output
    assert "srv-001" in result.output
    assert "el8-x86_64" in result.output  # 主机侧 OS 键仍读到了
    joined = result.output
    assert "build_driver_index.py" in joined
    assert "Traceback" not in joined


def test_scan_without_driver_repo_json_is_parsable(
    ctx_and_repo: tuple[_FakeCtx, Path], tmp_path: Path
) -> None:
    result = CliRunner().invoke(
        cli,
        [
            "driver",
            "scan",
            "-i",
            "inventory.yaml",
            "--drivers",
            str(tmp_path / "no-such-drivers"),
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 1, result.output
    payload = json.loads(result.stdout)
    assert payload[0]["host_id"] == "srv-001"
    assert payload[0]["os_key"] == "el8-x86_64"
    assert payload[0]["code"] == "DRIVER_REPO_UNAVAILABLE"


def test_install_dry_run_never_calls_executor(
    ctx_and_repo: tuple[_FakeCtx, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    _, drivers_root = ctx_and_repo
    from firmware_manager.drivers import executor as executor_module

    def _boom(**kwargs: object) -> None:
        msg = "dry-run 不应调用执行器"
        raise AssertionError(msg)

    monkeypatch.setattr(executor_module, "run_driver_job", _boom)
    result = CliRunner().invoke(
        cli,
        [
            "driver",
            "install",
            "-i",
            "inventory.yaml",
            "--drivers",
            str(drivers_root),
            "-v",
            "linkdata",
            "--dry-run",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "INSTALL" in result.output


def test_driver_upload_creates_repo_content_and_index(tmp_path: Path) -> None:
    root = tmp_path / "drivers"
    package = tmp_path / "ps3stor-1.2.3-1.el8.x86_64.rpm"
    package.write_bytes(b"FAKE-RPM")
    result = CliRunner().invoke(
        cli,
        [
            "driver",
            "upload",
            "--drivers",
            str(root),
            "--package",
            str(package),
            "--vendor",
            "Linkdata",
            "--os-key",
            "el8-x86_64",
            "--version",
            "1.2.3",
            "--module",
            "ps3stor",
        ],
    )
    assert result.exit_code == 0, result.output
    assert "已入库" in result.output
    assert (root / "DRIVERS.sha256").is_file()
    assert DriverRepository(root).verify() == ()


def test_driver_upload_reports_bad_version_as_click_error(tmp_path: Path) -> None:
    package = tmp_path / "ps3stor-1.2.3-1.el8.x86_64.rpm"
    package.write_bytes(b"FAKE-RPM")
    result = CliRunner().invoke(
        cli,
        [
            "driver",
            "upload",
            "--drivers",
            str(tmp_path / "drivers"),
            "--package",
            str(package),
            "--vendor",
            "Linkdata",
            "--os-key",
            "el8-x86_64",
            "--version",
            "v1.2 beta",
            "--module",
            "ps3stor",
        ],
    )
    assert result.exit_code == 1
    assert "Traceback" not in result.output
    assert "校验未通过" in result.output


def _write_matrix(tmp_path: Path, body: str) -> Path:
    path = tmp_path / "targets" / "prod-mix.yaml"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8", newline="")
    return path


def test_scan_uses_matrix_pinned_version(
    ctx_and_repo: tuple[_FakeCtx, Path], tmp_path: Path
) -> None:
    _, drivers_root = ctx_and_repo
    _add_package(drivers_root, version="2.0.0.90")
    _add_package(drivers_root, version="2.0.0.105")
    write_driver_index(drivers_root)
    matrix = _write_matrix(
        tmp_path,
        "schema_version: 1\ndrivers:\n  - vendor: linkdata\n    module: ps3stor\n"
        '    targets:\n      el8-x86_64: "2.0.0.90"\n',
    )
    result = CliRunner().invoke(
        cli,
        [
            "driver",
            "scan",
            "-i",
            "inventory.yaml",
            "--drivers",
            str(drivers_root),
            "--matrix",
            str(matrix),
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert payload[0]["target_version"] == "2.0.0.90"
    assert payload[0]["module"] == "ps3stor"


def test_scan_without_matrix_covers_every_driver_in_repo(
    ctx_and_repo: tuple[_FakeCtx, Path],
) -> None:
    ctx, drivers_root = ctx_and_repo
    _add_package(drivers_root, vendor="broadcom", module="mpt3sas", version="45.0.0.1")
    write_driver_index(drivers_root)
    ctx.repo._devices.append(
        Device(
            host_id="srv-001",
            device_type=DeviceType.HBA,
            vendor="Broadcom",
            pci_address="0000:01:00.0",
        )
    )
    result = CliRunner().invoke(
        cli,
        [
            "driver",
            "scan",
            "-i",
            "inventory.yaml",
            "--drivers",
            str(drivers_root),
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert sorted((row["vendor"], row["module"]) for row in payload) == [
        ("broadcom", "mpt3sas"),
        ("linkdata", "ps3stor"),
    ]


def test_scan_matrix_with_unknown_version_fails_fast(
    ctx_and_repo: tuple[_FakeCtx, Path], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, drivers_root = ctx_and_repo
    matrix = _write_matrix(
        tmp_path,
        "schema_version: 1\ndrivers:\n  - vendor: linkdata\n    module: ps3stor\n"
        '    targets:\n      el8-x86_64: "9.9.9"\n',
    )

    def _boom(*args: object, **kwargs: object) -> dict:
        msg = "矩阵不合法时不应该去连主机"
        raise AssertionError(msg)

    monkeypatch.setattr(driver_cli, "probe_hosts", _boom)
    result = CliRunner().invoke(
        cli,
        [
            "driver",
            "scan",
            "-i",
            "inventory.yaml",
            "--drivers",
            str(drivers_root),
            "--matrix",
            str(matrix),
        ],
    )
    assert result.exit_code == 1
    assert "没有这个版本" in result.output
    assert "Traceback" not in result.output


def test_scan_vendor_filter_limits_scope(ctx_and_repo: tuple[_FakeCtx, Path]) -> None:
    _, drivers_root = ctx_and_repo
    _add_package(drivers_root, vendor="broadcom", module="mpt3sas", version="45.0.0.1")
    write_driver_index(drivers_root)
    result = CliRunner().invoke(
        cli,
        [
            "driver",
            "scan",
            "-i",
            "inventory.yaml",
            "--drivers",
            str(drivers_root),
            "-v",
            "broadcom",
            "--format",
            "json",
        ],
    )
    assert result.exit_code == 0, result.output
    payload = json.loads(result.stdout)
    assert {row["vendor"] for row in payload} == {"broadcom"}


def test_install_reboot_flag_is_passed_to_executor(
    ctx_and_repo: tuple[_FakeCtx, Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    """``driver install`` 默认 ``reboot=False``；加 ``--reboot`` 才透传 True（默认不自动重启）。"""
    _, drivers_root = ctx_and_repo
    from firmware_manager.drivers import executor as executor_module
    from firmware_manager.drivers.executor import DriverJobResult, DriverTaskResult

    captured: list[dict] = []

    def _fake_run_driver_job(**kwargs: object):
        captured.append(dict(kwargs))
        entries = kwargs["entries"]
        tasks = tuple(
            DriverTaskResult(
                host_id=e.host_id,
                vendor=e.vendor,
                module=e.module,
                action=e.action,
                result="INSTALLED",
                code=None,
                installed_version=e.target_version,
                target_version=e.target_version,
                loaded=True,
                reboot_required=False,
                message="ok",
            )
            for e in entries
        )
        return DriverJobResult(
            job_id=str(kwargs["job_id"]), vendors=("linkdata",), tasks=tasks
        )

    monkeypatch.setattr(executor_module, "run_driver_job", _fake_run_driver_job)
    for extra, expected in (([], False), (["--reboot"], True)):
        result = CliRunner().invoke(
            cli,
            [
                "driver",
                "install",
                "-i",
                "inventory.yaml",
                "--drivers",
                str(drivers_root),
                "--yes",
                *extra,
            ],
        )
        assert result.exit_code == 0, result.output
        assert captured[-1]["reboot"] is expected


def test_install_help_mentions_reboot_is_opt_in() -> None:
    result = CliRunner().invoke(cli, ["driver", "install", "--help"])
    assert result.exit_code == 0
    assert "--reboot" in result.output
    assert "默认不重启" in result.output


def test_install_has_no_version_option() -> None:
    result = CliRunner().invoke(cli, ["driver", "install", "--help"])
    assert result.exit_code == 0
    assert "--matrix" in result.output
    assert "--version" not in result.output


def test_driver_upload_accepts_multiple_packages_with_guessed_os_key(tmp_path: Path) -> None:
    root = tmp_path / "drivers"
    el8 = tmp_path / "ps3stor-1.2.3-1.el8.x86_64.rpm"
    el9 = tmp_path / "ps3stor-1.2.3-1.el9.x86_64.rpm"
    el8.write_bytes(b"FAKE-RPM-8")
    el9.write_bytes(b"FAKE-RPM-9")
    result = CliRunner().invoke(
        cli,
        [
            "driver",
            "upload",
            "--drivers",
            str(root),
            "--package",
            str(el8),
            "--package",
            str(el9),
            "--vendor",
            "Linkdata",
            "--module",
            "ps3stor",
            "--pci-id",
            "1000:10e2",
        ],
    )
    assert result.exit_code == 0, result.output
    assert result.output.count("已入库") == 2
    assert DriverRepository(root).verify() == ()
    base = root / "linkdata" / "ps3stor"
    assert (base / "el8-x86_64" / "1.2.3" / "driver.yaml").is_file()
    assert (base / "el9-x86_64" / "1.2.3" / "driver.yaml").is_file()
def test_driver_upload_dir_scans_vendor_release_tree(tmp_path: Path) -> None:
    """``--dir`` 扫描厂商发布目录：只收 rpm/deb、每包各推模块、跳过项打到 stderr。"""
    src = tmp_path / "Drivers"
    (src / "X86_64" / "Linux" / "Kylin").mkdir(parents=True)
    (src / "X86_64" / "Linux" / "Kylin" / "sxe2-1.1.3.0_Kylin_v10_sp3_2403-x86_64.rpm").write_bytes(b"A")
    (src / "X86_64" / "Linux" / "Kylin" / "sxe2rdma-1.1.3.0_Kylin_v10_sp3_2403-x86_64.rpm").write_bytes(b"B")
    (src / "X86_64" / "Linux" / "Kylin" / "sxe2.exe").write_bytes(b"C")
    (src / "X86_64" / "Linux" / "Kylin" / "notes.md5").write_text("deadbeef")
    root = tmp_path / "drivers"
    result = CliRunner().invoke(
        cli,
        ["driver", "upload", "--drivers", str(root), "--dir", str(src), "--vendor", "Linkdata"],
    )
    assert result.exit_code == 0, result.output
    assert DriverRepository(root).verify() == ()
    base = root / "linkdata"
    for module in ("sxe2", "sxe2rdma"):
        assert (base / module / "kylinv10-x86_64" / "1.1.3.0" / "driver.yaml").is_file()


def test_driver_upload_dir_rejects_fixed_os_key_and_version(tmp_path: Path) -> None:
    src = tmp_path / "Drivers"
    src.mkdir()
    (src / "ps3stor-1.2.3-1.el8.x86_64.rpm").write_bytes(b"A")
    root = tmp_path / "drivers"
    for extra_args in (["--os-key", "el8-x86_64"], ["--version", "1.2.3"]):
        result = CliRunner().invoke(
            cli,
            ["driver", "upload", "--drivers", str(root), "--dir", str(src), "--vendor", "Linkdata", *extra_args],
        )
        assert result.exit_code != 0
        assert "--os-key" in result.output or "--version" in result.output
    assert not list(root.rglob("driver.yaml"))
