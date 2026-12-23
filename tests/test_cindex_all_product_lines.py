"""cIndex 反查：**所有产品线共用同一份实现**（现场 JOB-20260924T112437 的根因）。

**现场症状**：srv-001 的 Broadcom HBA 9500-8i 升级 23 秒就失败，``task_events`` 里
``UPGRADE_FAILED / CONTROLLER_INDEX_DRIFT``（"``storcli64`` 输出中未找到 PCI 地址
``0000:41:00.0`` 对应的控制器索引"），而 host.log 里**根本没有 flash 命令** ——
刷写前的 cIndex 复校就把整个任务拦掉了。

**真因**：``BroadcomHBAAdapter._parse_controller_index`` 是唯一还在用**裸字符串比对**
的版本（``PCI_ADDRESS_ANY_RE``），而该正则只认 ``dddd:bb:dd.f``；
真机 ``storcli64 /call show all`` 打的是 ``PCI Address = 00:41:00:00``
（**2 位一段、末段冒号**）→ ``findall()`` 恒空 → 恒返回 ``None``。
Broadcom RAID / Linkdata 的同名方法早已改成"归一化 + 按 ``Controller = N`` 逐块"。

本文件钉的是**产品线之间的口径一致性**：同一份厂商输出喂给每条产品线，
结果必须一致；任何一种现场形态都要认，且认不出时必须 fail-closed（不许拿 c0 兜底）。
"""

from __future__ import annotations

import pytest

from firmware_manager.adapters.broadcom.hba import BroadcomHBAAdapter
from firmware_manager.adapters.broadcom.raid import BroadcomRAIDAdapter
from firmware_manager.adapters.linkdata.raid import LinkdataRAIDAdapter
from firmware_manager.adapters.parsing import (
    bdf_matches,
    controller_index_of_pci,
    find_pci_address,
    split_controller_blocks,
)
from firmware_manager.adapters.sugon.ib import SugonIBAdapter
from firmware_manager.adapters.sxe.nic import SxeNicAdapter

# 复用已有的假执行通道（回放厂商工具输出 + 回答"装了哪个工具"）。
from tests.test_adapter_pci_and_tools import _FakeExecutor, _hba

pytestmark = pytest.mark.failure_scenario

#: 真机 ``sxecli show`` 形态（2026-10-11 srv-003）：管道分隔表格，BDF 被拆成
#: ``Domain ID`` 与 ``BDF (bus/dev/func)`` 两列。旧夹具是"编号 + 完整 BDF + 版本"
#: 的裸行 —— 真机从未这么打过（见 ``tests/test_adapter_sxecli_table.py``）。
_SXECLI_TABLE = (
    "CLI Version      = 1.8.0.9 Jan 06 2026 06:15:31\n"
    "System Overview:\n"
    "    Controller 0:\n"
    "        +-----+------------------+-------------+----------+-------------------+-----------+-----------------+-----------------+\n"
    "        |Port |Mac Address       |Network Name |Domain ID |BDF (bus/dev/func) |Link Speed |Firmware Version |OptionRom Version|\n"
    "        +-----+------------------+-------------+----------+-------------------+-----------+-----------------+-----------------+\n"
    "        |0    |e4:b6:33:76:e4:c5 |ens6f0       |0000      |81:00.0            |No Link    |2.10.0.6         |2.10.0.6         |\n"
    "        +-----+------------------+-------------+----------+-------------------+-----------+-----------------+-----------------+\n"
)

