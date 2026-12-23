"""断电冷启动（B-1）：真的下发 `ipmitool chassis power cycle`，缺工具就报错（2026-10-13）。

用户口径（2026-10-13）：

> 当生效方式为掉电重启生效时，当用户选择机器重启时，直接执行 "ipmitool power cycle"
> 命令代替 "shutdown -r" 命令执行重启，当被控主机没有 ipmitool 工具时，报错提醒。

真实 SSH 不可能在单测里跑，所以这里走**未绑定方法 + 假 executor**：直接调
:``TaskRunner._issue_reboot``，逐字检查**到底下发了哪条命令**（§28 的故障注入同思路）。
这一步必须验到命令字面量 —— "计划里盖了章"与"执行期真的换了命令"是两件事，
中间任何一段断开，现场表现都是"刷完了、没激活"，而日志上看不出为什么。

2026-10-14 修订（用户口径）：下发点移到**主控机** —— 主控带外 ipmitool 为主，
被控机本地 KCS 降为兜底（现场被控机不保证装了 ipmitool）。选取顺序与
"两条都不成"时的合并错误信息，见本文件后半的新用例。
"""

from __future__ import annotations

import subprocess
from types import SimpleNamespace

import pytest

from firmware_manager.constants import ErrorCode
from firmware_manager.core import oob_power
from firmware_manager.core.activation import HOST_IPMITOOL_PROBE, HOST_POWER_CYCLE_COMMAND
from firmware_manager.core.executor.runner import TaskRunner


class _Result:
    def __init__(self, *, ok: bool, error_code=ErrorCode.HOST_UNREACHABLE, timed_out: bool = False):
        self.ok = ok
        self.error_code = error_code
        self.timed_out = timed_out


class _Executor:
    """记录下发了什么，并按脚本回话。"""

    def __init__(self, *, probe_ok: bool = True, detached_result=None):
        self.probe_ok = probe_ok
        self.detached_result = detached_result or _Result(ok=True, error_code=None)
        self.probes: list[str] = []
        self.detached: list[str] = []

    def run(self, command, *, timeout=None):
        self.probes.append(command)
        return _Result(ok=self.probe_ok)

    def run_detached(self, command, *, timeout=None):
        self.detached.append(command)
        return self.detached_result


def _runner(*, power_cycle: bool, executor: _Executor, host=None, ac_power_cycle: bool = False):
    """只装配 ``_issue_reboot`` 真正会碰的成员（未绑定方法 + 假 self）。"""
    fake = SimpleNamespace(
        _executor=executor,
        _host=host,
        _entry=SimpleNamespace(
            power_cycle_after_upgrade=power_cycle,
            ac_power_cycle_after_upgrade=ac_power_cycle,
        ),
        _executor_prefix=lambda: "",
    )
    # ``_power_cycle_required`` / ``_ac_power_cycle_required`` 用**真身**（它们读
    # ``_entry``），否则"标记从哪来"这一环就被测试自己替掉了。
    fake._power_cycle_required = lambda: TaskRunner._power_cycle_required(fake)
    fake._ac_power_cycle_required = lambda: TaskRunner._ac_power_cycle_required(fake)
    fake._issue_power_cycle = lambda: TaskRunner._issue_power_cycle(fake)
    fake._try_oob_power_cycle = lambda: TaskRunner._try_oob_power_cycle(fake)
    fake._issue_power_cycle_via_kcs = lambda reason: TaskRunner._issue_power_cycle_via_kcs(
        fake, reason
    )
    return fake


@pytest.fixture(autouse=True)
def _ipmitool_fallback_transport(monkeypatch: pytest.MonkeyPatch) -> None:
    """本文件测的是 ipmitool **兜底**传输（默认传输是 pyghmi，见 test_oob_power.py）。"""
    monkeypatch.setattr(oob_power, "_load_pyghmi_command", lambda: (None, "test: 强制走 ipmitool"))


def test_power_cycle_replaces_shutdown_when_the_plan_says_so() -> None:
    executor = _Executor()
    runner = _runner(power_cycle=True, executor=executor)
    assert TaskRunner._issue_reboot(runner) is True
    assert executor.probes == [HOST_IPMITOOL_PROBE], "断电前必须先探一次工具"
    (issued,) = executor.detached
    assert HOST_POWER_CYCLE_COMMAND in issued
    assert "shutdown -r" not in issued, "声明了掉电重启的设备，热重启一定白做"


def test_plain_reboot_is_untouched() -> None:
    """没声明冷启动的机器：一条多余命令都不发，仍是 ``shutdown -r now``。"""
    executor = _Executor()
    runner = _runner(power_cycle=False, executor=executor)
    assert TaskRunner._issue_reboot(runner) is True
    assert executor.probes == [], "不需要冷启动的机器不该多跑一条探测命令"
    (issued,) = executor.detached
    assert "shutdown -r now" in issued


