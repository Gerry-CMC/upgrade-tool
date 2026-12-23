"""厂商工具输出的**字段解析**回归（现场反馈：BDF / 厂商型号 / 当前版本三处取错）。

这些用例刻意用**真机形态**的文本：

* ``storcli64`` 的 ``PCI Address = 0000:3b:00:0`` 四段全冒号（不是 lspci 的点分形态）；
* ``storcli64 /call show all`` 每控制器一段、以 ``Controller = N`` 开头；
* ``sas4ircu DISPLAY`` 只有十进制 ``Bus`` / ``Device`` / ``Function``，且同时存在
  ``BIOS version`` 与 ``Firmware version``（后者才是运行固件版本）。

原先的解析只认点分 BDF、硬编码厂商、正则会咬到 ``CLI Version`` / ``BIOS version``，
真机上就表现为"BDF 抓不到、厂商一律 Broadcom、版本是 CLI 的版本"。本文件锁死修复。
"""

from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from firmware_manager.adapters.broadcom.hba import BroadcomHBAAdapter
from firmware_manager.adapters.broadcom.raid import BroadcomRAIDAdapter
from firmware_manager.adapters.linkdata.raid import LinkdataRAIDAdapter
from firmware_manager.adapters.parsing import (
    find_firmware_version,
    find_pci_address,
    infer_vendor_model,
    normalize_or_none,
    register_catalog_vendors,
)
from firmware_manager.catalog import load_catalog
from firmware_manager.identity import normalize_pci_address
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

#: 真机 storcli64 /call show all 的第一个控制器段（字段顺序按 storcli 实际输出）。
STORCLI_BLOCK = """
CLI Version = 007.2004.0000.0000 Nov 06, 2021
Operating system = Linux 5.4.0-42-generic
Controller = 0
Status = Optimal
Description = None

Product Name = AVAGO MegaRAID SAS-3 3108
Serial Number = SK12345678
SAS Address =  500605b00002a3c0
PCI Address = 0000:3b:00:0
System Time = 09/22/2026 08:00:00
Mfg. Date = 00/00/00
FW Package Version = 24.15.0-0051
BIOS Version = 06.32.00.00_4.17.03.00
NVDATA Version = 3.1507.00-0192
Driver Version = 07.727.03.00
Controller Mode = RAID
"""

#: Dell OEM 卡：厂商不能被一律报成 Broadcom。
STORCLI_DELL_BLOCK = """
Controller = 0
Status = Optimal
Product Name = PERC H730P Mini
Serial Number = ABC1234
PCI Address = 0000:04:00:0
FW Package Version = 25.5.9.0001
"""

#: sas4ircu DISPLAY：无点分 BDF，只有十进制三件套；BIOS 版本与固件版本同在。
SAS4IRCU_DISPLAY = """
Read configuration has been initiated for controller 0
------------------------------------------------------------------------
Controller information
------------------------------------------------------------------------
  Controller type                         : SAS3008
  Controller revision                     : 0002
  BIOS version                            : 08.37.00.00
  Firmware version                        : 16.00.01.00
  Channel description                     : 1 Serial Attached SCSI
  Initiator ID                            : 0
  Maximum physical devices                : 255
  Slot                                    : 0
  Segment                                 : 0
  Bus                                     : 59
  Device                                  : 0
  Function                                : 0
  RAID Support                            : No
"""


def test_normalize_pci_address_accepts_colon_and_dot_forms() -> None:
    """storcli 的 ``0000:3b:00:0`` 与 lspci 的 ``0000:3b:00.0`` 必须收敛成同一个串。"""
    assert normalize_pci_address("0000:3b:00:0") == "0000:3b:00.0"
    assert normalize_pci_address("0000:3b:00.0") == "0000:3b:00.0"
    assert normalize_pci_address("3b:00.0") == "0000:3b:00.0"
    assert normalize_or_none("not-a-bdf") is None


def test_storcli_bdf_is_read_from_colon_form() -> None:
    assert find_pci_address(STORCLI_BLOCK) == "0000:3b:00.0"


def test_sas4ircu_bdf_is_assembled_from_decimal_bus_fields() -> None:
    """Bus=59(0x3b) / Device=0 / Function=0 → ``0000:3b:00.0``。"""
    assert find_pci_address(SAS4IRCU_DISPLAY) == "0000:3b:00.0"


def test_storcli_firmware_version_is_not_cli_or_bios() -> None:
    """``CLI Version`` / ``BIOS Version`` / ``Driver Version`` 都不得被当成固件版本。"""
    assert find_firmware_version(STORCLI_BLOCK) == "24.15.0-0051"


def test_sas4ircu_firmware_version_is_not_bios_version() -> None:
    assert find_firmware_version(SAS4IRCU_DISPLAY) == "16.00.01.00"


def test_vendor_is_inferred_not_hardcoded() -> None:
    """AVAGO → Broadcom；Dell PERC → Dell（不得一律报成工具厂商）。"""
    vendor, model = infer_vendor_model(STORCLI_BLOCK, default_vendor="Broadcom")
    assert vendor == "Broadcom"
    assert model == "MegaRAID SAS-3 3108"

    vendor, model = infer_vendor_model(STORCLI_DELL_BLOCK, default_vendor="Broadcom")
    assert vendor == "Dell"
    assert model == "H730P Mini"


