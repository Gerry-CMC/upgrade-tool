"""``drivers/probe.py``：一台主机的驱动面只读探针（SSH 侧用假 executor 驱动）。"""

from __future__ import annotations

from firmware_manager.drivers import commands
from firmware_manager.drivers.probe import HostProbe, probe_host
from firmware_manager.transport.executor import CommandResult

RHEL8 = 'NAME="Red Hat Enterprise Linux"\nID="rhel"\nVERSION_ID="8.8"\n'
UBUNTU22 = 'NAME="Ubuntu"\nVERSION_ID="22.04"\nID=ubuntu\n'
BOOT_OUT = "/sys/devices/pci0000:00/0000:00:01.0/0000:41:00.0/host0\n"


class _FakeExecutor:
    """按命令前缀回放的假 executor（照 tests/test_adapter_pci_and_tools.py 的写法）。"""

    def __init__(self, responses: dict[str, CommandResult | tuple[int, str]]) -> None:
        self._responses = responses
        self.commands: list[str] = []

    def run(self, command: str, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        for prefix, answer in self._responses.items():
            if command.startswith(prefix):
                if isinstance(answer, CommandResult):
                    return answer
                code, out = answer
                return CommandResult(command=command, return_code=code, stdout=out)
        return CommandResult(command=command, return_code=0, stdout="")


def _rhel_responses(**overrides: object) -> dict[str, object]:
    responses: dict[str, object] = {
        commands.OS_RELEASE: (0, RHEL8),
        commands.UNAME_ARCH: (0, "x86_64\n"),
        commands.UNAME_RELEASE: (0, "4.18.0-477.10.1.el8_8.x86_64\n"),
        commands.PKG_MANAGER: (0, "rpm\n"),
        commands.BOOT_DEVICE_BDFS: (0, BOOT_OUT),
        "modinfo": (0, "2.0.0.90\n"),
        commands.MODULE_LOADED.split("|")[0].strip(): (0, "ps3stor 123456 0\n"),
    }
    responses.update(overrides)
    return responses


def test_probe_reads_os_identity_and_os_key() -> None:
    executor = _FakeExecutor(_rhel_responses())
    probe = probe_host(executor, host_id="srv-001", modules=("ps3stor",), timeout=60)
    assert (probe.os_id, probe.os_version, probe.arch) == ("rhel", "8.8", "x86_64")
    assert probe.os_key == "el8.8-x86_64"
    assert probe.pkg_manager == "rpm"
    assert probe.kernel.startswith("4.18.0")


def test_probe_reads_module_version_and_loaded_flag() -> None:
    executor = _FakeExecutor(_rhel_responses())
    probe = probe_host(executor, host_id="srv-001", modules=("ps3stor",), timeout=60)
    assert probe.module_versions == {"ps3stor": "2.0.0.90"}
    assert probe.module_loaded == {"ps3stor": True}


def test_probe_reports_unloaded_module_as_false() -> None:
    responses = _rhel_responses()
    responses[commands.MODULE_LOADED.split("|")[0].strip()] = (1, "")
    responses["modinfo"] = (0, "2.0.0.90\n")
    probe = probe_host(
        _FakeExecutor(responses), host_id="srv-001", modules=("ps3stor",), timeout=60
    )
    assert probe.module_loaded == {"ps3stor": False}


def test_probe_missing_module_version_is_none() -> None:
    responses = _rhel_responses()
    responses["modinfo"] = (1, "")
    probe = probe_host(
        _FakeExecutor(responses), host_id="srv-001", modules=("ps3stor",), timeout=60
    )
    assert probe.module_versions == {"ps3stor": None}


def test_probe_debian_host_yields_deb_manager() -> None:
    responses = _rhel_responses()
    responses[commands.OS_RELEASE] = (0, UBUNTU22)
    responses[commands.PKG_MANAGER] = (0, "deb\n")
    probe = probe_host(
        _FakeExecutor(responses), host_id="srv-002", modules=("ps3stor",), timeout=60
    )
    assert probe.os_key == "ubuntu22.04-x86_64"
    assert probe.pkg_manager == "deb"


def test_probe_all_commands_failed_leaves_fields_empty_and_boot_unknown() -> None:
    executor = _FakeExecutor({})
    for cmd in (
        commands.OS_RELEASE,
        commands.UNAME_ARCH,
        commands.UNAME_RELEASE,
        commands.PKG_MANAGER,
        commands.BOOT_DEVICE_BDFS,
    ):
        executor._responses[cmd] = (1, "")
    probe = probe_host(executor, host_id="srv-003", modules=("ps3stor",), timeout=60)
    assert isinstance(probe, HostProbe)
    assert probe.os_key == ""
    assert probe.pkg_manager == ""
    assert probe.boot_state_known is False
    assert probe.boot_bdfs == ()


def test_probe_boot_bdfs_are_normalised_lowercase() -> None:
    responses = _rhel_responses()
    responses[commands.BOOT_DEVICE_BDFS] = (0, "0000:41:00.0\n0000:81:00.1\n")
    probe = probe_host(
        _FakeExecutor(responses), host_id="srv-001", modules=("ps3stor",), timeout=60
    )
    assert probe.boot_state_known is True
    assert probe.boot_bdfs == ("0000:41:00.0", "0000:81:00.1")


def test_probe_empty_boot_output_is_not_known() -> None:
    responses = _rhel_responses()
    responses[commands.BOOT_DEVICE_BDFS] = (0, "")
    probe = probe_host(
        _FakeExecutor(responses), host_id="srv-001", modules=("ps3stor",), timeout=60
    )
    assert probe.boot_state_known is False


def test_probe_reads_pci_inventory() -> None:
    responses = _rhel_responses()
    responses[commands.PCI_INVENTORY] = (0, "0x1000:0x10e2:0x1000:0x4010\n0x1ff2:0x30a2::\n")
    probe = probe_host(
        _FakeExecutor(responses), host_id="srv-001", modules=("ps3stor",), timeout=60
    )
    assert probe.pci_state_known is True
    assert probe.pci_ids == ("1000:10e2:1000:4010", "1ff2:30a2")


def test_probe_empty_pci_inventory_is_not_known() -> None:
    responses = _rhel_responses()
    responses[commands.PCI_INVENTORY] = (0, "")
    probe = probe_host(
        _FakeExecutor(responses), host_id="srv-001", modules=("ps3stor",), timeout=60
    )
    assert probe.pci_state_known is False
    assert probe.pci_ids == ()


def test_probe_queries_package_manager_and_running_version() -> None:
    responses = _rhel_responses()
    responses["rpm -q "] = (1, "ps3stor\n")  # 部分包未装时 rpm -q 整体 rc=1，但 stdout 仍列出已装包
    responses["cat /sys/module/"] = (0, "2.0.0.88\n")
    probe = probe_host(
        _FakeExecutor(responses),
        host_id="srv-001",
        modules=("ps3stor", "mpt3sas"),
        package_names={"ps3stor": ("ps3stor", "ps3stor-driver"), "mpt3sas": ("mpt3sas",)},
        timeout=60,
    )
    assert probe.installed_packages == frozenset({"ps3stor"})
    assert probe.running_versions == {"ps3stor": "2.0.0.88", "mpt3sas": "2.0.0.88"}
    assert probe.package_installed("ps3stor", "ps3stor") is True
    assert probe.package_installed("mpt3sas", "mpt3sas") is False


def test_probe_deb_package_query_only_counts_install_ok_installed() -> None:
    responses = _rhel_responses()
    responses[commands.PKG_MANAGER] = (0, "deb\n")
    responses["dpkg-query -W"] = (
        0,
        "sxe2 install ok installed\nolddrv deinstall ok config-files\n",
    )
    probe = probe_host(
        _FakeExecutor(responses),
        host_id="srv-002",
        modules=("sxe2", "olddrv"),
        package_names={"sxe2": ("sxe2",), "olddrv": ("olddrv",)},
        timeout=60,
    )
    assert probe.installed_packages == frozenset({"sxe2"})
    assert probe.package_installed("sxe2", "sxe2") is True
    assert probe.package_installed("olddrv", "olddrv") is False
