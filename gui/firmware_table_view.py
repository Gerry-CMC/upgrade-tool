"""第 2 步固件表的**控件构造**：版本下拉、生效方式格。

与 :mod:`gui.firmware_table_state`（纯数据判断）分工：那边不碰 Qt，这边只造控件、
不持有状态 —— 所需的一切（是否启用、候选版本、已选版本字典、回调）都由调用方传入。

**为什么不放进 ``RefreshMixin``**：``gui/refresh.py`` 已到行数预算上限，而结构棘轮
（``tests/test_module_size_budget.py``）只许缩不许长；``docs/复杂度欠账.md`` 又明确禁止
再加第四个 Mixin。把"造控件"这段无状态逻辑挪出来，两边都不违反。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

__all__ = ["activation_item", "version_combo"]

try:
    from PySide6.QtCore import Qt
    from PySide6.QtWidgets import QComboBox, QTableWidgetItem
except ImportError as exc:  # pragma: no cover - 环境不完整路径
    import sys

    from firmware_manager.deps import reinstall_hint

    sys.stderr.write(
        "运行环境不完整：缺少图形界面组件 PySide6。\n" + reinstall_hint(("PySide6",)) + "\n"
        f"原始错误：{exc}\n"
    )
    raise SystemExit(2) from exc


def version_combo(
    product: Any,
    component: Any,
    *,
    enabled: bool,
    versions: tuple[str, ...],
    store: dict[str, str],
    root: Path | None,
    on_picked: Callable[[str], None],
) -> QComboBox:
    """某一组件的「目标版本」下拉；不属于当前组件时**禁用并写明原因**。

    列始终存在，不适用时灰显 + 占位符：消失的列会让人以为"这里本来就不能选"。

    ``store`` 是"该组件的已选版本"字典，本函数会**就地回写**它（选中项可能因为
    版本已从仓库消失而退回到最新一版）—— 这是原有行为，表格与生成计划都读它。
    ``on_picked`` 在用户改选时被调用（参数是新的版本文本）。
    """
    from firmware_manager.constants import COMPONENT_LABELS

    label = COMPONENT_LABELS[component]
    combo = QComboBox()
    if not enabled:
        combo.addItem(f"（本次不刷{label}）")
        combo.setEnabled(False)
        combo.setToolTip(
            f"当前「升级组件」不包含{label}。要刷它，请把第 2 步最上面的"
            f"「升级组件」改成单选「{label}」，或改成两项同升。"
        )
        return combo
    if versions:
        combo.addItems(list(versions))
        chosen = store.get(product.key)
        if chosen not in versions:
            chosen = versions[0]
        combo.setCurrentText(chosen)
        store[product.key] = chosen
        combo.setToolTip(
            f"要刷成哪一版{label}（该产品目录下已入库的 {len(versions)} 个版本，最新的在最上面）"
        )
    else:
        store.pop(product.key, None)
        combo.addItem(f"（没有已入库的{label}包）")
        combo.setEnabled(False)
        combo.setToolTip(
            f"该产品目录下找不到声明为「{label}」组件的固件包。\n"
            f"目录：{root / product.firmware_dir_display if root else product.firmware_dir_display}\n"
            f"下一步：点下面的「上传固件」上传{label}包 —— 对话框里把「升级组件」"
            f"也选成「{label}」；或用「查看产品型号与固件」→"
            "「检查固件仓库」确认该目录里的 manifest.yaml 声明的是哪个组件。"
        )
    combo.currentTextChanged.connect(lambda text: on_picked(text))
    return combo


def activation_item(
    activation: Any, *, ac_power_off_timeout: int, reboot_timeout: int
) -> QTableWidgetItem:
    """「生效方式」格（只读）。断电冷启动标红：它决定刷完还要不要再来一趟。

    格内是短标签，tooltip 开头补上**完整文案**（括号里那句"普通重启不生效"
    从格内移到这里）再接原有操作提示 —— 缩短不能以丢信息为代价。
    """
    from firmware_manager.constants import Activation
    from firmware_manager.core.activation import (
        ac_power_off_notice,
        activation_label,
        needs_ac_power_cycle,
        needs_cold_boot,
        power_cycle_notice,
    )

    from .firmware_table_state import activation_cell_text

    item = QTableWidgetItem(activation_cell_text(activation))
    full = activation_label(activation)
    if needs_cold_boot(activation):
        item.setForeground(Qt.GlobalColor.red)
        notice = (
            ac_power_off_notice(
                ac_power_off_timeout=ac_power_off_timeout,
                reboot_timeout=reboot_timeout,
            )
            if needs_ac_power_cycle(activation)
            else power_cycle_notice()
        )
        item.setToolTip(f"{full}\n\n{notice}")
    elif activation is None:
        item.setToolTip(
            "读不到这个版本对应的 manifest，无法判断生效方式 —— "
            "固件仓库索引可能没刷新（第 2 步的「查看产品型号与固件」里可检查）"
        )
    elif activation is Activation.HOT_APPLY:
        item.setToolTip(f"{full}\n这一行的「机器是否重启」选「否」即可")
    else:
        item.setToolTip(f"{full}\n这一行请选「是」")
    return item


def set_activation_cell(
    table: Any,
    row: int,
    column: int,
    *,
    picked: Sequence[tuple[Any, str]],
    activation_of: Callable[[Any, str], Any],
    activation_item_factory: Callable[[Any], QTableWidgetItem],
) -> None:
    """写「生效方式」格：单组件 → 只读 item；同升 → 两个只读标签**并排**。

    并排而不是上下：这一格要回答的正是"两个组件各自要不要重启"，并排一眼能对上
    哪一个组件；上下两行会把行高撑开，表格只剩几行。

    ``picked`` 是 ``((组件, 版本), …)``；``activation_of(组件, 版本)`` 返回该组合的
    生效方式；``activation_item_factory(生效方式)`` 造出只读单元格。
    """
    from PySide6.QtWidgets import QHBoxLayout, QLabel, QWidget

    table.removeCellWidget(row, column)
    if len(picked) <= 1:
        activation = activation_of(*picked[0]) if picked else None
        table.setItem(row, column, activation_item_factory(activation))
        return

    from firmware_manager.constants import COMPONENT_LABELS
    from firmware_manager.core.activation import needs_cold_boot

    box = QWidget()
    line = QHBoxLayout(box)
    line.setContentsMargins(0, 0, 8, 0)
    line.setSpacing(12)
    notes: list[str] = []
    for component, version in picked:
        activation = activation_of(component, version)
        item = activation_item_factory(activation)
        label = QLabel(f"{COMPONENT_LABELS[component]}：{item.text()}")
        label.setToolTip(item.toolTip())
        if needs_cold_boot(activation):
            label.setStyleSheet("color: #c62828")
        line.addWidget(label)
        if item.toolTip():
            notes.append(f"{COMPONENT_LABELS[component]}：{item.toolTip()}")
    box.setToolTip("\n\n".join(notes))
    table.setCellWidget(row, column, box)
