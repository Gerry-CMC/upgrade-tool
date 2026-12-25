"""``drivers/reboot.py``：安装后重启（下发 → 下行门 → 等回环）—— SSH / 执行器 / 探针全打桩。

钉住五件事（都是现场踩过或极易写错的）：

1. 重启命令必须 ``sudo -n bash -c '…nohup shutdown -r now…; echo submitted'``（带空格 + 哨兵）；
2. **下行门**：``shutdown`` 是异步的 —— 命令刚下发时 SSH 还通，必须先观测到离线再等回环；
3. 下行门预算 = ``reboot_timeout`` 的 1/6，夹在 [30, 120]（与固件 runner 同口径）；
4. 回环等待用 ``reboot_timeout`` 的**剩余**预算，且必须判 ``LivenessProbeResult.reachable``
   （dataclass 恒真 —— ``if result:`` 会让超时永远测不到）；
5. 失败一律返回 ``(False, 说明)``，不抛异常（调用方据此把已装任务改判 ``REBOOT_TIMEOUT``）。
"""

from __future__ import annotations

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import ErrorCode, LivenessState
from firmware_manager.core.models.adapter_result import AdapterResult
from firmware_manager.core.models.host import Host
from firmware_manager.drivers import reboot as reboot_module
from firmware_manager.drivers.reboot import down_gate_budget, reboot_host
from firmware_manager.transport.executor import CommandResult
from firmware_manager.transport.liveness import LivenessProbeResult


def _host() -> Host:
    return Host(
        id="srv-001", hostname="srv-001", address="10.0.0.11", port=22, username="root", enabled=True
    )


def _probe(reachable: bool) -> LivenessProbeResult:
    state = LivenessState.SSH_UP if reachable else LivenessState.ALL_DOWN
    return LivenessProbeResult(host_id="srv-001", state=state, ssh_up=reachable, ping_up=reachable)


class _FakeClock:
    """单调时钟假件：``sleep`` 直接推进时间（测试不真等 30~120 秒）。"""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += max(seconds, 1.0)


class _FakeSSH:
    mode = "ok"
    instances: list[_FakeSSH] = []

    def __init__(self, host: Host, settings: Settings) -> None:
        self.host = host
        self.closed = False
        _FakeSSH.instances.append(self)

    def connect(self) -> AdapterResult:
        if _FakeSSH.mode == "fail":
            return AdapterResult.blocked(ErrorCode.SSH_CONNECT_FAILED, "建连超时")
        return AdapterResult.ok(message="ok")

    def privilege_prefix(self) -> str:
        return "sudo -n"

    def close(self) -> None:
        self.closed = True


class _FakeRemoteExecutor:
    calls: list[tuple[str, int | None]] = []
    result: CommandResult | None = None

    def __init__(self, ssh: _FakeSSH, settings: Settings) -> None:
        pass

    def run_detached(self, command: str, *, timeout: int | None = None) -> CommandResult:
        _FakeRemoteExecutor.calls.append((command, timeout))
        if _FakeRemoteExecutor.result is not None:
            return _FakeRemoteExecutor.result
        return CommandResult(command=command, return_code=0, stdout="submitted\n")


class _FakeProber:
    """``probe`` 按 ``script`` 逐个吐结果（用尽后重复最后一个）；记录回环等待的超时入参。"""

    script: list[bool] = []
    wait_result: bool = True
    probe_calls: int = 0
    wait_timeouts: list[int] = []

    def __init__(self, settings: Settings) -> None:
        pass

    def probe(self, host: Host) -> LivenessProbeResult:
        _FakeProber.probe_calls += 1
        index = min(_FakeProber.probe_calls - 1, len(_FakeProber.script) - 1)
        return _probe(_FakeProber.script[index])

    def wait_until_reachable(self, host: Host, *, timeout_seconds: int) -> LivenessProbeResult:
        _FakeProber.wait_timeouts.append(timeout_seconds)
        return _probe(_FakeProber.wait_result)


@pytest.fixture
def stubbed(monkeypatch: pytest.MonkeyPatch):
    """打桩 SSH / 执行器 / 探针 / 时钟；每个用例拿一份干净的 Settings 与假时钟。"""
    _FakeSSH.mode = "ok"
    _FakeSSH.instances = []
    _FakeRemoteExecutor.calls = []
    _FakeRemoteExecutor.result = None
    _FakeProber.script = [True, False]
    _FakeProber.wait_result = True
    _FakeProber.probe_calls = 0
    _FakeProber.wait_timeouts = []
    clock = _FakeClock()
    monkeypatch.setattr(reboot_module, "SSHManager", _FakeSSH)
    monkeypatch.setattr(reboot_module, "RemoteExecutor", _FakeRemoteExecutor)
    monkeypatch.setattr(reboot_module, "LivenessProber", _FakeProber)
    monkeypatch.setattr(reboot_module, "time", clock)
    return clock, Settings()