#: 现场实测形态：**一台机器上两张卡**，且 ``Controller = N`` 每张卡各出现两次
#: （命令级表头 + ``Basics`` 段）。这是 srv-001 的真实布局 ——
#: Controller 0 = MegaRAID 9560-8i @ ``00:42:00:00``，Controller 1 = HBA 9500-8i @ ``00:41:00:00``。
STORCLI_TWO_CONTROLLERS = """\
CLI Version = 007.2203.0000.0000 May 11, 2022
Operating system = Linux 5.14.0-284.11.1.el9_2.x86_64
Controller = 0
Status = Success
Description = None


Basics :
======
Controller = 0
Model = MegaRAID 9560-8i 4GB
Serial Number = SPE1027088
SAS Address = 500062b21cf1ff80
PCI Address = 00:42:00:00


Version :
=======
Firmware Version = 5.300.02-4030


CLI Version = 007.2203.0000.0000 May 11, 2022
Operating system = Linux 5.14.0-284.11.1.el9_2.x86_64
Controller = 1
Status = Success
Description = None


Basics :
======
Controller = 1
Adapter Type =   SAS3808(A0)
Model = HBA 9500-8i
Serial Number = SKC0465049
SAS Address =  500062b20bea4cc0
PCI Address = 00:41:00:00


Version :
=======
Firmware Package Build = 39.00.00.00
Firmware Version = 39.00.00.00
"""

#: 每条产品线一个 ``(名字, 解析函数)``：**全部走同一份共享实现**。
_PARSERS = (
    ("BroadcomHBA", BroadcomHBAAdapter._parse_controller_index),
    ("BroadcomRAID", BroadcomRAIDAdapter._parse_controller_index),
    ("LinkdataRAID", LinkdataRAIDAdapter._parse_controller_index),
    ("Ps3HBA(继承)", LinkdataRAIDAdapter._parse_controller_index),
)


# ---------------------------------------------------------------------- #
# 1) 每条产品线对同一份输出必须给出同一个答案
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(("name", "parse"), _PARSERS, ids=[item[0] for item in _PARSERS])
def test_every_product_line_resolves_the_same_cindex(name: str, parse) -> None:
    """同一份 ``/call show all`` 输出，各产品线都要定位到正确的控制器编号。

    负向验证：把 HBA 那份改回"裸字符串 + ``PCI_ADDRESS_ANY_RE``"（本次修复前的实现），
    本用例对该行立刻变红（``None != 1``）—— 这正是现场那次 23 秒失败的成因。
    """
    del name
    assert parse(STORCLI_TWO_CONTROLLERS, "0000:41:00.0") == 1
    assert parse(STORCLI_TWO_CONTROLLERS, "0000:42:00.0") == 0


def test_controller_index_of_pci_uses_the_shared_helper() -> None:
    """共享实现本身：逐块 + 归一化，两种段式都能对上。"""
    assert controller_index_of_pci(STORCLI_TWO_CONTROLLERS, "00:41:00:00") == 1
    assert controller_index_of_pci(STORCLI_TWO_CONTROLLERS, "0000:41:00.0") == 1
    assert controller_index_of_pci(STORCLI_TWO_CONTROLLERS, "41:00.0") == 1


def test_controller_index_of_pci_is_fail_closed() -> None:
    """认不出就返回 ``None`` —— **绝不允许**拿 c0 当未知设备的替身（§8 R24）。

    负向验证：把返回值改成 ``0`` 兜底，本用例变红。
    """
    assert controller_index_of_pci(STORCLI_TWO_CONTROLLERS, "0000:99:00.0") is None
    assert controller_index_of_pci("", "0000:41:00.0") is None
    assert controller_index_of_pci(STORCLI_TWO_CONTROLLERS, "") is None
    assert controller_index_of_pci(STORCLI_TWO_CONTROLLERS, "zz:zz") is None


def test_split_merges_repeated_headers_into_two_blocks() -> None:
    """两张卡 = 两块（每张卡的"命令表头 + Basics 正文"必须合并，否则身份缺失）。"""
    blocks = split_controller_blocks(STORCLI_TWO_CONTROLLERS)

    assert len(blocks) == 2
    assert find_pci_address(blocks[0]) == "0000:42:00.0"
    assert find_pci_address(blocks[1]) == "0000:41:00.0"


