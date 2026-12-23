"""生效方式「AC 完全掉电」的执行口径（2026-10-23）。

用户口径：

> 生效方式增加：AC完全掉电；逻辑为：更新完等待用户掉电再上电，不下发重启命令。

**两段独立预算**（2026-10-27 用户口径：刷完等 AC 掉电默认 15 分钟 → 60 分钟，
**检测到掉电后的逻辑不变**）：

* 等现场拔电：``settings.timeout.ac_power_off_timeout``，默认 **3600 秒（60 分钟）**
  —— 拔电是人的动作，人还没走到机器前就不能算超时；
* 确认离线后等回环：``settings.timeout.reboot_timeout``，默认 **900 秒（15 分钟）**，
  且**重新起算满额**（与本次改动前完全一致）。

见 ``constants.DEFAULT_AC_POWER_OFF_TIMEOUT_SECONDS`` / ``DEFAULT_REBOOT_TIMEOUT_SECONDS``
与 ``runner._wait_until_reachable``。

三件事必须钉住：

1. **计划期**：AC 盖到本机每一条，且**压过** power_cycle_after_upgrade（AC 更强
   且不需要任何通道）；冷启动通道预检对 AC 条目不该生效；
2. **执行期一条命令都不发** —— 既不 shutdown -r，也不 chassis power cycle；
3. **等待期必须先观测到离线**，否则"机器一直通电"会被 wait_until_reachable
   当成"已经回环"。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import Activation, PlanAction, TaskFsmState
from firmware_manager.core.executor.runner import TaskRunner
from firmware_manager.core.models.manifest import FirmwareManifest
from firmware_manager.core.models.plan import UpgradePlanEntry
from firmware_manager.core.models.task import UpgradeTask
from firmware_manager.core.planner.reboot_policy import (
    apply_host_reboot_policy,
    host_ac_power_cycle_hosts,
)
from firmware_manager.core.preflight.checks import PreflightEngine
from firmware_manager.core.verify.verifier import VerifyEngine

_SHA = "a" * 64


# ---------------------------------------------------------------------- #
# 1. 计划期：主机取最强，AC 压过自动冷启动
# ---------------------------------------------------------------------- #
def _entry(
    *,
    index: int,
    host_id: str = "srv-001",
    ac: bool = False,
    power_cycle: bool = False,
    reboot: bool = True,
) -> UpgradePlanEntry:
    return UpgradePlanEntry(
        host_id=host_id,
        device_id=f"d-{host_id}-{index}",
        pci_address="0000:41:00.0",
        current_version="1.0",
        target_version="2.0",
        firmware_id="firmware-x",
        firmware_sha256=_SHA,
        action=PlanAction.UPGRADE,
        reboot_after_upgrade=reboot,
        power_cycle_after_upgrade=power_cycle,
        ac_power_cycle_after_upgrade=ac,
    )


def test_host_ac_power_cycle_hosts_is_a_union() -> None:
    entries = [
        _entry(index=0, host_id="h1", ac=True),
        _entry(index=1, host_id="h1"),
        _entry(index=2, host_id="h2", power_cycle=True),
    ]
    assert host_ac_power_cycle_hosts(entries) == {"h1"}


def test_apply_host_policy_promotes_the_whole_host_to_ac() -> None:
    """同机只要一张卡要 AC 拔电，整机按 AC；并清掉自动下发标志。"""
    entries = [
        _entry(index=0, host_id="h1", power_cycle=True),
        _entry(index=1, host_id="h1", ac=True),
        _entry(index=2, host_id="h1"),
        _entry(index=3, host_id="h2", power_cycle=True),
    ]
    result = apply_host_reboot_policy(entries)

    h1 = [entry for entry in result if entry.host_id == "h1"]
    assert all(entry.ac_power_cycle_after_upgrade for entry in h1)
    assert not any(entry.power_cycle_after_upgrade for entry in h1), (
        "AC 更强：留着自动下发标志会凭空触发冷启动通道预检并真的发出 power cycle"
    )

    h2 = [entry for entry in result if entry.host_id == "h2"]
    assert all(entry.power_cycle_after_upgrade for entry in h2)
    assert not any(entry.ac_power_cycle_after_upgrade for entry in h2)


def test_apply_host_policy_veto_still_wins_over_ac() -> None:
    """操作员选「不重启」时 AC 也不触发（沿用 power_cycle_required 的触发口径）。"""
    entries = [
        _entry(index=0, host_id="h1", ac=True, reboot=False),
        _entry(index=1, host_id="h1", ac=True),
    ]
    result = apply_host_reboot_policy(entries)
    assert not any(entry.reboot_after_upgrade for entry in result)


# ---------------------------------------------------------------------- #
# 2. 执行期：一条命令都不发
# ---------------------------------------------------------------------- #
class _Executor:
    """记录下发了什么；AC 口径下它必须**一条都收不到**。"""

    def __init__(self) -> None:
        self.probes: list[str] = []
        self.detached: list[str] = []

    def run(self, command: str, *, timeout: int | None = None) -> Any:
        self.probes.append(command)
        return SimpleNamespace(ok=True, error_code=None, timed_out=False)

    def run_detached(self, command: str, *, timeout: int | None = None) -> Any:
        self.detached.append(command)
        return SimpleNamespace(ok=True, error_code=None, timed_out=False)


def _reboot_runner(*, ac: bool, power_cycle: bool, executor: _Executor) -> Any:
    fake = SimpleNamespace(
        _executor=executor,
        _host=SimpleNamespace(id="srv-001"),
        _entry=SimpleNamespace(
            power_cycle_after_upgrade=power_cycle,
            ac_power_cycle_after_upgrade=ac,
        ),
        _executor_prefix=lambda: "",
    )
    fake._power_cycle_required = lambda: TaskRunner._power_cycle_required(fake)
    fake._ac_power_cycle_required = lambda: TaskRunner._ac_power_cycle_required(fake)
    return fake


def test_ac_mode_dispatches_nothing_at_all() -> None:
    executor = _Executor()
    runner = _reboot_runner(ac=True, power_cycle=False, executor=executor)

    assert TaskRunner._issue_reboot(runner) is True
    assert executor.probes == [], "AC 完全掉电连 ipmitool 都不探，更不该下发任何命令"
    assert executor.detached == [], "绝不许发 shutdown -r，也不许发 chassis power cycle"
    assert "不下发任何重启/冷启动命令" in runner._reboot_dispatch_note
    assert "AC" in runner._reboot_dispatch_note


def test_ac_wins_over_auto_power_cycle_at_execution() -> None:
    """计划条目万一两个标志都为真（手改计划 / 旧产物），执行期也必须按 AC 走。"""
    executor = _Executor()
    runner = _reboot_runner(ac=True, power_cycle=True, executor=executor)

    assert TaskRunner._issue_reboot(runner) is True
    assert executor.probes == []
    assert executor.detached == []


# ---------------------------------------------------------------------- #
# 3. 刷前预检：AC 不需要通道，门禁不该生效
# ---------------------------------------------------------------------- #
def test_cold_boot_channel_gate_skips_ac_entries(monkeypatch: pytest.MonkeyPatch) -> None:
    from firmware_manager.core import oob_power

    called: list[int] = []
    monkeypatch.setattr(
        oob_power,
        "probe_power_state",
        lambda **kw: called.append(1) or None,
    )
    engine = PreflightEngine(
        settings=Settings(), executor=SimpleNamespace(run=lambda *a, **k: None)
    )
    entry = SimpleNamespace(
        power_cycle_after_upgrade=True,
        ac_power_cycle_after_upgrade=True,
    )
    assert engine._check_cold_boot_channel(host=SimpleNamespace(), entry=entry) is None
    assert called == [], "AC 不下发命令，就不该去探任何冷启动通道"


# ---------------------------------------------------------------------- #
# 4. 等待期：必须先观测到离线
# ---------------------------------------------------------------------- #
def _fake_runner_with_settings(*, timeout: int = 1, ac_timeout: int | None = None) -> Any:
    """替身：两段预算默认都是 1 秒（下行门 / 上行等待各一份）。

    ``_deadline=None`` 对应当前 Task 没有总超时（纯等待用例）—— 真实 Runner 上它是
    “本 Task 的截止时刻”，AC 下行门后会被补回已耗时间（见 ``_wait_until_reachable``）。
    """
    fake = SimpleNamespace(
        _settings=SimpleNamespace(
            timeout=SimpleNamespace(
                reboot_timeout=timeout,
                ac_power_off_timeout=timeout if ac_timeout is None else ac_timeout,
                device_lost_rescan_interval=5,
            )
        ),
        _host=SimpleNamespace(id="srv-001"),
        _deadline=None,
    )
    fake._describe_reboot_wait = TaskRunner._describe_reboot_wait
    # SimpleNamespace 不把函数当方法绑定 —— 必须显式把 self 绑回去。
    fake._ac_power_off_timeout = lambda: TaskRunner._ac_power_off_timeout(fake)
    fake._down_gate_budget = lambda *, require_down: TaskRunner._down_gate_budget(
        fake, require_down=require_down
    )
    return fake


def test_manual_ac_wait_fails_when_the_host_never_powers_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """一直通电不等于已经回环。人员没拔电时必须如实收口，不能判成功。"""
    from firmware_manager.transport import liveness

    class _AlwaysUp:
        def __init__(self, settings: Any) -> None:
            pass

        def probe(self, host: Any) -> Any:
            return SimpleNamespace(reachable=True)

        def wait_until_reachable(self, host: Any, *, timeout_seconds: int) -> Any:
            raise AssertionError("没观测到离线就不该进入上行等待")

    monkeypatch.setattr(liveness, "LivenessProber", _AlwaysUp)
    fake = _fake_runner_with_settings()

    assert TaskRunner._wait_until_reachable(fake, require_down=True) is False
    assert "未观测到主机离线" in fake._last_reboot_note
    assert "AC 完全掉电" in fake._last_reboot_note
    assert fake._last_wait_went_down is False


def test_manual_ac_wait_succeeds_after_offline_then_online(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """观测到离线后，上行预算**重新起算满额**（不是扣掉等拔电用掉的时间）。

    与自动重启的区别就在这里：现场走过去拔电的时间不该吃掉等开机的时间。
    """
    from firmware_manager.transport import liveness

    made: list[Any] = []

    class _DownThenUp:
        def __init__(self, settings: Any) -> None:
            self.calls = 0
            self.uplink_timeout: int | None = None
            made.append(self)

        def probe(self, host: Any) -> Any:
            self.calls += 1
            return SimpleNamespace(reachable=self.calls == 1)  # 第一次在线，随后观测到离线

        def wait_until_reachable(self, host: Any, *, timeout_seconds: int) -> Any:
            self.uplink_timeout = timeout_seconds
            return SimpleNamespace(
                reachable=True,
                state=SimpleNamespace(value="SSH_UP"),
                ssh_up=True,
                ping_up=True,
            )

    monkeypatch.setattr(liveness, "LivenessProber", _DownThenUp)
    fake = _fake_runner_with_settings()  # reboot_timeout=1s，下行门必然吃掉整段预算

    assert TaskRunner._wait_until_reachable(fake, require_down=True) is True
    assert "已观测到主机离线" in fake._last_reboot_note
    assert fake._last_wait_went_down is True
    # 旧口径（两段共用一条总预算）这里只剩 ~0s；新口径重新给满 1s。
    assert made[0].uplink_timeout == 1


def test_ac_wait_reports_down_observed_once_before_the_up_gate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """观测到离线的那一刻要**回调一次**：上层据此把状态从「等拔电」推进到「等回环」。

    2026-10-24 现场（JOB-20261024T010313）：两段在同一个状态里跑完，界面上只有一个
    不换挡的秒表 —— 现场拔完电盯着不断增长的"已等待"，无从知道工具到底看没看见掉电，
    也就不知道该不该上电。
    """
    from firmware_manager.transport import liveness

    class _DownThenUp:
        def __init__(self, settings: Any) -> None:
            self.calls = 0

        def probe(self, host: Any) -> Any:
            self.calls += 1
            return SimpleNamespace(reachable=self.calls == 1)  # 第一次在线，随后观测到离线

        def wait_until_reachable(self, host: Any, *, timeout_seconds: int) -> Any:
            return SimpleNamespace(
                reachable=True,
                state=SimpleNamespace(value="SSH_UP"),
                ssh_up=True,
                ping_up=True,
            )

    monkeypatch.setattr(liveness, "LivenessProber", _DownThenUp)
    fake = _fake_runner_with_settings()
    seen: list[str] = []

    assert (
        TaskRunner._wait_until_reachable(
            fake, require_down=True, on_down_observed=lambda: seen.append("down")
        )
        is True
    )
    assert seen == ["down"], "观测到离线后必须回调，且只能回调一次"


def test_ac_wait_never_calls_back_when_no_power_off_is_seen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """没观测到离线 → **不许**回调：上层靠它换挡，没换挡就不能宣称"已断电"。"""
    from firmware_manager.transport import liveness

    class _AlwaysUp:
        def __init__(self, settings: Any) -> None:
            pass

        def probe(self, host: Any) -> Any:
            return SimpleNamespace(reachable=True)

        def wait_until_reachable(self, host: Any, *, timeout_seconds: int) -> Any:
            raise AssertionError("没观测到离线就不该进入上行等待")

    monkeypatch.setattr(liveness, "LivenessProber", _AlwaysUp)
    fake = _fake_runner_with_settings()
    seen: list[str] = []

    assert (
        TaskRunner._wait_until_reachable(
            fake, require_down=True, on_down_observed=lambda: seen.append("down")
        )
        is False
    )
    assert seen == []
    assert fake._last_wait_went_down is False


def test_auto_reboot_still_shares_one_total_budget(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """自动重启 / 冷启动不受本次改动影响：下行门吃掉的时间仍从总预算里扣。"""
    from firmware_manager.transport import liveness

    made: list[Any] = []

    class _DownThenUp:
        def __init__(self, settings: Any) -> None:
            self.calls = 0
            self.uplink_timeout: int | None = None
            made.append(self)

        def probe(self, host: Any) -> Any:
            self.calls += 1
            return SimpleNamespace(reachable=self.calls == 1)

        def wait_until_reachable(self, host: Any, *, timeout_seconds: int) -> Any:
            self.uplink_timeout = timeout_seconds
            return SimpleNamespace(
                reachable=True,
                state=SimpleNamespace(value="SSH_UP"),
                ssh_up=True,
                ping_up=True,
            )

    monkeypatch.setattr(liveness, "LivenessProber", _DownThenUp)
    fake = _fake_runner_with_settings(timeout=60)

    assert TaskRunner._wait_until_reachable(fake) is True
    assert made[0].uplink_timeout is not None
    assert 0 < made[0].uplink_timeout < 60, "下行门用掉的时间必须从总预算里扣掉"


def test_down_gate_budget_splits_ac_wait_from_the_reboot_wait() -> None:
    """两段预算必须分开：等拔电 = ``ac_power_off_timeout``；自动重启仍取 1/6。

    负向：把 ``_down_gate_budget`` 改回恒读 ``reboot_timeout``，第一行立刻红 ——
    现场就只有 15 分钟走到机器前拔电，2026-10-27 用户口径不成立。
    """
    fake = _fake_runner_with_settings(timeout=600, ac_timeout=3600)
    assert TaskRunner._down_gate_budget(fake, require_down=True) == 3600
    assert TaskRunner._down_gate_budget(fake, require_down=False) == 100, "600 // 6"

    # 自动重启的夹取区间没变：[30, 120]（900 // 6 = 150 被夹到 120）
    assert (
        TaskRunner._down_gate_budget(
            _fake_runner_with_settings(timeout=900, ac_timeout=3600), require_down=False
        )
        == 120
    )
    assert (
        TaskRunner._down_gate_budget(
            _fake_runner_with_settings(timeout=60, ac_timeout=3600), require_down=False
        )
        == 30
    )


def test_ac_down_gate_does_not_eat_the_task_deadline(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """现场拔电用掉的时间要补回 Task 自己的截止时刻。

    用户口径是「检测到掉电后逻辑不变」：``_deadline`` 只约束工具侧的刷后稳定期与
    版本重读重试，不能让“人走得慢”的等拔电时间把它直接耗干。
    """
    from firmware_manager.transport import liveness

    class _DownThenUp:
        def __init__(self, settings: Any) -> None:
            self.calls = 0

        def probe(self, host: Any) -> Any:
            self.calls += 1
            return SimpleNamespace(reachable=self.calls == 1)  # 第一次在线，随后观测到离线

        def wait_until_reachable(self, host: Any, *, timeout_seconds: int) -> Any:
            return SimpleNamespace(
                reachable=True,
                state=SimpleNamespace(value="SSH_UP"),
                ssh_up=True,
                ping_up=True,
            )

    monkeypatch.setattr(liveness, "LivenessProber", _DownThenUp)
    fake = _fake_runner_with_settings()
    fake._deadline = 1000.0

    assert TaskRunner._wait_until_reachable(fake, require_down=True) is True
    assert fake._deadline > 1000.0, "等拔电耗掉的时间没有被补回 Task 截止时刻"


# ---------------------------------------------------------------------- #
# 4b. 短时掉电的补盲：boot_id 作为**持久**重启证据（2026-10-23 现场）
#
# 现场 JOB-20261023T085856：现场确已 3-5s 掉电上电，但掉电窗口整个落在两次 30s
# 采样之间 —— 下行门约 30 次采样全部看到 SSH_UP，于是判「900s 内未观测到主机离线」
# → HOST_UNREACHABLE / REBOOT_TIMEOUT。结论是机器其实重启过，只是没有一次采样
# 恰好落在掉电窗口里。
#
# 修法（B+C）：在告诉现场拔电**之前**取一次 boot_id 当基线；下行门每一轮除开「看到掉线」
# 外，再比对一次 boot_id —— 只要机器真的重新开过机，它在任意一次后续采样里都会与
# 基线不同，与采样频率无关。两条判据是**或**关系（C），但都拿不到证据时仍按旧口径
# 收口（不放宽「一直在线就算成功」）。
# ---------------------------------------------------------------------- #
def _evidence_runner(*, baseline: str | None, current: str | None, timeout: int = 1) -> Any:
    """下行门替身：存活探测由用例自行替换，boot_id 回读固定返回 current。"""
    fake = _fake_runner_with_settings(timeout=timeout)
    fake._reboot_baseline_boot_id = baseline
    fake._read_boot_id = lambda **kw: current
    return fake


def _always_up_prober() -> Any:
    """存活探测永远在线：模拟「掉电窗口完全落在两次采样之间」。"""

    class _AlwaysUp:
        def __init__(self, settings: Any) -> None:
            pass

        def probe(self, host: Any) -> Any:
            return SimpleNamespace(reachable=True)

        def wait_until_reachable(self, host: Any, *, timeout_seconds: int) -> Any:
            return SimpleNamespace(
                reachable=True,
                state=SimpleNamespace(value="SSH_UP"),
                ssh_up=True,
                ping_up=True,
            )

    return _AlwaysUp


def test_short_power_cut_is_caught_by_boot_id_without_observed_outage(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """机器已重新启动（boot_id 变了）→ 即使一次都没采到掉线也必须判成功。"""
    from firmware_manager.transport import liveness

    monkeypatch.setattr(liveness, "LivenessProber", _always_up_prober())
    fake = _evidence_runner(baseline="boot-A", current="boot-B")

    assert TaskRunner._wait_until_reachable(fake, require_down=True) is True
    assert fake._last_wait_went_down is True
    assert fake._last_wait_down_evidence == "boot_id"
    assert "boot_id" in fake._last_reboot_note
    assert "重新启动" in fake._last_reboot_note


def test_unchanged_boot_id_still_fails_like_before(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """boot_id 与基线一致 = 机器确实没重启过 → 仍须如实收口。

    这条钉住 C 的边界：合并判据是**或**，不是放宽 —— 「一直在线」本身永远不算成功。
    """
    from firmware_manager.transport import liveness

    monkeypatch.setattr(liveness, "LivenessProber", _always_up_prober())
    fake = _evidence_runner(baseline="boot-A", current="boot-A")

    assert TaskRunner._wait_until_reachable(fake, require_down=True) is False
    assert fake._last_wait_went_down is False
    assert "未观测到主机离线" in fake._last_reboot_note
    assert "boot_id" in fake._last_reboot_note, "收口文案要说明 boot_id 也核过，避免现场再猜"


def _install_boot_probe(
    monkeypatch: pytest.MonkeyPatch,
    *,
    stdout: str = "BOOT_ID=abc-123\n",
    connect_ok: bool = True,
    run_error: BaseException | None = None,
) -> list[str]:
    """把 _read_boot_id 依赖的**短会话**装上替身；返回收到的命令列表。"""
    from firmware_manager.transport import executor as executor_module
    from firmware_manager.transport import ssh as ssh_module

    seen: list[str] = []

    class _FakeSSH:
        def __init__(self, host: Any, settings: Any) -> None:
            self.closed = False

        def connect(self) -> Any:
            return SimpleNamespace(is_success=connect_ok)

        def close(self) -> None:
            self.closed = True

    class _FakeExecutor:
        def __init__(self, ssh: Any, settings: Any) -> None:
            self.ssh = ssh

        def run(self, command: str, **kw: Any) -> Any:
            seen.append(command)
            if run_error is not None:
                raise run_error
            return SimpleNamespace(error_code=None, timed_out=False, stdout=stdout)

    monkeypatch.setattr(ssh_module, "SSHManager", _FakeSSH)
    monkeypatch.setattr(executor_module, "RemoteExecutor", _FakeExecutor)
    return seen


def test_read_boot_id_parses_probe_output(monkeypatch: pytest.MonkeyPatch) -> None:
    """只读回读：解析 BOOT_ID= 行；命令字面量必须钉住（与现场排障口径同源）。"""
    seen = _install_boot_probe(monkeypatch)
    fake = _fake_runner_with_settings()

    assert TaskRunner._read_boot_id(fake) == "abc-123"
    assert "/proc/sys/kernel/random/boot_id" in seen[0]


def test_read_boot_id_uses_a_fresh_short_session(monkeypatch: pytest.MonkeyPatch) -> None:
    """必须**自开短会话**，绝不复用执行期长连接。

    重启之后 self._executor 那条长连接已随机器断掉（SSHManager.client() 不重连），
    复用它会每 30s 稳定失败 → boot_id 证据永远是「没变化」，2026-10-23 那台短时
    掉电的机器还是会被判 REBOOT_TIMEOUT。
    """
    _install_boot_probe(monkeypatch, stdout="BOOT_ID=fresh-1\n")

    class _DeadExecutor:
        def run(self, *args: Any, **kwargs: Any) -> Any:
            raise AssertionError("不得复用执行期长连接（重启后它已随机器断掉）")

    fake = _fake_runner_with_settings()
    fake._executor = _DeadExecutor()

    assert TaskRunner._read_boot_id(fake) == "fresh-1"


def test_read_boot_id_returns_none_when_unavailable(monkeypatch: pytest.MonkeyPatch) -> None:
    """读不到（建不起来 / 命令失败 / 输出为空）一律返回 None —— 不得误判成「没变化」。"""
    fake = _fake_runner_with_settings()

    _install_boot_probe(monkeypatch, connect_ok=False)
    assert TaskRunner._read_boot_id(fake) is None

    _install_boot_probe(monkeypatch, run_error=OSError("ssh 断了"))
    assert TaskRunner._read_boot_id(fake) is None

    _install_boot_probe(monkeypatch, stdout="BOOT_ID=\n")
    assert TaskRunner._read_boot_id(fake) is None

    _install_boot_probe(monkeypatch, stdout="nothing here\n")
    assert TaskRunner._read_boot_id(fake) is None


# ---------------------------------------------------------------------- #
# 5. 刷后归因：版本没变时给出「AC 完全掉电」的下一步
# ---------------------------------------------------------------------- #
def _ac_manifest() -> FirmwareManifest:
    return FirmwareManifest(
        manifest_version=1,
        id="test-pkg",
        vendor="broadcom",
        device_type="raid",
        adapter="MockAdapter",
        identity={"models": ["9440-8i"], "controller_modes": ["RAID"]},
        target_version="2.10.0.6",
        version={"field": "FW Package", "regex": r"FW Package\s+([0-9.]+)"},
        firmware={"file": "fw.bin", "sha256": _SHA},
        upgrade={"tool": "storcli64"},
        verify={"expected_version": "2.10.0.6"},
        reboot_required=True,
        activation=Activation.AC_POWER_CYCLE_REQUIRED,
        risk_level="medium",
    )


def _ac_task(*, reboot_required: bool) -> UpgradeTask:
    return UpgradeTask(
        task_id="TASK-001",
        job_id="JOB-20261023T120000-GERRY-PC-001",
        host_id="srv-001",
        device_id="d-0000_3b_00_0",
        state=TaskFsmState.VERIFYING,
        current_version="6.14",
        original_version="6.14",
        target_version="2.10.0.6",
        reboot_required=reboot_required,
    )


def test_pending_activation_hint_names_ac_full_power_off() -> None:
    verdict = SimpleNamespace(health_ok=True, config_ok=True)
    note = VerifyEngine._pending_activation_note(
        task=_ac_task(reboot_required=True),
        firmware=_ac_manifest(),
        verdict=verdict,
        actual="6.14",
    )
    assert note is not None
    assert "AC 完全掉电" in note
    assert "不下发任何重启/冷启动命令" in note
    assert "power_cycle_after_upgrade" not in note, "不能把两种方式说混"
