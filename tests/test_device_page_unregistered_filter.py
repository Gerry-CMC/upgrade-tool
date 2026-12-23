"""**注释掉 products.yaml 里的型号，设备页还留着那张卡** —— 界面噪音 regression。

现场事实（2026-10-15 用户截图）：``config/products.yaml`` 里 IB 那条产品已被 ``#`` 注释掉，
对应的固件 manifest 也删了，可「① 扫描设备」之后 srv-06 的两行 ``I400GS1-1380-A``
照样出现在设备表里，动作永远停在「待生成计划」、目标版本永远是 ``—``。

**这不是 bug，是分层**：发现层问的是硬件（``ibstat`` / ``storcli64`` / ``lspci`` class），
一个字都不读配置表；``products.yaml`` 只管"升不升、升到哪版、用哪个工具"。
所以注释掉型号**不该**让卡消失 —— 让卡消失就等于让"这台机器上有这张卡"这个事实消失，
那是本项目最忌讳的静默漏发现。唯一"注释即消失"的是 SWITCH 族，因为它不参与
``lspci`` class 自动发现，只能靠 ``pci_ids`` 精确命中（对照 ``test_discovery_switch_*``）。

于是本次改的是**展示层**：设备页默认只画"这张表管得着的卡"，未在册的行摘到
:attr:`gui.main.MainWindow._hidden_unregistered_rows` 里留档，并用空表提示 / 日志
说清"不是没扫到，是被藏了"。判据落在 Core 的
:func:`firmware_manager.product_scope.split_unregistered_rows`（GUI 与 CLI 同源），
且**刻意取宽松的那一个**（不传 ``only``，PCI 优先 + 型号串兜底）——
误藏一张能刷的在册卡，比多看一行噪音严重得多。

本文件钉住四件事：
① 判据本身（在册/未在册/表读不到）；② 默认隐藏且留档；
③ 勾选「显示未登记设备」全部回来；④ 空表提示说的是"被藏了"而不是"没有设备"。
"""

from __future__ import annotations

from pathlib import Path

import pytest

from firmware_manager.catalog import load_catalog
from firmware_manager.product_scope import split_unregistered_rows

pytestmark = pytest.mark.failure_scenario

#: 自带夹具表：**只登记两张卡**，IB 那条按现场做法原样注释掉（``#`` 前缀 = 从未在册）。
#:
#: 注释行写在表里有两个用处：① 这份文件就是"注释掉之后"的样子，读它的人一眼看懂场景；
#: ② 顺手钉住"``save_catalog`` 会整体重写、抹掉手工注释行"这个已知边界 ——
#: 所以本文件的断言**不依赖注释还在**，只依赖"表里没有这条产品"。
_PRODUCTS_FIXTURE = """\
version: 1
products:
- model: 2230-16i
  vendor: Linkdata
  device_type: hba
  firmware_dir: hba/Linkdata/2230-16i
  tool: ps3cli
  pci_ids:
  - 1ff2:20a2
- model: 9560-16i
  vendor: broadcom
  device_type: raid
  firmware_dir: raid/broadcom/9560-16i
  tool: storcli64
  pci_ids:
  - 1000:10e2:1000:4000
#- model: 400GS1-1380-A
#  vendor: Sugon
#  display_vendor: ''
#  device_type: ib
#  firmware_dir: ib/Sugon/400GS1-1380-A
#  tool: shcacli
#  pci_ids:
#  - 1cb8:11a2:1cb8:1c11
"""


@pytest.fixture(scope="module")
def products_path(tmp_path_factory: pytest.TempPathFactory) -> Path:
    """夹具表落盘（``newline=""``：Windows 上写出 CRLF 会让逐字比对失真）。"""
    path = tmp_path_factory.mktemp("unregistered") / "products.yaml"
    path.write_text(_PRODUCTS_FIXTURE, encoding="utf-8", newline="")
    return path