@pytest.mark.failure_scenario
def test_missing_ipmitool_reports_tool_missing_instead_of_a_host_outage() -> None:
    """被控机没装 ipmitool → **如实报 ``TOOL_MISSING``**，不下发、也不假装下发过。

    只断言"没下发"是不够的：现场看到的会是"重启失败（主机已失联）"，完全猜不到
    真正原因是机器上没装 ipmitool。判据用的是 ``_enter_host_reboot`` 读的那个登记处。
    """
    executor = _Executor(probe_ok=False)
    runner = _runner(power_cycle=True, executor=executor)
    assert TaskRunner._issue_reboot(runner) is False
    assert executor.detached == [], "没有 ipmitool 就一条都不许下发"
    code, message = runner._reboot_dispatch_error
    assert code is ErrorCode.TOOL_MISSING
    assert "ipmitool" in message and "没有下发" in message
    assert "shutdown -r" not in message, "缺工具时不许悄悄退回热重启"


def test_dropped_session_counts_as_dispatched() -> None:
    """掉电会掐断会话：超时 / 无错误码都算**送达**（与 shutdown 同一口径）。"""
    for result in (
        _Result(ok=False, error_code=None, timed_out=True),
        _Result(ok=False, error_code=None),
    ):
        executor = _Executor(detached_result=result)
        assert TaskRunner._issue_reboot(_runner(power_cycle=True, executor=executor)) is True


# ---------------------------------------------------------------------- #
# 2026-10-14：主控带外为主、被控机 KCS 兜底
# ---------------------------------------------------------------------- #
def _bmc_host(address: str | None = "10.0.0.9") -> SimpleNamespace:
    """带 BMC 的假 host：bmc_login() 是模型侧凭据解析的唯一入口。"""
    return SimpleNamespace(
        bmc_address=address,
        bmc_login=lambda: ("ADMIN", "Secr3t"),
    )


def _oob_returns(monkeypatch, *, returncode: int = 0, stderr: str = "") -> list[list[str]]:
    """把主控带外命令的返回值脚本化，并记录每一次 argv。"""
    calls: list[list[str]] = []

    def fake_run_local(command, *, timeout, text=False):
        calls.append(list(command))
        return subprocess.CompletedProcess(
            args=list(command), returncode=returncode, stdout="", stderr=stderr
        )

    monkeypatch.setattr(oob_power, "run_local", fake_run_local)
    return calls


def test_oob_power_cycle_is_used_first_and_skips_kcs(monkeypatch) -> None:
    """配了 BMC 且主控能下发 → 走带外，**不再**去被控机探/跑 KCS。"""
    calls = _oob_returns(monkeypatch)
    executor = _Executor()
    runner = _runner(power_cycle=True, executor=executor, host=_bmc_host())
    assert TaskRunner._issue_reboot(runner) is True
    assert executor.probes == [], "带外成功就不该再探被控机的 ipmitool"
    assert executor.detached == [], "带外成功就不该再走 KCS"
    (argv,) = calls
    assert argv[:3] == ["ipmitool", "-I", "lanplus"]
    assert "Secr3t" not in argv, "口令绝不进 argv（只能走 -f 口令文件）"


def test_oob_failure_falls_back_to_target_kcs(monkeypatch) -> None:
    """带外下发了但失败（BMC 不可达）→ 仍回退被控机 KCS，不直接判失败。"""
    _oob_returns(monkeypatch, returncode=1, stderr="Unable to establish LAN session")
    executor = _Executor()
    runner = _runner(power_cycle=True, executor=executor, host=_bmc_host())
    assert TaskRunner._issue_reboot(runner) is True
    assert executor.probes == [HOST_IPMITOOL_PROBE]
    assert HOST_POWER_CYCLE_COMMAND in executor.detached[0]


def test_missing_local_ipmitool_falls_back_to_target_kcs(monkeypatch) -> None:
    """主控没装 ipmitool → 带外不算尝试过，干净回退 KCS（被控机装了就行）。"""

    def fake_run_local(command, *, timeout, text=False):
        raise FileNotFoundError("ipmitool")

    monkeypatch.setattr(oob_power, "run_local", fake_run_local)
    executor = _Executor()
    runner = _runner(power_cycle=True, executor=executor, host=_bmc_host())
    assert TaskRunner._issue_reboot(runner) is True
    assert executor.probes == [HOST_IPMITOOL_PROBE]