def test_down_gate_budget_is_reboot_timeout_over_six_clamped() -> None:
    settings = Settings()  # reboot_timeout 默认 900s → 900//6=150 → 夹到 120
    assert down_gate_budget(settings) == 120
    tight = settings.model_copy(
        update={"timeout": settings.timeout.model_copy(update={"reboot_timeout": 60})}
    )
    assert down_gate_budget(tight) == 30  # 60//6=10 → 夹到 30


def test_reboot_host_issues_shutdown_then_waits_for_host_to_come_back(stubbed) -> None:
    clock, settings = stubbed
    ok, note = reboot_host(_host(), settings)
    assert ok is True, note
    assert "已重启并回环" in note
    # ① 下发：带提权空格的 bash -c + nohup shutdown + 哨兵，走 run_detached
    assert len(_FakeRemoteExecutor.calls) == 1
    command, timeout = _FakeRemoteExecutor.calls[0]
    assert command.startswith("sudo -n bash -c '")
    assert "nohup shutdown -r now" in command and "echo submitted" in command
    assert timeout == 60
    # ② 下行门：先看到在线、再看到离线（时钟被 sleep 推进，没有真等）
    assert _FakeProber.probe_calls >= 2
    assert clock.slept and sum(clock.slept) >= 1.0
    # ③ 回环等待：预算 ≤ reboot_timeout（扣掉了下行门已用时间）
    assert len(_FakeProber.wait_timeouts) == 1
    assert 0 < _FakeProber.wait_timeouts[0] <= int(settings.timeout.reboot_timeout)
    # ④ SSH 连接一定被关掉（不泄漏会话）
    assert _FakeSSH.instances and all(inst.closed for inst in _FakeSSH.instances)


def test_reboot_host_fails_when_host_never_goes_down(stubbed) -> None:
    """重启命令下发后主机一直在线（重启没生效）→ 不得当成已回环。"""
    _, settings = stubbed
    _FakeProber.script = [True]  # 一直可达
    ok, note = reboot_host(_host(), settings)
    assert ok is False
    assert "未观测到主机离线" in note
    assert _FakeProber.wait_timeouts == []  # 下行门没过，不进上行等待


def test_reboot_host_fails_when_host_does_not_come_back(stubbed) -> None:
    _, settings = stubbed
    _FakeProber.script = [False]
    _FakeProber.wait_result = False
    ok, note = reboot_host(_host(), settings)
    assert ok is False
    assert "未回环" in note
    assert _FakeProber.wait_timeouts and _FakeProber.wait_timeouts[0] > 0


def test_reboot_host_reports_connect_failure_without_issuing_command(stubbed) -> None:
    _, settings = stubbed
    _FakeSSH.mode = "fail"
    ok, note = reboot_host(_host(), settings)
    assert ok is False
    assert "重启命令未下发" in note and "建连超时" in note
    assert _FakeRemoteExecutor.calls == []
    assert _FakeProber.probe_calls == 0


def test_reboot_host_reports_dispatch_failure(stubbed) -> None:
    """下发命令本身传输层报错（error_code 非空且非 0 rc）→ 报下发失败，不进等待。"""
    _, settings = stubbed
    _FakeRemoteExecutor.result = CommandResult(
        command="x",
        return_code=1,
        stderr="sudo：需要密码",
        error_code=ErrorCode.SSH_CONNECT_FAILED,
    )
    ok, note = reboot_host(_host(), settings)
    assert ok is False
    assert "重启命令下发失败" in note and "需要密码" in note
    assert _FakeProber.probe_calls == 0


def test_reboot_host_accepts_session_cut_after_shutdown(stubbed) -> None:
    """重启会切断会话：``timed_out`` / 非 0 退出码（无传输错误）也算「已下发」。"""
    _, settings = stubbed
    _FakeProber.script = [True, False]
    _FakeRemoteExecutor.result = CommandResult(command="x", return_code=255, timed_out=True)
    ok, note = reboot_host(_host(), settings)
    assert ok is True, note
