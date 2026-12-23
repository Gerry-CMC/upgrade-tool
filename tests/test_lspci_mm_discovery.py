"""只读发现不该强依赖厂商工具：用 ``lspci -nnDvmm`` 靠 PCI 身份把型号定死（2026-09-29）。

**用户原话**："设备的发现扫描为什么不能依赖于 lspci 相关的命令，查找 vendor id、
device id、subvendor id、subdevice id 去识别设备呢？不能强依赖工具，当设备第一次使用
该工具时，``/tmp/fwmanager/dist/`` 目录肯定是不存在的。"

**改前的真缺陷**：只读探测跑的是 ``lspci -nnD`` —— **不带 ``-v``，打不出子系统**，
手里只有 ``vendor:device``。而 Linkdata ``1ff2:20a2`` 一个 ID 底下挂着
2230-10i / 16e / 16i / 18i / 8e / 8i / 2233-16i 一整族，谁都分不开，
于是只能靠"操作员点名择优"**猜**一个名字（真机 srv-003 上连那张**根本不是 2230-18i**
的卡也被猜成了 2230-18i）。

**改后**（真机实测，172.17.235.30）::

    Slot:    0000:41:00.0   SVendor: 1ff2   SDevice: 20a2   → 与所有声明冲突 → 不猜（None）
    Slot:    0000:81:00.0   SVendor: 1ff2   SDevice: 0a21   → 精确命中 2230-18i
    Slot:    0000:81:00.1   SVendor: 1ff2   SDevice: 0a21   → 精确命中 2230-18i

零厂商工具、零 ``/tmp/fwmanager/dist``，型号由**证据**给出。
（当前固件版本仍然只有厂商 CLI 读得到 —— 那是"刷写"的前置，不是"识别"的前置；
一键升级的 ``①′`` 会自动补铺工具再重扫，见 ``tests/test_tool_priming.py``。）
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.adapters.parsing import parse_lspci_mm, parse_lspci_nn

pytestmark = pytest.mark.failure_scenario

# ---------------------------------------------------------------------- #
# 真机原文（172.17.235.30 / lspci 3.7.0，没有 pci.ids 数据库）
# ---------------------------------------------------------------------- #
_LSPCI_MM_REAL = """\
Slot:\t0000:00:00.0
Class:\tHost bridge [0600]
Vendor:\tAdvanced Micro Devices, Inc. [AMD] [1022]
Device:\tDevice [14a4]
SVendor:\tAdvanced Micro Devices, Inc. [AMD] [1022]
SDevice:\tDevice [14a4]
Rev:\t01
NUMANode:\t0

Slot:\t0000:41:00.0
Class:\tSerial Attached SCSI controller [0107]
Vendor:\tUnknown vendor [1ff2]
Device:\tDevice [20a2]
SVendor:\tUnknown vendor [1ff2]
SDevice:\tDevice [20a2]
Rev:\t10
PhySlot:\t6
NUMANode:\t0
IOMMUGroup:\t27

Slot:\t0000:65:00.0
Class:\tSATA controller [0106]
Vendor:\tAdvanced Micro Devices, Inc. [AMD] [1022]
Device:\tFCH SATA Controller [AHCI mode] [7901]
SVendor:\tAdvanced Micro Devices, Inc. [AMD] [1022]
SDevice:\tFCH SATA Controller [AHCI mode] [7901]
Rev:\t51

Slot:\t0000:81:00.0
Class:\tSerial Attached SCSI controller [0107]
Vendor:\tUnknown vendor [1ff2]
Device:\tDevice [20a2]
SVendor:\tUnknown vendor [1ff2]
SDevice:\tDevice [0a21]
PhySlot:\t20
NUMANode:\t1
IOMMUGroup:\t48

Slot:\t0000:81:00.1
Class:\tSerial Attached SCSI controller [0107]
Vendor:\tUnknown vendor [1ff2]
Device:\tDevice [20a2]
SVendor:\tUnknown vendor [1ff2]
SDevice:\tDevice [0a21]
PhySlot:\t20
NUMANode:\t1
IOMMUGroup:\t48

