"""逻辑索引别名必须**按各产品线的实际编号形态**动态适配（2026-10-08）。

## 现场问题

``CONTROLLER_ALIAS_PATTERN`` 写死成 ``^[cC]\\d+$``，而各产品线的"编号"是
**厂商工具自己的编址方式**：

==========  =======  ==========================================
产品线       编号      来源
==========  =======  ==========================================
storcli64    ``c0``   ``/cN``
ps3cli RAID  ``c0``   ``/cN``
ps3cli SW    ``psw0`` ``/pswN``（**不是** ``/cN``）
sxecli       ``p0``   ``/pN``
sxe2cli      ``p0``   按 BDF 寻址，编号只作展示
shcacli      ``shca0````-d shca_N``（枚举走 ``ibstat``，**不是** ``/cN``）
==========  =======  ==========================================

于是 ``Device(controller_index_raw="p0")`` 抛 ``ValidationError``，而
``DiscoveryEngine.to_devices`` 是**整批 fail-fast** —— 一台装了 Linkdata/ZKTL 网卡的
机器，**整次发现**直接以 ``ValueError`` 结束（NIC/IB/Switch 一个都扫不出来）。
随包 ``config/products.yaml`` 里 NIC(8 行) / IB(1 行) / SWITCH(8 行) 都在，所以
这条路径是**可达的**，不是"某厂商还没适配"。

## 第二个（更隐蔽的）缺陷

即使放开了形态，**发现期别名**与**执行期反查结果**也必须同源：

* ``sxe2cli`` 发现期写 ``c{n}``、反查返回 ``p{n}`` → 刷写前
  ``_check_controller_index_drift`` 必然判 ``CONTROLLER_INDEX_DRIFT`` 阻断；
* ``shcacli`` 的 ``index_prefix`` 是空串 → 反查返回裸 ``"0"``，与 ``shca0`` 不符；
* ``Ps3SwitchAdapter`` 沿用父类 ``c`` 前缀 → 与 ``psw0`` 不符。

## 本文件钉住的三件事

1. **形态**：``c0`` / ``p0`` / ``psw0`` / ``shca0`` 全部可入库；但
   ``looks_like_controller_alias`` 用于**拒绝身份**，不能放宽成"字母+数字"
   （``srv0`` / ``node1`` 这类正常主机名必须继续放行）；
2. **一致性**：每条产品线 ``发现期别名 == 前缀 + parse_index(BDF)``（否则假漂移阻断）；
3. **Switch 动态枚举**：编号由卡自己回答（首个失败即停），不是写死的 ``/psw0`` + ``range(8)``。

负向验证（改回旧行为 → 必须变红）：把 ``CONTROLLER_ALIAS_PATTERN`` 改回
``^[cC]\\d+$``、把 ``sxe2cli`` 的别名改回 ``c{n}``、把 Switch 的 ``index_prefix``
改回 ``c``、把 Switch 的 ``discover`` 改回写死 ``/psw0`` + ``range(8)`` —— 四者各打红对应用例。
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest

from firmware_manager.adapters.linkdata.switch import Ps3SwitchAdapter
from firmware_manager.adapters.sugon.ib import SugonIBAdapter
from firmware_manager.adapters.sxe.nic import SxeNicAdapter
from firmware_manager.adapters.sxe.nic2 import Sxe2NicAdapter
from firmware_manager.config import Settings
from firmware_manager.constants import CONTROLLER_ALIAS_PATTERN, DeviceType, ErrorCode
from firmware_manager.core.discovery.engine import DiscoveryEngine
from firmware_manager.core.models.device import Device
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.plan import CardMember, UpgradePlanEntry
from firmware_manager.identity import (
    assert_path_safe,
    controller_index_key,
    controller_index_number,
    looks_like_controller_alias,
)
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

#: 厂商工具真正会打出来的编号形态（逐条对应文件头那张表）。
_VENDOR_ALIASES = ("c0", "c1", "p0", "p1", "psw0", "psw1", "shca0", "shca1")
#: 这些**不是**索引：判"是否像索引"时不能误命中（它们会被当成正常主机名/目录键）。
_NOT_ALIASES = ("srv0", "node1", "h1", "srv-001", "d-0000_81_00_0", "")


# ---------------------------------------------------------------------- #
# 1. 形态
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize("alias", _VENDOR_ALIASES)
def test_device_accepts_every_vendor_index_form(alias: str) -> None:
    """``Device`` 必须收下全部产品线的真实编号形态（写死 c 前缀 = 整机发现失败）。"""
    device = Device(
        host_id="srv-001",
        device_type=DeviceType.NIC,
        pci_address="0000:27:00.0",
        controller_index_raw=alias,
    )
    assert device.controller_index_raw == alias


@pytest.mark.parametrize("alias", _VENDOR_ALIASES)
def test_plan_entry_and_card_member_accept_every_vendor_index_form(alias: str) -> None:
    """计划条目与同卡成员同样要收 —— 否则"发现成功、生成计划时炸"。"""
    member = CardMember(device_id="d-0000_27_00_0", controller_alias=alias)
    assert member.controller_alias == alias

    entry = UpgradePlanEntry(
        host_id="srv-001",
        device_id="d-0000_27_00_0",
        pci_address="0000:27:00.0",
        controller_alias=alias,
        current_version="2.3.0.12",
        target_version="2.3.0.12",
        firmware_id="fw-x",
        firmware_sha256="a" * 64,
        action="UPGRADE",
    )
    assert entry.controller_alias == alias


@pytest.mark.parametrize("value", _NOT_ALIASES)
def test_identity_rejection_is_not_widened_to_letters_plus_digits(value: str) -> None:
    """``looks_like_controller_alias`` 是**拒绝身份**用的，不能变成"字母+数字"。

    放宽成 ``^[A-Za-z]*\\d+$`` 会把 ``srv0`` / ``node1`` 这类正常主机名判成
    "不得作为目录键" —— 用户给主机起个带数字的名字就保存不了。
    """
    assert looks_like_controller_alias(value) is False
    if value:
        assert assert_path_safe(value, "host_id") == value


@pytest.mark.parametrize("alias", _VENDOR_ALIASES)
def test_identity_rejection_still_catches_every_vendor_index_form(alias: str) -> None:
    """反过来：真索引仍必须被挡住（拿 ``psw0`` 当 device_id 是不可接受的）。"""
    assert looks_like_controller_alias(alias) is True
    with pytest.raises(ValueError, match="逻辑控制器索引"):
        assert_path_safe(alias, "device_id")


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("c0", 0),
        ("c12", 12),
        ("p0", 0),
        ("psw2", 2),
        ("shca3", 3),
        ("0", 0),
        ("Controller 1", None),
        ("", None),
        (None, None),
        ("srv0", None),
    ],
)
def test_controller_index_number_is_the_single_extractor(
    raw: str | None, expected: int | None
) -> None:
    """取数字**只有一个实现**：``str(payload)[1:]`` 那种硬切会把 ``psw0`` 切成 ``sw0``。"""
    assert controller_index_number(raw) == expected


def test_controller_index_key_keeps_the_vendor_prefix() -> None:
    """目录名里的短标识保留真实前缀（``psw0`` 不该被压成 ``c0``）。"""
    assert controller_index_key("psw0") == "psw0"
    assert controller_index_key("shca2") == "shca2"
    assert controller_index_key("c1") == "c1"
    assert controller_index_key("Controller 1") == "c1"
    assert controller_index_key("") == ""


# ---------------------------------------------------------------------- #
# 2. 端到端：发现产物 → Device（旧实现在这里抛 ValueError，整机发现失败）
# ---------------------------------------------------------------------- #
#: 真机 ``sxecli show`` 形态（2026-10-11 srv-003）：管道分隔表格，BDF 被拆成
#: ``Domain ID`` 与 ``BDF (bus/dev/func)`` 两列，``Port`` 列就是 ``/pN`` 的 N。
#: 旧夹具是"编号 + 完整 BDF + 版本"的裸行 —— 真机从未这么打过（见
#: ``tests/test_adapter_sxecli_table.py``）。
_SXECLI_OUT = (
    "CLI Version      = 1.8.0.9 Jan 06 2026 06:15:31\n"
    "System Overview:\n"
    "    Controller 0:\n"
    "        +-----+------------------+-------------+----------+-------------------+-----------+-----------------+-----------------+\n"
    "        |Port |Mac Address       |Network Name |Domain ID |BDF (bus/dev/func) |Link Speed |Firmware Version |OptionRom Version|\n"
    "        +-----+------------------+-------------+----------+-------------------+-----------+-----------------+-----------------+\n"
    "        |0    |e4:b6:33:76:e4:c5 |ens6f0       |0000      |27:00.0            |No Link    |2.3.0.12         |2.3.0.12         |\n"
    "        |1    |e4:b6:33:de:c0:c1 |ens6f1       |0000      |27:00.1            |No Link    |2.3.0.12         |2.3.0.12         |\n"
    "        +-----+------------------+-------------+----------+-------------------+-----------+-----------------+-----------------+\n"
)
_SXE2CLI_OUT = "\n".join(
    [
        "Controller 0:",
        "|Device|MAC Address|Network Name|Vendor ID|Device ID|Description|Firmware Version|MAC|",
        "|0000:27:00.0 |e4:36:88:43:86:a1 |ens5f0 |0000 |27:00.0 |Unknown |2.3.0.12 |x|",
        "|0000:27:00.1 |e4:36:88:43:86:a2 |ens5f1 |0000 |27:00.0 |Unknown |2.3.0.12 |y|",
    ]
)
#: ``(Adapter 类, 工具输出, 期望别名, 用哪个 BDF 反查)``
#: IB（shcacli）不在此列：真机 IB 卡**无 BDF**，枚举走 ``ibstat``、身份只能由
#: ``shcacli cmd -d shca_N productinfo`` 的 Serial 建立，须走专用的
#: :func:`test_ib_discover_derives_identity_from_productinfo_serial`。
_DISCOVERY_CASES: tuple[tuple[type, str, str, str], ...] = (
    (SxeNicAdapter, _SXECLI_OUT, "p0", "0000:27:00.0"),
    (Sxe2NicAdapter, _SXE2CLI_OUT, "p0", "0000:27:00.0"),
)


def _engine() -> DiscoveryEngine:
    engine = DiscoveryEngine.__new__(DiscoveryEngine)
    engine._host = Host(id="srv-001", address="10.0.0.1", username="root")
    return engine


def _bare(adapter_cls: type) -> Any:
    return adapter_cls(ssh=None, sftp=None, executor=None, settings=None)


@pytest.mark.parametrize(("adapter_cls", "output", "alias", "bdf"), _DISCOVERY_CASES)
def test_discovered_devices_reach_the_device_model(
    adapter_cls: type, output: str, alias: str, bdf: str
) -> None:
    """``parse_devices`` 的产物必须能进 ``to_devices``（旧实现整批抛 ValueError）。"""
    adapter = _bare(adapter_cls)
    raw = [dict(item) for item in adapter.parse_devices(output)]
    assert raw, "夹具没有解析出任何设备，用例失去意义"

    devices = _engine().to_devices(raw, adapter_name=adapter.name, adapter=None)
    assert devices
    assert devices[0].controller_index_raw == alias
    assert devices[0].device_id, "身份派生失败（device_id 为空）"


@pytest.mark.parametrize(("adapter_cls", "output", "alias", "bdf"), _DISCOVERY_CASES)
def test_discovery_alias_matches_the_pre_flash_lookup(
    adapter_cls: type, output: str, alias: str, bdf: str
) -> None:
    """**发现期别名 == 前缀 + 执行期反查编号** —— 不同源就会误报 ``CONTROLLER_INDEX_DRIFT``。

    ``_check_controller_index_drift`` 比的就是这两个值：快照（发现期）与
    下发前重新 ``resolve_controller_index`` 的结果。只要有一处前缀写错，
    一张完全正常的卡就会被挡在刷写之前（且现场看不出为什么）。
    """
    adapter = _bare(adapter_cls)
    devices = _engine().to_devices(
        [dict(item) for item in adapter.parse_devices(output)],
        adapter_name=adapter.name,
        adapter=None,
    )
    index = adapter.parse_index(bdf, output)
    assert index is not None, "反查不到编号"
    assert devices[0].controller_index_raw == f"{adapter.index_prefix}{index}" == alias


@pytest.mark.parametrize("adapter_cls", [SxeNicAdapter, Sxe2NicAdapter, SugonIBAdapter])
def test_every_command_driven_adapter_declares_a_vendor_prefix(adapter_cls: type) -> None:
    """命令驱动产品线必须显式声明前缀（空串会让反查返回裸数字，与快照不符）。"""
    adapter = _bare(adapter_cls)
    assert adapter.index_prefix, f"{adapter_cls.__name__} 没声明 index_prefix"
    assert adapter.index_prefix != "c", (
        f"{adapter_cls.__name__} 的编号不是 c 前缀（写死 c 会与真实编址不符）"
    )


# ---------------------------------------------------------------------- #
# 2b. IB（shcacli）：枚举走 ibstat、身份走 productinfo 的 Serial
# ---------------------------------------------------------------------- #
#: 真机 ``ibstat`` 形态（2026-10-12）：每个 ``CA 'shca_N'`` 一块，只给设备名与
#: ``Firmware version``，**没有 BDF、也没有 Serial**。
_IBSTAT_OUT = (
    "CA 'shca_0'\n"
    "\tCA type: SHCA_400G_P1_4514\n"
    "\tNumber of ports: 1\n"
    "\tFirmware version: 2.500.4.83\n"
    "\tNode GUID: 0x0002c90300e51f20\n"
    "CA 'shca_1'\n"
    "\tCA type: SHCA_400G_P1_4514\n"
    "\tNumber of ports: 1\n"
    "\tFirmware version: 2.500.4.63\n"
)


def _productinfo_out(serial: str, part_name: str, fw: str) -> str:
    """真机 ``shcacli cmd -d shca_N productinfo`` 表格（含 status code=0）。"""
    return (
        "Configurations\n"
        "+---------------+----------------------+\n"
        "| Item          | Value                |\n"
        "+---------------+----------------------+\n"
        "| Part Number   | P0205001             |\n"
        f"| Part Name     | {part_name}          |\n"
        f"| Serial Number | {serial}     |\n"
        "| Revision      | V1.0                 |\n"
        f"| FW Version    | {fw}          |\n"
        "+---------------+----------------------+\n"
        "status code=0 msg=success\n"
    )


#: ``lspci -nnD`` 里两张 IB 卡（class ``0207``，vendor:device ``1cb8:11a2``）。
#: BDF 升序（``7f`` < ``a8``）与 ``ibstat`` 的 ``shca0``/``shca1`` 一一对应。
_LSPCI_TWO_IB = (
    "0000:7f:00.0 InfiniBand controller [0207]: Sugon 400G IB [1cb8:11a2]\n"
    "0000:a8:00.0 InfiniBand controller [0207]: Sugon 400G IB [1cb8:11a2]\n"
)
#: 只有 1 张 IB 卡的 lspci 输出（与 2 个 CA 数量不等 → 无法可靠配对）。
_LSPCI_ONE_IB = "0000:7f:00.0 InfiniBand controller [0207]: Sugon 400G IB [1cb8:11a2]\n"


class _IBExecutor:
    """按设备名回答 ``ibstat`` / ``shcacli cmd -d shca_N productinfo`` / ``lspci -nnD``。

    ``lspci_out`` 为 ``None``（默认）时 ``lspci`` 失败（非 0）→ 不挂 pci_address，
    行为与旧用例逐字一致；新用例显式传入 IB 行才会真配对。
    """

    def __init__(self, productinfo_by_name: dict[str, str], lspci_out: str | None = None) -> None:
        self.productinfo_by_name = productinfo_by_name
        self.lspci_out = lspci_out
        self.commands: list[str] = []

    def run(self, command: str, *, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        stripped = command.strip()
        if stripped == "ibstat":
            return CommandResult(
                command=command, return_code=0, stdout=_IBSTAT_OUT, raw_stdout=_IBSTAT_OUT
            )
        if stripped == "lspci -nnD":
            if self.lspci_out is None:
                return CommandResult(command=command, return_code=1, stdout="", raw_stdout="")
            return CommandResult(
                command=command, return_code=0, stdout=self.lspci_out, raw_stdout=self.lspci_out
            )
        match = re.search(r"-d\s+shca_(\d+)\s+productinfo", command)
        if match is not None:
            text = self.productinfo_by_name.get(f"shca_{match.group(1)}", "")
            if text:
                return CommandResult(command=command, return_code=0, stdout=text, raw_stdout=text)
        return CommandResult(command=command, return_code=1, stdout="", raw_stdout="")


def _ib_adapter(
    productinfo_by_name: dict[str, str], lspci_out: str | None = None
) -> SugonIBAdapter:
    return SugonIBAdapter(
        ssh=None,
        sftp=None,
        executor=_IBExecutor(productinfo_by_name, lspci_out=lspci_out),
        settings=Settings(),
    )


_TWO_CA_PRODUCTINFO = {
    "shca_0": _productinfo_out("P020500100000164", "I400GS1-1380-A", "2.500.4.83"),
    "shca_1": _productinfo_out("P020500100000165", "I400GS1-1380-A", "2.500.4.63"),
}


def test_ib_cmd_list_enumerates_via_ibstat() -> None:
    """发现枚举命令 = ``ibstat``（同时供 GUI「下一步」提示复用，一字不差）。"""
    assert SugonIBAdapter.cmd_list() == "ibstat"
    assert "show all" not in SugonIBAdapter.cmd_list()


def test_ib_cmd_show_and_flash_use_underscored_device_name() -> None:
    """``-d`` 参数是**带下划线**的设备名 ``shca_N``（发现期 alias 无下划线）。"""
    adapter = _bare(SugonIBAdapter)
    assert adapter.cmd_show(0) == "shcacli cmd -d shca_0 productinfo"
    assert adapter.cmd_flash(1, "/tmp/fw.bin") == "shcacli upgrade -d shca_1 -i /tmp/fw.bin b -f"


def test_ib_flash_declares_burn_confirmation() -> None:
    """``shcacli upgrade`` 刷写前问 ``Burn firmware? (y/n):``；非交互 SSH 下 stdin 秒 EOF
    → "Aborted by user"（码 -221825）。故本 Adapter 必须声明喂 "y\n"（传输层注入，
    配置表禁 shell 元字符）。"""
    assert SugonIBAdapter.flash_confirm_input == "y\n"


def test_ib_parse_devices_yields_shca_alias_without_underscore() -> None:
    """ibstat 的 ``shca_0`` 洗成**无下划线** ``shca0``（过厂商前缀白名单），版本照收。"""
    adapter = _bare(SugonIBAdapter)
    raw = adapter.parse_devices(_IBSTAT_OUT)
    assert [item["controller_index_raw"] for item in raw] == ["shca0", "shca1"]
    assert raw[0]["firmware_version"] == "2.500.4.83"
    assert raw[1]["firmware_version"] == "2.500.4.63"
    # ibstat 给不出 BDF / Serial：parse_devices 只产设备名 + 版本。
    assert all("pci_address" not in item and "serial" not in item for item in raw)


def test_ib_discover_derives_identity_from_productinfo_serial() -> None:
    """discover() 逐台 productinfo 补 Serial → ``to_devices`` 靠 Serial 建身份、不再抛错。"""
    adapter = _ib_adapter(_TWO_CA_PRODUCTINFO)
    found = adapter.discover()
    assert found.is_success, found.message

    payload = found.payload["devices"]
    assert [item["controller_index_raw"] for item in payload] == ["shca0", "shca1"]
    assert all(item.get("serial") for item in payload)

    devices = _engine().to_devices(
        [dict(item) for item in payload], adapter_name=adapter.name, adapter=None
    )
    assert [d.controller_index_raw for d in devices] == ["shca0", "shca1"]
    assert all(d.device_id for d in devices), "Serial 建身份失败（device_id 为空）"
    # 型号来自 productinfo 的 Part Name，靠 _model_affinity 子串命中 manifest。
    assert devices[0].model == "I400GS1-1380-A"


def test_ib_discover_skips_ca_without_serial() -> None:
    """读不到 Serial 的 CA 必须被**跳过**，而不是吐出去把整批发现带崩。"""
    adapter = _ib_adapter({"shca_0": _TWO_CA_PRODUCTINFO["shca_0"]})  # shca_1 无 productinfo
    found = adapter.discover()
    assert found.is_success, found.message
    aliases = [item["controller_index_raw"] for item in found.payload["devices"]]
    assert aliases == ["shca0"], "无 Serial 的 shca_1 应被跳过"
    assert "跳过" in found.message


def test_ib_discover_blocks_when_no_ca_has_identity() -> None:
    """全部 CA 都拿不到 Serial → 阻断（禁止入库无身份设备），而不是返回空成功。"""
    adapter = _ib_adapter({})
    found = adapter.discover()
    assert not found.is_success


def test_ib_discover_attaches_pci_address_via_lspci() -> None:
    """lspci 按 IB class 反查到与 CA 数量相等的 BDF → discover 挂上 pci_address。

    一旦带上 pci_address，``derive_device_id`` 走 PCI 优先（见 identity.py）：
    device_id 从 ``s-<serial>`` 变 ``d-<bdf>-<serial>``，与 NIC 同一链路。
    """
    adapter = _ib_adapter(_TWO_CA_PRODUCTINFO, lspci_out=_LSPCI_TWO_IB)
    found = adapter.discover()
    assert found.is_success, found.message

    payload = found.payload["devices"]
    # BDF 升序（7f < a8）与 shca0/shca1 升序配对。
    assert [item.get("pci_address") for item in payload] == ["0000:7f:00.0", "0000:a8:00.0"]
    assert all(item["metadata"]["pci_source"] == "lspci" for item in payload)

    devices = _engine().to_devices(
        [dict(item) for item in payload], adapter_name=adapter.name, adapter=None
    )
    # device_id 以 d- 开头，含 bdf 与 serial。
    assert devices[0].device_id.startswith("d-")
    assert "0000_7f_00_0" in devices[0].device_id
    assert "P020500100000164" in devices[0].device_id


def test_ib_discover_falls_back_when_bdf_count_mismatch() -> None:
    """lspci 只 1 个 IB BDF、CA 有 2 → 不挂 pci_address，device_id 仍 ``s-<serial>``（不阻断）。"""
    adapter = _ib_adapter(_TWO_CA_PRODUCTINFO, lspci_out=_LSPCI_ONE_IB)
    found = adapter.discover()
    assert found.is_success, found.message

    payload = found.payload["devices"]
    assert all("pci_address" not in item for item in payload), "数量不等不应挂 BDF"

    devices = _engine().to_devices(
        [dict(item) for item in payload], adapter_name=adapter.name, adapter=None
    )
    assert all(d.device_id.startswith("s-") for d in devices)


def test_ib_discover_falls_back_when_lspci_fails() -> None:
    """lspci 命令失败（无 pci_address）→ serial 身份保留，退回今天的 ``s-<serial>`` 形态。"""
    adapter = _ib_adapter(_TWO_CA_PRODUCTINFO)  # lspci_out=None → lspci 非 0
    found = adapter.discover()
    assert found.is_success, found.message

    payload = found.payload["devices"]
    assert all("pci_address" not in item for item in payload)
    assert all(item.get("serial") for item in payload), "无 BDF 仍须保留 Serial 建身份"

    devices = _engine().to_devices(
        [dict(item) for item in payload], adapter_name=adapter.name, adapter=None
    )
    assert all(d.device_id.startswith("s-") for d in devices)


def test_ib_resolve_controller_index_matches_snapshot() -> None:
    """对配对 BDF 调 resolve_controller_index → ``shca{idx}`` 与发现期快照一致。

    刷写前漂移前检（``_check_controller_index_drift``）比的就是这两个值，同源才不误报。
    """
    adapter = _ib_adapter(_TWO_CA_PRODUCTINFO, lspci_out=_LSPCI_TWO_IB)
    found = adapter.discover()
    assert found.is_success, found.message
    devices = _engine().to_devices(
        [dict(item) for item in found.payload["devices"]], adapter_name=adapter.name, adapter=None
    )
    for device in devices:
        resolved = adapter.resolve_controller_index(device.pci_address or "")
        assert resolved.is_success, resolved.message
        # 反查结果逐字等于发现期 controller_index_raw（漂移前检可通过）。
        assert resolved.payload["controller_index"] == device.controller_index_raw
    assert devices[0].controller_index_raw == "shca0"
    assert devices[1].controller_index_raw == "shca1"


def test_ib_resolve_controller_index_blocks_unknown_bdf() -> None:
    """传入不在配对内的 BDF → 非 success（fail-closed，真消失才触发）。"""
    adapter = _ib_adapter(_TWO_CA_PRODUCTINFO, lspci_out=_LSPCI_TWO_IB)
    resolved = adapter.resolve_controller_index("0000:ff:00.0")
    assert not resolved.is_success
    assert resolved.error_code is ErrorCode.CONTROLLER_INDEX_DRIFT


def test_ib_resolve_controller_index_blocks_illegal_bdf() -> None:
    """非法/空 PCI 地址 → DEVICE_NOT_FOUND（不猜、不发无谓的命令）。"""
    adapter = _ib_adapter(_TWO_CA_PRODUCTINFO, lspci_out=_LSPCI_TWO_IB)
    resolved = adapter.resolve_controller_index("")
    assert not resolved.is_success
    assert resolved.error_code is ErrorCode.DEVICE_NOT_FOUND


def test_ib_verify_reads_version_from_productinfo_table() -> None:
    """``_VERSION_RE`` 要能吃 productinfo 的 ``| FW Version | x |`` 表格形态。"""
    adapter = _bare(SugonIBAdapter)
    text = _productinfo_out("P020500100000164", "I400GS1-1380-A", "2.500.4.83")
    assert adapter.extract_firmware_version(text) == "2.500.4.83"
    # 也兼容 ibstat 的冒号形态（同一正则两处都要过）。
    assert adapter.extract_firmware_version("\tFirmware version: 2.500.4.63\n") == "2.500.4.63"


# ---------------------------------------------------------------------- #
# 3. Switch：编号由卡自己回答（不是写死的 /psw0 + range(8)）
#
# ⚠️ 本段模拟**真机 ps3cli 3.9.0.4**（2026-12-28 srv-010 取证，见
# ``tests/test_switch_ps3cli_real_commands.py``）：明细命令是 ``show pcieswinfo``
# （+ ``show mfginfo`` 取序列号），``show all`` 在本版**不存在**（rc=1 + 帮助页）。
# 模拟器故意对 ``show all`` 回 rc=1，命令模板若退回旧值，本段会立刻打红。
# ---------------------------------------------------------------------- #
def _switch_pcieswinfo(index: int) -> str:
    """一台 Switch 的 ``/pswN show pcieswinfo`` 回显（头部含 BDF，身份可派生）。"""
    return (
        "CLI Version      = 3.9.0.4 Dec 01 2026 02:19:33\n"
        f"PCIe Switch {index} (0000:{0x40 + index:02x}:00.0):\n"
        "----------------------------\n"
        "    Status      = Success\n"
        "    Description = None\n"
        "    Vendor Name   = Stars\n"
        "    Product Name  = Stars PSW63104\n"
        f"        Vendor ID                         = 0x1eb6\n"
        f"        Device ID                         = 0x601{index}\n"
        f"        SubVendor ID                      = 0x1eb6\n"
        f"        SubDevice ID                      = 0x601{index}\n"
        "        FW Version                        = 1.2.3\n"
        "        Build Date                        = Aug 06 2026 02:55:13\n"
    )


def _switch_mfginfo(index: int) -> str:
    """``/pswN show mfginfo``：序列号在表格里（不是 ``key = value`` 形态）。"""
    return (
        f"PCIe Switch {index} (0000:{0x40 + index:02x}:00.0):\n"
        "    Status      = Success\n"
        "    MfgInfo Configuration:\n"
        "        +-------------------------------+\n"
        "        |PSW_Prop      |Value           |\n"
        "        +--------------+----------------+\n"
        f"        |Serial Number |PSWSN{index:04d}        |\n"
        "        +-------------------------------+\n"
    )


class _SwitchExecutor:
    """按"卡上实际有几台"回答 ``/pswN show pcieswinfo`` / ``show mfginfo``：越界即 rc=1。"""

    def __init__(self, count: int) -> None:
        self.count = count
        self.commands: list[str] = []

    def run(self, command: str, *, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        match = re.search(r"/psw(\d+)\s+(show\s+\w+)$", command)
        if match is None:
            # 工具路径探测（test -x …）：回"没探到"，让命令原样下发。
            return CommandResult(command=command, return_code=1, stdout="", raw_stdout="")
        index, sub = int(match.group(1)), match.group(2).strip()
        if sub == "show pcieswinfo":
            if index >= self.count:
                return CommandResult(command=command, return_code=1, stdout="", raw_stdout="")
            text = _switch_pcieswinfo(index)
        elif sub == "show mfginfo":
            if index >= self.count:
                return CommandResult(command=command, return_code=1, stdout="", raw_stdout="")
            text = _switch_mfginfo(index)
        else:
            # 本版 ps3cli 里 ``show all`` / ``show`` / ``show dualimage`` 都不存在 →
            # rc=1 + 非空帮助页（真机行为，旧实现正是被这段帮助页骗成了"一台设备"）。
            return CommandResult(
                command=command, return_code=1, stdout="List of commands: show set get\n", raw_stdout=""
            )
        return CommandResult(command=command, return_code=0, stdout=text, raw_stdout=text)


def _switch_adapter(count: int) -> tuple[Ps3SwitchAdapter, _SwitchExecutor]:
    executor = _SwitchExecutor(count)
    adapter = Ps3SwitchAdapter(ssh=None, sftp=None, executor=executor, settings=Settings())
    return adapter, executor


def _switch_probes(commands: list[str]) -> list[str]:
    """只数枚举命令（``show pcieswinfo``），不含 ``show mfginfo`` 与路径探测。"""
    return [c for c in commands if "show pcieswinfo" in c]


@pytest.mark.parametrize("count", [1, 2, 3])
def test_switch_discovery_follows_the_card_not_a_hardcoded_index(count: int) -> None:
    """卡上有几台 Switch，就发现几台 —— 编号由探测结果决定。

    旧实现写死 ``/psw0 show all`` + ``range(8)`` 扫文本，**永远只能认出 ``psw0``**
    （``/psw1`` 的输出根本没被下发过）。
    """
    adapter, _executor = _switch_adapter(count)
    found = adapter.discover()
    assert found.is_success, found.message
    aliases = [item["controller_index_raw"] for item in found.payload["devices"]]
    assert aliases == [f"psw{index}" for index in range(count)]


def test_switch_discovery_stops_at_the_first_missing_index() -> None:
    """探测在第一个不存在的编号处停下（不做无谓的 16 次往返）。"""
    adapter, executor = _switch_adapter(2)
    adapter.discover()
    probed = _switch_probes(executor.commands)
    assert len(probed) == 3, f"应探 0/1/2 三次（第 3 次失败即停），实际 {probed}"


def test_switch_discovery_does_not_emit_devices_without_identity() -> None:
    """读不到身份时**不吐设备** —— 吐出去会让 ``to_devices`` 把整机发现带走。"""

    class _NoIdentity(_SwitchExecutor):
        def run(self, command: str, *, timeout: int | None = None) -> CommandResult:
            match = re.search(r"/psw(\d+)\s+(show\s+\w+)$", command)
            if match is None:
                return super().run(command, timeout=timeout)
            self.commands.append(command)
            index = int(match.group(1))
            if index > 0:
                return CommandResult(command=command, return_code=1, stdout="", raw_stdout="")
            sub = match.group(2).strip()
            if sub == "show pcieswinfo":
                # 无 BDF、无序列号（头部的 PCIe Switch 0 不带括号 BDF）
                text = "PCIe Switch 0:\n    Status      = Success\n    FW Version  = 1.2.3\n"
            elif sub == "show mfginfo":
                # mfginfo 也没有 Serial Number 行
                text = "PCIe Switch 0:\n    Status      = Success\n"
            else:
                return CommandResult(command=command, return_code=1, stdout="", raw_stdout="")
            return CommandResult(command=command, return_code=0, stdout=text, raw_stdout=text)

    executor = _NoIdentity(1)
    adapter = Ps3SwitchAdapter(ssh=None, sftp=None, executor=executor, settings=Settings())
    found = adapter.discover()
    assert not found.is_success
    assert "身份" in found.message


def test_switch_discovered_devices_carry_the_real_identity_fields() -> None:
    """发现结果要能直接喂给 ``to_devices``：BDF / 序列号 / 型号 / 当前版本 / 健康。"""
    from firmware_manager.constants import HealthStatus

    adapter, _executor = _switch_adapter(2)
    found = adapter.discover()
    assert found.is_success, found.message
    first = found.payload["devices"][0]
    assert first["pci_address"] == "0000:40:00.0"
    assert first["serial"] == "PSWSN0000"
    assert first["model"] == "PSW63104"
    assert first["vendor"] == "Stars"
    assert first["firmware_version"] == "1.2.3"
    assert first["health"] == HealthStatus.OPTIMAL.value
    assert first["pci_vendor_id"] == "1eb6"
    assert first["pci_device_id"] == "6010"

    devices = _engine().to_devices(
        [dict(item) for item in found.payload["devices"]],
        adapter_name=adapter.name,
        adapter=None,
    )
    assert [d.firmware_version for d in devices] == ["1.2.3", "1.2.3"]
    assert [d.serial for d in devices] == ["PSWSN0000", "PSWSN0001"]


def test_switch_resolve_prefix_matches_the_discovered_alias() -> None:
    """Switch 的 cIndex 复校必须拿 ``pswN`` 比 ``pswN``（不是 ``cN``）。"""
    adapter, _executor = _switch_adapter(2)
    assert adapter.index_prefix == "psw"

    found = adapter.discover()
    devices = _engine().to_devices(
        [dict(item) for item in found.payload["devices"]],
        adapter_name=adapter.name,
        adapter=None,
    )
    assert [d.controller_index_raw for d in devices] == ["psw0", "psw1"]

    resolved = adapter.resolve_controller_index(devices[1].pci_address or "")
    assert resolved.is_success, resolved.message
    assert resolved.payload["controller_index"] == devices[1].controller_index_raw

    binding = adapter.controller_binding_of(devices[1].pci_address or "")
    assert binding is not None
    assert binding["controller_index"] == devices[1].controller_index_raw
    assert binding["serial"] == "PSWSN0001"
    assert binding["model"] == "PSW63104"


def test_switch_snapshot_reset_clears_its_own_enumeration_cache() -> None:
    """``reset_controller_snapshot`` 必须同时清掉 Switch 自己的枚举缓存。

    只清父类那份时，刷写前的 cIndex 复校会复用发现期的旧输出
    （"拿旧文本跟自己比"）→ ``CONTROLLER_INDEX_DRIFT`` 静默失效。
    """
    adapter, executor = _switch_adapter(1)
    adapter.discover()
    first = len(_switch_probes(executor.commands))

    adapter.reset_controller_snapshot()
    adapter.discover()
    second = len(_switch_probes(executor.commands)) - first
    assert second == 2, "枚举结果没有被清掉（reset 后应重新探测：1 次成功 + 1 次越界）"


# ---------------------------------------------------------------------- #
# 4. 结构护栏：源码里不许再出现写死的索引正则
# ---------------------------------------------------------------------- #
#: 这些正则只认 ``c`` 前缀 —— 换个产品线就解析不出编号。
_DEAD_INDEX_REGEXES = (r"^[cC](\d+)$", r"^[cCpP]*(\d+)$", r"^[cC](\d+)")


def _regex_literals_in(path: Path) -> list[str]:
    """收集一个 .py 文件里**真的被用到的**正则字面量。

    **必须走 AST 而不是文本包含**：本仓库的 docstring 会刻意写出
    ``^[cC](\\d+)$`` 来解释"为什么不能这么写"，文本匹配会把"解释"当成"抄了一份"
    从而误报（项目里为同一类坑栽过好几次，见技能 §7.6.2 / §7.15）。
    """
    import ast

    tree = ast.parse(path.read_text(encoding="utf-8"))
    literals: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        for arg in node.args:
            if isinstance(arg, ast.Constant) and isinstance(arg.value, str):
                literals.append(arg.value)
    return literals


def test_no_module_still_hardcodes_a_c_only_index_regex() -> None:
    """整个 ``adapters/`` 包内不许再有"只认 c 前缀"的索引正则。

    取数字只有一个实现：``firmware_manager.identity.controller_index_number``。
    多一份副本就多一条"某些产品线解析不出来"的漂移路径。
    """
    adapters_root = Path(__file__).resolve().parents[1] / "firmware_manager" / "adapters"
    offenders: list[str] = []
    for path in sorted(adapters_root.rglob("*.py")):
        for literal in _regex_literals_in(path):
            if any(dead in literal for dead in _DEAD_INDEX_REGEXES):
                offenders.append(f"{path.relative_to(adapters_root.parent.parent)}: {literal!r}")
    assert not offenders, (
        "这些文件里还有写死的 c 前缀索引正则，请改用 identity.controller_index_number：\n  "
        + "\n  ".join(offenders)
    )


def test_alias_pattern_is_a_vendor_prefix_allowlist() -> None:
    """形态判据是**厂商前缀白名单**，不是"字母+数字"（否则 ``srv0`` 会被误杀）。"""
    compiled = re.compile(CONTROLLER_ALIAS_PATTERN)
    for alias in _VENDOR_ALIASES:
        assert compiled.match(alias), alias
    for value in ("srv0", "node1", "abc123"):
        assert not compiled.match(value), value
