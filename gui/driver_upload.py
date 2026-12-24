"""「上传驱动…」对话框 —— 批量把本地 rpm/deb 入库（只选厂商 + 多选包 + 勾支持的产品卡）。

对话框只做三件事：选包（可多选）、确认自动带出的字段（表格里可改）、显示「将写入哪」。
校验 / 建目录 / 写 driver.yaml / 重建 DRIVERS.sha256 / 体检 全在
:func:`firmware_manager.drivers.publish.publish_drivers`。
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from pathlib import Path

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
)

from firmware_manager.drivers.publish import DriverDraft, guess_driver_fields, guess_os_key

#: 「OS 键」候选提示（只在猜不出时给人看，不是白名单）。与 ``osinfo.os_key`` 产出逐字一致。
_COMMON_OS_KEYS: tuple[str, ...] = (
    "el7-x86_64",
    "el8-x86_64",
    "el9-x86_64",
    "ubuntu20.04-x86_64",
    "ubuntu22.04-x86_64",
    "ubuntu24.04-x86_64",
    "debian11-x86_64",
    "debian12-x86_64",
    "kylinv10-x86_64",
    "openeuler22-x86_64",
    "el8-aarch64",
    "ubuntu22.04-aarch64",
)

_TABLE_HEADERS: tuple[str, ...] = ("文件", "OS 键*", "版本*", "架构", "包名")
_COL_FILE, _COL_OS_KEY, _COL_VERSION, _COL_ARCH, _COL_NAME = 0, 1, 2, 3, 4

CardsByVendor = Mapping[str, Sequence[tuple[str, tuple[str, ...]]]]


class DriverUploadDialog(QDialog):
    """「上传驱动包」：厂商 + 内核模块 + 支持的产品卡 + 多选包表格 → 一次入库多个 OS 版本。"""

    def __init__(
        self,
        parent,
        *,
        drivers_root: str,
        vendors: Sequence[str] = (),
        repo_vendors: Sequence[str] = (),
        cards_by_vendor: CardsByVendor | None = None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("上传驱动包")
        self.resize(920, 580)
        self._drivers_root = drivers_root or "drivers"
        self._cards_by_vendor: dict[str, tuple[tuple[str, tuple[str, ...]], ...]] = {
            key: tuple(value) for key, value in (cards_by_vendor or {}).items()
        }

        outer = QVBoxLayout(self)
        hint = QLabel(
            "选好厂商与内核模块名，一次多选几个 .rpm / .deb —— OS 键 / 版本 / 架构按包文件名自动带出"
            "（表格里可改）；勾上支持的产品卡，部署时只在真有这张卡的主机上安装。\n"
            "点「入库」会建目录、写 driver.yaml、重建 DRIVERS.sha256；"
            "同一 厂商 + 模块 + OS 键 + 版本 再传一次 = 覆盖。"
        )
        hint.setWordWrap(True)
        outer.addWidget(hint)

        form = QFormLayout()
        self.vendor_combo = QComboBox()
        self.vendor_combo.setEditable(True)
        self.vendor_combo.addItems(list(dict.fromkeys([*vendors, *repo_vendors])))
        form.addRow("厂商*：", self.vendor_combo)

        self.module_combo = QComboBox()
        self.module_combo.setEditable(True)
        self.module_combo.setToolTip("内核模块名（modinfo 查的那个），如 ps3stor —— 一个批次共用一个模块")
        form.addRow("内核模块*：", self.module_combo)
        outer.addLayout(form)

        outer.addWidget(QLabel("支持的产品卡（可多选；都不勾 = 不限卡）："))
        self._cards_container = QVBoxLayout()
        outer.addLayout(self._cards_container)
        self.pci_ids_edit = QLineEdit()
        self.pci_ids_edit.setPlaceholderText(
            "也可手填 PCI 身份，逗号分隔：1000:10e2, 1000:10e2:1000:4010"
        )
        outer.addWidget(self.pci_ids_edit)

        self.packages_table = QTableWidget(0, len(_TABLE_HEADERS))
        self.packages_table.setHorizontalHeaderLabels(list(_TABLE_HEADERS))
        self.packages_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.packages_table.horizontalHeader().setStretchLastSection(True)
        self.packages_table.setToolTip("OS 键候选：" + " / ".join(_COMMON_OS_KEYS))
        outer.addWidget(self.packages_table, 1)

        pick_row = QHBoxLayout()
        pick_button = QPushButton("选择驱动包…（可多选）")
        pick_button.clicked.connect(self._pick_files)
        pick_row.addWidget(pick_button)
        pick_row.addStretch(1)
        outer.addLayout(pick_row)

        self.preview = QLabel("")
        self.preview.setWordWrap(True)
        outer.addWidget(self.preview)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.ok_button = QPushButton("入库")
        self.ok_button.clicked.connect(self.accept)
        buttons.addWidget(self.ok_button)
        cancel_button = QPushButton("取消")
        cancel_button.clicked.connect(self.reject)
        buttons.addWidget(cancel_button)
        outer.addLayout(buttons)

        self.vendor_combo.currentTextChanged.connect(self._on_vendor_changed)
        self.module_combo.currentTextChanged.connect(self._sync)
        self.pci_ids_edit.textChanged.connect(self._sync)
        self.packages_table.itemChanged.connect(self._sync)
        self._rebuild_cards()
        self._sync()

    # ------------------------------------------------------------------ #
    def _rebuild_cards(self) -> None:
        while self._cards_container.count():
            item = self._cards_container.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        vendor = self.vendor_combo.currentText().strip().lower()
        for model, pci_ids in self._cards_by_vendor.get(vendor, ()):
            label = f"{model}（{', '.join(pci_ids)}）" if pci_ids else model
            box = QCheckBox(label)
            box.setProperty("pci_ids", tuple(pci_ids))
            box.toggled.connect(self._on_card_toggled)
            self._cards_container.addWidget(box)

    def _on_vendor_changed(self, *_args: object) -> None:
        self._rebuild_cards()
        self._sync()

    def _on_card_toggled(self, _checked: bool) -> None:
        keys: list[str] = []
        for index in range(self._cards_container.count()):
            widget = self._cards_container.itemAt(index).widget()
            if isinstance(widget, QCheckBox) and widget.isChecked():
                for key in widget.property("pci_ids") or ():
                    if key not in keys:
                        keys.append(key)
        self.pci_ids_edit.setText(", ".join(keys))

    def _pick_files(self) -> None:
        chosen, _filt = QFileDialog.getOpenFileNames(
            self, "选择驱动包（可多选）", "", "驱动包 (*.rpm *.deb);;所有文件 (*)"
        )
        if not chosen:
            return
        for name in chosen:
            self._add_row(Path(name))
        if not self.module_combo.currentText().strip():
            name_item = self.packages_table.item(0, _COL_NAME)
            if name_item is not None and name_item.text().strip():
                self.module_combo.setCurrentText(name_item.text().strip().replace("-", "_"))
        self._sync()

    def _add_row(self, path: Path) -> None:
        name, version, arch = guess_driver_fields(path.name)
        os_key = guess_os_key(path.name, arch)
        row = self.packages_table.rowCount()
        self.packages_table.insertRow(row)
        cells = (path.name, os_key, version, arch, name)
        for column, text in enumerate(cells):
            self.packages_table.setItem(row, column, QTableWidgetItem(text))
        file_item = self.packages_table.item(row, _COL_FILE)
        if file_item is not None:
            file_item.setData(Qt.ItemDataRole.UserRole, str(path))

    def _cell(self, row: int, column: int) -> str:
        item = self.packages_table.item(row, column)
        return item.text().strip() if item is not None else ""

    def _sync(self, *_args: object) -> None:
        vendor = self.vendor_combo.currentText().strip().lower() or "<厂商>"
        module = self.module_combo.currentText().strip() or "<模块>"
        rows = self.packages_table.rowCount()
        missing = [
            self._cell(row, _COL_FILE)
            for row in range(rows)
            if not self._cell(row, _COL_OS_KEY) or not self._cell(row, _COL_VERSION)
        ]
        text = (
            f"将入库 {rows} 个包到：{self._drivers_root}/{vendor}/{module}/<OS 键>/<版本>/"
            f"（driver.yaml + 包文件），并重建 {self._drivers_root}/DRIVERS.sha256"
        )
        if missing:
            text += f"\n还缺字段（OS 键 / 版本）：{', '.join(missing)}"
        self.preview.setText(text)
        self.ok_button.setEnabled(
            rows > 0 and not missing and bool(self.module_combo.currentText().strip())
        )

    def drafts(self) -> tuple[DriverDraft, ...]:
        """把表格搬成 ``DriverDraft`` 列表（值校验留给 Core，界面不重复判一遍）。"""
        vendor = self.vendor_combo.currentText().strip()
        module = self.module_combo.currentText().strip()
        if not vendor or not module:
            msg = "厂商与内核模块名都必须填"
            raise ValueError(msg)
        pci_ids = tuple(part.strip() for part in self.pci_ids_edit.text().split(",") if part.strip())
        result: list[DriverDraft] = []
        for row in range(self.packages_table.rowCount()):
            file_item = self.packages_table.item(row, _COL_FILE)
            source = file_item.data(Qt.ItemDataRole.UserRole) if file_item is not None else ""
            result.append(
                DriverDraft(
                    vendor=vendor,
                    module=module,
                    version=self._cell(row, _COL_VERSION),
                    os_key=self._cell(row, _COL_OS_KEY),
                    package_file=Path(str(source)),
                    package_name=self._cell(row, _COL_NAME),
                    pci_ids=pci_ids,
                )
            )
        return tuple(result)


__all__ = ["DriverUploadDialog"]
