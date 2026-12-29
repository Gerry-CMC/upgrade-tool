"""「固件仓库目录不存在」时点【上传固件】：目录应当**自动建出来**，而不是把人堵回去。

现场口径（2026-12-28 用户）：装好工具后工作区里没有 ``firmware/``（它不进 git，
打包版也是空目录），于是点【上传固件】只弹一句
「固件仓库目录不存在：工具没找到 firmware/ 目录」—— 而上传本身就是这个目录的**唯一**
生产者，拦在这里等于"要建它，得先有它"。

本文件钉住两条行为：

1. **读路径不改写磁盘**：``_require_firmware_dir()`` 默认仍然只报「不存在」并返回
   ``None``（「检查固件仓库」「查看产品型号与固件」这类只读入口不该悄悄建目录）；
2. **写路径自动建目录**：``_wizard_upload_firmware()`` 走 ``create=True``，目录不在就
   ``mkdir(parents=True)``，随后照常落 manifest + ``MANIFESTS.sha256``。

做法沿用 ``test_gui_wizard_dialogs.py``：子进程 + offscreen Qt，替掉 QFileDialog 与
QDialog.exec，跑**真实的** slot，最后读真实的落盘结果。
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
_MARK = "<<<FW_DIR_AUTOCREATE>>>"
_QT_ABORT_HINTS = (
    "could not load the Qt platform plugin",
    "could not connect to display",
    "xcb",
    "Aborted",
    "This application failed to start",
)


_SCRIPT = r"""
import json, shutil, sys, tempfile
from pathlib import Path

sys.path.insert(0, r"__ROOT__")

from PySide6.QtWidgets import QApplication, QDialog, QPushButton

import gui.main as gm
import gui.build as gb
import gui.refresh as gr
import gui.wizard as gw

RESULT = {}
tmp = Path(tempfile.mkdtemp())
app = QApplication([])

PICKED = {"bin": None}


class _StubFiles:
    @staticmethod
    def getOpenFileName(*_a, **_k):
        return (str(PICKED["bin"] or ""), "固件镜像 (*.bin)")

    @staticmethod
    def getOpenFileNames(*_a, **_k):
        return ([], "所有文件 (*)")

    @staticmethod
    def getSaveFileName(*_a, **_k):
        return ("", "")

    @staticmethod
    def getExistingDirectory(*_a, **_k):
        return ""


for _mod in (gm, gw, gb, gr):
    _mod.QFileDialog = _StubFiles


def _accept(dialog):
    # 只模拟「导入固件镜像」：点「选择文件…」把 .bin 定下来，然后确定。
    for button in dialog.findChildren(QPushButton):
        if button.text() == "选择文件…":
            button.click()
            break
    return QDialog.DialogCode.Accepted


QDialog.exec = _accept

from firmware_manager.catalog import ProductCatalog, ProductModel, save_catalog

w = gm.MainWindow()
warns = []
w._warn = lambda m: warns.append(str(m))
logs = []
_orig_log = w._log
w._log = lambda m: (logs.append(str(m)), _orig_log(m))

cfg = tmp / "settings.yaml"
shutil.copy2(Path("config") / "settings.yaml", cfg)
product = ProductModel(
    model="X100",
    vendor="Acme",
    device_type="raid",
    firmware_dir="raid/acme/x100",
    tool="",
    adapter="MockAdapter",
    pci_ids=("1ab8:00e6:1ff2:4010",),
)
save_catalog(tmp / "products.yaml", ProductCatalog(products=(product,)))

# 仓库目录**故意不建**：就是现场那份"工作区里没有 firmware/"的状态。
repo = tmp / "fw_missing"
RESULT["repo_exists_before"] = repo.is_dir()

w.settings_edit.setText(str(cfg))
w.firmware_edit.setText(str(repo))
w._reload_catalog()

# ---- 读路径（默认 create=False）：只报不存在，不落盘 ----
warns.clear()
RESULT["read_only_result"] = w._require_firmware_dir() is None
RESULT["read_only_warns"] = list(warns)
RESULT["repo_exists_after_read"] = repo.is_dir()

# ---- 写路径（上传固件）：自动建目录，然后照常入库 ----
image = tmp / "x100-3.0.0.bin"
image.write_bytes(b"\x02" * 128)
PICKED["bin"] = image
warns.clear()
w._wizard_upload_firmware()

RESULT["repo_exists_after_upload"] = repo.is_dir()
RESULT["upload_warns"] = list(warns)
RESULT["manifest_exists"] = (
    repo / "raid" / "acme" / "x100" / "3.0.0" / "manifest.yaml"
).is_file()
RESULT["index_exists"] = (repo / "MANIFESTS.sha256").is_file()
RESULT["logs"] = list(logs)[-10:]

