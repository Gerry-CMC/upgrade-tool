"""§10 固件仓库「改已有」动作的按钮级冒烟（GUI 第 2 步「查看 / 修改已有…」）。

**为什么要跑到按钮这一层**：服务层（``publisher`` / ``vendor_admin``）已经由
``test_repo_admin.py`` 覆盖了，但"点了按钮到底行不行"是另一类缺陷 ——
对话框参数拼错、signal 连错、异常被吞，单测全都看不见。
本文件把 ``QFileDialog`` / ``QInputDialog`` / ``QMessageBox`` 换成替身，
再调**真实的 slot**，断言仓库真的被改了。

和 ``test_gui_layout.py`` 一样跑在子进程里：无头 Linux 上 ``QFontDatabase``
会让解释器直接 abort，放进子进程才不会带走整个 pytest。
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
_MARK = "<<<GUI_REPO_ACTIONS>>>"
_QT_ABORT_HINTS = (
    "could not load the Qt platform plugin",
    "could not connect to display",
    "xcb",
    "Aborted",
    "This application failed to start",
)


def _run_actions() -> dict:
    script = f'''
import json, sys, tempfile
from pathlib import Path
sys.path.insert(0, {str(_ROOT)!r})
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QInputDialog, QMessageBox,
)

import gui.main as gm
from firmware_manager.firmware_repo import (
    FirmwareDraft, describe_packages, list_vendors, publish,
)

RESULT = {{}}
with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    repo = tmp / "fw"
    repo.mkdir()
    image = tmp / "fw-1.0.0.bin"
    image.write_bytes(b"\\x01" * 64)
    publish(repo, FirmwareDraft(
        vendor="Acme", device_type="raid", model="X100", version="1.0.0",
        bin_path=image, adapter="MockAdapter", tool="acmecli",
        pci_vendor="1abc", pci_device="00e6",
    ))
    before = describe_packages(repo)[0]
    RESULT["vendor_before"] = before.vendor
    RESULT["rollback_default"] = before.rollback_supported

    app = QApplication([])
    w = gm.MainWindow()
    w.firmware_edit.setText(str(repo))
    warns = []
    w._warn = lambda m: warns.append(str(m))

    # ---- 替身：不弹真窗，也不真的等用户选文件 ----
    class _StubFiles:
        picked = None
        @staticmethod
        def getOpenFileName(*_a, **_k):
            return (str(_StubFiles.picked), "固件镜像 (*.bin)")
    gm.QFileDialog = _StubFiles
    QDialog.exec = lambda self: QDialog.DialogCode.Accepted
    QInputDialog.getText = staticmethod(lambda *a, **k: ("Acme-New", True))
    QMessageBox.question = staticmethod(lambda *a, **k: QMessageBox.StandardButton.Yes)

    # 1) 修改已有固件（不重选镜像 → 沿用原镜像；不勾回滚 → 依旧 false）
    RESULT["modify_ok"] = w._modify_package(repo, before)
    after = describe_packages(repo)[0]
    RESULT["image_kept"] = after.firmware_file == before.firmware_file
    RESULT["rollback_still_off"] = after.rollback_supported

    # 2) 改厂商名
    RESULT["rename_ok"] = w._rename_vendor(repo, "acme")
    renamed = describe_packages(repo)[0]
    RESULT["vendor_after"] = renamed.vendor
    RESULT["id_after"] = renamed.manifest_id
    RESULT["adapter_kept"] = renamed.adapter

    # 3) 批量改默认工具（传一个 info 让表单预填成 newtool）
    from types import SimpleNamespace
    info = SimpleNamespace(vendor="acme-new", tools=("newtool",), adapters=("MockAdapter",))
    RESULT["defaults_ok"] = w._edit_vendor_defaults(repo, "acme-new", info)
    RESULT["tool_after"] = describe_packages(repo)[0].tool

    # 4) 删除
    RESULT["delete_ok"] = w._delete_package(repo, describe_packages(repo)[0])
    RESULT["index_gone"] = not (repo / "MANIFESTS.sha256").exists()

    RESULT["warns"] = [str(item) for item in warns]

print("{_MARK}" + json.dumps(RESULT))
'''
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
        timeout=240,
        check=False,
    )
    for line in (completed.stdout or "").splitlines():
        if line.startswith(_MARK):
            return json.loads(line[len(_MARK) :])
    blob = f"{completed.stdout}\n{completed.stderr}"
    if any(hint.lower() in blob.lower() for hint in _QT_ABORT_HINTS):
        pytest.skip(f"当前环境起不了 Qt（{completed.returncode}）：{blob.strip()[:400]}")
    raise AssertionError(f"子进程没给出结果（退出码 {completed.returncode}）：\n{blob[:2000]}")


@pytest.fixture(scope="module")
def actions() -> dict:
    return _run_actions()


def test_rollback_defaults_to_false(actions: dict) -> None:
    """新入库与"改已有"之后，回滚都必须是关闭的 —— 只有显式给了旧镜像才启用。"""
    assert actions["rollback_default"] is False
    assert actions["rollback_still_off"] is False


def test_modify_existing_firmware_keeps_the_image(actions: dict) -> None:
    assert actions["modify_ok"] is True
    assert actions["image_kept"] is True
    assert not actions["warns"], actions["warns"]


def test_rename_vendor_moves_the_package(actions: dict) -> None:
    assert actions["rename_ok"] is True
    assert actions["vendor_after"] == "acme-new"
    assert actions["id_after"] == "acme-new-X100-1.0.0"
    # adapter 是代码里的类名，改名不能顺手动它
    assert actions["adapter_kept"] == "MockAdapter"


def test_edit_vendor_defaults_writes_manifest(actions: dict) -> None:
    assert actions["defaults_ok"] is True
    assert actions["tool_after"] == "newtool"


def test_delete_package_drops_index_when_repo_empties(actions: dict) -> None:
    assert actions["delete_ok"] is True
    assert actions["index_gone"] is True


def _run_repair() -> dict:
    """复现「删了一些固件 + 手改过 manifest」→ 整仓拒绝加载，再用修复恢复。

    这正是用户报错框的成因：纯删除会被加载时自愈，但掺进"哈希不符"后
    ``heal_index`` 会 fail-closed 放弃，于是整仓拒绝加载。修复靠
    :meth:`MainWindow._rebuild_index_and_check`（refresh_index + 体检）。
    """
    script = f'''
import json, sys, tempfile
from pathlib import Path
sys.path.insert(0, {str(_ROOT)!r})
from PySide6.QtWidgets import QApplication

import gui.main as gm
from firmware_manager.config import Settings
from firmware_manager.errors import ManifestSchemaError
from firmware_manager.firmware_repo import (
    FirmwareDraft, FirmwareRepository, describe_packages, publish,
)

RESULT = {{}}
with tempfile.TemporaryDirectory() as tmp:
    tmp = Path(tmp)
    repo = tmp / "fw"
    repo.mkdir()

    def _mk(model, version, byte):
        image = tmp / f"{{model}}-{{version}}.bin"
        image.write_bytes(bytes([byte]) * 64)
        publish(repo, FirmwareDraft(
            vendor="Acme", device_type="raid", model=model, version=version,
            bin_path=image, adapter="MockAdapter", tool="acmecli",
            pci_vendor="1abc", pci_device="00e6",
        ))

    _mk("X100", "1.0.0", 0x01)
    _mk("Y200", "2.0.0", 0x02)

    # 制造"缺失"：绕开 GUI 受管删除，直接删掉一个版本目录
    import shutil as _sh
    victim = next(p for p in describe_packages(repo) if p.model == "Y200")
    _sh.rmtree(victim.package_dir)

    # 制造"哈希不符"：手工往另一个 manifest.yaml 追加一行注释（不改字段，
    # 所以镜像 .bin 哈希仍对得上，只是索引里的 manifest 哈希过时了）
    keeper = next(p for p in describe_packages(repo) if p.model == "X100")
    with keeper.manifest_path.open("a", encoding="utf-8") as fh:
        # 注意：外层是 f-string，换行必须写成两个反斜杠加 n —— 只写一个会被
        # **外层**先展开成真换行，子进程脚本直接 SyntaxError（unterminated string）。
        fh.write("# 手工改动，制造索引与磁盘不一致\\n")

    # 修复前：整仓应拒绝加载（缺失 + 哈希不符 → heal_index fail-closed）
    load_failed = False
    try:
        FirmwareRepository(repo, settings=Settings()).load_all()
    except ManifestSchemaError:
        load_failed = True
    RESULT["load_failed"] = load_failed

    app = QApplication([])
    w = gm.MainWindow()
    w.firmware_edit.setText(str(repo))
    ok, message = w._rebuild_index_and_check(repo)
    RESULT["repair_ok"] = ok
    RESULT["repair_message"] = message
    RESULT["survivors"] = [p.model for p in describe_packages(repo)]

print("{_MARK}" + json.dumps(RESULT))
'''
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
        timeout=240,
        check=False,
    )
    for line in (completed.stdout or "").splitlines():
        if line.startswith(_MARK):
            return json.loads(line[len(_MARK) :])
    blob = f"{completed.stdout}\n{completed.stderr}"
    if any(hint.lower() in blob.lower() for hint in _QT_ABORT_HINTS):
        pytest.skip(f"当前环境起不了 Qt（{completed.returncode}）：{blob.strip()[:400]}")
    raise AssertionError(f"子进程没给出结果（退出码 {completed.returncode}）：\n{blob[:2000]}")


@pytest.fixture(scope="module")
def repair() -> dict:
    return _run_repair()


def test_broken_index_blocks_load(repair: dict) -> None:
    """缺失 + 哈希不符同时存在时，修复前整仓必须拒绝加载（fail-closed）。"""
    assert repair["load_failed"] is True


def test_repair_index_recovers_the_repository(repair: dict) -> None:
    """修复后：体检通过，且仓库按磁盘实际内容重新可加载（只剩 X100）。"""
    assert repair["repair_ok"] is True, repair["repair_message"]
    assert repair["survivors"] == ["X100"]
