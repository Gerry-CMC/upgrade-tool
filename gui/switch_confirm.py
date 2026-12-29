"""PCIe Switch 刷写的**强制确认**弹窗 + 执行前的通用二次确认。

为什么单独一个文件：

1. ``gui/main.py`` 已顶到行数棘轮（6350 行，见 ``tests/test_module_size_budget.py``），
   弹窗逻辑与主窗口状态无关（只吃计划文档与 Manifest），拆出来既守住棘轮，
   也让无头用例能直接构造 / 驱动对话框；
2. 判定与文案在 Core（``firmware_manager.core.switch_guard``），CLI 用的是**同一套**
   —— 两处口径不可能漂开。

**为什么 Switch 要"强制"**：Switch 固件里带拓扑配置，刷错型号/版本会把 PCIe 拓扑恢复
出厂默认（lane 拆分与端口配置改变），不是刷回旧版本就能立刻救回来的。所以这道门：

* **默认按钮是「取消」**（回车 / Esc 都不会刷写）；
* 「确认继续刷写」**在勾选"我已逐台核对"之前是灰的** —— 不能一个回车连点两下蒙过去；
* 弹窗里逐台列出「主机 · BDF · 编号 · 组件 当前→目标（型号·包 id）」，让人真的能核对；
* 它**在通用「二次确认」之前**，两次确认是刻意叠加：前一次针对 Switch 的不可逆后果，
  后一次是全局的"真实刷写无法中断"。
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QMessageBox,
    QPlainTextEdit,
    QVBoxLayout,
)

from firmware_manager.core.switch_guard import (
    SWITCH_TOPOLOGY_WARNING,
    switch_entry_line,
    switch_upgrade_entries,
)
from gui.theme import set_role, set_variant

__all__ = ["SwitchFlashConfirmDialog", "confirm_real_flash", "confirm_switch_flash"]

#: 勾选框文案：勾了才放行「确认继续刷写」。**不写"我同意"**（那是可以无脑点的），
#: 要写清勾的是"我逐台核对过"。
_ACK_TEXT = (
    "我已逐台核对上面的「型号 / 当前版本 → 目标版本 / 固件包」，并已知晓："
    "刷错固件会把 PCIe 拓扑恢复默认"
)


class SwitchFlashConfirmDialog(QDialog):
    """PCIe Switch 强制确认对话框（逐台核对清单 + 勾选放行 + 默认按钮为取消）。"""

    def __init__(self, parent: Any = None, lines: Sequence[str] = ()) -> None:
        super().__init__(parent)
        self.setWindowTitle("⚠ PCIe Switch 固件升级 —— 强制确认")
        self.setMinimumWidth(860)
        layout = QVBoxLayout(self)

        self.title_label = QLabel(f"本次将刷写 {len(lines)} 台 PCIe Switch")
        set_role(self.title_label, "title")
        self.title_label.setWordWrap(True)
        layout.addWidget(self.title_label)

        self.warning_label = QLabel(SWITCH_TOPOLOGY_WARNING)
        self.warning_label.setWordWrap(True)
        layout.addWidget(self.warning_label)

        self.lines_view = QPlainTextEdit("\n".join(f"· {line}" for line in lines))
        self.lines_view.setReadOnly(True)
        self.lines_view.setMinimumHeight(120)
        layout.addWidget(self.lines_view)

        self.ack_box = QCheckBox(_ACK_TEXT)
        self.ack_box.toggled.connect(self._sync_ok)
        layout.addWidget(self.ack_box)

        self.button_box = QDialogButtonBox(self)
        self.ok_button = self.button_box.addButton(
            "确认继续刷写", QDialogButtonBox.ButtonRole.AcceptRole
        )
        self.cancel_button = self.button_box.addButton(
            "取消", QDialogButtonBox.ButtonRole.RejectRole
        )
        set_variant(self.ok_button, "danger")
        self.ok_button.setEnabled(False)
        self.cancel_button.setDefault(True)
        self.button_box.accepted.connect(self.accept)
        self.button_box.rejected.connect(self.reject)
        layout.addWidget(self.button_box)

    def _sync_ok(self, *_args: object) -> None:
        self.ok_button.setEnabled(self.ack_box.isChecked())


def confirm_switch_flash(parent: Any, document: Any, manifests: Any) -> bool:
    """计划里**有**要刷写的 Switch → 弹强制确认并返回是否放行；**没有** → 直接 ``True``。

    返回 ``False`` 的时候调用方必须直接中止（不许"当作继续"）。
    """
    entries = switch_upgrade_entries(document, manifests)
    if not entries:
        return True
    lines = [switch_entry_line(entry, manifests) for entry in entries]
    dialog = SwitchFlashConfirmDialog(parent, lines)
    return dialog.exec() == QDialog.DialogCode.Accepted


def confirm_real_flash(
    parent: Any,
    document: Any,
    summary: Any,
    risk_note: str = "",
    manifests: Any = (),
) -> bool:
    """真实刷写前的两道门：「PCIe Switch 强制确认」→「通用二次确认」。

    通用那一道的文案与按钮口径**逐字不变**（与拆分前 ``_on_upgrade`` 里的那段一致）：
    默认按钮是「否」，刷写中途不可中断。两道门都要过才返回 ``True``。
    """
    if not confirm_switch_flash(parent, document, manifests):
        return False
    answer = QMessageBox.warning(
        parent,
        "二次确认",
        f"即将真实刷写 {summary.upgrade_planned} 台设备。\n\n"
        f"{risk_note}"
        "刷写进行中无法中断（仅能在设备之间取消）。是否继续？",
        QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
        QMessageBox.StandardButton.No,
    )
    return answer == QMessageBox.StandardButton.Yes
