"""`MainWindow._on_upgrade` 真的把 Switch 强制确认接进了 GUI 执行路径。

单测 `gui/switch_confirm.py` 只证明「函数本身对不对」；这里补的是**接线**：
点「④ 执行升级」→ 选「是（真实刷写）」之后，必须真的弹出 Switch 强制确认，
拒绝即中止（不弹通用二次确认、不起后台线程）；接受后才轮到通用「二次确认」。
"""

from __future__ import annotations

import os
from types import SimpleNamespace

import pytest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

from PySide6.QtWidgets import QApplication, QDialog, QMessageBox

from firmware_manager.constants import Component, PlanAction
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.plan import ComponentPlan, UpgradePlanEntry
from gui import switch_confirm as sc

pytestmark = pytest.mark.failure_scenario


def _app() -> QApplication:
    return QApplication.instance() or QApplication([])


@pytest.fixture()
def window():
    from gui.main import MainWindow

    _app()
    win = MainWindow()
    win._warns = []
    win._warn = lambda message: win._warns.append(str(message))  # type: ignore[method-assign]
    win._preload_worker_imports = lambda: None  # type: ignore[method-assign]
    yield win
    for name in ("_close_poll_timer", "_exec_refresh_timer"):
        timer = getattr(win, name, None)
        if timer is not None:
            timer.stop()
    worker = win._snapshot_worker
    if worker is not None:
        worker.stop()
    thread = win._thread
    if thread is not None and thread.isRunning():
        thread.quit()
        thread.wait(3000)


_SWITCH = FirmwareManifest.model_validate(
    {
        "manifest_version": 1,
        "id": "stars-C82PSW63104-3.9.0.4",
        "vendor": "stars",
        "device_type": "switch",
        "adapter": "Ps3SwitchAdapter",
        "identity": {"pci": [{"vendor": "1eb6", "device": "6011"}], "models": ["C82 PSW 63104"]},
        "target_version": "3.9.0.4",
        "version": {"field": "FW Version", "regex": r"FW\s+Version\s*=\s*([0-9.]+)"},
        "firmware": {"file": "x.bin", "sha256": "a" * 64},
        "upgrade": {"tool": "ps3cli", "min_tool_version": "1.0.0", "params": {}},
        "verify": {"expected_version": "3.9.0.4"},
        "rollback": {"supported": False},
        "reboot_required": False,
        "risk_level": "medium",
    }
)


def _switch_plan() -> SimpleNamespace:
    entry = UpgradePlanEntry(
        host_id="srv-010",
        device_id="d-0000_23_00_0",
        pci_address="0000:23:00.0",
        controller_alias="psw0",
        action=PlanAction.UPGRADE,
        components=(
            ComponentPlan(
                component=Component.FIRMWARE,
                current_version="3.8.0.4",
                target_version="3.9.0.4",
                manifest_id=_SWITCH.id,
                image_sha256="b" * 64,
            ),
        ),
    )
    return SimpleNamespace(plans=[entry], summary=SimpleNamespace(upgrade_planned=1))


def _wire_window(window, monkeypatch, calls: list[str]) -> None:
    window._plan_document = _switch_plan()
    window._plan_path = "plan.json"
    window._require_inventory = lambda: SimpleNamespace()  # type: ignore[method-assign]
    window._wizard_capacity = lambda silent=True: None  # type: ignore[method-assign]
    window._manifests = lambda: [_SWITCH]  # type: ignore[method-assign]
    window._enabled_hosts = lambda ctx: []  # type: ignore[method-assign]
    monkeypatch.setattr(QMessageBox, "question", lambda *_a, **_k: QMessageBox.StandardButton.Yes)


def test_rejecting_the_switch_confirmation_aborts_before_the_generic_confirm(
    window, monkeypatch
) -> None:
    calls: list[str] = []
    _wire_window(window, monkeypatch, calls)

    def _switch_exec(self, *_a):
        calls.append("switch")
        return QDialog.DialogCode.Rejected

    monkeypatch.setattr(sc.SwitchFlashConfirmDialog, "exec", _switch_exec)

    def _warn(*_a, **_k):
        calls.append("generic")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "warning", _warn)

    window._on_upgrade()

    assert calls == ["switch"], f"Switch 确认被拒后不该再弹通用确认：{calls}"
    assert window._thread is None or not window._thread.isRunning(), "被拒后不该起执行线程"


def test_accepting_both_confirms_reaches_the_host_filter(window, monkeypatch) -> None:
    calls: list[str] = []
    _wire_window(window, monkeypatch, calls)

    def _switch_exec(self, *_a):
        calls.append("switch")
        return QDialog.DialogCode.Accepted

    monkeypatch.setattr(sc.SwitchFlashConfirmDialog, "exec", _switch_exec)

    def _warn(*_a, **_k):
        calls.append("generic")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "warning", _warn)

    window._on_upgrade()

    assert calls == ["switch", "generic"], calls
    # 过了两道确认 → 走到主机过滤；本用例 `_enabled_hosts` 返回空 → 在这里被拦下
    assert any("主机均未启用" in message for message in window._warns), window._warns
