"""重启等待的**判定逻辑**（现场回归：机器早已重启进系统，状态还卡在等待重启/重启中）。

现场事故链（2026-09-24，JOB-20260924T065757-GERRY-PC-001）：

1. ``TaskRunner._wait_until_reachable`` 调 ``LivenessProber.wait_until_reachable`` 时
   把关键字写成 ``timeout=``，而签名是 ``timeout_seconds=`` —— 于是**每一次**主机级
   重启都抛 ``TypeError``，重启等待从未真正执行过；
2. 该调用点在主机屏障（``_reboot_hosts_after_upgrade``）里，**不在**
   ``TaskRunner.run()`` 的异常收口范围内，异常直接穿透整轮 Job；
3. 挂起在 ``REBOOT_PENDING`` 的 Task 永远落不了 ``final_state`` ——
   界面上就是"机器已经重启进系统了，状态还停在等待重启/重启中"。

本文件钉住三件事：

* ``_wait_until_reachable`` 能真的跑通（关键字/返回值口径），且**先确认机器掉线**
  再等回环（否则第一次探测会因为"shutdown 还没生效"而立刻判已回环）；
* ``JobOrchestrator._reboot_first`` 把重启异常收口成终态，而不是让整轮 Job 崩掉；
* 失败时的证据（三通道探测结论）会写进等待说明，供日志/事件流回查。
"""

from __future__ import annotations

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import LivenessState, TaskFsmState
from firmware_manager.core.executor.runner import TaskRunner
from firmware_manager.core.models.host import Host
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.transport.liveness import LivenessProbeResult

pytestmark = pytest.mark.failure_scenario


# ---------------------------------------------------------------------- #
# 时间替身：下行门最短预算 30s，真等会把用例拖成"慢测试"
# ---------------------------------------------------------------------- #
class _FakeClock:
    """只推进 ``sleep`` 的假时钟 —— 让"等 30 秒"在用例里瞬间走完。"""

    def __init__(self) -> None:
        self.now = 0.0
        self.slept: list[float] = []

    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.slept.append(seconds)
        self.now += max(0.0, float(seconds))


@pytest.fixture(autouse=True)
def fake_clock(monkeypatch: pytest.MonkeyPatch) -> _FakeClock:
    """替换 runner 模块里的 ``time``（该模块所有等待都走它）。"""
    from firmware_manager.core.executor import runner as runner_module

    clock = _FakeClock()
    monkeypatch.setattr(runner_module, "time", clock)
    return clock


# ---------------------------------------------------------------------- #
# 替身
# ---------------------------------------------------------------------- #
class _FakeProber:
    """按脚本吐探测结果的替身（不碰网络）。

    ``script`` 是 ``LivenessState`` 序列，超出长度后一直返回最后一个。
    记录每次 ``wait_until_reachable`` 收到的关键字 —— **这正是当年写错的那个参数**。
    """

    def __init__(self, script: list[LivenessState], *, settings=None) -> None:
        self._script = script or [LivenessState.SSH_UP]
        self._index = 0
        self.wait_calls: list[dict] = []
        self.probe_calls = 0
        self.instances: list[_FakeProber] = []
        _FakeProber.last = self  # type: ignore[attr-defined]

    # 与真实 LivenessProber 同形
    def probe(self, host, ssh=None) -> LivenessProbeResult:
        self.probe_calls += 1
        return self._result()

    def wait_until_reachable(self, host, *, timeout_seconds: int) -> LivenessProbeResult:
        self.wait_calls.append({"host": host, "timeout_seconds": timeout_seconds})
        self._index = min(self._index + 1, len(self._script) - 1)
        return self._result()

    def _result(self) -> LivenessProbeResult:
        state = self._script[min(self._index, len(self._script) - 1)]
        return LivenessProbeResult(
            host_id="srv003",
            state=state,
            ssh_up=state is LivenessState.SSH_UP,
            ping_up=state in (LivenessState.SSH_UP, LivenessState.PING_UP),
            oob_ping_up=None,
            power_on=None,
        )


def _runner(*, reboot_timeout: int = 900, rescan: int = 30) -> TaskRunner:
    """只装 ``_wait_until_reachable`` 需要的两个字段（该方法不碰 Runner 其余部分）。

    ``Settings`` 是 ``frozen=True`` 的 pydantic 模型 → 只能 ``model_copy(update=...)``。
    """
    runner = TaskRunner.__new__(TaskRunner)
    settings = Settings()
    timeout = settings.timeout.model_copy(
        update={"reboot_timeout": reboot_timeout, "device_lost_rescan_interval": rescan}
    )
    runner._settings = settings.model_copy(update={"timeout": timeout})
    runner._host = Host(id="srv003", hostname="srv003", address="10.0.0.13", username="root")
    return runner


@pytest.fixture
def fake_prober(monkeypatch: pytest.MonkeyPatch):
    """把 ``LivenessProber`` 换成替身；返回"按脚本造替身"的工厂。"""

    def install(script: list[LivenessState]) -> type[_FakeProber]:
        def factory(_settings=None):
            return _FakeProber(script)

        monkeypatch.setattr("firmware_manager.transport.liveness.LivenessProber", factory)
        return _FakeProber

    return install


