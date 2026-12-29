"""Switch 发现必须用**本版 ps3cli 真实存在**的子命令（2026-12-28 真机取证 srv-010）。

取证现场：172.17.235.251（srv-010），ps3cli 3.9.0.4，PCIe Switch 0 = 0000:23:00.0
（lspci ``1eb6:6011``）。实测：

* ``ps3cli /psw0 show all`` → **rc=1 + 整页帮助**（``/pswx`` 族没有裸 ``show all``，
  也没有裸 ``show``）—— 旧实现把它当明细命令，探测第一个编号就失败，
  于是一台在位的 Switch 被报成 ``UNSUPPORTED / ps3cli 没认出它``；
* ``ps3cli /psw0 show pcieswinfo`` → rc=0，头部 ``PCIe Switch 0 (0000:23:00.0):``，
  含 ``Vendor Name = Stars`` / ``Product Name = Stars PSW63104`` /
  ``Vendor ID = 0x1eb6`` / ``Device ID = 0x6011`` / ``FW Version = 3.8.0.4`` /
  ``Status = Success``；
* ``ps3cli /psw0 show mfginfo`` → rc=0，``|Serial Number |P020100110000000|``；
* ``ps3cli /psw1 show pcieswinfo`` → **rc=1**，正文 ``Status = Failure`` /
  ``Pcie switch not found(PS3LIB_ERRNO_PSW_NOT_FOUND …)`` —— 枚举的\"首个失败即停\"靠 rc。

夹具 ``tests/fixtures/ps3cli_psw*_show_*.txt`` 是上述命令的原样输出（首两行是
``# cmd:`` / ``# exit_code:`` 元信息，加载时剥掉）。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from firmware_manager.adapters.linkdata.switch import Ps3SwitchAdapter
from firmware_manager.config import Settings
from firmware_manager.constants import DeviceType, ErrorCode, HealthStatus
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

_FIXTURES = Path(__file__).with_name("fixtures")


def _fixture(name: str) -> str:
    """读夹具正文（剥掉 ``# cmd:`` / ``# exit_code:`` 两行元信息）。"""
    text = (_FIXTURES / name).read_text(encoding="utf-8")
    return "\n".join(
        line
        for line in text.splitlines()
        if not line.startswith(("# cmd:", "# exit_code:"))
    )


class _RealPs3cli:
    """按真机行为回话：只有 ``show pcieswinfo`` / ``show mfginfo`` 存在，且只有 psw0 有。"""

    def __init__(self, *, count: int = 1) -> None:
        self.count = count
        self.commands: list[str] = []

    def run(self, command: str, *, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        match = re.search(r"/psw(\d+)\s+(show\s+\w+)$", command)
        if match is None:
            # 工具路径探测（test -x …）与其它命令：回\"没探到\"，让命令原样下发。
            return CommandResult(command=command, return_code=1, stdout="", raw_stdout="")
        index, sub = int(match.group(1)), match.group(2).strip()
        if sub == "show all" or sub == "show":
            # 真机行为：本版 ps3cli 没有这条子命令 → rc=1 + 整页帮助。
            help_text = _fixture("ps3cli_psw0_show_all_help.txt")
            return CommandResult(command=command, return_code=1, stdout=help_text, raw_stdout=help_text)
        if index >= self.count:
            fail = _fixture("ps3cli_psw1_show_pcieswinfo.txt")
            return CommandResult(command=command, return_code=1, stdout=fail, raw_stdout=fail)
        name = {
            "show pcieswinfo": "ps3cli_psw0_show_pcieswinfo.txt",
            "show mfginfo": "ps3cli_psw0_show_mfginfo.txt",
            "show version": "ps3cli_psw0_show_version.txt",
        }.get(sub)
        if name is None:
            return CommandResult(command=command, return_code=1, stdout="", raw_stdout="")
        text = _fixture(name)
        return CommandResult(command=command, return_code=0, stdout=text, raw_stdout=text)


def _adapter(executor: Any) -> Ps3SwitchAdapter:
    return Ps3SwitchAdapter(ssh=None, sftp=None, executor=executor, settings=Settings())


def _manifest() -> FirmwareManifest:
    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": "stars-C82PSW63104-3.9.0.4",
            "vendor": "stars",
            "device_type": "switch",
            "adapter": "Ps3SwitchAdapter",
            "identity": {"pci": [{"vendor": "1eb6", "device": "6011"}], "models": ["C82 PSW 63104"]},
            "target_version": "3.9.0.4",
            "version": {"field": "FW Version", "regex": r"FW\s+Version\s*=\s*([0-9.]+)"},
            "firmware": {"file": "swfwpkg3.9.0.4.bin", "sha256": "a" * 64},
            "upgrade": {"tool": "ps3cli", "min_tool_version": "1.0.0", "params": {}},
            "verify": {"expected_version": "3.9.0.4"},
            "rollback": {"supported": False},
            "reboot_required": False,
            "risk_level": "high",
        }
    )


def test_no_switch_command_template_uses_a_subcommand_this_ps3cli_lacks() -> None:
    """命令模板里不许再出现本版 ps3cli 没有的 ``show all`` / ``show`` / ``show dualimage``。"""
    templates = {
        "_CMD_SHOW_ALL": Ps3SwitchAdapter._CMD_SHOW_ALL,
        "_CMD_SHOW_CTRL": Ps3SwitchAdapter._CMD_SHOW_CTRL,
        "_CMD_SHOW_TOPLOG": Ps3SwitchAdapter._CMD_SHOW_TOPLOG,
    }
    for name, template in templates.items():
        assert "/psw{c_index}" in template, f"{name} 必须走 /psw 族：{template}"
        assert not re.search(r"\bshow\s+all\b", template), f"{name} 用了本版不存在的 show all：{template}"
        assert not re.search(r"/psw\{c_index\}\s+show\s*$", template), f"{name} 是裸 show：{template}"


