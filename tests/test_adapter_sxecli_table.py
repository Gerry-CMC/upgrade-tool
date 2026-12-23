"""``sxecli`` 的**真机输出**解析契约（2026-10-11 srv-003，``sxecli`` 1.8.0.9）。

## 现场问题

srv-003 上两张 Linkdata 1160-2X（``1ff2:10a1`` / 子系统 ``1ff2:0c11``）被 lspci
正常枚举，工具却报：

    ⚠ srv-003 / d-0000_41_00_1 不排入刷写（UNSUPPORTED）：设备「0000:41:00.1」已被
      lspci 枚举到（卡在位、PCIe 上联正常），但 sxecli 没认出它

根因有两条，都在本文件里钉住：

1. **命令写错**：``cmd_list`` / ``cmd_show`` 照厂商命令表写成 ``sxecli show all`` /
   ``sxecli /pN show all``，而真机 ``sxecli help`` 只认 ``sxecli show`` 与
   ``sxecli /px show`` —— ``show all`` 回一页帮助（退出码 0），于是发现期拿到的
   是帮助文本，``parse_devices`` 解析不出任何设备。
2. **解析写错**：真机 ``sxecli show`` 打的是**管道分隔表格**，BDF 被拆成
   ``Domain ID``（``0000``）与 ``BDF (bus/dev/func)``（``41:00.0``）两列，
   而旧解析按"编号 + 完整 BDF + 版本"的裸行正则抓 —— 一条都匹配不上。

## 本文件钉住的三件事

1. **命令**：列表/详情命令必须是真机 ``help`` 里有的形态（``show``，不是 ``show all``）；
2. **解析**：真机表格 → 完整 BDF（域 + BDF 两列拼）、``/pN`` 编号、固件版本、MAC、网卡名；
3. **一致性**：发现期别名 == ``前缀 + parse_index(BDF)``（否则刷写前误报
   ``CONTROLLER_INDEX_DRIFT``）。

负向验证（改回旧行为 → 必须变红）：把 ``cmd_list`` 改回 ``sxecli show all``、
把 ``parse_devices`` 改回裸行正则、把 ``_row_bdf`` 改成只取 BDF 列不拼域 ——
三者各打红对应用例。
"""

from __future__ import annotations

import pytest

from firmware_manager.adapters.sxe.nic import SxeNicAdapter
from firmware_manager.config import Settings
from firmware_manager.constants import DeviceType
from firmware_manager.core.discovery.engine import DiscoveryEngine
from firmware_manager.core.models.host import Host

pytestmark = pytest.mark.failure_scenario

#: 真机 ``sxecli show`` 原文（srv-003，2026-10-11，``sxecli`` 1.8.0.9）。
#: 两张 1160-2X 端口：``41:00.0`` / ``41:00.1``，域 ``0000``，版本 ``1.8.0.9``。
_REAL_SHOW = """\
CLI Version      = 1.8.0.9 Jan 06 2026 06:15:31
Operating System = Linux 5.14.0-162.6.1.el9_1.x86_64
System Time      = 2026-10-11 03:33:28
System Overview:
---------------
    Status      = Success
    Description = None
    Controller 0:
    ------------
        +---------------------------------------------------------------------------------------------------------------------+
        |Port |Mac Address       |Network Name |Domain ID |BDF (bus/dev/func) |Link Speed |Firmware Version |OptionRom Version|
        +-----+------------------+-------------+----------+-------------------+-----------+-----------------+-----------------+
        |0    |e4:b6:33:76:e4:c5 |ens6f0       |0000      |41:00.0            |No Link    |1.8.0.9          |1.8.0.9          |
        |1    |e4:b6:33:de:c0:c1 |ens6f1       |0000      |41:00.1            |No Link    |1.8.0.9          |1.8.0.9          |
        +-----+------------------+-------------+----------+-------------------+-----------+-----------------+-----------------+
"""

