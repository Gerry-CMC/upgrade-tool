"""「上传驱动…」对话框 —— 把本地 rpm/deb 入库到驱动仓库（与「导入固件镜像」同心智）。

对话框只做三件事：选包、填字段、显示「将写入哪」。校验 / 建目录 / 写 driver.yaml /
重建 DRIVERS.sha256 / 体检 全在 :func:`firmware_manager.drivers.publish.publish_driver`。
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path

from PySide6.QtWidgets import (
    QComboBox,
    QDialog,
    QFileDialog,
    QFormLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QPushButton,
    QVBoxLayout,
)

from firmware_manager.drivers.publish import DriverDraft, guess_driver_fields

#: 「OS 键」下拉的候选（可编辑，用户可以自己敲）。只是常见值，不是白名单。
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
    "openeuler22.03-x86_64",
    "el8-aarch64",
    "ubuntu22.04-aarch64",
)


class DriverUploadDialog(QDialog):
    """「上传驱动…」表单：选包 → 填厂商 / OS 键 / 版本 / 内核模块 → 入库。"""

    def __init__(
        self,
        parent,
        *,
        drivers_root: str,
        vendors: Sequence[str] = (),
        repo_vendors: Sequence[str] = (),
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("上传驱动包")
        self.resize(760, 460)
        self._drivers_root = drivers_root or "drivers"
        self._picked: Path | None = None

        outer = QVBoxLayout(self)
        hint = QLabel(
            "选一个 .rpm / .deb 驱动包，填好厂商 / OS 键 / 版本 / 内核模块名 —— "
            "点「入库」会自动建目录、写 driver.yaml、重建 DRIVERS.sha256。\n"
            "同一个 厂商 + OS 键 + 版本 再传一次 = 覆盖（旧包文件随之删掉）。"
        )
        hint.setWordWrap(True)
        outer.addWidget(hint)

        form = QFormLayout()
        self.package_edit = QLineEdit()
        self.package_edit.setReadOnly(True)
        self.package_edit.setPlaceholderText("（还没选）点右侧「选择文件…」挑一个 .rpm / .deb")
        pick_button = QPushButton("选择文件…")
        pick_button.clicked.connect(self._pick_file)
        package_row = QHBoxLayout()
        package_row.addWidget(self.package_edit, 1)
        package_row.addWidget(pick_button)
        form.addRow("驱动包文件*：", package_row)

        self.vendor_combo = QComboBox()
        self.vendor_combo.setEditable(True)
        self.vendor_combo.addItems(list(dict.fromkeys([*vendors, *repo_vendors])))
        form.addRow("厂商*：", self.vendor_combo)

        self.os_key_combo = QComboBox()
        self.os_key_combo.setEditable(True)
        self.os_key_combo.addItems(list(_COMMON_OS_KEYS))
        self.os_key_combo.setCurrentText("el8-x86_64")
        form.addRow("OS 键*：", self.os_key_combo)

        self.version_edit = QLineEdit()
        self.version_edit.setPlaceholderText("如 1.2.3（选包后自动带出，可改）")
        form.addRow("驱动版本*：", self.version_edit)

        self.module_edit = QLineEdit()
        self.module_edit.setPlaceholderText("内核模块名（modinfo 查的那个），如 ps3stor")
        form.addRow("内核模块*：", self.module_edit)

        self.name_edit = QLineEdit()
        self.name_edit.setPlaceholderText("留空 = 按包文件名推导")
        form.addRow("包名：", self.name_edit)
        outer.addLayout(form)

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

        for combo in (self.vendor_combo, self.os_key_combo):
            combo.currentTextChanged.connect(self._sync)
        for edit in (self.version_edit, self.module_edit, self.name_edit):
            edit.textChanged.connect(self._sync)
        self._sync()

    # ------------------------------------------------------------------ #
    def _pick_file(self) -> None:
        chosen, _filt = QFileDialog.getOpenFileName(
            self, "选择驱动包", "", "驱动包 (*.rpm *.deb);;所有文件 (*)"
        )
        if not chosen:
            return
        self._picked = Path(chosen)
        self.package_edit.setText(str(self._picked))
        name, version, arch = guess_driver_fields(self._picked.name)
        if name and not self.name_edit.text().strip():
            self.name_edit.setText(name)
        if name and not self.module_edit.text().strip():
            self.module_edit.setText(name.replace("-", "_"))
        if version and not self.version_edit.text().strip():
            self.version_edit.setText(version)
        if arch:
            head = self.os_key_combo.currentText().strip().rsplit("-", 1)[0] or "el8"
            self.os_key_combo.setCurrentText(f"{head}-{arch}")
        self._sync()

    def _sync(self, *_args: object) -> None:
        vendor = self.vendor_combo.currentText().strip().lower() or "<厂商>"
        module = self.module_edit.text().strip().lower() or "<模块>"
        os_key = self.os_key_combo.currentText().strip().lower() or "<os_key>"
        version = self.version_edit.text().strip() or "<版本>"
        package_name = self._picked.name if self._picked else "<包文件>"
        self.preview.setText(
            f"将写入：{self._drivers_root}/{vendor}/{module}/{os_key}/{version}/"
            f"（driver.yaml + {package_name}），并重建 {self._drivers_root}/DRIVERS.sha256"
        )
        self.ok_button.setEnabled(self._picked is not None)

    def draft(self) -> DriverDraft:
        """把表单搬成 :class:`DriverDraft`（值校验留给 Core，界面不重复判一遍）。"""
        if self._picked is None:
            msg = "还没选驱动包文件"
            raise ValueError(msg)
        return DriverDraft(
            vendor=self.vendor_combo.currentText().strip(),
            module=self.module_edit.text().strip(),
            version=self.version_edit.text().strip(),
            os_key=self.os_key_combo.currentText().strip(),
            package_file=self._picked,
            package_name=self.name_edit.text().strip(),
        )


__all__ = ["DriverUploadDialog"]
