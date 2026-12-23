"""「上传固件」的**动作顺序**：对话框先开、文件后选（2026-10-19 用户口径）。

现场口径：点【上传固件】之后，要先弹出「导入固件镜像」对话框，让人把「升级组件」
（固件 / CPLD）定下来，**然后**再选要入库的 .bin；不能反过来先弹系统文件框、再问组件。

为什么这个顺序是对的（而不只是习惯）：

1. **决定与素材的顺序**：工程师是先知道"这一轮要传的是哪一份镜像（固件还是 CPLD）"，
   再去目录里挑对应的那个 .bin。反过来的话，他是在"还不知道这份镜像归到哪一列"的时候
   先做了一次选择；而系统文件框一关，整件事就得从头再来（要重新点一次【上传固件】）。
2. **版本号是从文件名猜的**（``presentation._guess_version``）：把文件放在「升级组件」
   之后，视线顺序正好是"定组件 → 选文件 → 版本号自动带出来"，一次都不用回看。

本文件钉住四件事（一次子进程跑完，读真实对话框的状态）：

* 系统文件框**没有**在对话框之前弹出（``events`` 的第一项必须是 dialog）；
* 「升级组件」那一行在「镜像文件」**上面**，版本行在它下面；
* 没选文件时【开始入库】是**灰的**（而不是点了再弹一句"请先选文件"）；
* 选中文件后版本号按文件名带出；用户亲手改过的版本号**不被**下一次选文件覆盖。

做法沿用 ``test_gui_cpld_upload.py``：子进程 + offscreen Qt，替掉 QFileDialog 与
QDialog.exec，最后读真实的控件状态。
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
_MARK = "<<<UPLOAD_ORDER>>>"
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
def flow() -> dict:
    return _run(_SCRIPT)


def test_the_dialog_opens_before_any_file_picker(flow: dict) -> None:
    """用户报的那一条：点【上传固件】先弹的必须是本对话框，不是系统文件框。

    ``events`` 由替身按**真实发生顺序**追加：对话框 exec 一次、文件框每弹一次。
    曾经第一项就是 ``file`` —— 组件还没问，人已经被推到文件系统里了。
    """
    assert flow["title"].startswith("导入固件镜像"), flow
    assert flow["events"][0] == "dialog", flow["events"]
    assert flow["events_after_empty_click"] == ["dialog"], flow["events_after_empty_click"]
    assert flow["events_after_pick"] == ["dialog", "file"], flow["events_after_pick"]


def test_the_image_row_sits_below_the_component_row(flow: dict) -> None:
    """表单的阅读顺序 = 决定的顺序：产品型号 → 升级组件 → 镜像文件 → 版本。"""
    rows = flow["rows"]
    assert rows["产品型号*："] < rows["升级组件*："] < rows["镜像文件*："], rows
    assert rows["镜像文件*："] < rows["固件版本*："], rows


def test_the_accept_button_waits_for_an_image(flow: dict) -> None:
    """没选文件就没有可入库的东西：置灰，而不是"点了再报错"。"""
    assert flow["accept_enabled_before"] is False, flow
    assert flow["accept_enabled_after"] is True, flow
    assert flow["source_shown"].endswith("2.10.0.6.bin"), flow["source_shown"]


def test_the_version_comes_from_the_picked_file(flow: dict) -> None:
    """选中文件后版本号自动带出；**用户亲手改过的**不被下一次选文件覆盖。"""
    assert flow["version_after_pick"] == "2.10.0.6", flow["version_after_pick"]
    assert flow["version_after_retype"] == "9.9.9", flow["version_after_retype"]


_SCRIPT = r"""
import json, os, shutil, sys, tempfile
from pathlib import Path

ROOT = Path(r"__ROOT__")
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import (
    QApplication, QDialog, QFormLayout, QLineEdit, QPushButton,
)

tmp = Path(tempfile.mkdtemp(prefix="up_order_"))
shutil.copy2(ROOT / "config" / "settings.yaml", tmp / "settings.yaml")

from firmware_manager.catalog import ProductCatalog, ProductModel, save_catalog

R = {"events": []}

linkdata = ProductModel(
    model="3260-10i", vendor="Linkdata", device_type="raid",
    firmware_dir="raid/Linkdata/3260-10i", tool="ps3cli",
)
save_catalog(tmp / "products.yaml", ProductCatalog(products=(linkdata,)))
repo = tmp / "fw"
repo.mkdir()
image = tmp / "2.10.0.6.bin"
image.write_bytes(b"\x02" * 128)


class _StubFiles:
    @staticmethod
    def getOpenFileName(*_a, **_k):
        # 记下"文件框什么时候弹的" —— 本文件的核心就是它必须**晚于**对话框。
        R["events"].append("file")
        return (str(image), "固件镜像 (*.bin)")

    @staticmethod
    def getOpenFileNames(*_a, **_k):
        return ([], "所有文件 (*)")

    @staticmethod
    def getSaveFileName(*_a, **_k):
        return ("", "")

    @staticmethod
    def getExistingDirectory(*_a, **_k):
        return ""


def _rows(form):
    out = {}
    for row in range(form.rowCount()):
        item = form.itemAt(row, QFormLayout.ItemRole.LabelRole)
        label = item.widget() if item is not None else None
        if label is not None:
            out[label.text()] = row
    return out


def _button(dialog, text):
    return next(b for b in dialog.findChildren(QPushButton) if b.text() == text)


def _version_edit(dialog):
    return next(
        e for e in dialog.findChildren(QLineEdit) if "2.10.0.6" in e.placeholderText()
    )


def _source_edit(dialog):
    return next(
        e for e in dialog.findChildren(QLineEdit) if "选择文件…" in e.placeholderText()
    )


def _accept(dialog):
    R["events"].append("dialog")
    R["title"] = dialog.windowTitle()
    R["rows"] = _rows(dialog.findChild(QFormLayout))
    accept = _button(dialog, "开始入库")
    R["accept_enabled_before"] = accept.isEnabled()
    # 空手点一下：按钮是灰的，不该有任何入库动作、也不该顺手弹文件框。
    accept.click()
    R["events_after_empty_click"] = list(R["events"])
    _button(dialog, "选择文件…").click()
    R["events_after_pick"] = list(R["events"])
    R["accept_enabled_after"] = accept.isEnabled()
    R["source_shown"] = _source_edit(dialog).text()
    ver = _version_edit(dialog)
    R["version_after_pick"] = ver.text()
    # 模拟"用户亲手改过版本号"：textEdited 只在用户输入时发，setText 不发 ——
    # 手发一次才能把"改过之后不再被文件名覆盖"这条钉住。
    ver.setText("9.9.9")
    ver.textEdited.emit("9.9.9")
    _button(dialog, "选择文件…").click()
    R["version_after_retype"] = ver.text()
    return QDialog.DialogCode.Rejected  # 只验对话框，入库路径由别的用例钉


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

QDialog.exec = _accept
w._wizard_upload_firmware()
print("__MARK__" + json.dumps(R, ensure_ascii=False, default=str))
"""