@pytest.mark.failure_scenario
def test_both_channels_failing_reports_both_reasons(monkeypatch) -> None:
    """两条通道都不成时，错误信息必须**同时**给出两边原因。"""
    _oob_returns(monkeypatch, returncode=1, stderr="Unable to establish LAN session")
    executor = _Executor(probe_ok=False)
    runner = _runner(power_cycle=True, executor=executor, host=_bmc_host())
    assert TaskRunner._issue_reboot(runner) is False
    assert executor.detached == []
    code, message = runner._reboot_dispatch_error
    assert code is ErrorCode.TOOL_MISSING
    assert "LAN session" in message, "要带上带外那一路的原因"
    assert "ipmitool" in message, "要带上被控机没工具这一路的原因"


# ---------------------------------------------------------------------- #
# 2026-10-19：带外下发的有界重试 + 发送后真相确认（方案 B）
# ---------------------------------------------------------------------- #
def _script_oob(monkeypatch, results: list) -> list[str]:
    """把 oob_power 的写/读原语脚本化，并记录调用顺序（issue / probe）。"""
    calls: list[str] = []
    queue = list(results)

    def fake_issue(**kwargs: object):
        calls.append("issue")
        return queue.pop(0)

    def fake_probe(**kwargs: object):
        calls.append("probe")
        return oob_power.OobPowerResult(
            attempted=True, ok=True, power_state="on", reason="只读回读"
        )

    monkeypatch.setattr(oob_power, "issue_power_cycle", fake_issue)
    monkeypatch.setattr(oob_power, "probe_power_state", fake_probe)
    return calls


def test_oob_is_retried_when_the_request_never_left_the_controller(monkeypatch) -> None:
    """resend_safe=True 的失败（建链失败）→ 有界重试；第 2 次成功即收口，不再走 KCS。"""
    failed = oob_power.OobPowerResult(attempted=True, ok=False, resend_safe=True, reason="建链失败")
    ok = oob_power.OobPowerResult(attempted=True, ok=True, reason="ok")
    calls = _script_oob(monkeypatch, [failed, ok])
    executor = _Executor()
    runner = _runner(power_cycle=True, executor=executor, host=_bmc_host())

    assert TaskRunner._issue_reboot(runner) is True
    assert executor.probes == [], "带外第 2 次成功，不该再探被控机"
    assert executor.detached == []
    assert calls == ["issue", "issue"]


def test_oob_is_not_resent_when_the_request_may_have_taken_effect(monkeypatch) -> None:
    """resend_safe=False（已上路、回包丢了）→ **绝不用 KCS 补发**，按已下发收口。"""
    uncertain = oob_power.OobPowerResult(
        attempted=True, ok=False, resend_safe=False, reason="对端无回应"
    )
    calls = _script_oob(monkeypatch, [uncertain])
    executor = _Executor()
    runner = _runner(power_cycle=True, executor=executor, host=_bmc_host())

    assert TaskRunner._issue_reboot(runner) is True
    assert executor.probes == [] and executor.detached == [], "不确定是否已生效时不许再发"
    assert calls == ["issue", "probe"], "只读回读做真相确认，不盲重发"
    assert runner._reboot_dispatch_note, "未确认的结论要能进事件流/日志"


def test_oob_unavailable_retries_then_falls_back_to_kcs(monkeypatch) -> None:
    """带外一直不可用（resend_safe=True）→ 重试后有界放弃，干净回退被控机 KCS。"""
    unavailable = oob_power.OobPowerResult(
        attempted=False, ok=False, resend_safe=True, reason="主控没通道"
    )
    _script_oob(monkeypatch, [unavailable] * 5)
    executor = _Executor()
    runner = _runner(power_cycle=True, executor=executor, host=_bmc_host())

    assert TaskRunner._issue_reboot(runner) is True
    assert executor.probes == [HOST_IPMITOOL_PROBE]
    assert HOST_POWER_CYCLE_COMMAND in executor.detached[0]


def test_oob_retry_is_bounded(monkeypatch) -> None:
    """重试**有界**：带外全失败时恰好调用 OOB_POWER_CYCLE_ATTEMPTS 次。"""
    from firmware_manager.core.executor.runner import OOB_POWER_CYCLE_ATTEMPTS

    unavailable = oob_power.OobPowerResult(
        attempted=False, ok=False, resend_safe=True, reason="主控没通道"
    )
    queue = [unavailable] * 10
    calls: list[int] = []

    def fake_issue(**kwargs: object):
        calls.append(1)
        return queue.pop(0)

    monkeypatch.setattr(oob_power, "issue_power_cycle", fake_issue)
    monkeypatch.setattr(
        oob_power,
        "probe_power_state",
        lambda **kw: oob_power.OobPowerResult(attempted=True, ok=True, reason="ok"),
    )
    executor = _Executor()
    assert TaskRunner._issue_reboot(_runner(power_cycle=True, executor=executor, host=_bmc_host()))
    assert len(calls) == OOB_POWER_CYCLE_ATTEMPTS
