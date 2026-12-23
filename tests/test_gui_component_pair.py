"""第 2 步「升级组件」三选一与同升的**界面契约**（T8，2026-10-16）。

组件化升级在界面上最容易出的两种错，本文件各钉一条：

* **列会漂**：版本列从"一列"变成"每组件一列"，写死列号的地方必须改成按表头名取；
* **静默错位**："看着是 CPLD、实际刷固件"。故组件一变就**作废**已生成的计划，
  并且不适用的列**灰显 + 写明原因**，而不是悄悄消失。

这五条对应计划里 T8 的体验验收标准；真实 CPLD 包不存在，故这里只用界面状态与
内置固件仓库的现状断言，不假设某个组件一定有包。
"""

from __future__ import annotations

from pathlib import Path

import pytest

pytestmark = pytest.mark.failure_scenario


@pytest.fixture(autouse=True)
def _gui_points_at_seeded_repo(firmware_repo_with_version: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """让本文件所有 ``MainWindow()`` 都指向自带固件的临时仓库。

    本文件的契约依赖"表格里至少有一行带已入库版本的产品"（见模块 docstring）。
    仓库里的真实 ``firmware/**/manifest.yaml`` 可能被清理，故改用测试自足的仓库，
    而不是把断言绑在仓库当前有没有示例固件上。
    """
    monkeypatch.setattr("gui.build._DEFAULT_FIRMWARE", str(firmware_repo_with_version))


def _window():
    pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")
    from PySide6.QtWidgets import QApplication

    from gui.main import MainWindow

    QApplication.instance() or QApplication([])
    w = MainWindow()
    w._warn = lambda _message: None
    return w


def _column_of(w, header: str) -> int:
    headers = [
        w.firmware_table.horizontalHeaderItem(c).text()
        for c in range(w.firmware_table.columnCount())
    ]
    return headers.index(header)


def _seed_row(w) -> str:
    """选一个有已入库固件的产品，让表格出现一行；返回它的产品键。"""
    from firmware_manager.catalog import versions_of

    root = Path(w.firmware_edit.text())
    key = next(
        k
        for k, _label in w.products_combo.items()
        if w._catalog is not None
        and w._catalog.get(k) is not None
        and versions_of(root, w._catalog.get(k))
    )
    w.products_combo.set_selected([key])
    return key


def _pick(w, value: str) -> None:
    from PySide6.QtWidgets import QApplication

    index = w.component_combo.findData(value)
    assert index >= 0, f"「升级组件」下拉里没有 {value}"
    w.component_combo.setCurrentIndex(index)
    for _ in range(3):
        QApplication.processEvents()


# ---------------------------------------------------------------------- #
# ① 三个选择：固件 / CPLD / 同升
# ---------------------------------------------------------------------- #
def test_component_dropdown_offers_single_and_pair() -> None:
    w = _window()

    labels = [w.component_combo.itemText(i) for i in range(w.component_combo.count())]

    assert labels == ["固件", "CPLD", "CPLD + 固件（同升）"], labels
    assert w.component_combo.currentData() == "firmware", "缺省仍是固件（既有行为）"


# ---------------------------------------------------------------------- #
# ② 不适用的版本列：灰显 + 明确占位符（而不是消失）
# ---------------------------------------------------------------------- #
def test_the_version_column_of_an_unselected_component_is_disabled_with_a_reason() -> None:
    w = _window()
    _seed_row(w)
    cpld_col = _column_of(w, "CPLD 目标版本")
    fw_col = _column_of(w, "目标版本")

    # 缺省固件：CPLD 列在，但不可编辑且写明原因（列消失会让人以为"本来就不能选"）
    cpld = w.firmware_table.cellWidget(0, cpld_col)
    assert cpld is not None, "CPLD 版本列必须始终存在"
    assert not cpld.isEnabled()
    assert cpld.currentText().startswith("（本次不刷"), cpld.currentText()
    assert "CPLD" in cpld.toolTip()

    # 切到同升：两列都不再是"本次不刷"占位 —— 要么列出可选项，要么写明没包
    _pick(w, "both")
    for column in (fw_col, cpld_col):
        combo = w.firmware_table.cellWidget(0, column)
        assert not combo.currentText().startswith("（本次不刷"), combo.currentText()

    # 切到 CPLD：固件列反过来灰显
    _pick(w, "cpld")
    fw = w.firmware_table.cellWidget(0, fw_col)
    assert not fw.isEnabled()
    assert fw.currentText().startswith("（本次不刷"), fw.currentText()


# ---------------------------------------------------------------------- #
# ③ 生效方式：同升时两个并排（顺序 CPLD → 固件）
# ---------------------------------------------------------------------- #
def test_a_pair_shows_both_activations_side_by_side() -> None:
    from PySide6.QtWidgets import QLabel

    from firmware_manager.constants import Activation

    w = _window()
    key = _seed_row(w)
    w._selected_component = "both"
    w._selected_versions[key] = "1.0.0"
    w._selected_versions_cpld[key] = "2.0.0"
    # 真实仓库里没有 CPLD 包，故这里给出发方式（这一格只回答"普通重启够不够"）
    w._activation_of = lambda _product, version, component=None: (
        Activation.POWER_CYCLE_REQUIRED if version == "2.0.0" else Activation.HOT_APPLY
    )

    w._set_activation_cell(w.firmware_table, 0, w._catalog.get(key))

    cell = w.firmware_table.cellWidget(0, w._COL_ACTIVATION)
    assert cell is not None, "同升必须并排显示两个组件的生效方式"
    texts = [label.text() for label in cell.findChildren(QLabel)]
    assert len(texts) == 2, texts
    # CPLD 要断电冷启动 → 带 ⚠；固件刷完即生效 → 不带
    assert texts[0].startswith("CPLD：⚠"), texts
    assert texts[1].startswith("固件：") and "⚠" not in texts[1], texts


# ---------------------------------------------------------------------- #
# ③b 同升那一格用**短**文案：长标签把单元格撑爆（2026-10-19 现场），
#     完整说明只能活在 tooltip 里，缩短不以丢信息为代价。
# ---------------------------------------------------------------------- #
def test_the_pair_cell_shows_short_labels_with_the_full_wording_in_tooltips() -> None:
    from PySide6.QtWidgets import QLabel

    from firmware_manager.constants import Activation

    w = _window()
    key = _seed_row(w)
    w._selected_component = "both"
    w._selected_versions[key] = "1.0.0"
    w._selected_versions_cpld[key] = "2.0.0"
    w._activation_of = lambda _product, version, component=None: (
        Activation.POWER_CYCLE_REQUIRED if version == "2.0.0" else Activation.HOT_APPLY
    )

    w._set_activation_cell(w.firmware_table, 0, w._catalog.get(key))

    cell = w.firmware_table.cellWidget(0, w._COL_ACTIVATION)
    labels = cell.findChildren(QLabel)
    texts = [label.text() for label in labels]
    # 格内不带括号补充语（"（普通重启不生效）"/"（无需重启）"）—— 那正是撑爆宽度的一句
    assert all("（" not in text for text in texts), texts
    # 而完整文案在 tooltip 里一字不少（悬停能看到"普通重启不生效"）
    assert "普通重启不生效" in labels[0].toolTip(), labels[0].toolTip()
    assert "刷完即生效（无需重启）" in labels[1].toolTip(), labels[1].toolTip()


# ---------------------------------------------------------------------- #
# ④ 门禁：缺哪个组件的版本就点名哪一个（含目录与下一步）
# ---------------------------------------------------------------------- #
def test_the_gate_names_the_missing_component_and_the_directory() -> None:
    w = _window()
    key = _seed_row(w)
    warns: list[str] = []
    w._warn = lambda message: warns.append(str(message))
    w._selected_component = "both"
    w._selected_versions[key] = "1.0.0"  # 固件有
    w._selected_versions_cpld.pop(key, None)  # CPLD 没选

    assert w._require_component_versions() is False
    assert warns, "缺选必须给提示，不能静默返回"
    assert "CPLD" in warns[-1] and "manifest.yaml" in warns[-1], warns[-1]


# ---------------------------------------------------------------------- #
# ⑤ 组件切换：作废旧计划 + 日志留痕（"选了 CPLD 却跑了固件"不可能）
# ---------------------------------------------------------------------- #
def test_switching_component_invalidates_the_plan_and_logs_the_choice() -> None:
    w = _window()
    logs: list[str] = []
    w._log = lambda message: logs.append(str(message))
    w._plan_document = object()
    w._plan_path = "plan.yaml"

    _pick(w, "cpld")

    assert w._plan_document is None and w._plan_path is None, "旧组件生成的计划必须作废"
    assert any("本次升级组件" in line for line in logs), logs
    assert any("作废" in line for line in logs), logs
