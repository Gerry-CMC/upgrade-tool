"""「上传固件」的组件选择（2026-10-16）—— CPLD 包终于能从界面入库。

背景：运行期早就能选 CPLD 刷写，但**入库侧**没有组件入口 —— GUI 上传的每一个包都被
写成缺省 `component: firmware`，于是「CPLD 目标版本」列永远是空的，现场只能手改
`manifest.yaml`。本文件用无头 Qt 跑**真实**的 `_wizard_upload_firmware`，钉住两件事：

1. 对话框里有「升级组件」下拉；选 CPLD 后 manifest 落 `component: cpld`，新版本记进
   **CPLD** 那一列（而不是固件列），行标签也从「固件版本」改成「CPLD 版本」；
2. 型号的 Adapter 没实现 CPLD 时，该选项**置灰**、组件退回固件 —— 不让现场白传一个
   注定被计划期 `COMPONENT_COMMAND_MISSING` 阻断的包。

做法沿用 ``test_gui_upload_activation.py``：子进程 + offscreen Qt，替掉 QFileDialog 与
QDialog.exec，最后读真实的 manifest 与界面状态。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

pytestmark = pytest.mark.failure_scenario

_ROOT = Path(__file__).resolve().parent.parent
_MARK = "<<<CPLD_UPLOAD>>>"
_QT_ABORT_HINTS = (
    "could not load the Qt platform plugin",
    "could not connect to display",
    "xcb",
    "Aborted",
    "This application failed to start",
)


def _run(body: str) -> dict:
    script = body.replace("__MARK__", _MARK).replace("__ROOT__", str(_ROOT))
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env.setdefault("PYTHONIOENCODING", "utf-8")
    try:
        completed = subprocess.run(
            [sys.executable, "-c", script],
            cwd=str(_ROOT),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=env,
            timeout=300,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:  # pragma: no cover - 环境异常路径
        raise AssertionError(f"子进程跑满 300s 没结束：{exc}") from None
    for line in (completed.stdout or "").splitlines():
        if line.startswith(_MARK):
            return json.loads(line[len(_MARK) :])
    blob = f"{completed.stdout}\n{completed.stderr}"
    if any(hint.lower() in blob.lower() for hint in _QT_ABORT_HINTS):
        pytest.skip(f"当前环境起不了 Qt（{completed.returncode}）：{blob.strip()[:400]}")
    raise AssertionError(f"子进程没给出结果（退出码 {completed.returncode}）：{blob[:2500]}")


@pytest.fixture(scope="module")
def uploaded() -> dict:
    return _run(_UPLOAD_CPLD)


@pytest.fixture(scope="module")
def gated() -> dict:
    return _run(_NON_CPLD_ADAPTER)


def test_dialog_offers_component_and_defaults_to_firmware(uploaded: dict) -> None:
    assert uploaded["component_items"] == ["固件", "CPLD"], uploaded
    assert uploaded["default_component"] == "firmware", uploaded
    assert uploaded["cpld_item_enabled"] is True, uploaded


def test_cpld_choice_is_written_into_the_manifest(uploaded: dict) -> None:
    """选 CPLD 就必须落 component: cpld —— 否则 CPLD 版本列看不到这个包。"""
    assert uploaded["picked_component"] == "cpld", uploaded
    assert uploaded["manifest_exists"] is True, uploaded
    assert uploaded["manifest_component"] == "cpld", uploaded


def test_cpld_choice_lands_in_the_cpld_version_column(uploaded: dict) -> None:
    """新版本要记进 CPLD 那一列，且**不能**污染固件列的选中值。"""
    assert uploaded["selected_cpld_version"] == "V18", uploaded
    assert uploaded["selected_firmware_version"] is None, uploaded


def test_version_row_follows_the_component(uploaded: dict) -> None:
    """CPLD 的版本号形如 V18 —— 行标签叫「固件版本」会让人填错。"""
    assert "V18" in uploaded["version_placeholder_after"], uploaded
    assert uploaded["version_label_after"] == "CPLD 版本*：", uploaded


def test_cpld_is_gated_by_the_adapter(gated: dict) -> None:
    """Broadcom 的 Adapter 没实现 CPLD：选项置灰，且已选的 CPLD 会退回固件。"""
    assert gated["cpld_enabled_before_swap"] is True, gated
    assert gated["component_before_swap"] == "cpld", gated
    assert gated["component_after_swap"] == "firmware", gated
    assert gated["cpld_enabled_after_swap"] is False, gated


_UPLOAD_CPLD = r"""
import json, os, shutil, sys, tempfile
from pathlib import Path