def _device_row(**overrides) -> dict:
    """srv-06 上那张 IB 卡（设备自报 ``I400GS1-1380-A``，配置表里没有它）。"""
    row = {
        "host_id": "srv-06",
        "device_id": "d-0000_38_00_0-SER1",
        "pci_address": "0000:38:00.0",
        "device_type": "ib",
        "vendor": "Sugon",
        "model": "I400GS1-1380-A",
        "firmware_version": "2.500.4.83",
        "pci_vendor_id": "1cb8",
        "pci_device_id": "11a2",
        "subsystem_vendor_id": "1cb8",
        "subsystem_device_id": "1c11",
        "planned": False,
    }
    row.update(overrides)
    return row


def _registered_row(**overrides) -> dict:
    """srv-003 上那张在册的 HBA（``1ff2:20a2`` 在夹具表里）。"""
    row = {
        "host_id": "srv-003",
        "device_id": "d-0000_81_00_0",
        "pci_address": "0000:81:00.0",
        "controller_alias": "c0",
        "device_type": "hba",
        "vendor": "Linkdata",
        "model": "2230-16i",
        "firmware_version": "2.10.0.6",
        "pci_vendor_id": "1ff2",
        "pci_device_id": "20a2",
        "subsystem_vendor_id": "",
        "subsystem_device_id": "",
        "planned": False,
    }
    row.update(overrides)
    return row


# ====================================================================== #
# 一、Core 判据：在册 / 未在册 / 表读不到
# ====================================================================== #
def test_commented_out_model_counts_as_unregistered(products_path: Path) -> None:
    """注释掉的那条 → 未在册；表里还在的那条 → 在册。"""
    catalog = load_catalog(products_path)

    registered, unregistered = split_unregistered_rows([_registered_row(), _device_row()], catalog)

    assert [row["model"] for row in registered] == ["2230-16i"]
    assert [row["model"] for row in unregistered] == ["I400GS1-1380-A"]


def test_a_missing_catalog_hides_nothing(products_path: Path) -> None:
    """``catalog is None``（表坏了 / 还没配）时**全部算在册**。

    表读不到不是设备的错。这时把设备页清空，用户只会以为"这台机器没卡"，
    比看见几行噪音严重得多 —— 与发现层的 fail-open 同一条取向。
    """
    rows = [_registered_row(), _device_row()]

    registered, unregistered = split_unregistered_rows(rows, None)

    assert registered == rows
    assert unregistered == []


def test_the_rule_is_deliberately_loose(products_path: Path) -> None:
    """判据**不传 ``only``**：在册但这次没点名的卡绝不该被藏。

    "未登记"与"这次没选它"是两个问题，后者由「第 2 步」的选择集管（:meth:`_filter_devices`）。
    两者混用会导致：选了 9560-16i 之后，2230-16i 从设备页消失 ——
    而它明明是能刷、随时可以被点名的在册卡。
    """
    catalog = load_catalog(products_path)

    registered, unregistered = split_unregistered_rows([_registered_row()], catalog)

    assert len(registered) == 1
    assert unregistered == []


def test_a_registered_card_with_a_drifting_model_string_stays_visible(
    products_path: Path,
) -> None:
    """型号串和表里写法不同、但 PCI 身份在表里 → 仍算在册。

    设备自报常有大小写/前缀漂移（``I400GS1-1380-A`` vs ``400GS1-1380-A``）。
    判据走 :func:`product_of_row`（PCI 优先 + 型号串兜底），拿裸表内 PCI 认领，
    收紧成"型号必须逐字相等"就会误藏能刷的卡。
    """
    catalog = load_catalog(products_path)
    row = _registered_row(model="LINKDATA-2230-16I-RETAIL")  # 表里没有这个写法

    registered, unregistered = split_unregistered_rows([row], catalog)

    assert len(registered) == 1
    assert unregistered == []


# ====================================================================== #
# 二、展示层：设备页默认只画在册的行
# ====================================================================== #
def _window(products_path: Path):
    """起一个只装了配置表的主窗口（不连主机、不读库、不设选择集＝全量视图）。"""
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    window = MainWindow()
    window._catalog = load_catalog(products_path)
    return window