def test_switch_discovery_reads_identity_from_real_ps3cli_output() -> None:
    """真机输出 → 一台带身份、型号、当前版本、健康的 Switch。"""
    executor = _RealPs3cli(count=1)
    found = _adapter(executor).discover()
    assert found.is_success, found.message
    (device,) = found.payload["devices"]
    assert device["controller_index_raw"] == "psw0"
    assert device["pci_address"] == "0000:23:00.0"
    assert device["serial"] == "P020100110000000"
    assert device["vendor"] == "Stars"
    # 型号必须能被 matcher 的 `_model_affinity` 认出来（"PSW63104" ⊂ "C82 PSW 63104"）
    assert device["model"] == "PSW63104"
    assert device["firmware_version"] == "3.8.0.4"
    assert device["health"] == HealthStatus.OPTIMAL.value
    assert device["pci_vendor_id"] == "1eb6"
    assert device["pci_device_id"] == "6011"
    assert device["subsystem_vendor_id"] == "1eb6"
    assert device["subsystem_device_id"] == "6011"
    assert device["device_type"] == DeviceType.SWITCH.value


def test_switch_discovery_probes_the_real_subcommand_and_stops_at_the_first_failure() -> None:
    """下发的是 ``show pcieswinfo``（+ ``show mfginfo``），从不打 ``show all``。"""
    executor = _RealPs3cli(count=1)
    _adapter(executor).discover()
    issued = [c for c in executor.commands if c.startswith("ps3cli")]
    assert issued, "发现一次都没调 ps3cli"
    assert all("show all" not in cmd for cmd in issued), issued
    probes = [c for c in issued if c == "ps3cli /psw0 show pcieswinfo"]
    assert probes, f"没有探查真实存在的 show pcieswinfo：{issued}"
    # 越界编号只探了一次（首个失败即停），不是 16 次全打一遍
    assert issued.count("ps3cli /psw1 show pcieswinfo") == 1, issued


def test_switch_discovery_does_not_turn_help_text_into_a_device() -> None:
    """``show all`` 的 rc=1 + 帮助页不能当成\"psw0 的明细\"（旧实现正是这么干的）。"""

    class _HelpOnly(_RealPs3cli):
        def run(self, command: str, *, timeout: int | None = None) -> CommandResult:
            self.commands.append(command)
            if re.search(r"/psw\d+\s+show all$", command):
                help_text = _fixture("ps3cli_psw0_show_all_help.txt")
                return CommandResult(
                    command=command, return_code=1, stdout=help_text, raw_stdout=help_text
                )
            return CommandResult(command=command, return_code=1, stdout="", raw_stdout="")

    found = _adapter(_HelpOnly()).discover()
    assert not found.is_success
    assert found.error_code is ErrorCode.DEVICE_NOT_FOUND
    assert "身份" in found.message or "未发现" in found.message


def test_switch_health_reads_the_authoritative_status_field() -> None:
    """``Status = Success`` → Optimal；``Status = Failure`` → Failed（不许判 Unknown 卡住预检）。"""
    ok = _fixture("ps3cli_psw0_show_pcieswinfo.txt")
    assert Ps3SwitchAdapter.map_health(ok) is HealthStatus.OPTIMAL
    fail = _fixture("ps3cli_psw1_show_pcieswinfo.txt")
    assert Ps3SwitchAdapter.map_health(fail) is HealthStatus.FAILED


def test_switch_firmware_version_comes_from_fw_version_field() -> None:
    """真实输出里当前版本是 ``FW Version = 3.8.0.4``（不是 ``FW Package``）。"""
    adapter = _adapter(_RealPs3cli(count=1))
    text = _fixture("ps3cli_psw0_show_pcieswinfo.txt")
    assert adapter.extract_firmware_version(text) == "3.8.0.4"
    # 也要能读 ``show version`` 里的 Active Firmware 行
    version_text = _fixture("ps3cli_psw0_show_version.txt")
    assert adapter.extract_firmware_version(version_text) == "3.8.0.4"


def test_switch_preflight_and_verify_run_real_commands_and_parse_them() -> None:
    """预检（健康门槛）与升级后校验都必须能在真实输出上跑通而不因命令不存在失败。"""
    from firmware_manager.core.models.device import Device

    executor = _RealPs3cli(count=1)
    adapter = _adapter(executor)
    device = Device(
        host_id="srv-010",
        device_type=DeviceType.SWITCH,
        pci_address="0000:23:00.0",
        controller_index_raw="psw0",
        health=HealthStatus.OPTIMAL,
        adapter="Ps3SwitchAdapter",
    )
    manifest = _manifest()

    pre = adapter.preflight(device, manifest)
    assert pre.is_success, pre.message
    assert not any("show all" in c for c in executor.commands), executor.commands

    # verify 用的是升级目标版本：真机当前 3.8.0.4 ≠ 目标 3.9.0.4 → 必须如实报不匹配
    executor2 = _RealPs3cli(count=1)
    adapter2 = _adapter(executor2)
    after = adapter2.verify(device, manifest)
    assert not after.is_success
    assert after.error_code is ErrorCode.VERIFY_VERSION_MISMATCH, after.message
    assert not any("show all" in c for c in executor2.commands), executor2.commands