ROOT = Path(r"__ROOT__")
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QFormLayout, QLineEdit, QPushButton

tmp = Path(tempfile.mkdtemp(prefix="cpld_up_"))
shutil.copy2(ROOT / "config" / "settings.yaml", tmp / "settings.yaml")

from firmware_manager.catalog import ProductCatalog, ProductModel, save_catalog

def _combo(dialog, key):
    for combo in dialog.findChildren(QComboBox):
        if combo.findData(key) >= 0:
            return combo
    return None

def _product_combo(dialog):
    for combo in dialog.findChildren(QComboBox):
        if any("→" in combo.itemText(i) for i in range(combo.count())):
            return combo
    return None

def _item_enabled(combo, key):
    index = combo.findData(key)
    if index < 0:
        return None
    return bool(combo.model().item(index).isEnabled())

class _StubFiles:
    @staticmethod
    def getOpenFileName(*_a, **_k):
        return (str(tmp / "cpld-v18.bin"), "固件镜像 (*.bin)")

    @staticmethod
    def getOpenFileNames(*_a, **_k):
        return ([], "所有文件 (*)")

    @staticmethod
    def getSaveFileName(*_a, **_k):
        return ("", "")

    @staticmethod
    def getExistingDirectory(*_a, **_k):
        return ""


def _window(repo):
    import gui.main as gm
    import gui.wizard as gw

    gw.QFileDialog = _StubFiles
    gm.QFileDialog = _StubFiles
    app = QApplication([])
    w = gm.MainWindow()
    w._warn = lambda m: R.setdefault("warns", []).append(str(m))
    w.settings_edit.setText(str(tmp / "settings.yaml"))
    w.firmware_edit.setText(str(repo))
    w._reload_catalog()
    return w

R = {}
linkdata = ProductModel(
    model="3260-10i", vendor="Linkdata", device_type="raid",
    firmware_dir="raid/Linkdata/3260-10i", tool="ps3cli",
)
save_catalog(tmp / "products.yaml", ProductCatalog(products=(linkdata,)))
repo = tmp / "fw"
repo.mkdir()
(tmp / "cpld-v18.bin").write_bytes(b"\x03" * 96)

w = _window(repo)


def _accept(dialog):
    # 2026-10-19：镜像文件改成在对话框里选（先定组件、再选文件）—— 不点它就没有
    # 可入库的东西，「开始入库」也是灰的。
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "选择文件…").click()
    combo = _combo(dialog, "cpld")
    R["component_items"] = [combo.itemText(i) for i in range(combo.count())]
    R["default_component"] = combo.currentData()
    R["cpld_item_enabled"] = _item_enabled(combo, "cpld")
    version = next(
        edit for edit in dialog.findChildren(QLineEdit)
        if "2.10.0.6" in edit.placeholderText()
    )
    combo.setCurrentIndex(combo.findData("cpld"))
    R["picked_component"] = combo.currentData()
    R["version_placeholder_after"] = version.placeholderText()
    form = dialog.findChild(QFormLayout)
    label = form.labelForField(version) if form is not None else None
    R["version_label_after"] = label.text() if label is not None else None
    version.setText("V18")
    return QDialog.DialogCode.Accepted


QDialog.exec = _accept
w._wizard_upload_firmware()

import yaml