def test_vendor_falls_back_to_tool_vendor_without_clue() -> None:
    vendor, model = infer_vendor_model("Controller type : SAS3008", default_vendor="Broadcom")
    assert vendor == "Broadcom"
    assert model == "SAS3008"


def test_no_product_field_returns_no_model_but_keeps_vendor() -> None:
    vendor, model = infer_vendor_model("Status = Optimal", default_vendor="Broadcom")
    assert vendor == "Broadcom"
    assert model is None


def test_ps3cli_stars_card_is_not_reported_as_the_tool_vendor() -> None:
    """Stars 与 Linkdata 共用 ps3cli：``StarsHBA 2120-16i`` 必须定成 Stars，不得回落工具厂商。

    现场（srv-007 / 0000:a8:00.0）：PCI 是 Stars 的 ``1eb6:20a1:1eb6:2120``，但旧的
    厂商词表只认 linkdata，于是设备被入库成 ``vendor=Linkdata`` —— 设备页那列显示成
    「Linkdata 2120-16i」，与产品表的「Stars 2120-16i」对不上。
    """
    vendor, model = infer_vendor_model(
        "Product Name = StarsHBA 2120-16i", default_vendor="Linkdata"
    )
    assert vendor == "Stars"
    assert model == "2120-16i"  # 前缀连同 HBA 一起剥掉，不留 "HBA 2120-16i"

    # 真 Linkdata 卡仍按原样识别，不受新增厂商词影响。
    vendor, model = infer_vendor_model(
        "Product Name = Linkdata 2230-18i", default_vendor="Linkdata"
    )
    assert vendor == "Linkdata"
    assert model == "2230-18i"


def test_megaraid_series_name_is_kept_in_model() -> None:
    """``MegaRAID`` 是产品系列名，剥厂商前缀时不能把它一起削掉。"""
    _, model = infer_vendor_model(
        "Product Name = Broadcom MegaRAID 9560-16i", default_vendor="Broadcom"
    )
    assert model == "MegaRAID 9560-16i"


def test_catalog_vendors_are_added_to_the_vocabulary() -> None:
    """产品表里的新厂商（ZKTL / Sugon）自动进词表，不用再改本模块。

    这是 Stars 那次修复的另一半：词表不再靠人肉同步 —— 读 ``products.yaml`` 时
    把 vendor 列补进来，新增厂商只登记产品表就生效。
    """
    register_catalog_vendors(["ZKTL", "Sugon"])
    try:
        assert infer_vendor_model(
            "Product Name = ZKTL TL3260-18i 8G", default_vendor="Linkdata"
        ) == ("ZKTL", "TL3260-18i 8G")
        assert infer_vendor_model("Product Name = Sugon 400GS1-1380-A") == (
            "Sugon",
            "400GS1-1380-A",
        )
    finally:
        register_catalog_vendors(())  # 全局词表：不把派生词漏给其他用例


def test_catalog_vendors_never_override_the_hand_written_aliases() -> None:
    """派生只追加：规范写法与 OEM 别名都不能被产品表的小写写法顶掉。"""
    register_catalog_vendors(["broadcom", "Linkdata", "ZKTL"])
    try:
        vendor, _ = infer_vendor_model("Product Name = PERC H740P")
        assert vendor == "Dell", "手写别名（perc → Dell）必须仍然生效"
        vendor, _ = infer_vendor_model("Product Name = Broadcom 9560-16i")
        assert vendor == "Broadcom", "派生词不覆盖手写表的规范写法"
    finally:
        register_catalog_vendors(())


def test_every_vendor_in_the_real_catalog_is_recognised() -> None:
    """真实产品表里的每个 vendor 都必须被词表认得（词表不得与产品表脱节）。"""
    catalog_path = Path(__file__).resolve().parents[1] / "config" / "products.yaml"
    catalog = load_catalog(catalog_path)  # 读表顺带注册词表
    assert catalog.products
    for vendor in {product.vendor for product in catalog.products}:
        found, _ = infer_vendor_model(f"Product Name = {vendor} X-1")
        # 表里 ``broadcom`` 是小写，词表的规范写法是 ``Broadcom``：只比大小写不敏感。
        assert found is not None and found.lower() == vendor.lower(), (vendor, found)


# ======================================================================
# 端到端：走真 Adapter 的 discover / resolve_controller_index
# ======================================================================
#: 双控制器 ``/call show all``：两段都带 ``Controller = N``，用来验证**不串台**。
STORCLI_CALL_SHOW_ALL = (
    STORCLI_BLOCK
    + """
Controller = 1
Status = Optimal
Description = None

Product Name = Broadcom MegaRAID 9560-16i
Serial Number = SK87654321
PCI Address = 0000:5e:00:0
FW Package Version = 52.16.1-0154
BIOS Version = 08.35.00.00
Controller Mode = RAID
"""
)