#: 真机 ``sxecli /p0 show`` 原文（key=value 形态，升级后验证走这条）。
_REAL_SHOW_P0 = """\
CLI Version      = 1.8.0.9 Jan 06 2026 06:15:31
Operating System = Linux 5.14.0-162.6.1.el9_1.x86_64
System Time      = 2026-10-11 04:17:47
Port 0:
------
    Status      = Success
    Description = None
    Basics:
    ------
        SOC Status                         = INIT_FINISHED
        SOC Temperature (Degree Celsius)   = 31
        Firmware Version                   = 1.8.0.9
        OptionRom Version                  = 1.8.0.9
        Mac Address                        = e4:b6:33:76:e4:c5
        Port Link                          = 0
        Link Status                        = 0
        Link Speed                         = No Link
"""

#: ``sxecli show all`` 的真机回显：**一页帮助**（退出码 0）。旧命令拿到的就是它。
_REAL_SHOW_ALL_HELP = """\
    Network Interface Controller Command Line Tool 1.8.0.9 Jan 06 2026 06:15:31

help - lists all the commands with their usage. E.g. sxecli help
<command> help - gives details about a particular command. E.g. sxecli add help

List of commands:

Commands   Description
-------------------------------------------------------------------
show       Displays information about an element
upgrade    Upgrade file to given device
/px        Controller port specific commands
"""


def _adapter() -> SxeNicAdapter:
    return SxeNicAdapter(ssh=None, sftp=None, executor=None, settings=Settings())


# ---------------------------------------------------------------------- #
# 1) 命令必须是真机 help 里有的形态
# ---------------------------------------------------------------------- #
def test_list_and_show_commands_are_the_ones_the_real_cli_accepts() -> None:
    """``show all`` 不是有效命令（真机回一页帮助）—— 列表/详情都只能用 ``show``。

    负向验证：把 ``cmd_list`` 改回 ``sxecli show all``，本用例立刻变红。
    """
    adapter = _adapter()
    assert adapter.cmd_list() == "sxecli show"
    assert adapter.cmd_show(0) == "sxecli /p0 show"
    assert adapter.cmd_show(1) == "sxecli /p1 show"
    assert "show all" not in adapter.cmd_list()
    assert "show all" not in adapter.cmd_show(0)


def test_flash_command_matches_the_vendor_help_line() -> None:
    """刷写模板与真机 ``sxecli help`` 的 ``sxecli /px upgrade file=<filepath>`` 对齐。"""
    assert _adapter().cmd_flash(1, "/tmp/fw.bin") == "sxecli /p1 upgrade file=/tmp/fw.bin"


# ---------------------------------------------------------------------- #
# 2) 真机表格 → 设备字典
# ---------------------------------------------------------------------- #
def test_real_table_parses_both_ports_with_full_bdf_and_version() -> None:
    """真机表格解析出两个端口：完整 BDF（域 + BDF 两列拼）、``/pN`` 编号、版本、MAC。"""
    devices = _adapter().parse_devices(_REAL_SHOW)

    assert [d["pci_address"] for d in devices] == ["0000:41:00.0", "0000:41:00.1"]
    assert [d["controller_index_raw"] for d in devices] == ["p0", "p1"]
    assert [d["firmware_version"] for d in devices] == ["1.8.0.9", "1.8.0.9"]
    assert all(d["device_type"] == DeviceType.NIC.value for d in devices)
    assert devices[0]["metadata"]["mac_address"] == "e4:b6:33:76:e4:c5"
    assert devices[0]["metadata"]["network_name"] == "ens6f0"
    assert devices[1]["metadata"]["mac_address"] == "e4:b6:33:de:c0:c1"
    assert devices[1]["metadata"]["network_name"] == "ens6f1"


def test_domain_id_is_combined_into_the_bdf() -> None:
    """``Domain ID`` 非 ``0000`` 时必须拼进 BDF —— 只取 BDF 列会归一成错误的域。

    负向验证：把 ``_row_bdf`` 改成只取 BDF 列，本用例立刻变红。
    """
    text = _REAL_SHOW.replace("|0000      |", "|0001      |")
    devices = _adapter().parse_devices(text)
    assert [d["pci_address"] for d in devices] == ["0001:41:00.0", "0001:41:00.1"]