Slot:\t0000:a1:00.0
Class:\tEthernet controller [0200]
Vendor:\tUnknown vendor [1ff2]
Device:\tDevice [10b1]
SVendor:\tUnknown vendor [1ff2]
SDevice:\tDevice [0c21]
Rev:\t20
"""

#: 同一台机器的老命令输出（``-nnD``）：**没有子系统那两段**。
_LSPCI_NN_REAL = """\
0000:41:00.0 Serial Attached SCSI controller [0107]: Device [1ff2:20a2] (rev 10)
0000:81:00.0 Serial Attached SCSI controller [0107]: Device [1ff2:20a2]
0000:81:00.1 Serial Attached SCSI controller [0107]: Device [1ff2:20a2]
0000:a1:00.0 Ethernet controller [0200]: Device [1ff2:10b1] (rev 20)
0000:a1:00.1 Ethernet controller [0200]: Device [1ff2:10b1] (rev 20)
"""

_LINKDATA_18I = ("1ff2", "20a2", "1ff2", "0a21")
_LINKDATA_OTHER = ("1ff2", "20a2", "1ff2", "20a2")

#: 出厂产品表里与 1ff2:20a2 相关的那一行（2230-18i 声明了子系统）。
_PRODUCTS = """\
version: 1
products:
- model: 2230-18i
  vendor: Linkdata
  device_type: hba
  firmware_dir: hba/Linkdata/2230-18i
  tool: ps3cli
  pci_ids:
  - 1ff2:20a2:1ff2:0a21
- model: 2230-16i
  vendor: Linkdata
  device_type: hba
  firmware_dir: hba/Linkdata/2230-16i
  tool: ps3cli
  pci_ids:
  - 1ff2:20a2:1ff2:0a23
