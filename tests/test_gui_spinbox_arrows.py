"""参数设置里的数值输入框：**上下箭头必须能加减，且点哪个方向就是哪个方向**。

现场反馈（2026-10-26）：参数设置里那一列 QSpinBox 的箭头"点了没反应"。
根因不在对话框 —— 全局样式表给 QSpinBox 设了 background / border / padding
却没有声明 ``::up-button`` / ``::down-button`` 的几何，Qt 的样式表样式于是把
这两个子控件算成**左右并排**：两个三角都画在右端、一左一右，命中区也跟着错位。
只"看起来有箭头"是假象，点上去落不到对应按钮上。

所以这里不看源码、不数样式表里的字符，而是**真的点**：把参数设置对话框建出来，
对每一行的数值输入框取 ``SC_SpinBoxUp`` / ``SC_SpinBoxDown`` 的矩形，断言
两者上下排列，再各点一下中心，断言值变大 / 变小。

**为什么跑在子进程里**：与 ``test_gui_layout.py`` 一致 —— 无头 Linux 上
``QFontDatabase`` 会让解释器直接 abort（``try`` 捕不到），放进子进程后最多是
本用例失败或跳过，不会带走整个 pytest。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.failure_scenario

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

_ROOT = Path(__file__).resolve().parent.parent

_MARK = "<<<GUI_SPINBOX_ARROWS>>>"

_QT_ABORT_HINTS = (
    "could not load the Qt platform plugin",
    "could not connect to display",
    "xcb",
    "Aborted",
    "This application failed to start",
)


def _probe_spinboxes() -> dict:
    """子进程：建出参数设置对话框，逐个点它的上下箭头，返回结构快照。"""
    script = f'''
import json, os, shutil, sys, tempfile
from pathlib import Path

sys.path.insert(0, {str(_ROOT)!r})
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import (
    QApplication, QDialog, QDoubleSpinBox, QSpinBox, QStyle, QStyleOptionSpinBox,
)

import gui.wizard as gw
from gui.theme import apply_theme

RESULT = {{"rows": []}}
tmp = Path(tempfile.mkdtemp())
shutil.copy2(Path("config") / "settings.yaml", tmp / "settings.yaml")

app = QApplication([])
#: Windows 11 样式正是出问题的那个（样式表样式会用它算子控件矩形）。
#: 无该样式的环境（Linux）退回默认样式 —— 断言同样成立，只是不再复现原 bug。
if "windows11" in __import__("PySide6.QtWidgets", fromlist=["QStyleFactory"]).QStyleFactory.keys():
    app.setStyle("windows11")
apply_theme(app)


def _rects(spin):
    opt = QStyleOptionSpinBox()
    opt.initFrom(spin)
    opt.subControls = QStyle.SC_SpinBoxUp | QStyle.SC_SpinBoxDown | QStyle.SC_SpinBoxEditField
    style = spin.style()
    return (
        style.subControlRect(QStyle.CC_SpinBox, opt, QStyle.SC_SpinBoxUp, spin),
        style.subControlRect(QStyle.CC_SpinBox, opt, QStyle.SC_SpinBoxDown, spin),
    )


def _exec_stand_in(dialog):
    """替身 exec：只处理参数设置，量完就走（不保存任何东西）。"""
    if not dialog.windowTitle().startswith("参数设置"):
        return QDialog.DialogCode.Rejected
    dialog.show()
    app.processEvents()
    spins = dialog.findChildren(QSpinBox) + dialog.findChildren(QDoubleSpinBox)
    for spin in spins:
        # 勾选框没勾时控件是禁用的；点不动不是箭头的问题，这里显式打开。
        spin.setEnabled(True)
        app.processEvents()
        up, down = _rects(spin)
        spin.setValue((spin.minimum() + spin.maximum()) / 2)
        before = spin.value()
        QTest.mouseClick(spin, Qt.LeftButton, Qt.NoModifier, up.center())
        after_up = spin.value()
        spin.setValue(before)
        QTest.mouseClick(spin, Qt.LeftButton, Qt.NoModifier, down.center())
        after_down = spin.value()
        RESULT["rows"].append(
            {{
                "kind": type(spin).__name__,
                "width": spin.width(),
                "up": [up.x(), up.y(), up.width(), up.height()],
                "down": [down.x(), down.y(), down.width(), down.height()],
                "up_stepped": after_up > before,
                "down_stepped": after_down < before,
            }}
        )
    dialog.reject()
    return QDialog.DialogCode.Rejected


QDialog.exec = _exec_stand_in

from gui.main import MainWindow

w = MainWindow()
w._warn = lambda message: None
w.settings_edit.setText(str(tmp / "settings.yaml"))
w._wizard_settings()

print("{_MARK}" + json.dumps(RESULT, ensure_ascii=False))
'''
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
            timeout=180,
            check=False,
        )
    except subprocess.TimeoutExpired as exc:
        raise AssertionError(
            f"子进程跑满 180s 没结束（对话框可能弹成了真模态窗）。\n"
            f"---- 输出尾部 ----\n{((exc.stdout or '') + (exc.stderr or ''))[-1200:]}"
        ) from None
    for line in (completed.stdout or "").splitlines():
        if line.startswith(_MARK):
            return json.loads(line[len(_MARK) :])
    blob = f"{completed.stdout}\n{completed.stderr}"
    if any(hint.lower() in blob.lower() for hint in _QT_ABORT_HINTS):
        pytest.skip(f"当前环境起不了 Qt（{completed.returncode}）：{blob.strip()[:400]}")
    raise AssertionError(f"子进程没给出结果（退出码 {completed.returncode}）：\n{blob[:2500]}")


@pytest.fixture(scope="module")
def rows() -> list[dict]:
    return _probe_spinboxes()["rows"]


def test_settings_dialog_has_numeric_rows_with_steppers(rows: list[dict]) -> None:
    """表单里确实有两类数值输入框（int / float），否则下面的断言是空转。"""
    kinds = {row["kind"] for row in rows}
    assert kinds == {"QSpinBox", "QDoubleSpinBox"}, kinds
    assert len(rows) >= 10, f"参数设置里只有 {len(rows)} 个数值行，量错了控件？"


def test_up_and_down_buttons_are_stacked_vertically(rows: list[dict]) -> None:
    """上/下按钮必须**上下**排列（修复前是左右并排：绘制与命中区一起错位）。"""
    for row in rows:
        up_x, _up_y, up_w, up_h = row["up"]
        down_x, down_y, down_w, down_h = row["down"]
        assert up_h > 0 and down_h > 0, row
        assert up_x == down_x and up_w == down_w, f"up/down 不在同一列：{row}"
        assert row["up"][1] + up_h <= down_y, f"up/down 不是上下排列：{row}"


def test_buttons_sit_at_the_right_edge(rows: list[dict]) -> None:
    """箭头在输入框右端，而不是压在文字上。"""
    for row in rows:
        up_x = row["up"][0]
        up_w = row["up"][2]
        assert up_x > row["width"] / 2, row
        assert up_x + up_w <= row["width"], row


def test_each_arrow_steps_the_value_in_its_own_direction(rows: list[dict]) -> None:
    """点上面的箭头 = 加，点下面的箭头 = 减 —— 这条就是"箭头有没有功能"。"""
    for row in rows:
        assert row["up_stepped"] is True, f"点上面的箭头没有加：{row}"
        assert row["down_stepped"] is True, f"点下面的箭头没有减：{row}"