class _FakeExecutor:
    """按命令前缀回放厂商工具输出：不连真机，只验证"命令拼对没有 + 解析对没有"。"""

    def __init__(self, responses: dict[str, str]) -> None:
        self._responses = responses
        self.commands: list[str] = []

    def run(self, command: str, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        for prefix, text in self._responses.items():
            if command.startswith(prefix):
                return CommandResult(command=command, return_code=0, stdout=text)
        return CommandResult(command=command, return_code=0, stdout="")


def _raid_adapter(executor: _FakeExecutor) -> BroadcomRAIDAdapter:
    stub = SimpleNamespace()
    return BroadcomRAIDAdapter(ssh=stub, sftp=stub, executor=executor, settings=None)


def _hba_adapter(executor: _FakeExecutor) -> BroadcomHBAAdapter:
    stub = SimpleNamespace()
    return BroadcomHBAAdapter(ssh=stub, sftp=stub, executor=executor, settings=None)


def test_storcli_discover_reads_real_fields_for_every_controller() -> None:
    executor = _FakeExecutor({"storcli64 /call show all": STORCLI_CALL_SHOW_ALL})
    result = _raid_adapter(executor).discover()

    assert result.is_success
    devices = result.payload["devices"]
    assert len(devices) == 2
    assert devices[0]["pci_address"] == "0000:3b:00.0"
    assert devices[0]["vendor"] == "Broadcom"
    assert devices[0]["model"] == "MegaRAID SAS-3 3108"
    assert devices[0]["firmware_version"] == "24.15.0-0051"
    assert devices[0]["controller_index_raw"] == "c0"
    # 第二台不能被第一台的值串台
    assert devices[1]["pci_address"] == "0000:5e:00.0"
    assert devices[1]["model"] == "MegaRAID 9560-16i"
    assert devices[1]["firmware_version"] == "52.16.1-0154"
    assert devices[1]["controller_index_raw"] == "c1"


def test_discover_never_sends_unfilled_command_template() -> None:
    """``/c{c_index} /call show`` 未 format 就下发过（字面残留 ``{c_index}``）——锁死。"""
    executor = _FakeExecutor({"storcli64 /call show all": STORCLI_CALL_SHOW_ALL})
    _raid_adapter(executor).discover()
    assert executor.commands
    assert all("{c_index}" not in command for command in executor.commands)


def test_discover_falls_back_to_per_controller_when_call_show_all_is_thin() -> None:
    """/call show all 拿不到关键字段时，退回"按编号逐台 show all"，而不是空手而归。"""
    executor = _FakeExecutor(
        {
            "storcli64 /call show all": "CLI Version = 007.2004\nStatus = Success\n",
            "storcli64 /call show": (
                "Ctl Model              Ports PDs DGs DNOpt VDs VNOpt BBU sPR DS EHS ASOs Hlth\n"
                "  0 AVAGOMegaRAIDSAS3    8   2   1     0   1     0 Opt On  1   Y     N Opt\n"
            ),
            "storcli64 /c0 show all": STORCLI_BLOCK,
        }
    )
    result = _raid_adapter(executor).discover()

    assert result.is_success
    assert "storcli64 /c0 show all" in executor.commands
    assert result.payload["devices"][0]["pci_address"] == "0000:3b:00.0"


def test_resolve_controller_index_matches_across_bdf_separator_styles() -> None:
    """库里存点分、storcli 打全冒号 —— 两侧不规范化就永远反查不到 cIndex。"""
    executor = _FakeExecutor({"storcli64 /call show all": STORCLI_CALL_SHOW_ALL})
    result = _raid_adapter(executor).resolve_controller_index("0000:3b:00.0")

    assert result.is_success
    assert result.payload["controller_index"] == "c0"


def test_ps3cli_adapter_uses_the_same_parsing_contract() -> None:
    """ps3cli 与 storcli 同源：同一份文本必须解析出同一批字段（防止两份代码漂开）。"""
    executor = _FakeExecutor(
        {"ps3cli /call show all": STORCLI_CALL_SHOW_ALL.replace("storcli", "ps3cli")}
    )
    stub = SimpleNamespace()
    result = LinkdataRAIDAdapter(ssh=stub, sftp=stub, executor=executor, settings=None).discover()

    assert result.is_success
    device = result.payload["devices"][0]
    assert device["pci_address"] == "0000:3b:00.0"
    assert device["firmware_version"] == "24.15.0-0051"


# 原 ``test_sas4ircu_discover_assembles_bdf_and_ignores_bios_version`` 已删除：
# ``sas4ircu`` 命令集于 2026-09-27 随"每个 Adapter 恰好一个工具"一并移除，
# 那条链路（端到端发现一张 HBA 卡）由
# ``tests/test_adapter_pci_and_tools.py::test_hba_discovers_a_9500_card_through_storcli``
# 覆盖。``SAS4IRCU_DISPLAY`` 样本保留在上面 —— 它钉的是**共享解析**对
# "十进制 Bus/Device/Function" 形态的处理，那一路仍被 HBA 的 BDF 兜底用到。
