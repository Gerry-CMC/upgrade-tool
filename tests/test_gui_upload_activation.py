"""「上传固件」向导里选的生效方式必须真的落盘，且不被上一版预填吃掉（2026-10-14）。

现场两条缺陷并存，症状却像同一条：

1. Qt 的 QComboBox.addItem(label, Activation.X) 会把 str 子类降级成**普通 str**，
   core.activation 的映射用 is 比较 → 除"留空"外的任何选择都落成「刷完即生效」；
2. _sync() 把"从上一版继承"接到了生效方式自己的变化信号上，用户刚选的
   「掉电冷启动」会被立刻改回上一版的值。

做法沿用 test_gui_wizard_dialogs.py：子进程 + 无头 Qt，替掉 QFileDialog 与
QDialog.exec，跑**真实的** _wizard_upload_firmware，最后读真实的 manifest。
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
_MARK = "<<<UPLOAD_ACTIVATION>>>"
_QT_ABORT_HINTS = (
    "could not load the Qt platform plugin",
    "could not connect to display",
    "xcb",
    "Aborted",
    "This application failed to start",
)

#: 子进程脚本。r-字符串：子进程源码里的 b"\x01" 必须原样保留，不能被父进程先解开。
_SCRIPT = r"""
import json, os, shutil, sys, tempfile
from pathlib import Path

ROOT = Path(r"__ROOT__")
sys.path.insert(0, str(ROOT))
os.environ["QT_QPA_PLATFORM"] = "offscreen"

from PySide6.QtWidgets import QApplication, QComboBox, QDialog, QLineEdit, QPushButton

tmp = Path(tempfile.mkdtemp(prefix="upload_act_"))
shutil.copy2(ROOT / "config" / "settings.yaml", tmp / "settings.yaml")

from firmware_manager.catalog import ProductCatalog, ProductModel, save_catalog
product = ProductModel(
    model="X100", vendor="Acme", device_type="raid",
    firmware_dir="raid/acme/x100", tool="acmecli", adapter="MockAdapter",
    pci_ids=("1ab8:00e6:1ff2:4010",),
)
save_catalog(tmp / "products.yaml", ProductCatalog(products=(product,)))

repo = tmp / "fw"
repo.mkdir()
from firmware_manager.firmware_repo import FirmwareDraft, publish
old = tmp / "old.bin"
old.write_bytes(b"\x01" * 64)
publish(
    repo,
    FirmwareDraft(
        vendor="Acme", device_type="raid", model="X100", version="1.0.0",
        bin_path=old, adapter="MockAdapter", tool="acmecli",
        reboot_required=True, target_subdir="raid/acme/x100",
    ),
)
new = tmp / "fw.bin"
new.write_bytes(b"\x02" * 128)

import gui.main as gm
import gui.wizard as gw


class _StubFiles:
    @staticmethod
    def getOpenFileName(*_a, **_k):
        return (str(new), "固件镜像 (*.bin)")

    @staticmethod
    def getOpenFileNames(*_a, **_k):
        return ([], "所有文件 (*)")

    @staticmethod
    def getSaveFileName(*_a, **_k):
        return ("", "")

    @staticmethod
    def getExistingDirectory(*_a, **_k):
        return ""


gm.QFileDialog = _StubFiles
gw.QFileDialog = _StubFiles

R = {}

import firmware_manager.firmware_repo as frepo

_real_publish = frepo.publish


def _spy(root, draft, **kwargs):
    R["draft_activation"] = getattr(draft.activation, "value", draft.activation)
    R["draft_reboot"] = draft.reboot_required
    return _real_publish(root, draft, **kwargs)


frepo.publish = _spy

app = QApplication([])
w = gm.MainWindow()
w._warn = lambda m: R.setdefault("warns", []).append(str(m))
w.settings_edit.setText(str(tmp / "settings.yaml"))
w.firmware_edit.setText(str(repo))
w._reload_catalog()


def _accept(dialog):
    # 2026-10-19：镜像文件改成在对话框里选 —— 先点它，否则「开始入库」是灰的、
    # 收尾也没有可入库的镜像。
    next(b for b in dialog.findChildren(QPushButton) if b.text() == "选择文件…").click()
    combos = dialog.findChildren(QComboBox)
    act = next(
        c for c in combos if any("生效" in c.itemText(i) for i in range(c.count()))
    )
    R["initial_index"] = act.currentIndex()
    # 模拟用户把「生效方式」改成最后一项：掉电冷启动
    act.setCurrentIndex(2)
    R["index_after_pick"] = act.currentIndex()
    ver = next(
        e for e in dialog.findChildren(QLineEdit) if "2.10.0.6" in e.placeholderText()
    )
    ver.setText("1.0.0")
    R["index_after_version"] = act.currentIndex()
    R["index_at_accept"] = act.currentIndex()
    return QDialog.DialogCode.Accepted


QDialog.exec = _accept
w._wizard_upload_firmware()

import yaml

manifest_path = repo / "raid" / "acme" / "x100" / "1.0.0" / "manifest.yaml"
body = yaml.safe_load(manifest_path.read_text(encoding="utf-8"))
R["manifest"] = {
    "activation": body.get("activation"),
    "reboot_required": body.get("reboot_required"),
}
print("__MARK__" + json.dumps(R, ensure_ascii=False, default=str))
"""


def _run() -> dict:
    script = _SCRIPT.replace("__MARK__", _MARK).replace("__ROOT__", str(_ROOT))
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
def upload() -> dict:
    return _run()


def test_activation_pick_is_not_clobbered_by_the_inherit_prefill(upload: dict) -> None:
    """选了「掉电冷启动」之后，对话框里的这一格必须保持用户的选择。

    旧实现把"从上一版继承"接在激活方式自己的变化信号上：一改就被改回上一版，
    现场表现就是"选了但对话框没反应 / 还是不生效"。
    """
    assert upload["initial_index"] == 1, upload  # 从已入库 1.0.0 继承『需重启』
    assert upload["index_after_pick"] == 2, f"用户的选择被预填改回去了：{upload}"
    assert upload["index_after_version"] == 2, upload
    assert upload["index_at_accept"] == 2, upload


def test_upload_wizard_persists_the_chosen_activation(upload: dict) -> None:
    """走真实向导上传后，manifest 必须声明用户选的那一种生效方式。

    旧实现里 Qt 把枚举降级成普通 str，"掉电冷启动"会被写成 reboot_required=False
    且不写 activation —— 等于声明"刷完即生效"，现场刷完版本没变才发现。
    """
    assert upload["draft_reboot"] is True, upload
    assert upload["draft_activation"] == "power_cycle_required", upload
    assert upload["manifest"] == {
        "activation": "power_cycle_required",
        "reboot_required": True,
    }, upload