manifest = repo / "raid" / "Linkdata" / "3260-10i" / "V18" / "manifest.yaml"
R["manifest_exists"] = manifest.is_file()
if manifest.is_file():
    R["manifest_component"] = yaml.safe_load(manifest.read_text(encoding="utf-8")).get("component")
R["selected_cpld_version"] = w._selected_versions_cpld.get(linkdata.key)
R["selected_firmware_version"] = w._selected_versions.get(linkdata.key)
print("__MARK__" + json.dumps(R, ensure_ascii=False, default=str))
"""

_NON_CPLD_ADAPTER = r"""
import json, os, shutil, sys, tempfile
from pathlib import Path

ROOT = Path(r"__ROOT__")
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QFormLayout, QLineEdit, QPushButton

tmp = Path(tempfile.mkdtemp(prefix="cpld_up_"))
shutil.copy2(ROOT / "config" / "settings.yaml", tmp / "settings.yaml")

from firmware_manager.catalog import ProductCatalog, ProductModel, save_catalog

def _combo(dialog, key):
    for combo in dialog.findChildren(QComboBox):
        if combo.findData(key) >= 0:
            return combo
    return None

def _product_combo(dialog):
    for combo in dialog.findChildren(QComboBox):
        if any("→" in combo.itemText(i) for i in range(combo.count())):
            return combo
    return None

def _item_enabled(combo, key):
    index = combo.findData(key)
    if index < 0:
        return None
    return bool(combo.model().item(index).isEnabled())

class _StubFiles:
    @staticmethod
    def getOpenFileName(*_a, **_k):
        return (str(tmp / "cpld-v18.bin"), "固件镜像 (*.bin)")

    @staticmethod
    def getOpenFileNames(*_a, **_k):
        return ([], "所有文件 (*)")

    @staticmethod
    def getSaveFileName(*_a, **_k):
        return ("", "")

    @staticmethod
    def getExistingDirectory(*_a, **_k):
        return ""


def _window(repo):
    import gui.main as gm
    import gui.wizard as gw

    gw.QFileDialog = _StubFiles
    gm.QFileDialog = _StubFiles
    app = QApplication([])
    w = gm.MainWindow()
    w._warn = lambda m: R.setdefault("warns", []).append(str(m))
    w.settings_edit.setText(str(tmp / "settings.yaml"))
    w.firmware_edit.setText(str(repo))
    w._reload_catalog()
    return w

R = {}
linkdata = ProductModel(
    model="3260-10i", vendor="Linkdata", device_type="raid",
    firmware_dir="raid/Linkdata/3260-10i", tool="ps3cli",
)
broadcom = ProductModel(
    model="9560-8i", vendor="broadcom", device_type="raid",
    firmware_dir="raid/broadcom/9560-8i", tool="storcli64",
)
save_catalog(tmp / "products.yaml", ProductCatalog(products=(linkdata, broadcom)))
repo = tmp / "fw"
repo.mkdir()

w = _window(repo)


def _accept(dialog):
    combo = _combo(dialog, "cpld")
    products = _product_combo(dialog)
    combo.setCurrentIndex(combo.findData("cpld"))
    R["component_before_swap"] = combo.currentData()
    R["cpld_enabled_before_swap"] = _item_enabled(combo, "cpld")
    products.setCurrentIndex(products.findData(broadcom.key))
    R["component_after_swap"] = combo.currentData()
    R["cpld_enabled_after_swap"] = _item_enabled(combo, "cpld")
    return QDialog.DialogCode.Rejected


