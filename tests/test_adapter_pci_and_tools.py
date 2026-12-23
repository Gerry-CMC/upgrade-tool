"""厂商工具侧的现场修复回归（2026-09-22 实测）。

三件事，每一件都对应一个"卡在眼前却用不了"的真实故障：

1. **PCI ID 提取**：``storcli64 show all`` 里的 ``Vendor Id = 0x1000`` / ``Device Id = 0xE6``
   是"用 PCI ID 反查型号"的唯一输入（见 :mod:`firmware_manager.pci_catalog`）；
2. **HBA 的工具不是一个而是两个**：9500-8i 的 Manifest 与 ``products.yaml`` 都写
   ``tool: storcli64``，而旧实现把 ``tool_binary`` 钉死成 ``sas4ircu``
   → 现场只装了 storcli64 的机器上这张卡**永远发现不了**；
3. **两处解析假阳性**：``Rebuild Rate = 30`` 被判成"正在重建"（健康度假降级），
   ``show all`` 的命令级表头被当成一张独立的卡（身份缺失 → 整次扫描失败）。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from firmware_manager.adapters.broadcom.hba import (
    BroadcomHBAAdapter,
    _iter_list_entries,
)
from firmware_manager.adapters.broadcom.raid import (
    BroadcomRAIDAdapter,
    _split_controller_blocks,
)
from firmware_manager.adapters.parsing import find_pci_address, find_pci_ids, parse_lspci_nn
from firmware_manager.constants import ControllerMode, HealthStatus
from firmware_manager.identity import normalize_pci_address
from firmware_manager.transport.executor import CommandResult

pytestmark = pytest.mark.failure_scenario

#: 现场实测的 ``storcli64 /call show all`` 片段（HBA 9500-8i）。
#: 注意 ``Controller = 0`` 出现**两次**：一次是命令级表头，一次在 ``Basics`` 段里。
STORCLI_HBA_SHOW_ALL = """\
CLI Version = 007.2203.0000.0000 May 11, 2022
Operating system = Linux 5.14.0-284.11.1.el9_2.x86_64
Controller = 0
Status = Success
Description = None


Basics :
======
Controller = 0
Adapter Type =   SAS3808(A0)
Model = HBA 9500-8i
Serial Number = SKC0465049
SAS Address =  500062b20bea4cc0
PCI Address = 00:41:00:00


Version :
=======
Firmware Package Build = 39.00.00.00
Firmware Version = 39.00.00.00
Bios Version = 09.51.00.00_26.00.00.00
NVDATA Version = 39.02.00.11
Driver Name = mpt3sas
Driver Version = 43.100.00.00


PCI Version :
===========
Vendor Id = 0x1000
Device Id = 0xE6
SubVendor Id = 0x1000
SubDevice Id = 0x4060


Status :
======
Controller Status = OK