# ================================================================== #
# 1. 关键字 / 返回值口径（当年就死在这里）
# ================================================================== #
def test_wait_until_reachable_uses_timeout_seconds_keyword(fake_prober) -> None:
    """必须用 ``timeout_seconds=`` 调探测 —— 写成 ``timeout=`` 会抛 TypeError。

    这是本文件的**核心回归**：真实事故里它抛 ``TypeError``，重启等待从未跑过。
    """
    cls = fake_prober([LivenessState.SSH_UP])
    runner = _runner(reboot_timeout=900)

    assert runner._wait_until_reachable() is True
    calls = cls.last.wait_calls
    assert calls, "必须真的调用过探测（抛异常时这里会是空的）"
    assert calls[0]["timeout_seconds"] >= 0, "关键字必须是 timeout_seconds"
    assert calls[0]["host"].id == "srv003"


def test_wait_until_reachable_returns_bool_not_dataclass(fake_prober) -> None:
    """返回**布尔**：直接返回探测结果对象的话 ``if result:`` 恒为真，超时检测不到。"""
    fake_prober([LivenessState.ALL_DOWN])
    runner = _runner(reboot_timeout=0, rescan=5)

    result = runner._wait_until_reachable()
    assert isinstance(result, bool)
    assert result is False


# ================================================================== #
# 2. 下行门：先等机器掉线，再等回环
# ================================================================== #
def test_down_gate_probes_before_waiting_for_return(fake_prober) -> None:
    """机器一直可达时，**下行门**要先探一次，并如实记下"没观测到掉线"。

    没有这一步，``shutdown -r now`` 返回后的第一次探测会因为"内核还在关服务、
    SSH 仍可用"而立刻判"已回环"，工具随即在机器真正断电那一刻去重连 → 必然失败。
    """
    cls = fake_prober([LivenessState.SSH_UP])
    runner = _runner(reboot_timeout=900, rescan=5)

    assert runner._wait_until_reachable() is True
    assert cls.last.probe_calls >= 1, "下行门必须自己探一次（不能只看 wait 的返回值）"
    note = runner._last_reboot_note
    assert "未观测到主机离线" in note


def test_down_gate_records_observed_outage(fake_prober) -> None:
    """机器确实掉线（``ALL_DOWN``）→ 等待说明里写明"已观测到主机离线（重启已生效）"。"""
    fake_prober([LivenessState.ALL_DOWN, LivenessState.SSH_UP])
    runner = _runner(reboot_timeout=900, rescan=5)

    assert runner._wait_until_reachable() is True
    assert "已观测到主机离线" in runner._last_reboot_note


def test_wait_note_carries_three_channel_evidence(fake_prober) -> None:
    """等待说明必须带三通道证据：只看 SSH 会把"网络通但 sshd 没起"判成没回来。"""
    fake_prober([LivenessState.PING_UP])
    runner = _runner(reboot_timeout=0, rescan=5)

    runner._wait_until_reachable()
    note = runner._last_reboot_note
    assert "SSH=" in note and "带内 Ping=" in note
    assert LivenessState.PING_UP.value in note


# ================================================================== #
# 3. 主机屏障处的异常收口（异常不得让挂起 Task 落不了盘）
# ================================================================== #
class _StubRunner:
    """只实现 ``_reboot_first`` 用到的两个入口。"""

    def __init__(self, *, boom: bool) -> None:
        self.boom = boom
        self.crashed: list[tuple[UpgradeTask, BaseException]] = []

    def run_host_reboot(self, task: UpgradeTask) -> UpgradeTask:
        if self.boom:
            msg = (
                "LivenessProber.wait_until_reachable() got an unexpected keyword argument 'timeout'"
            )
            raise TypeError(msg)
        return task.model_copy(update={"state": "WAIT_REBOOT"})

    def settle_crash(self, task: UpgradeTask, exc: BaseException) -> UpgradeTask:
        self.crashed.append((task, exc))
        return task.model_copy(update={"final_state": "FAILED"})


def _pending_task() -> UpgradeTask:
    """挂在主机屏障上的 Task（flash 已完成、等本机其他设备一起重启）。"""
    return UpgradeTask(
        task_id="TASK-001",
        job_id="JOB-20260924T065757-GERRY-PC-001",
        host_id="srv-003",
        device_id="d-0000_81_00_0",
    ).model_copy(update={"state": TaskFsmState.REBOOT_PENDING})


def test_reboot_first_returns_task_on_success() -> None:
    """正常路径：原样返回 ``run_host_reboot`` 的结果，不误触发收口。"""
    from firmware_manager.core.orchestrator import JobOrchestrator

    runner = _StubRunner(boom=False)
    result = JobOrchestrator._reboot_first(runner, _pending_task())

    assert result.state == "WAIT_REBOOT"
    assert runner.crashed == []


def test_reboot_first_settles_crash_instead_of_propagating() -> None:
    """异常必须在此收口 —— 穿透出去会让挂起 Task 永远落不了 ``final_state``。"""
    from firmware_manager.core.orchestrator import JobOrchestrator

    runner = _StubRunner(boom=True)
    result = JobOrchestrator._reboot_first(runner, _pending_task())

    assert runner.crashed, "异常必须交给 settle_crash"
    assert result.final_state == "FAILED", "收口后必须是终态，而不是继续挂在 REBOOT_PENDING"
    assert "unexpected keyword argument" in str(runner.crashed[0][1])