QDialog.exec = _accept
w._wizard_upload_firmware()
print("__MARK__" + json.dumps(R, ensure_ascii=False, default=str))
"""


@pytest.fixture(scope="module")
def pair_defaults() -> dict:
    return _run(_PAIR_DEFAULTS)


def test_the_upload_default_is_always_firmware(pair_defaults: dict) -> None:
    """「升级组件」缺省**恒为「固件」**，不看第 2 步（用户 2026-10-19 14:10 口径）。

    固件包是绝大多数次上传；把缺省押在 CPLD 上（2026-10-16 ~ 10-19 曾如此）会让
    一份 `2.10.0.6.bin` 很容易被写成 `component: cpld` —— 那是与 2026-10-16
    「CPLD 包写成固件包」**对称**的另一种错标。两个方向都要自己在下拉里表态。

    这条用例**改过**：早先的版本断言"跟随第 2 步"（cpld → cpld、both → cpld），
    那是当时用户的明确选择；2026-10-19 按新口径收回，断言随之反过来 ——
    保留一处分区断点（CPLD 项仍然可用）以免把"缺省固件"误实现成"禁用 CPLD"。
    """
    assert pair_defaults["firmware"]["default"] == "firmware"
    assert pair_defaults["cpld"]["default"] == "firmware", pair_defaults["cpld"]
    assert pair_defaults["both"]["default"] == "firmware", pair_defaults["both"]
    assert pair_defaults["both"]["cpld_enabled"] is True, pair_defaults["both"]
    assert pair_defaults["both"]["version_label"] == "固件版本*：", pair_defaults["both"]


_PAIR_DEFAULTS = r"""
import json, os, shutil, sys, tempfile
from pathlib import Path

ROOT = Path(r"__ROOT__")
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QFormLayout, QLineEdit, QPushButton

tmp = Path(tempfile.mkdtemp(prefix="cpld_pair_"))
shutil.copy2(ROOT / "config" / "settings.yaml", tmp / "settings.yaml")

from firmware_manager.catalog import ProductCatalog, ProductModel, save_catalog


class _StubFiles:
    @staticmethod
    def getOpenFileName(*_a, **_k):
        return (str(tmp / "CPLD_V18_RAID-3260-18i.bin"), "固件镜像 (*.bin)")

    @staticmethod
    def getOpenFileNames(*_a, **_k):
        return ([], "所有文件 (*)")

    @staticmethod
    def getSaveFileName(*_a, **_k):
        return ("", "")

    @staticmethod
    def getExistingDirectory(*_a, **_k):
        return ""


def _window(repo):
    import gui.main as gm
    import gui.wizard as gw

    gw.QFileDialog = _StubFiles
    gm.QFileDialog = _StubFiles
    app = QApplication([])
    w = gm.MainWindow()
    w._warn = lambda m: R.setdefault("warns", []).append(str(m))
    w.settings_edit.setText(str(tmp / "settings.yaml"))
    w.firmware_edit.setText(str(repo))
    w._reload_catalog()
    return w


R = {}
linkdata = ProductModel(
    model="3260-18i 8G", vendor="Linkdata", device_type="raid",
    firmware_dir="raid/Linkdata/3260-18i-8G", tool="ps3cli",
)
save_catalog(tmp / "products.yaml", ProductCatalog(products=(linkdata,)))
repo = tmp / "fw"
repo.mkdir()
(tmp / "CPLD_V18_RAID-3260-18i.bin").write_bytes(b"CPLD" * 24)

w = _window(repo)

CAP = {}


def _capture(dialog):
    combo = next(c for c in dialog.findChildren(QComboBox) if c.findData("cpld") >= 0)
    CAP["default"] = combo.currentData()
    index = combo.findData("cpld")
    CAP["cpld_enabled"] = bool(combo.model().item(index).isEnabled())
    version = next(
        edit for edit in dialog.findChildren(QLineEdit)
        if "V18" in edit.placeholderText() or "2.10.0.6" in edit.placeholderText()
    )
    form = dialog.findChild(QFormLayout)
    label = form.labelForField(version) if form is not None else None
    CAP["version_label"] = label.text() if label is not None else None
    return QDialog.DialogCode.Rejected


QDialog.exec = _capture
for _step2 in ("firmware", "cpld", "both"):
    CAP.clear()
    w._selected_component = _step2
    w._wizard_upload_firmware()
    R[_step2] = dict(CAP)

print("__MARK__" + json.dumps(R, ensure_ascii=False, default=str))
"""