def test_device_page_hides_the_unregistered_card_by_default(products_path: Path) -> None:
    """默认勾选状态（不勾）下：未在册的行不画进表，且**留档**而不是丢掉。"""
    window = _window(products_path)
    assert window.devices_show_unregistered.isChecked() is False

    kept = window._hide_unregistered([_registered_row(), _device_row()])

    assert [row["model"] for row in kept] == ["2230-16i"]
    assert [row["model"] for row in window._hidden_unregistered_rows] == ["I400GS1-1380-A"]

    from gui.presentation import _DEVICE_HEADERS

    window._fill_device_table(kept)
    column = _DEVICE_HEADERS.index("厂商 / 型号")
    texts = {
        window.devices_table.item(r, column).text() for r in range(window.devices_table.rowCount())
    }
    assert window.devices_table.rowCount() == 1
    assert not any("400GS1" in text or "I400GS1" in text for text in texts)


def test_checking_the_box_brings_everything_back(products_path: Path) -> None:
    """勾上「显示未登记设备」：一行都不藏，且留档清空（提示语随之不再出现）。

    排障要的就是这个：BDF、当前版本、导出原始输出都得能在这张卡上拿到 ——
    隐藏是显示偏好，不该把信息销毁。
    """
    window = _window(products_path)
    window.devices_show_unregistered.setChecked(True)

    rows = [_registered_row(), _device_row()]
    kept = window._hide_unregistered(rows)

    assert kept == rows
    assert window._hidden_unregistered_rows == []
    assert window._hidden_unregistered_note() == ""


def test_note_is_silent_when_nothing_was_hidden(products_path: Path) -> None:
    """全都在册时不占界面：提示语返回空串。"""
    window = _window(products_path)

    window._hide_unregistered([_registered_row()])

    assert window._hidden_unregistered_note() == ""


def test_empty_table_says_cards_are_hidden_not_missing(products_path: Path) -> None:
    """表被清空成 0 行时，空表提示必须说"被藏了 N 台"，而不是"没有设备数据"。

    静默少一批卡是本项目最忌讳的事；这句话还得同时给出去哪儿登记（config/products.yaml）。
    """
    window = _window(products_path)

    window._hide_unregistered([_device_row()])
    hint = window._device_empty_hint("")

    assert "另有 1 台设备被默认隐藏" in hint
    assert "1 台未登记" in hint
    assert "显示未登记设备" in hint
    assert "products.yaml" in hint
    # 顺序也钉住：不能拿上一次的扫描失败明细去解释一个"被自己藏起来"的空表。
    assert "还没有设备数据" not in hint


@pytest.mark.parametrize("planned", [False, True])
def test_both_views_apply_the_same_rule(products_path: Path, planned: bool) -> None:
    """扫描视图与计划视图同一口径 —— 勾选框切哪个视图都立刻生效。

    两条重算路径各设了针对另一视图的守卫（有计划时 ``_refresh_device_table_for_selection``
    刻意不动、没计划时 ``_refresh_device_table`` 无行可画），所以开关必须连到分派口
    :meth:`_refresh_device_page`。直接连其中任一条，另一视图要么没反应、要么被清空。
    """
    from types import SimpleNamespace

    window = _window(products_path)
    rows = [
        {
            **_registered_row(),
            "action": "UPGRADE",
            "risk_level": "HIGH",
            "reason": "",
            "current_version": "6.14",
            "target_version": "2.10.0.6",
        },
        {
            **_device_row(),
            "action": "UPGRADE",
            "risk_level": "HIGH",
            "reason": "",
            "current_version": "2.500.4.83",
            "target_version": "",
        },
    ]
    if planned:
        window._plan_document = SimpleNamespace(plans=[])
        window._plan_rows = lambda: [dict(row) for row in rows]
    else:
        window._last_scan_rows = [dict(row) for row in rows]

    window._refresh_device_page()
    assert window.devices_table.rowCount() == 1, "默认只画在册的那张卡"

    window.devices_show_unregistered.setChecked(True)
    window._refresh_device_page()
    assert window.devices_table.rowCount() == 2, "勾上之后两张都要回来"