# ---------------------------------------------------------------------- #
# 2) 四种现场 BDF 形态：认得出、且不误认
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0000:41:00.0", True),  # lspci / 多数工具
        ("0000:41:00:0", True),  # storcli 旧版四段全冒号
        ("00:41:00:00", True),  # storcli64 /call show all 的 PCI Address（每段 2 位）
        ("41:00.0", True),  # 三段短形态（无 domain）
        ("0000:41:00.1", False),  # 同卡不同功能号：不是同一台设备
        ("0000:42:00.0", False),  # 别的槽位（srv-001 上真有一张 9560-8i 在这儿）
        ("", False),
        ("zz:zz", False),
    ],
)
def test_bdf_matches_accepts_every_real_form_and_rejects_lookalikes(
    raw: str, expected: bool
) -> None:
    """归一化后比对：认得出四种真机形态，也不会把"相邻的卡"判成同一台。"""
    assert bdf_matches(raw, "0000:41:00.0") is expected


# ---------------------------------------------------------------------- #
# 3) 走命令驱动路径的两条产品线（SXE / Sugon）
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("adapter_cls", "text", "bdf"),
    [
        (SxeNicAdapter, _SXECLI_TABLE, "0000:81:00.0"),
        (SxeNicAdapter, _SXECLI_TABLE, "81:00.0"),  # 库里存短形态
        (SugonIBAdapter, "shca0 0000:41:00.0 FW 1.2.3\n", "0000:41:00.0"),
        (SugonIBAdapter, "shca0 0000:41:00.0 FW 1.2.3\n", "41:00.0"),  # 库里存短形态
    ],
)
def test_command_driven_lines_normalize_both_sides(adapter_cls, text: str, bdf: str) -> None:
    """命令驱动产品线也走共享的 ``bdf_matches``：**两侧形态任意组合**都要对得上。

    旧实现是"把 ``pci_address`` 现截一段再比字符串"（各家自截一段、SXE / Sugon
    直接 ``==``），只在"库里的形态恰好等于工具打的形态"时才对。归一化之后
    ``0000:81:00.0`` / ``81:00.0`` / ``00:81:00:00`` 指的是同一台设备。

    负向验证：把任一行的 ``parse_index`` 改回裸字符串比对，本用例对"库里存短形态"
    那三条立刻变红。
    """
    adapter = adapter_cls(ssh=None, sftp=None, executor=None, settings=None)

    assert adapter.parse_index(bdf, text) is not None


def test_command_driven_lines_still_reject_an_absent_device() -> None:
    """不匹配时必须返回 ``None``（上层随即阻断，不猜设备名）。"""
    adapter = SugonIBAdapter(ssh=None, sftp=None, executor=None, settings=None)

    assert adapter.parse_index("0000:99:00.0", "shca0 0000:41:00.0 FW 1.2.3\n") is None


# ---------------------------------------------------------------------- #
# 4) 端到端：HBA 的 resolve_controller_index（现场那条链路）
# ---------------------------------------------------------------------- #
def test_hba_resolve_controller_index_succeeds_on_real_storcli_output() -> None:
    """现场那条链路本身：``storcli64 /call show all`` → cIndex，必须成功。

    这是 JOB-20260924T112437 失败的那一步。修复前它返回 ``DEVICE_NOT_FOUND``，
    于是 ``_check_controller_index_drift`` 判 ``CONTROLLER_INDEX_DRIFT``、flash 从未下发。
    """
    executor = _FakeExecutor(
        {
            "storcli64 -v": "StorCli Ver 007.2203",
            "storcli64 /call show all": STORCLI_TWO_CONTROLLERS,
        },
        available=("storcli64",),
    )
    adapter = _hba(executor)

    result = adapter.resolve_controller_index("0000:41:00.0")

    assert result.is_success, result.message
    assert result.payload["controller_index"] == "c1", "另一张卡在 c0，绝不能取它"
    assert adapter.tool_binary == "storcli64"