print("__MARK__" + json.dumps(RESULT, ensure_ascii=False))
"""


def _run() -> dict:
    script = _SCRIPT.replace("__ROOT__", str(_ROOT)).replace("__MARK__", _MARK)
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env.setdefault("PYTHONIOENCODING", "utf-8")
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
    for line in (completed.stdout or "").splitlines():
        if line.startswith(_MARK):
            return json.loads(line[len(_MARK) :])
    blob = f"{completed.stdout}\n{completed.stderr}"
    if any(hint.lower() in blob.lower() for hint in _QT_ABORT_HINTS):
        pytest.skip(f"当前环境起不了 Qt（{completed.returncode}）：{blob.strip()[:400]}")
    raise AssertionError(f"子进程没给出结果（退出码 {completed.returncode}）：{blob[:2500]}")


@pytest.fixture(scope="module")
def flow() -> dict:
    return _run()


def test_read_only_entry_still_refuses_a_missing_repo(flow: dict) -> None:
    """只读入口不建目录：仍然返回 None 并提示（免得「检查固件仓库」悄悄落盘）。"""
    assert flow["read_only_result"] is True, flow
    assert any("固件仓库目录不存在" in m for m in flow["read_only_warns"]), flow
    assert flow["repo_exists_after_read"] is False, flow


def test_upload_creates_the_missing_repo_and_publishes(flow: dict) -> None:
    """写路径：仓库目录被自动建出来，manifest 与 MANIFESTS.sha256 都落盘。"""
    assert flow["repo_exists_after_upload"] is True, flow
    assert not flow["upload_warns"], flow["upload_warns"]
    assert flow["manifest_exists"] is True, flow
    assert flow["index_exists"] is True, flow
    assert any("固件仓库目录不存在" in line for line in flow["logs"]), flow["logs"]


# ---------------------------------------------------------------------- #
# 启动时就把默认 firmware/ 建出来（2026-12-28 用户口径）
# ---------------------------------------------------------------------- #

_STARTUP_SCRIPT = r"""
import json, sys, tempfile
from pathlib import Path

sys.path.insert(0, r"__ROOT__")

from PySide6.QtWidgets import QApplication

import gui.build as gb
import gui.main as gm

RESULT = {}
tmp = Path(tempfile.mkdtemp())
app = QApplication([])

fresh = tmp / "fresh" / "firmware"
blocked = tmp / "blocked_fw"
blocked.write_text("同名文件占住路径", encoding="utf-8")

_orig = gb.resolve_default_path


_STATE = {"target": fresh}


def _patched(relative):
    # 只替换 ``firmware`` 这一项：默认路径解析的结果就是"工具打算去哪找"
    if relative == "firmware":
        return _STATE["target"]
    return _orig(relative)


gb.resolve_default_path = _patched


def _build(target):
    _STATE["target"] = target
    warns = []
    w = gm.MainWindow()
    w._warn = lambda m: warns.append(str(m))
    return w, warns


# 1) 默认目录不存在 → 启动即建出来，首屏就绪行显示「固件仓库 ✓」
w, warns = _build(fresh)
RESULT["created"] = fresh.is_dir()
RESULT["ready_line"] = w.ready_label.text()
RESULT["warns"] = list(warns)
RESULT["log"] = w.log_view.toPlainText()

# 2) 建不出来（路径被同名文件占住）→ 启动不许崩、不弹窗，只记日志
_STATE["target"] = blocked
warns2 = []
w2 = gm.MainWindow()
w2._warn = lambda m: warns2.append(str(m))
RESULT["blocked_still_file"] = blocked.is_file()
RESULT["blocked_warns"] = list(warns2)
RESULT["blocked_ready_line"] = w2.ready_label.text()
RESULT["blocked_log"] = w2.log_view.toPlainText()

print("__MARK2__" + json.dumps(RESULT, ensure_ascii=False))
"""


def _run_startup() -> dict:
    script = _STARTUP_SCRIPT.replace("__ROOT__", str(_ROOT))
    env = dict(os.environ)
    env["QT_QPA_PLATFORM"] = "offscreen"
    env.setdefault("PYTHONIOENCODING", "utf-8")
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
    for line in (completed.stdout or "").splitlines():
        if line.startswith("__MARK2__"):
            return json.loads(line[len("__MARK2__") :])
    blob = f"{completed.stdout}\n{completed.stderr}"
    if any(hint.lower() in blob.lower() for hint in _QT_ABORT_HINTS):
        pytest.skip(f"当前环境起不了 Qt（{completed.returncode}）：{blob.strip()[:400]}")
    raise AssertionError(f"子进程没给出结果（退出码 {completed.returncode}）：{blob[:2500]}")


@pytest.fixture(scope="module")
def startup() -> dict:
    return _run_startup()


def test_startup_creates_the_default_firmware_dir(startup: dict) -> None:
    """首屏就绪行不该因为工作区里没有 firmware/ 就一直是 ✗。"""
    assert startup["created"] is True, startup
    assert "固件仓库 ✓" in startup["ready_line"], startup["ready_line"]
    assert not startup["warns"], startup["warns"]
    assert "已自动创建" in startup["log"], startup["log"][-500:]


def test_startup_survives_when_the_dir_cannot_be_created(startup: dict) -> None:
    """建不出来（路径被同名文件占住）只记日志告警，不弹窗、不让启动失败。"""
    assert startup["blocked_still_file"] is True, startup
    assert not startup["blocked_warns"], startup["blocked_warns"]
    assert "无法自动创建" in startup["blocked_log"], startup["blocked_log"][-500:]
    assert "固件仓库 ✗" in startup["blocked_ready_line"], startup["blocked_ready_line"]