Policies :
========
Rebuild Rate                    0 %     30%
Auto Rebuild = Off
Deny SCSI Passthrough = No
Support Shield State = No
"""

#: 现场实测的 ``storcli64 /c0 show all``（同上，命令换成了带编号的形式）。
STORCLI_HBA_SHOW_C0 = STORCLI_HBA_SHOW_ALL


class _FakeExecutor:
    """回放厂商工具输出，并回答"目标机上装了哪个工具"。"""

    def __init__(self, responses: dict[str, str], *, available: tuple[str, ...] = ()) -> None:
        self._responses = responses
        self._available = set(available)
        self.commands: list[str] = []

    def run(self, command: str, timeout: int | None = None) -> CommandResult:
        self.commands.append(command)
        if command.startswith("test -x "):
            return CommandResult(command=command, return_code=1, stdout="")
        if command.startswith("command -v "):
            # 生产侧把探测包成 ``command -v name || echo <MISSING>``，只取首个 token。
            rest = command.split("command -v ", 1)[1]
            name = rest.strip().strip("'\"")
            name = name.split()[0] if name.split() else name
            name = name.strip("'\"")
            if name in self._available:
                return CommandResult(command=command, return_code=0, stdout=f"/usr/bin/{name}\n")
            return CommandResult(command=command, return_code=1, stdout="")
        for prefix, text in self._responses.items():
            if command.startswith(prefix) or command.endswith(prefix):
                return CommandResult(command=command, return_code=0, stdout=text)
        return CommandResult(command=command, return_code=0, stdout="")


def _stub() -> SimpleNamespace:
    return SimpleNamespace()


def _hba(executor: _FakeExecutor) -> BroadcomHBAAdapter:
    return BroadcomHBAAdapter(ssh=_stub(), sftp=_stub(), executor=executor, settings=None)


def _raid(executor: _FakeExecutor) -> BroadcomRAIDAdapter:
    return BroadcomRAIDAdapter(ssh=_stub(), sftp=_stub(), executor=executor, settings=None)


# ---------------------------------------------------------------------- #
# 1) PCI ID 提取
# ---------------------------------------------------------------------- #
def test_find_pci_ids_reads_all_four_fields() -> None:
    assert find_pci_ids(STORCLI_HBA_SHOW_ALL) == {
        "pci_vendor_id": "1000",
        "pci_device_id": "00e6",
        "subsystem_vendor_id": "1000",
        "subsystem_device_id": "4060",
    }


def test_find_pci_ids_does_not_mistake_subvendor_for_vendor() -> None:
    """``SubVendor Id`` 里含有 ``Vendor Id`` 字样 —— 没有 lookbehind 就会取错值。"""
    ids = find_pci_ids("SubVendor Id = 0x14e4\nSubDevice Id = 0x1000\n")

    assert ids == {"subsystem_vendor_id": "14e4", "subsystem_device_id": "1000"}
    assert "pci_vendor_id" not in ids


def test_find_pci_ids_returns_nothing_when_absent() -> None:
    """取不到就留空 —— 猜错一个 ID 会把卡认成另一个型号。"""
    assert find_pci_ids("Firmware Version = 1.0\n") == {}


# ---------------------------------------------------------------------- #
# 1b) BDF 的三种现场形态都要认（``PCI Address`` 字段曾被判非法）
# ---------------------------------------------------------------------- #
@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        ("0000:3b:00.0", "0000:3b:00.0"),  # lspci
        ("0000:3b:00:0", "0000:3b:00.0"),  # storcli 四段全冒号
        ("00:41:00:00", "0000:41:00.0"),  # storcli64 show all 的 PCI Address（每段 2 位）
        ("41:00.0", "0000:41:00.0"),  # 三段短形态（无 domain）
        ("0100:41:00:00", "0100:41:00.0"),
    ],
)
def test_normalize_pci_address_accepts_every_real_world_form(raw: str, expected: str) -> None:
    assert normalize_pci_address(raw) == expected


def test_storcli_pci_address_field_is_parsed_not_rejected() -> None:
    """现场实测：``show all`` 里写的是 ``PCI Address = 00:41:00:00``。

    不认它就只能退回"Bus/Device/Function 十进制组装"那条兜底；一旦工具版本差异
    少打一个字段，设备就没有 BDF，``device_id`` 只能退到序列号。
    """
    assert find_pci_address("PCI Address = 00:41:00:00\n") == "0000:41:00.0"
    assert find_pci_address(STORCLI_HBA_SHOW_ALL) == "0000:41:00.0"


def test_normalize_pci_address_still_rejects_ambiguous_or_bogus_values() -> None:
    """三段全冒号（``41:00:0``）与"2 位一段四段式"无法区分 —— 宁可判非法也不猜。"""
    for bogus in ("41:00:00", "zz:zz", "", "0000:3b:00.8"):
        with pytest.raises(ValueError):
            normalize_pci_address(bogus)


# ---------------------------------------------------------------------- #
# 2) lspci 没有 pci.ids 数据库时的解析
# ---------------------------------------------------------------------- #
def test_parse_lspci_nn_handles_output_without_pci_ids_database() -> None:
    """最小化安装的服务器上 lspci 只打数字 ID：``Class [0107]: Device [1000:00e6]``。"""
    rows = parse_lspci_nn("0000:41:00.0 Class [0107]: Device [1000:00e6]\n")

    assert len(rows) == 1
    assert rows[0]["bdf"] == "0000:41:00.0"
    assert rows[0]["device_type"] == "hba"
    assert rows[0]["pci_vendor_id"] == "1000"
    assert rows[0]["pci_device_id"] == "00e6"
    assert rows[0]["class_code"] == "0107"
    assert rows[0]["description"] == "", "占位词 'Device' 不是卡名，不能当型号填进设备表"


def test_parse_lspci_nn_keeps_the_readable_name_when_available() -> None:
    line = (
        "0000:41:00.0 Ethernet controller [0200]: Intel Corporation I350 Gigabit "
        "Network Connection [8086:1521] (rev 01)\n"
    )
    rows = parse_lspci_nn(line)

    assert rows[0]["description"] == "Intel Corporation I350 Gigabit Network Connection"
    assert rows[0]["class_label"] == "Ethernet controller"


# ---------------------------------------------------------------------- #
# 3) HBA 适配器：**只用一个工具**（产品表声明的 storcli64）
# ---------------------------------------------------------------------- #
def test_hba_uses_exactly_one_tool() -> None:
    """每个 Adapter 恰好一个工具（2026-09-27 口径）：候选列表与二选一机制已移除。

    负向验证：把 ``DeviceAdapter.tool_binaries()`` 改回"候选列表"、并给
    ``BroadcomHBAAdapter`` 加回 ``tool_candidates``，本用例立刻变红
    （``('sas4ircu', 'storcli64') != ('storcli64',)``）。
    """
    adapter = _hba(_FakeExecutor({}))

    assert adapter.tool_binary == "storcli64"
    assert adapter.tool_binaries() == ("storcli64",)


def test_hba_detect_names_the_declared_tool_when_it_is_absent() -> None:
    """工具没装时报错要说得出**是哪个**工具 —— 现场据此决定去第 3 步传送什么。"""
    result = _hba(_FakeExecutor({})).detect()

    assert not result.is_success
    assert "storcli64" in result.message
    assert "sas4ircu" not in result.message, "已移除的工具名不该再出现在提示里"


def test_hba_discovers_a_9500_card_through_storcli() -> None:
    """端到端：现场只装了 storcli64 时，这张 9500-8i 必须能被发现。"""
    executor = _FakeExecutor(
        {
            "storcli64 -v": "StorCli Ver 007.2203",
            "storcli64 /call show all": STORCLI_HBA_SHOW_ALL,
            "storcli64 /c0 show all": STORCLI_HBA_SHOW_C0,
        },
        available=("storcli64",),
    )
    result = _hba(executor).discover()

    assert result.is_success, result.message
    devices = result.payload["devices"]
    assert len(devices) == 1, "``Controller = 0`` 出现两次是命令表头，不是两张卡"
    device = devices[0]
    assert device["device_type"] == "hba"
    assert device["controller_mode"] == ControllerMode.HBA.value
    assert device["pci_address"] == "0000:41:00.0"
    assert device["pci_vendor_id"] == "1000"
    assert device["pci_device_id"] == "00e6"
    assert device["firmware_version"] == "39.00.00.00"
    assert device["health"] == HealthStatus.OPTIMAL.value
    assert device["serial"] == "SKC0465049"


def test_iter_list_entries_deduplicates_repeated_controller_headers() -> None:
    entries = _iter_list_entries(STORCLI_HBA_SHOW_ALL)

    assert entries == [(0, "500062b20bea4cc0")]


def test_hba_mode_inference_prefers_explicit_hba_over_passthrough_flags() -> None:
    """``Deny SCSI Passthrough = No`` 是能力开关，不是"卡处于 IT 直通模式"。"""
    adapter = _hba(_FakeExecutor({}))

    mode = adapter._infer_controller_mode(STORCLI_HBA_SHOW_ALL)

    assert mode is ControllerMode.HBA


def test_hba_mode_inference_reads_an_explicit_controller_mode_field() -> None:
    adapter = _hba(_FakeExecutor({}))

    assert adapter._infer_controller_mode("Controller Mode = RAID\n") is ControllerMode.RAID
    assert adapter._infer_controller_mode("Controller Mode = IT\n") is ControllerMode.IT


def test_hba_health_accepts_storcli_status_lines() -> None:
    """``Controller Status = OK`` 不在旧的关键词表里，不加这一档健康度永远是"未知"。"""
    assert BroadcomHBAAdapter.map_health("Controller Status = OK\n") is HealthStatus.OPTIMAL
    assert BroadcomHBAAdapter.map_health("Status = Success\n") is HealthStatus.OPTIMAL
    assert BroadcomHBAAdapter.map_health("Controller Status = Failed\n") is HealthStatus.FAILED


# ---------------------------------------------------------------------- #
# 4) RAID 侧的两处解析假阳性
# ---------------------------------------------------------------------- #
def test_split_merges_the_command_header_into_the_controller_block() -> None:
    """表头段没有任何身份字段；切成独立一块会让整次扫描因"身份缺失"失败。"""
    blocks = _split_controller_blocks(STORCLI_HBA_SHOW_ALL)

    assert len(blocks) == 1
    assert "Adapter Type" in blocks[0]


def test_split_keeps_two_real_controllers_apart() -> None:
    text = (
        "Controller = 0\nBasics :\n====\nModel = A\n\nController = 1\nBasics :\n====\nModel = B\n"
    )

    blocks = _split_controller_blocks(text)

    assert len(blocks) == 2
    assert "Model = A" in blocks[0] and "Model = B" in blocks[1]


def test_raid_parse_drops_a_block_without_identity() -> None:
    """身份缺失必须丢弃而不是上抛：一条坏块不该让整台机器扫不出来。"""
    adapter = _raid(_FakeExecutor({}))
    header_only = "Controller = 0\nStatus = Success\nDescription = None\n"

    assert adapter._parse_controller_block(header_only, boot_bdfs=set()) is None


def test_raid_health_ignores_rebuild_rate_knobs() -> None:
    """``Rebuild Rate = 30`` 是调速上限；判成 REBUILDING 会让升级被软阻断。"""
    text = "Controller = 0\nBasics :\n====\nModel = HBA 9500-8i\nPolicies :\n====\nRebuild Rate   0 %  30%\nAuto Rebuild = Off\nController Status = OK\n"

    assert BroadcomRAIDAdapter.map_health(text) is HealthStatus.OPTIMAL


def test_raid_health_still_flags_a_real_degraded_array() -> None:
    assert BroadcomRAIDAdapter.map_health("VD0 State = Degraded\n") is HealthStatus.DEGRADED
    assert BroadcomRAIDAdapter.map_health("VD0 State = Rebuilding\n") is HealthStatus.REBUILDING