"""


# ====================================================================== #
# 一、解析器：``-nnDvmm`` → 与 parse_lspci_nn 同形状的行（多了子系统）
# ====================================================================== #
def test_parse_lspci_mm_reads_the_subsystem_pair() -> None:
    """``SVendor`` / ``SDevice`` 就是子系统两段 —— 这是"不靠厂商工具也能定型号"的全部依据。"""
    rows = {row["bdf"]: row for row in parse_lspci_mm(_LSPCI_MM_REAL)}

    assert rows["0000:81:00.0"]["subsystem_vendor_id"] == "1ff2"
    assert rows["0000:81:00.0"]["subsystem_device_id"] == "0a21"
    assert rows["0000:41:00.0"]["subsystem_device_id"] == "20a2"


def test_parse_lspci_mm_takes_the_last_bracket_as_the_id() -> None:
    """厂商名自己带方括号（``Advanced Micro Devices, Inc. [AMD] [1022]``）——
    取**最后一个** ``[xxxx]`` 才是 ID，取第一个会拿到 "AMD"。"""
    rows = {row["bdf"]: row for row in parse_lspci_mm(_LSPCI_MM_REAL)}

    amd = rows["0000:65:00.0"]
    assert amd["pci_vendor_id"] == "1022"
    assert amd["pci_device_id"] == "7901"
    assert amd["subsystem_vendor_id"] == "1022"
    assert amd["description"] == "FCH SATA Controller [AHCI mode]"


def test_parse_lspci_mm_extracts_class_code_and_label() -> None:
    rows = {row["bdf"]: row for row in parse_lspci_mm(_LSPCI_MM_REAL)}

    assert rows["0000:81:00.0"]["class_code"] == "0107"
    assert rows["0000:81:00.0"]["device_type"] == "hba"
    assert rows["0000:a1:00.0"]["class_code"] == "0200"
    assert rows["0000:a1:00.0"]["device_type"] == "nic"


def test_parse_lspci_mm_skips_classes_this_tool_does_not_touch() -> None:
    """Host bridge 之类的行不进结果（本工具只处理存储与网卡）。"""
    assert "0000:00:00.0" not in {row["bdf"] for row in parse_lspci_mm(_LSPCI_MM_REAL)}


def test_parse_lspci_mm_does_not_invent_a_card_name() -> None:
    """没有 pci.ids 时 ``Device:`` 打的是占位词 ``Device`` —— 必须落成空串，
    不能当型号写进设备表（用户会看到一台叫 "Device" 的卡）。"""
    rows = {row["bdf"]: row for row in parse_lspci_mm(_LSPCI_MM_REAL)}

    assert rows["0000:81:00.0"]["description"] == ""


def test_parse_lspci_mm_keeps_a_real_card_name_when_pci_ids_exists() -> None:
    """有 pci.ids 的机器上 ``Device:`` 是真卡名 —— 那是"仓库认不出 ID"时的显示兜底。"""
    text = (
        "Slot:\t0000:42:00.0\n"
        "Class:\tRAID bus controller [0104]\n"
        "Vendor:\tBroadcom / LSI [1000]\n"
        "Device:\tMegaRAID 9560-8i 4GB [10e2]\n"
        "SVendor:\tBroadcom / LSI [1000]\n"
        "SDevice:\tMegaRAID 9560-8i 4GB [4010]\n"
    )
    rows = parse_lspci_mm(text)

    assert len(rows) == 1
    assert rows[0]["description"] == "MegaRAID 9560-8i 4GB"
    assert rows[0]["pci_device_id"] == "10e2"
    assert rows[0]["subsystem_device_id"] == "4010"
    assert rows[0]["device_type"] == "raid"


def test_parse_lspci_mm_tolerates_a_missing_subsystem_pair() -> None:
    """某些设备不报子系统 —— 如实留空，不编。"""
    text = (
        "Slot:\t0000:81:00.0\n"
        "Class:\tSerial Attached SCSI controller [0107]\n"
        "Vendor:\tUnknown vendor [1ff2]\n"
        "Device:\tDevice [20a2]\n"
    )
    rows = parse_lspci_mm(text)

    assert len(rows) == 1
    assert rows[0]["subsystem_vendor_id"] == ""
    assert rows[0]["subsystem_device_id"] == ""


def test_parse_lspci_mm_flushes_the_last_block_without_a_trailing_blank_line() -> None:
    text = (
        "Slot:\t0000:81:00.0\nClass:\tSerial Attached SCSI controller [0107]\n"
        "Vendor:\tUnknown vendor [1ff2]\nDevice:\tDevice [20a2]\n"
        "Slot:\t0000:81:00.1\nClass:\tSerial Attached SCSI controller [0107]\n"
        "Vendor:\tUnknown vendor [1ff2]\nDevice:\tDevice [20a2]\n"
    )
    assert [row["bdf"] for row in parse_lspci_mm(text)] == ["0000:81:00.0", "0000:81:00.1"]


def test_parse_lspci_mm_skips_blocks_without_a_slot_or_ids() -> None:
    text = "Class:\tSerial Attached SCSI controller [0107]\nVendor:\tUnknown vendor [1ff2]\n"
    assert parse_lspci_mm(text) == []


def test_both_parsers_return_the_same_field_shape() -> None:
    """两个解析器字段名必须一致 —— 上层 ``_filter_pci_rows`` / ``_lspci_devices``
    不区分是哪一条命令产出的行。"""
    mm_row = parse_lspci_mm(_LSPCI_MM_REAL)[0]
    nn_row = parse_lspci_nn(_LSPCI_NN_REAL)[0]

    assert set(mm_row) == set(nn_row)


def test_old_command_really_cannot_see_the_subsystem() -> None:
    """对照：``-nnD`` 的输出里就是没有子系统 —— 这是当初只能"点名猜"的根因。"""
    rows = parse_lspci_nn(_LSPCI_NN_REAL)

    assert {row["bdf"] for row in rows} >= {"0000:41:00.0", "0000:81:00.0"}
    assert all(row["subsystem_vendor_id"] == "" for row in rows)
    assert all(row["subsystem_device_id"] == "" for row in rows)


# ====================================================================== #
# 二、``PciCatalog.resolve``：报全了子系统却对不上 → 不猜
# ====================================================================== #
@pytest.fixture()
def catalog(tmp_path: Path):
    from firmware_manager.pci_catalog import PciCatalog

    path = tmp_path / "products.yaml"
    path.write_text(_PRODUCTS, encoding="utf-8", newline="")
    return PciCatalog.from_catalog_file(path)


def test_a_device_whose_subsystem_conflicts_is_never_given_a_model(catalog) -> None:
    """**本次修复的主用例**：设备子系统 ``1ff2:20a2``，表里 2230-* 声明的都是 ``1ff2:0a2x``。

    旧实现在这里用 ``candidates[0]`` 兜底 → 命名成 **2230-18i**（Manifest 那条排首位），
    于是一张**根本不是 2230-18i** 的卡顶着 2230-18i 的名字进了设备表与计划。
    """
    match = catalog.resolve(
        _LINKDATA_OTHER[0],
        _LINKDATA_OTHER[1],
        subvendor_id=_LINKDATA_OTHER[2],
        subdevice_id=_LINKDATA_OTHER[3],
        prefer_models=("2230-18i",),
    )

    assert match is None, "报全了子系统却与所有声明冲突 → 必须如实返回 None，不能猜一个型号"


def test_evidence_beats_preference_when_the_subsystem_matches(catalog) -> None:
    """反向对照：子系统对上时按**证据**定名，level 是 subsystem 级、且不标"择优"。"""
    match = catalog.resolve(
        _LINKDATA_18I[0],
        _LINKDATA_18I[1],
        subvendor_id=_LINKDATA_18I[2],
        subdevice_id=_LINKDATA_18I[3],
        prefer_models=("2230-16i",),
    )

    assert match is not None
    assert match.entry.model == "2230-18i", "证据说是 18i，点名 16i 也改不动它"
    assert match.level == "vendor+device+subsystem"
    assert match.preferred is False


def test_no_subsystem_reported_still_degrades_instead_of_failing(catalog) -> None:
    """设备**没报**子系统时仍然退化（信息不足即退化）—— 收紧只针对"报了却对不上"。"""
    match = catalog.resolve("1ff2", "20a2")

    assert match is not None, "老 lspci 拿不到子系统时不能整台机器都认不出来"
    assert match.level == "vendor+device(family)"


# ====================================================================== #
# 三、发现层端到端：真机原文 → Device（零厂商工具）
# ====================================================================== #
def _engine(**kwargs):
    from firmware_manager.config import Settings
    from firmware_manager.constants import DeviceType
    from firmware_manager.core.discovery.engine import DiscoveryEngine
    from firmware_manager.core.models.host import Host

    return DiscoveryEngine(
        host=Host(id="srv-003", address="10.0.0.3", username="root", password="pw"),
        settings=Settings(),
        device_types=(DeviceType.HBA,),
        firmware_root=Path("firmware"),
        **kwargs,
    )


def _devices_from(text: str, parser, **kwargs) -> list:
    from firmware_manager.core.discovery.engine import _filter_pci_rows

    engine = _engine(**kwargs)
    rows = _filter_pci_rows(parser(text), engine.pci_catalog())
    return engine._lspci_devices(rows)


def test_mm_output_identifies_the_cards_by_evidence_not_by_guess() -> None:
    """端到端：``-nnDvmm`` 原文 → 2230-18i 靠子系统命中（**不是**靠点名择优）。"""
    devices = {
        device.pci_address: device for device in _devices_from(_LSPCI_MM_REAL, parse_lspci_mm)
    }

    for bdf in ("0000:81:00.0", "0000:81:00.1"):
        device = devices[bdf]
        assert device.model == "2230-18i"
        assert device.subsystem_vendor_id == "1ff2"
        assert device.subsystem_device_id == "0a21"
        assert device.metadata.get("pci_catalog_level") == "vendor+device+subsystem"
        assert "pci_catalog_preferred" not in device.metadata, "有证据就不该留「猜」的痕迹"
        assert device.adapter == "PciFallback", "只读发现恒 PciFallback —— 永不刷写"


def test_mm_output_refuses_to_name_the_card_that_is_not_ours() -> None:
    """同一台机器上子系统为 ``1ff2:20a2`` 的那张卡：**不给它编型号**。"""
    devices = {
        device.pci_address: device for device in _devices_from(_LSPCI_MM_REAL, parse_lspci_mm)
    }

    assert "0000:41:00.0" in devices
    assert devices["0000:41:00.0"].model is None, (
        "子系统与所有声明冲突 → 不猜；编成 2230-18i 会让用户照着假名去刷"
    )


def test_mm_output_identifies_the_cards_even_without_a_preferred_model() -> None:
    """**不点名也能认出来** —— 这是"识别不依赖操作员选了什么"的直接证据。"""
    devices = {
        device.pci_address: device for device in _devices_from(_LSPCI_MM_REAL, parse_lspci_mm)
    }

    assert devices["0000:81:00.0"].model == "2230-18i"
    assert devices["0000:81:00.1"].model == "2230-18i"


def test_nn_output_is_the_documented_degradation() -> None:
    """对照（老路径）：``-nnD`` 拿不到子系统，**操作员点名 2230-18i** 时三张卡都猜成它 ——
    连那张不是的也猜成它。这正是改前的样子，保留它是为了锁住"为什么必须换命令"。

    走的是 :meth:`PciCatalog.resolve` 的**择优分支**（``prefer_models``）：设备侧没有
    子系统证据、同 ``vendor:device`` 的几张卡在证据上等价，于是让点名的 2230-18i 胜出。
    ``level`` 因此是 ``vendor+device`` 并带 ``pci_catalog_preferred`` 标记 —— 那声"我在猜"
    必须留痕，与**没点名**时按同族退化取 ``candidates[0]`` 的 ``vendor+device(family)``
    区分开（后者选到哪张取决于仓库加载顺序，不是可依赖的结论）。**这条退化路径保留着** ——
    老 lspci 认不出 ``-mm`` 时宁可给个可追溯的猜测，也不能让整台机器变成"认不出任何设备"。
    """
    devices = {
        device.pci_address: device
        for device in _devices_from(_LSPCI_NN_REAL, parse_lspci_nn, preferred_models=("2230-18i",))
    }

    assert devices["0000:81:00.0"].model == "2230-18i"
    assert devices["0000:81:00.0"].metadata.get("pci_catalog_level") == "vendor+device"
    assert devices["0000:81:00.0"].metadata.get("pci_catalog_preferred") == "1", (
        "靠点名而非子系统证据定名 —— 必须留「择优」的痕迹"
    )
    assert devices["0000:81:00.0"].subsystem_device_id is None
    assert devices["0000:41:00.0"].model == "2230-18i", "老路径下连不是它的那张也猜成它"


# ====================================================================== #
# 四、命令与老 lspci 兜底
# ====================================================================== #
def test_the_readonly_probe_asks_for_the_machine_readable_form() -> None:
    """命令必须是 ``-mm``（机器可读 + 详细），且**按 class 族收窄**。

    改回裸 ``-nnD`` 会让子系统再次丢失；去掉 ``-d`` 收窄则把整机设备（桥 / USB /
    显示 / 板载外设）全打进刷写日志 —— 2026-10-14 现场反馈"刷写前校验打印太多"。
    """
    from firmware_manager.core.discovery.engine import (
        _LSPCI_CLASS_SCOPES,
        _LSPCI_COMMAND,
        _LSPCI_FALLBACK_COMMAND,
    )

    assert "-nnDvmm" in _LSPCI_COMMAND, (
        "只读探测必须带 mm（机器可读 + 详细），否则拿不到 SVendor/SDevice"
    )
    for scope in _LSPCI_CLASS_SCOPES:
        assert f"-d '{scope}'" in _LSPCI_COMMAND, f"少了 class 收窄 {scope}"
    assert _LSPCI_COMMAND.count("lspci ") == len(_LSPCI_CLASS_SCOPES), (
        "每个 class 族各问一次，用 && 串起来；lspci 的多个 -d 只有最后一个生效"
    )
    assert _LSPCI_FALLBACK_COMMAND == "lspci -nnD"


def test_the_class_scope_covers_every_class_the_parser_keeps() -> None:
    """收窄范围必须覆盖 ``parse_lspci_mm`` 会保留的**全部** class 族。

    这是"收窄不会漏设备"的唯一依据：只要有一条保留 class 落在范围外，这台机器上那种卡
    就会从只读兜底里**静默消失**。新增设备类型映射时这条用例会先红。
    """
    from firmware_manager.adapters.parsing import _LSPCI_CLASS_TO_TYPE
    from firmware_manager.core.discovery.engine import _LSPCI_CLASS_SCOPES

    prefixes = {scope.rsplit(":", 1)[1][:2] for scope in _LSPCI_CLASS_SCOPES}
    for code in _LSPCI_CLASS_TO_TYPE:
        assert code[:2] in prefixes, f"class {code} 的族不在收窄范围里：{_LSPCI_CLASS_SCOPES}"


def test_probe_falls_back_to_the_old_command_when_mm_is_unsupported(monkeypatch) -> None:
    """老 lspci 不认 ``-mm``（打 usage 到 stdout）→ 退回 ``-nnD``，**不判整次探测失败**。"""
    import firmware_manager.transport.executor as executor_module

    seen: list[str] = []

    class _Result:
        def __init__(self, ok: bool, stdout: str) -> None:
            self.is_success = ok
            self.stdout = stdout
            self.raw = ""

    class _FakeExecutor:
        def __init__(self, *_args, **_kwargs) -> None: ...

        def run(self, command: str, timeout: int = 0):
            seen.append(command)
            if "-mm" in command:
                return _Result(False, "lspci: invalid option -- 'm'\nusage: lspci ...\n")
            return _Result(True, _LSPCI_NN_REAL)

    monkeypatch.setattr(executor_module, "RemoteExecutor", _FakeExecutor)
    engine = _engine(preferred_models=("2230-18i",))
    engine._ensure_ssh = lambda: object()  # type: ignore[method-assign]

    rows, probed = engine._lspci_probe()

    assert probed is True
    assert len(seen) == 2, "第一条 -mm 失败后必须真的再跑一条 -nnD"
    assert {row["bdf"] for row in rows} >= {"0000:81:00.0"}


def test_probe_reports_success_when_the_machine_has_no_supported_devices(monkeypatch) -> None:
    """lspci 跑通了、机器上真没卡 → ``probed=True`` + 空表（"没卡"与"通道不通"要分得开）。"""
    import firmware_manager.transport.executor as executor_module

    class _Result:
        is_success = True
        stdout = "Slot:\t0000:00:00.0\nClass:\tHost bridge [0600]\nVendor:\tAMD [1022]\nDevice:\tX [14a4]\n"
        raw = ""

    class _FakeExecutor:
        def __init__(self, *_args, **_kwargs) -> None: ...

        def run(self, command: str, timeout: int = 0):
            return _Result()

    monkeypatch.setattr(executor_module, "RemoteExecutor", _FakeExecutor)
    engine = _engine()
    engine._ensure_ssh = lambda: object()  # type: ignore[method-assign]

    rows, probed = engine._lspci_probe()

    assert (rows, probed) == ([], True)
