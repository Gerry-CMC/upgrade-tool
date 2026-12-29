"""CLI 侧的 PCIe Switch 强制确认：``--yes`` 不能替操作员点头，必须 ``--accept-switch-risk``。

为什么单列一个开关（用户口径 2026-12-28）：Switch 固件带拓扑配置，刷错型号/版本会把
PCIe 拓扑恢复默认。脚本里写死的 ``--yes`` 一旦被沿用就等于永久关掉这道门，所以
``--yes`` 单独出现时**直接报错**（不静默放行），必须再给一个更"响"的开关显式表态。

本文件钉住四件事：
1. ``upgrade`` 命令真带 ``--accept-switch-risk`` 选项；
2. 计划里没有 Switch → 不打印、不拦（普通卡不受影响）；
3. 计划里有 Switch + ``--yes`` 而没有 ``--accept-switch-risk`` → ``ClickException``，
   文案点名要补的开关；
4. 交互模式（无 ``--yes``）→ 打印逐台核对行并要求 ``click.confirm``；拒绝即中止。
"""

from __future__ import annotations

from types import SimpleNamespace

import click
import pytest

from firmware_manager.cli.upgrade import _switch_risk_gate, upgrade
from firmware_manager.constants import Component, PlanAction
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.plan import ComponentPlan, UpgradePlanEntry

pytestmark = pytest.mark.failure_scenario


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


def _document(*entries: UpgradePlanEntry) -> SimpleNamespace:
    return SimpleNamespace(plans=list(entries))


def test_upgrade_command_exposes_the_accept_switch_risk_flag() -> None:
    names = {param.name for param in upgrade.params}
    assert "accept_switch_risk" in names, (
        "CLI 少了 --accept-switch-risk：--yes 会把 Switch 强制确认永久关掉"
    )


def test_gate_is_silent_when_the_plan_has_no_switch(capsys) -> None:
    raid = _entry(alias="c0", manifest_id=_RAID.id)
    _switch_risk_gate(_document(raid), [_RAID], assume_yes=True, accept_switch_risk=False)
    assert capsys.readouterr().out == ""


def test_yes_alone_is_refused_and_names_the_flag_to_add(capsys) -> None:
    switch = _entry(alias="psw0", manifest_id=_SWITCH.id)
    with pytest.raises(click.ClickException) as excinfo:
        _switch_risk_gate(_document(switch), [_SWITCH], assume_yes=True, accept_switch_risk=False)
    message = str(excinfo.value)
    assert "--accept-switch-risk" in message, message
    assert "--yes" in message, message
    out = capsys.readouterr().out
    assert "PCIe Switch" in out and "恢复为出厂默认" in out, out
    assert "psw0" in out and "3.8.0.4 → 3.9.0.4" in out, out


def test_accept_switch_risk_lets_the_run_continue(capsys, monkeypatch) -> None:
    switch = _entry(alias="psw0", manifest_id=_SWITCH.id)

    def _no_confirm(*_a, **_k):  # pragma: no cover - 走到这里就是失败
        raise AssertionError("给了 --accept-switch-risk 就不该再问 click.confirm")

    monkeypatch.setattr(click, "confirm", _no_confirm)
    _switch_risk_gate(_document(switch), [_SWITCH], assume_yes=True, accept_switch_risk=True)
    out = capsys.readouterr().out
    assert "--accept-switch-risk" in out and "继续执行" in out, out


def test_interactive_mode_asks_and_aborts_when_declined(capsys, monkeypatch) -> None:
    switch = _entry(alias="psw0", manifest_id=_SWITCH.id)
    seen: list[str] = []
    answers = [True]

    def _confirm(text, *, abort=False):
        seen.append(text)
        if not answers.pop(0):
            if abort:
                raise click.Abort()
            return False
        return True

    monkeypatch.setattr(click, "confirm", _confirm)
    _switch_risk_gate(_document(switch), [_SWITCH], assume_yes=False, accept_switch_risk=False)
    assert seen and "逐台核对" in seen[0], seen
    assert "psw0" in capsys.readouterr().out

    answers.append(False)
    with pytest.raises(click.Abort):
        _switch_risk_gate(_document(switch), [_SWITCH], assume_yes=False, accept_switch_risk=False)
