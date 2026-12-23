"""**扫码结果把选中的型号显示成同芯片的另一个型号** —— 现场 regression。

现场事实（``config/workspace/backup/JOB-20260924T090739…/srv-003/controller.txt``）::

    Product Name    = 2230-18i          ← 实物就是 2230-18i
    Vendor ID       = 0x1ff2
    Device ID       = 0x20a2
    SubVendor ID    = 0x1ff2
    SubDevice ID    = 0x0a21            ← 与 products.yaml 里 2230-18i 的声明一致

故障形态：第 2 步选了 2230-18i，① 扫描后设备页的「厂商 / 型号」却写着 **2230-16i**。

根因（两层，缺一不可）：

1. **目标机上还没有厂商工具**（``ps3cli`` 要先靠「固件及工具传送」送过去），
   于是发现层退到 ``lspci -nnD`` **只读兜底**；而最小化安装的机器没有 ``pci.ids``，
   那一行只打得出 ``Device [1ff2:20a2]`` —— **第三、四段（子系统）根本不存在**。
2. ``PciCatalog.resolve`` 在"设备没报子系统"这一级只认**不带子系统**的声明：
   ``products.yaml`` 里 ``2230-16i`` 写的正是裸 ``1ff2:20a2``（一条兜底声明），
   它把整族卡都认领走；``2230-18i`` 声明了 ``1ff2:20a2:1ff2:0a21``，在这一级
   反而没资格。同一 ``vendor:device`` 的几个型号此时**证据等价**，谁都不是"读出来的"。

修法：把**操作员点名的型号**（第 2 步所选产品的 ``model``）带进发现层，
在"设备读不出子系统"这一级先认它（``PciCatalog.resolve(prefer_models=…)``），
展示层再用产品表口径的名字（``gui.main._filter_devices`` 的 ``matched_label``）。
两条硬边界：

* **择优压不过证据**：设备真报出子系统且与某条声明对上时，以那条为准；
* **确定冲突不给认领**：设备报的子系统与某条声明矛盾（"声明说不是这张卡"），
  点名也不认领 —— 那等于让操作员的选择覆盖硬件事实。

本文件按"证据分级"逐条钉住：没有点名 → 维持兜底行为；点名 → 认点名；
读到子系统 → 证据胜；冲突 → 谁都不认。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.catalog import load_catalog
from firmware_manager.config import Settings
from firmware_manager.constants import Component, DeviceType
from firmware_manager.core.discovery.engine import DiscoveryEngine
from firmware_manager.core.models.host import Host
from firmware_manager.pci_catalog import PciCatalog

pytestmark = pytest.mark.failure_scenario

#: 本文件**自带**的产品表夹具（每次会话写进临时目录）。
#:
#: ⚠️ 以前这里读的是**真实**的 ``config/products.yaml`` —— 而那张表按设计**只由人工编辑**
#: （V1.8：支持哪些型号的唯一权威，GUI 无编辑入口）。后果是：现场一旦按 V1.16 给 2230-*
#: 全族补上子系统（``1ff2:0a21`` 等），"2230-16i 是一条**裸**兜底声明"这个前提就没了，
#: 本文件六条断言集体失效 —— 而它们描述的行为**本身没错**，只是被"读一张会被人改的文件"
#: 绑住了。夹具自带三件事：① 2230-18i（``1ff2:20a2:1ff2:0a21``，且排在族内**首位**，
#: 多选点名时它先胜）② 2230-16i 的**裸兜底声明**（``1ff2:20a2``）③ 2230-10i
#: （``1ff2:0a22``）用来验"冲突即出局"。
_PRODUCTS_FIXTURE = """\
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
  - 1ff2:20a2
- model: 2230-10i
  vendor: Linkdata
  device_type: hba
  firmware_dir: hba/Linkdata/2230-10i
  tool: ps3cli
  pci_ids:
  - 1ff2:20a2:1ff2:0a22
- model: 9560-16i
  vendor: broadcom
  device_type: raid
  firmware_dir: raid/broadcom/9560-16i
  tool: storcli64
  pci_ids:
  - 1000:10e2:1000:4000
