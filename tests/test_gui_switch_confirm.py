"""`gui/switch_confirm.py`：PCIe Switch 的**强制确认弹窗**与执行前两道门。

钉住四件事（都是"如果被改回去就会误刷"的口径）：

1. **默认按钮是「取消」**，且「确认继续刷写」在勾选「我已逐台核对」之前是灰的
   —— 不能一个回车（或连点两下）就把 Switch 刷了；
2. 弹窗里逐台列出核对行 + 拓扑后果说明（不是一句空泛的"确定吗"）；
3. 计划里**没有** Switch 时**不弹**（`confirm_switch_flash` 直接 True，不打扰别的卡）；
4. `confirm_real_flash` 的顺序是「Switch 强制确认 → 通用二次确认」，
   任何一道拒绝都必须返回 False（调用方据此 `return`，不进入刷写）。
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


def _manifest(identifier: str, device_type: str, model: str) -> FirmwareManifest:
    return FirmwareManifest.model_validate(
        {
            "manifest_version": 1,
            "id": identifier,
            "vendor": "stars",
            "device_type": device_type,
            "adapter": "Ps3SwitchAdapter" if device_type == "switch" else "LinkdataRAIDAdapter",
            "identity": {"pci": [{"vendor": "1eb6", "device": "6011"}], "models": [model]},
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


_SWITCH = _manifest("stars-C82PSW63104-3.9.0.4", "switch", "C82 PSW 63104")
_RAID = _manifest("linkdata-3260-10i-2.10.0.6", "raid", "3260-10i")


def _entry(*, alias: str, manifest_id: str) -> UpgradePlanEntry:
    return UpgradePlanEntry(
        host_id="srv-010",
        device_id="d-0000_23_00_0",
        pci_address="0000:23:00.0",
        controller_alias=alias,
        action=PlanAction.UPGRADE,
        components=(
            ComponentPlan(
                component=Component.FIRMWARE,
                current_version="3.8.0.4",
                target_version="3.9.0.4",
                manifest_id=manifest_id,
                image_sha256="b" * 64,
            ),
        ),
    )


def _switch_document() -> SimpleNamespace:
    return SimpleNamespace(plans=[_entry(alias="psw0", manifest_id=_SWITCH.id)])


def _raid_document() -> SimpleNamespace:
    return SimpleNamespace(plans=[_entry(alias="c0", manifest_id=_RAID.id)])


@pytest.fixture()
def dialog_factory():
    _app()
    created: list[sc.SwitchFlashConfirmDialog] = []

    def _make(lines: list[str] | None = None) -> sc.SwitchFlashConfirmDialog:
        dialog = sc.SwitchFlashConfirmDialog(None, lines or ["srv-010 · 0000:23:00.0 · psw0"])
        created.append(dialog)
        return dialog

    yield _make
    for dialog in created:
        dialog.close()


def test_confirm_button_stays_disabled_until_the_acknowledgement_is_ticked(
    dialog_factory,
) -> None:
    dialog = dialog_factory()
    assert dialog.ok_button.isEnabled() is False, "没勾「我已逐台核对」就能点确认 = 可以无脑连点"
    dialog.ack_box.setChecked(True)
    assert dialog.ok_button.isEnabled() is True
    dialog.ack_box.setChecked(False)
    assert dialog.ok_button.isEnabled() is False


def test_cancel_is_the_default_button_so_enter_cannot_flash(dialog_factory) -> None:
    dialog = dialog_factory()
    assert dialog.cancel_button.isDefault() is True
    assert dialog.ok_button.isDefault() is False


def test_dialog_accepts_only_after_ack_and_rejects_on_cancel(dialog_factory) -> None:
    dialog = dialog_factory()
    dialog.ack_box.setChecked(True)
    dialog.ok_button.click()
    assert dialog.result() == QDialog.DialogCode.Accepted

    other = dialog_factory()
    other.cancel_button.click()
    assert other.result() == QDialog.DialogCode.Rejected


def test_dialog_lists_every_entry_line_and_the_topology_consequence(dialog_factory) -> None:
    lines = [
        "srv-010 · 0000:23:00.0 · psw0 · 固件 3.8.0.4 → 3.9.0.4",
        "srv-011 · 0000:24:00.0 · psw0",
    ]
    dialog = dialog_factory(lines)
    text = dialog.lines_view.toPlainText()
    for line in lines:
        assert line in text, text
    assert "拓扑" in dialog.warning_label.text()
    assert "2 台" in dialog.title_label.text()


def test_confirm_switch_flash_is_a_noop_without_switch_entries(monkeypatch) -> None:
    """计划里没有 Switch 就**不弹**任何东西（普通卡不该被这道门打扰）。"""

    class _ExplodingDialog:
        def __init__(self, *_a, **_k):  # pragma: no cover - 走到这里就是失败
            raise AssertionError("没有 Switch 条目时不该构造确认对话框")

    monkeypatch.setattr(sc, "SwitchFlashConfirmDialog", _ExplodingDialog)
    assert sc.confirm_switch_flash(None, _raid_document(), [_RAID]) is True


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        (QDialog.DialogCode.Accepted, True),
        (QDialog.DialogCode.Rejected, False),
    ],
)
def test_confirm_switch_flash_maps_the_dialog_result(monkeypatch, code, expected) -> None:
    monkeypatch.setattr(sc.SwitchFlashConfirmDialog, "exec", lambda self, *_a: code)
    assert sc.confirm_switch_flash(None, _switch_document(), [_SWITCH]) is expected


def test_confirm_real_flash_asks_the_switch_dialog_before_the_generic_confirm(monkeypatch) -> None:
    """顺序：先 Switch 强制确认，再通用二次确认；Switch 被拒时通用那道**不许**再问。"""
    calls: list[str] = []

    def _dialog_exec(self, *_a):
        calls.append("switch")
        return QDialog.DialogCode.Accepted

    def _warn(*_a, **_k):
        calls.append("generic")
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(sc.SwitchFlashConfirmDialog, "exec", _dialog_exec)
    monkeypatch.setattr(QMessageBox, "warning", _warn)
    summary = SimpleNamespace(upgrade_planned=1)

    assert sc.confirm_real_flash(None, _switch_document(), summary, "x", [_SWITCH]) is True
    assert calls == ["switch", "generic"], calls

    # Switch 被拒 → 通用确认不问、直接 False
    calls.clear()
    monkeypatch.setattr(
        sc.SwitchFlashConfirmDialog, "exec", lambda self, *_a: QDialog.DialogCode.Rejected
    )
    assert sc.confirm_real_flash(None, _switch_document(), summary, "x", [_SWITCH]) is False
    assert calls == [], calls

    # 通用确认被拒 → False
    calls.clear()
    monkeypatch.setattr(sc.SwitchFlashConfirmDialog, "exec", _dialog_exec)

    def _warn_no(*_a, **_k):
        calls.append("generic")
        return QMessageBox.StandardButton.No

    monkeypatch.setattr(QMessageBox, "warning", _warn_no)
    assert sc.confirm_real_flash(None, _switch_document(), summary, "x", [_SWITCH]) is False
    assert calls == ["switch", "generic"], calls


def test_generic_confirm_message_keeps_the_old_wording(monkeypatch) -> None:
    """通用二次确认的文案与拆分前逐字一致（默认按钮仍是「否」）。"""
    captured: dict[str, object] = {}

    def _warn(parent, title, text, buttons, default):
        captured.update(title=title, text=text, default=default)
        return QMessageBox.StandardButton.Yes

    monkeypatch.setattr(QMessageBox, "warning", _warn)
    summary = SimpleNamespace(upgrade_planned=7)
    assert sc.confirm_real_flash(None, _raid_document(), summary, "其中 1 台高风险。\n\n", [_RAID])
    assert captured["title"] == "二次确认"
    assert "即将真实刷写 7 台设备。" in str(captured["text"])
    assert "其中 1 台高风险。" in str(captured["text"])
    assert "刷写进行中无法中断" in str(captured["text"])
    assert captured["default"] == QMessageBox.StandardButton.No