def test_legacy_line_format_still_parses_as_a_fallback() -> None:
    """旧假设形态（真机未见过）仍作兜底解析 —— 某些旧版 sxecli 可能这么打。

    表格解析优先；只有表格一行都认不出时才走这条，避免"换个工具版本就整机发现失败"。
    """
    legacy = "0 0000:27:00.0 2.3.0.12\n1 0000:27:00.1 2.3.0.12\n"
    adapter = _adapter()

    devices = adapter.parse_devices(legacy)

    assert [d["pci_address"] for d in devices] == ["0000:27:00.0", "0000:27:00.1"]
    assert [d["controller_index_raw"] for d in devices] == ["p0", "p1"]
    assert [d["firmware_version"] for d in devices] == ["2.3.0.12", "2.3.0.12"]
    assert adapter.parse_index("0000:27:00.1", legacy) == 1


def test_help_page_yields_no_devices() -> None:
    """``show all`` 的帮助页里没有任何设备行 —— 解析必须返回空（不臆造）。

    这正是旧命令的现场症状：发现期拿到帮助文本，``parse_devices`` 却"成功"返回空，
    上层随即报"未发现任何设备"。
    """
    assert _adapter().parse_devices(_REAL_SHOW_ALL_HELP) == []


# ---------------------------------------------------------------------- #
# 3) 反查编号：与发现期同源
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("bdf", "expected"),
    [
        ("0000:41:00.0", 0),
        ("0000:41:00.1", 1),
        ("41:00.1", 1),  # 库里存短形态
        ("0000:99:00.0", None),  # 不在表里 → 不猜
    ],
)
def test_parse_index_matches_both_bdf_forms(bdf: str, expected: int | None) -> None:
    assert _adapter().parse_index(bdf, _REAL_SHOW) == expected


def test_discovery_alias_matches_the_pre_flash_lookup() -> None:
    """发现期别名 == ``前缀 + parse_index(BDF)`` —— 不同源就会误报 ``CONTROLLER_INDEX_DRIFT``。"""
    adapter = _adapter()
    devices = adapter.parse_devices(_REAL_SHOW)
    for device in devices:
        index = adapter.parse_index(str(device["pci_address"]), _REAL_SHOW)
        assert index is not None
        assert device["controller_index_raw"] == f"{adapter.index_prefix}{index}"


# ---------------------------------------------------------------------- #
# 4) 版本提取：表格与 key=value 两种形态
# ---------------------------------------------------------------------- #
def test_extract_firmware_version_from_table_and_from_port_show() -> None:
    """升级后验证走 ``/pN show``（key=value），全量表格喂进来也要能读出版本。"""
    adapter = _adapter()
    assert adapter.extract_firmware_version(_REAL_SHOW) == "1.8.0.9"
    assert adapter.extract_firmware_version(_REAL_SHOW_P0) == "1.8.0.9"


def test_cli_version_is_never_taken_as_the_firmware_version() -> None:
    """``CLI Version`` 是工具自己的版本，不能当成卡的固件版本。"""
    text = "CLI Version      = 1.8.0.9 Jan 06 2026 06:15:31\n"
    assert _adapter().extract_firmware_version(text) == ""


# ---------------------------------------------------------------------- #
# 5) 端到端：真机输出 → Device（旧实现在这里一台都产不出）
# ---------------------------------------------------------------------- #
def test_real_output_reaches_the_device_model() -> None:
    """``parse_devices`` 的产物必须能进 ``to_devices``，且身份可派生。"""
    engine = DiscoveryEngine.__new__(DiscoveryEngine)
    engine._host = Host(id="srv-003", address="172.17.235.30", username="root")
    adapter = _adapter()

    devices = engine.to_devices(
        [dict(item) for item in adapter.parse_devices(_REAL_SHOW)],
        adapter_name=adapter.name,
        adapter=None,
    )

    assert [d.device_id for d in devices] == ["d-0000_41_00_0", "d-0000_41_00_1"]
    assert [d.controller_index_raw for d in devices] == ["p0", "p1"]
    assert [d.firmware_version for d in devices] == ["1.8.0.9", "1.8.0.9"]


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(pytest.main([__file__, "-v"]))