- model: 400GS1-1380-A
  vendor: Sugon
  display_vendor: ''
  device_type: ib
  firmware_dir: ib/Sugon/400GS1-1380-A
  tool: shcacli
  pci_ids:
  - 1cb8:11a2:1cb8:1c11
"""


@pytest.fixture(scope="module")
def products_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """夹具表落盘（``newline=""``：Windows 上写出 CRLF 会让逐字比对失真）。"""
    path = tmp_path_factory.mktemp("catalog") / "products.yaml"
    path.write_text(_PRODUCTS_FIXTURE, encoding="utf-8", newline="")
    return path


@pytest.fixture(scope="module")
def shipped_catalog(products_path: Path) -> PciCatalog:
    return PciCatalog.from_catalog_file(products_path)


#: ``lspci -nnD`` 在一台没有 ``pci.ids`` 的机器上给出的那两段（子系统读不到）。
LINKDATA_2230_VENDOR = "1ff2"
LINKDATA_2230_DEVICE = "20a2"


# ====================================================================== #
# 一、证据分级：没有点名时维持兜底行为（这是"修复前"的正对照）
# ====================================================================== #
def test_without_a_selection_the_catch_all_row_still_wins(shipped_catalog: PciCatalog) -> None:
    """不点名时仍是老行为（兜底声明认领）—— 没有这条，下面的"修好了"无从对照。

    这不是"配置写错"：``1ff2:20a2`` 上确实同时有 2230-16i（裸声明）与 2230-18i
    （``1ff2:0a21``），设备侧一个字节的子系统都没报，谁都无法自证。
    """
    match = shipped_catalog.resolve(LINKDATA_2230_VENDOR, LINKDATA_2230_DEVICE)

    assert match is not None
    assert match.entry.model == "2230-16i"
    assert match.level == "vendor+device"
    assert match.preferred is False, "没点名就不该出现「择优」标记"


def test_selected_model_wins_when_the_machine_cannot_report_the_subsystem(
    shipped_catalog: PciCatalog,
) -> None:
    """**本次修复的主用例**：点名 2230-18i → 这张卡就报 2230-18i。

    只改了"谁优先"，没改"证据到哪一级"：``level`` 仍是 ``vendor+device``
    （设备侧确实只有两段），另用 ``preferred=True`` 标出"这是点名结论"。
    """
    match = shipped_catalog.resolve(
        LINKDATA_2230_VENDOR,
        LINKDATA_2230_DEVICE,
        prefer_models=("2230-18i",),
    )

    assert match is not None
    assert match.entry.model == "2230-18i"
    assert match.entry.vendor == "Linkdata"
    assert match.level == "vendor+device"
    assert match.preferred is True


def test_selected_model_wins_when_only_the_subsystem_vendor_is_known(
    shipped_catalog: PciCatalog,
) -> None:
    """设备只报得出子系统厂商（``1ff2``）时同样认点名 —— 那一半也定不到型号。

    2230-16i（裸 ``1ff2:20a2``）与 2230-18i（``1ff2:20a2:1ff2:0a21``）在这一级
    都"相容"（设备没说 ``0a21``，就不能算冲突），所以仍由点名决定；
    ``level`` 如实记成 ``vendor+device+subvendor``（设备确实报了厂商这一段）。
    """
    match = shipped_catalog.resolve(
        LINKDATA_2230_VENDOR,
        LINKDATA_2230_DEVICE,
        subvendor_id="1ff2",
        prefer_models=("2230-18i",),
    )

    assert match is not None
    assert match.entry.model == "2230-18i"
    assert match.level == "vendor+device+subvendor"
    assert match.preferred is True


@pytest.mark.parametrize(
    "prefer",
    [
        ("2230-18i",),  # products.yaml 的 model
        ("2230_18I",),  # 大小写 / 分隔符漂移
        ("linkdata::2230-18i",),  # 产品键（ProductModel.key 的形态）
        ("linkdata::223018i",),  # 归一后的产品键
        ("2230-16i", "2230-18i"),  # 多选：表里靠后的那个也要能被认出来
    ],
)
def test_preferred_model_accepts_product_keys_and_messy_spellings(
    shipped_catalog: PciCatalog, prefer: tuple[str, ...]
) -> None:
    """调用方可能给型号名、产品键或大小写不同的写法 —— 归一后都要能对上。"""
    match = shipped_catalog.resolve(
        LINKDATA_2230_VENDOR, LINKDATA_2230_DEVICE, prefer_models=prefer
    )

    assert match is not None
    assert match.entry.model == "2230-18i"


def test_selection_of_a_model_that_does_not_declare_this_pci_id_changes_nothing(
    shipped_catalog: PciCatalog,
) -> None:
    """点名了一个**与这块卡 PCI 身份无关**的型号 → 不影响结论（回退到兜底行）。"""
    match = shipped_catalog.resolve(
        LINKDATA_2230_VENDOR,
        LINKDATA_2230_DEVICE,
        prefer_models=("9560-16i",),
    )

    assert match is not None
    assert match.entry.model == "2230-16i"
    assert match.preferred is False


# ====================================================================== #
# 二、择优压不过证据：读到子系统时以声明为准
# ====================================================================== #
def test_a_confirmed_subsystem_match_beats_the_preference(shipped_catalog: PciCatalog) -> None:
    """设备报 ``1ff2:0a21``（2230-18i 的声明）→ 就算没点名也判 18i（系统子）。

    反过来也成立：设备报 ``1ff2:0a22`` 是 2230-10i，点名 2230-18i **不能**改判 ——
    否则"我想刷 18i"就能把一张 10i 显示成 18i。
    """
    nailed = shipped_catalog.resolve(
        LINKDATA_2230_VENDOR, LINKDATA_2230_DEVICE, subvendor_id="1ff2", subdevice_id="0a21"
    )
    assert nailed is not None and nailed.entry.model == "2230-18i"
    assert nailed.level == "vendor+device+subsystem"

    from_reports = shipped_catalog.resolve(
        LINKDATA_2230_VENDOR,
        LINKDATA_2230_DEVICE,
        subvendor_id="1ff2",
        subdevice_id="0a22",
        prefer_models=("2230-18i",),
    )
    assert from_reports is not None
    assert from_reports.entry.model == "2230-10i"
    assert from_reports.preferred is False


def test_a_conflicting_candidate_is_never_claimed_by_preference(
    shipped_catalog: PciCatalog,
) -> None:
    """设备报了个谁都没声明的子系统 → 与 2230-18i 的声明冲突，点名也不认领。

    落回兜底行（2230-16i）而不是 2230-18i：此时**明确已知**它不是 18i，
    哪怕操作员点的是 18i 也不能按 18i 报出来。
    """
    match = shipped_catalog.resolve(
        LINKDATA_2230_VENDOR,
        LINKDATA_2230_DEVICE,
        subvendor_id="1ff2",
        subdevice_id="9999",
        prefer_models=("2230-18i",),
    )

    assert match is not None
    assert match.entry.model != "2230-18i"
    assert match.entry.model == "2230-16i"


def test_unknown_vendor_device_still_returns_none(shipped_catalog: PciCatalog) -> None:
    """不猜原则不变：库里没有的 ``vendor:device`` → ``None``（不会因为点名就编出来）。"""
    assert shipped_catalog.resolve("ffff", "ffff", prefer_models=("2230-18i",)) is None


# ====================================================================== #
# 三、发现层：lspci 只读兜底的定名（真机路径）
# ====================================================================== #
def _engine(products_path: Path, **kwargs) -> DiscoveryEngine:
    return DiscoveryEngine(
        host=Host(id="srv-003", address="10.0.0.3", username="root", password="pw"),
        settings=Settings(),
        device_types=(DeviceType.HBA,),
        # 显式喂夹具目录：**不读** ``firmware/`` 旁边那张会被人工编辑的 products.yaml，
        # 否则本文件又会随别人的配置改动而红。
        pci_catalog=PciCatalog.from_catalog_file(products_path),
        **kwargs,
    )


#: 目标机没有 pci.ids 时 ``lspci -nnD`` 的一行：``description`` 为空（"Device" 是占位词），
#: 子系统两段取不到 —— 与我们手里那份现场备份的实际情况一致。
_LSPCI_ROW = {
    "bdf": "0000:81:00.0",
    "device_type": "hba",
    "pci_vendor_id": LINKDATA_2230_VENDOR,
    "pci_device_id": LINKDATA_2230_DEVICE,
    "subsystem_vendor_id": "",
    "subsystem_device_id": "",
    "description": "",
    "class_code": "0107",
    "class_label": "Serial Attached SCSI (SAS)",
}


def test_lspci_only_naming_uses_the_selected_model(products_path: Path) -> None:
    """**端到端**：选了 2230-18i → 只读兜底把这张卡定名成 2230-18i。

    这是用户看到的那一列（「厂商 / 型号」）的来源，也是入库快照的来源。
    """
    devices = _engine(products_path, preferred_models=("2230-18i",))._lspci_devices(
        [dict(_LSPCI_ROW)]
    )

    assert len(devices) == 1
    device = devices[0]
    assert device.model == "2230-18i"
    assert device.vendor == "Linkdata"
    assert device.device_type is DeviceType.HBA
    assert device.pci_address == "0000:81:00.0"
    assert device.subsystem_vendor_id is None, "lspci 读不到子系统，不得编一个出来"
    # 留痕：这是"点名择优"结论，不是读出来的子系统。
    assert device.metadata.get("pci_catalog_preferred") == "1"
    assert device.metadata.get("pci_catalog_level") == "vendor+device"
    assert device.adapter == "PciFallback"


def test_lspci_only_naming_without_a_selection_keeps_the_documented_fallback(
    products_path: Path,
) -> None:
    """没选型号（全量搜索）时行为不变：仍由表内那条兜底声明认领（2230-16i）。

    未点名时手上只有这四段数字 —— 这里给出的是"兜底声明给出的名字"，
    不是"读出来的型号"，所以**不写** ``pci_catalog_preferred`` 标记。
    """
    devices = _engine(products_path)._lspci_devices([dict(_LSPCI_ROW)])

    assert len(devices) == 1
    assert devices[0].model == "2230-16i"
    assert "pci_catalog_preferred" not in devices[0].metadata


def test_lspci_only_naming_ignores_a_type_outside_the_scan_scope(products_path: Path) -> None:
    """收窄仍生效：只扫 HBA 时，一个 NIC 行不会被塞进结果（点名也不能越权）。"""
    row = dict(_LSPCI_ROW, device_type="nic", pci_vendor_id="1ff2", pci_device_id="10b1")

    assert _engine(products_path, preferred_models=("1260-2A",))._lspci_devices([row]) == []


# ====================================================================== #
# 四、展示层：设备页「厂商 / 型号」列用产品表口径的名字
# ====================================================================== #
def _device_row(**overrides) -> dict:
    """srv-003 库里那条错行的原样字段（引擎兜底给了 2230-16i，子系统读不到）。"""
    row = {
        "host_id": "srv-003",
        "device_id": "d-0000_81_00_0",
        "pci_address": "0000:81:00.0",
        "device_type": "hba",
        "vendor": "Linkdata",
        "model": "2230-16i",
        "firmware_version": "",
        "pci_vendor_id": LINKDATA_2230_VENDOR,
        "pci_device_id": LINKDATA_2230_DEVICE,
        "subsystem_vendor_id": "",
        "subsystem_device_id": "",
        "planned": False,
    }
    row.update(overrides)
    return row


def _window_with_selection(products_path: Path, *keys: str):
    """起一个只装了产品表与选择集的主窗口（不连主机、不读库）—— 直接对纯函数取行。"""
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    window = MainWindow()
    catalog = load_catalog(products_path)
    window._catalog = catalog
    window.products_combo.set_items([(item.key, item.label) for item in catalog])
    window.products_combo.set_selected([catalog.get(key).key for key in keys])
    return window


def test_device_page_shows_the_selected_product_name(products_path: Path) -> None:
    """扫描行的「厂商 / 型号」列不能停在引擎那条兜底命名上。

    设备自报 ``2230-16i``（lspci 只读兜底的结论）、操作员点名 2230-18i、
    PCI 身份与所选产品相容 → 页面上写 **Linkdata 2230-18i**，
    并且 tooltip 里说明"设备自报的是什么"（可追溯，不盖掉原始信息）。
    """
    window = _window_with_selection(products_path, "linkdata::223018i")
    rows = window._filter_devices([_device_row()])

    assert len(rows) == 1, "PCI 身份与所选产品相容，这行必须留在表里"
    assert rows[0]["model"] == "2230-16i", "设备自报值不能被改写（排障要看原始信息）"
    assert rows[0]["matched_label"] == "Linkdata 2230-18i"

    from gui.presentation import _DEVICE_HEADERS

    window._fill_device_table(rows)
    cell = window.devices_table.item(0, _DEVICE_HEADERS.index("厂商 / 型号"))
    assert cell.text() == "Linkdata 2230-18i"
    assert "2230-16i" in cell.toolTip(), "被覆盖掉的设备自报值要能在 tooltip 里查到"


def test_device_page_keeps_the_reported_name_without_a_selection(products_path: Path) -> None:
    """没点产品（全量搜索）时不改写显示：仍是设备自报的 ``Linkdata 2230-16i``。"""
    window = _window_with_selection(products_path)
    rows = window._filter_devices([_device_row()])

    assert len(rows) == 1
    assert "matched_label" not in rows[0]


def test_plan_page_hides_vendor_for_pci_matched_ib_card(products_path: Path) -> None:
    """计划页与扫描页同一脱敏口径：IB 命中产品且配了 ``display_vendor=''`` → 厂商名被洗掉。

    回归：计划页不走 ``_filter_devices``，若 ``_plan_rows`` 不补 ``matched_label``，被引擎
    ``_enrich_pci_identity`` 回填的真实厂商名（Sugon）会直接漏进「厂商 / 型号」列。
    """
    from types import SimpleNamespace

    window = _window_with_selection(products_path)  # 不点名，走全表 PCI 脱敏
    # 版本按 ``components`` 逐条读（组件化 2026-10-15）：单值的
    # ``entry.current_version`` 在多组件下会抛，计划行的映射已不再消费它。
    entry = SimpleNamespace(
        host_id="srv-06",
        device_id="d-0000_38_00_0-SER1",
        pci_address="0000:38:00.0",
        controller_alias="shca0",
        components=(
            SimpleNamespace(
                component=Component.FIRMWARE,
                current_version="2.500.4.83",
                target_version="2.500.4.84",
            ),
        ),
        action=SimpleNamespace(value="UPGRADE"),
        risk_level=SimpleNamespace(value="HIGH"),
        reason=None,
    )
    window._plan_document = SimpleNamespace(plans=[entry])
    window._device_snapshot = lambda: {
        ("srv-06", "d-0000_38_00_0-SER1"): {
            "device_type": "ib",
            "vendor": "Sugon",
            "model": "I400GS1-1380-A",
            "pci_vendor_id": "1cb8",
            "pci_device_id": "11a2",
            "subsystem_vendor_id": "1cb8",
            "subsystem_device_id": "1c11",
        }
    }

    rows = window._plan_rows()
    assert rows[0]["matched_label"] == "400GS1-1380-A"  # 厂商隐藏、型号取产品表口径
    assert "Sugon" not in rows[0]["matched_label"]

    from gui.presentation import _DEVICE_HEADERS

    window._fill_device_table(rows)
    cell = window.devices_table.item(0, _DEVICE_HEADERS.index("厂商 / 型号"))
    assert cell.text() == "400GS1-1380-A"
    assert "Sugon" not in cell.text()


def test_device_page_drops_a_card_whose_subsystem_contradicts_the_selection(
    products_path: Path,
) -> None:
    """选了 2230-18i 而现场报 ``1ff2:0a22``（10i）→ **不认领**，该行从表里消失。

    宁可让用户看见"这台没扫到我要的卡"，也不静默把它标成 2230-18i。
    """
    window = _window_with_selection(products_path, "linkdata::223018i")
    rows = window._filter_devices(
        [
            _device_row(
                model="2230-10i",
                subsystem_vendor_id="1ff2",
                subsystem_device_id="0a22",
            )
        ]
    )

    assert rows == []
