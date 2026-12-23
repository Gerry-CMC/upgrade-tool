"""§17.1 冷启动通道预检（A 项，2026-10-19）。

现场（JOB-20261019T075812）：计划声明了 power_cycle_after_upgrade，但主控带外读不通、
被控机又没有 ipmitool —— 冷启动这条**刷后唯一**的激活动作根本发不出去。旧行为是：
刷写照做、任务落 HOST_UNREACHABLE/TOOL_MISSING，设备停在"已写入、未激活"。
本文件钉住新行为：这种情况必须在**刷写前**硬阻断，且只对声明了冷启动的设备生效。
"""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import ErrorCode
from firmware_manager.core import oob_power
from firmware_manager.core.activation import HOST_IPMITOOL_PROBE
from firmware_manager.core.preflight.checks import PreflightEngine

pytestmark = pytest.mark.failure_scenario


class _Result:
    def __init__(self, *, stdout: str = "") -> None:
        self.stdout = stdout
        self.error_code = None
        self.timed_out = False


class _SSH:
    def privilege_prefix(self) -> str:
        return "sudo -n "


class _Executor:
    """只记录目标机上跑的探测命令；ipmitool 在与否由构造参数决定。"""

    def __init__(self, *, ipmitool: bool) -> None:
        self.ipmitool = ipmitool
        self.commands: list[str] = []
        self._ssh = _SSH()

    def run(self, command: str, *, timeout: int | None = None) -> _Result:
        self.commands.append(command)
        return _Result(stdout="/usr/bin/ipmitool\n" if self.ipmitool else "")


def _host() -> SimpleNamespace:
    return SimpleNamespace(
        id="srv-004",
        bmc_address="172.17.232.150",
        bmc_login=lambda: ("Admin", "pw"),
    )


def _entry(*, power_cycle: bool = True) -> SimpleNamespace:
    return SimpleNamespace(power_cycle_after_upgrade=power_cycle)


def _probe(monkeypatch: pytest.MonkeyPatch, result: oob_power.OobPowerResult) -> None:
    monkeypatch.setattr(oob_power, "probe_power_state", lambda **kw: result)


def _ok_probe() -> oob_power.OobPowerResult:
    return oob_power.OobPowerResult(attempted=True, ok=True, power_state="on", reason="ok")


def _failed_probe() -> oob_power.OobPowerResult:
    return oob_power.OobPowerResult(attempted=True, ok=False, resend_safe=True, reason="对端无回应")


def test_skips_when_the_plan_does_not_need_a_cold_boot(monkeypatch: pytest.MonkeyPatch) -> None:
    """没声明冷启动的设备：不探带外、不跑目标机命令（不加多余门禁）。"""
    executor = _Executor(ipmitool=False)
    engine = PreflightEngine(settings=Settings(), executor=executor)
    called: list[int] = []
    monkeypatch.setattr(
        oob_power,
        "probe_power_state",
        lambda **kw: called.append(1) or _ok_probe(),
    )
    assert engine._check_cold_boot_channel(host=_host(), entry=_entry(power_cycle=False)) is None
    assert called == [] and executor.commands == []


def test_skips_without_a_target_execution_channel() -> None:
    """拿不到目标机执行通道时不判定（避免在测试装配上误伤）。"""
    engine = PreflightEngine(settings=Settings(), executor=None)
    assert engine._check_cold_boot_channel(host=_host(), entry=_entry()) is None


def test_passes_when_the_oob_channel_is_readable(monkeypatch: pytest.MonkeyPatch) -> None:
    executor = _Executor(ipmitool=False)
    engine = PreflightEngine(settings=Settings(), executor=executor)
    _probe(monkeypatch, _ok_probe())
    assert engine._check_cold_boot_channel(host=_host(), entry=_entry()) is None
    assert executor.commands == [], "带外通了就不该再去被控机探工具"


def test_passes_when_the_target_has_ipmitool(monkeypatch: pytest.MonkeyPatch) -> None:
    """带外不通、但被控机本地有 ipmitool → KCS 兜底可用，放行。"""
    executor = _Executor(ipmitool=True)
    engine = PreflightEngine(settings=Settings(), executor=executor)
    _probe(monkeypatch, _failed_probe())
    assert engine._check_cold_boot_channel(host=_host(), entry=_entry()) is None
    assert executor.commands == [f"sudo -n {HOST_IPMITOOL_PROBE}"]


def test_blocks_before_flash_when_neither_channel_works(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """两条通道都不成 → 刷写前硬阻断 COLD_BOOT_CHANNEL_UNAVAILABLE。"""
    executor = _Executor(ipmitool=False)
    engine = PreflightEngine(settings=Settings(), executor=executor)
    _probe(monkeypatch, _failed_probe())
    result = engine._check_cold_boot_channel(host=_host(), entry=_entry())
    assert result is not None
    assert result.error_code is ErrorCode.COLD_BOOT_CHANNEL_UNAVAILABLE
    assert "冷启动" in result.message
    assert "对端无回应" in result.message
    assert "刷写前" in result.message


def test_read_only_probe_is_retried_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """只读探活失败且 resend_safe → 重试一次（BMC 偶发慢响应）；重试成功即放行。"""
    executor = _Executor(ipmitool=False)
    engine = PreflightEngine(settings=Settings(), executor=executor)
    results = [_failed_probe(), _ok_probe()]
    calls: list[int] = []

    def fake_probe(**kw: object) -> oob_power.OobPowerResult:
        calls.append(1)
        return results[len(calls) - 1]

    monkeypatch.setattr(oob_power, "probe_power_state", fake_probe)
    assert engine._check_cold_boot_channel(host=_host(), entry=_entry()) is None
    assert len(calls) == 2


def test_the_new_item_is_declared_as_a_hard_pre_flash_block() -> None:
    """新项必须在 PREFLIGHT_ITEMS 里且是刷写前硬阻断（分级取自 §19.3 字典）。"""
    from firmware_manager.constants import ERROR_CODES, BlockingLevel
    from firmware_manager.core.preflight.checks import PREFLIGHT_ITEMS

    item = next(i for i in PREFLIGHT_ITEMS if i.name == "cold_boot_channel")
    assert item.error_code is ErrorCode.COLD_BOOT_CHANNEL_UNAVAILABLE
    assert ERROR_CODES[item.error_code].blocking is BlockingLevel.HARD
    assert ERROR_CODES[item.error_code].pre_flash is True
