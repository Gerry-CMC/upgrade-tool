"""§28 主机存活探测 —— 带内 / 带外双地址判定（§5 D3 / §14 / §17.3）。

**为什么要有这个文件**：这两条判定被混为一谈过，后果都是代价最高的误判：

* 只探 ``bmc_address`` → "OS 永远起不来"会被判成"主机已回环"，
  后续 SSH 全失败，且现场会以为机器是好的；
* 只探 ``address`` → OS 启动窗口内"正在重启"被判成"整机失联"（``ALL_DOWN``），
  直接转人工。

另外回归一个真实缺陷：``wait_until_reachable()`` 返回的是
:class:`LivenessProbeResult` 而不是 bool，调用方曾直接 ``if result:``
（dataclass 恒真），导致"重启超时"永远检测不到。
"""

from __future__ import annotations

from types import SimpleNamespace
from typing import Any

import pytest

from firmware_manager.config import Settings
from firmware_manager.constants import LivenessState
from firmware_manager.core.models.host import Host
from firmware_manager.transport import liveness as liveness_module
from firmware_manager.transport.liveness import LivenessProber, LivenessProbeResult

pytestmark = pytest.mark.failure_scenario


@pytest.fixture
def prober() -> LivenessProber:
    return LivenessProber(Settings())


@pytest.fixture
def no_ssh(monkeypatch: pytest.MonkeyPatch) -> None:
    """断开真实 SSH：探测里唯一会碰网络的一路，测试必须完全离线。"""
    monkeypatch.setattr(LivenessProber, "ssh_alive", lambda self, host, ssh=None: False)


@pytest.fixture
def ping_recorder(monkeypatch: pytest.MonkeyPatch) -> dict[str, list[str]]:
    """替换 ``_ping``：记录被探的地址，并按 ``up`` 集合返回结果。"""
    state: dict[str, list[str]] = {"calls": [], "up": set()}

    def fake_ping(address: str) -> bool:
        state["calls"].append(address)
        return address in state["up"]

    monkeypatch.setattr(liveness_module, "_ping", fake_ping)
    return state


def _host(**kwargs) -> Host:
    base = {
        "id": "srv001",
        "hostname": "srv001",
        "address": "10.0.0.11",
        "username": "root",
    }
    base.update(kwargs)
    return Host(**base)


# ================================================================== #
# 1. 两个地址各探各的（用户反馈的"探的是 host address 不是 bmc_address"）
# ================================================================== #
def test_probes_both_inband_and_outband_addresses(
    prober: LivenessProber,
    no_ssh: None,
    ping_recorder: dict[str, list[str]],
) -> None:
    """带内探 ``address``、带外探 ``bmc_address`` —— 两个地址都要被探到。"""
    host = _host(bmc_address="10.0.0.111", bmc_credentials_env="BMC_SRV001")

    result = prober.probe(host)

    assert set(ping_recorder["calls"]) == {"10.0.0.11", "10.0.0.111"}
    assert result.oob_ping_up is False  # 两个都不通
    assert result.state is LivenessState.ALL_DOWN


def test_outband_up_means_machine_alive_not_recovered(
    prober: LivenessProber,
    no_ssh: None,
    ping_recorder: dict[str, list[str]],
) -> None:
    """BMC 通 + 带内断 = 机器带电、OS 未起：继续等，绝不判失联/已回环。"""
    ping_recorder["up"].add("10.0.0.111")
    host = _host(bmc_address="10.0.0.111", bmc_credentials_env="BMC_SRV001")

    result = prober.probe(host)

    assert result.oob_ping_up is True
    assert result.state is LivenessState.POWER_ON_OS_DOWN
    assert result.unreachable is False  # 不许判 HOST_UNREACHABLE
    assert result.reachable is False  # 也不许当成"已回环"
    assert result.need_outbound_channel is True  # 提示走带外/现场介入


def test_inband_ping_up_is_recovered(prober: LivenessProber, no_ssh: None, ping_recorder) -> None:
    """带内 ICMP 通 = OS 网络栈已起，可以判定已回环（sshd 可能晚一点）。"""
    ping_recorder["up"].add("10.0.0.11")
    host = _host(bmc_address="10.0.0.111", bmc_credentials_env="BMC_SRV001")

    result = prober.probe(host)

    assert result.ping_up is True
    assert result.state is LivenessState.PING_UP
    assert result.reachable is True


def test_power_off_is_all_down_even_if_bmc_pingable(
    prober: LivenessProber,
    no_ssh: None,
    ping_recorder: dict[str, list[str]],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """IPMI 明确报电源 off：不是"OS 没起来"，是真没电 —— 带外证据更权威。"""
    ping_recorder["up"].add("10.0.0.111")
    monkeypatch.setattr(LivenessProber, "ipmi_power_status", lambda self, host: False)
    host = _host(bmc_address="10.0.0.111", bmc_credentials_env="BMC_SRV001")

    result = prober.probe(host)

    assert result.state is LivenessState.ALL_DOWN
    assert result.unreachable is True


def test_no_bmc_degrades_to_inband_only(
    prober: LivenessProber, no_ssh: None, ping_recorder: dict[str, list[str]]
) -> None:
    """未配 BMC：带外通道为 ``None``（不是 False），带内不通即判全断（§5 D3）。"""
    result = prober.probe(_host())

    assert result.oob_ping_up is None
    assert ping_recorder["calls"] == ["10.0.0.11"]  # 不去探不存在的 BMC
    assert result.state is LivenessState.ALL_DOWN


def test_ssh_up_wins(prober: LivenessProber, ping_recorder, monkeypatch) -> None:
    monkeypatch.setattr(LivenessProber, "ssh_alive", lambda self, host, ssh=None: True)
    result = prober.probe(_host())

    assert result.state is LivenessState.SSH_UP
    assert result.reachable is True
    assert ping_recorder["calls"] == []  # SSH 已通，不必再打 ICMP


# ================================================================== #
# 2. 返回值语义：等回环的结果**不是** bool
# ================================================================== #
def test_wait_until_reachable_returns_result_not_bool(
    prober: LivenessProber, no_ssh: None, ping_recorder: dict[str, list[str]]
) -> None:
    """超时返回不可达结果；``bool(result)`` 恒真 —— 调用方必须判 ``.reachable``。"""
    result = prober.wait_until_reachable(host=_host(), timeout_seconds=0)

    assert isinstance(result, LivenessProbeResult)
    assert result.reachable is False
    # 回归防护：这一行如果改成 assert not result，就是在重现那个"超时检测不到"的缺陷
    assert bool(result) is True


def test_wait_until_reachable_stops_when_inband_up(
    prober: LivenessProber, no_ssh: None, ping_recorder: dict[str, list[str]]
) -> None:
    """带内通即收敛；带外通**不**收敛（否则会在 OS 启动窗口里提前放行）。"""
    ping_recorder["up"].add("10.0.0.111")  # 只有 BMC 通
    host = _host(bmc_address="10.0.0.111", bmc_credentials_env="BMC_SRV001")

    result = prober.wait_until_reachable(host=host, timeout_seconds=0)

    assert result.state is LivenessState.POWER_ON_OS_DOWN
    assert result.reachable is False

    ping_recorder["up"].add("10.0.0.11")  # OS 起来了
    result = prober.wait_until_reachable(host=host, timeout_seconds=0)
    assert result.reachable is True


# ================================================================== #
# 3. 本地子进程不许弹黑窗（2026-10-14 现场回归）
#
# 打包成 ``console=False`` 的 exe 后，``ping`` / ``ipmitool`` 是控制台程序：
# 裸 ``subprocess.run`` 会让 Windows 给它们各分配一个 cmd 窗口。重启等待期
# 每 30 秒探一次，就成了"主控机不停闪黑窗"。修复落点是 ``run_local``，所以
# 这里钉"这两处调用必须走它"，而不是断言某个平台分支。
# ================================================================== #
def test_ping_goes_through_the_hidden_local_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    """``_ping`` 必须走 :func:`run_local`（本地子进程的唯一入口）。

    退回裸 ``subprocess.run`` 时本用例会真的去 ping 10.0.0.11 —— 这正是
    "改坏了"时希望看到的红灯。
    """
    seen: dict[str, Any] = {}

    def fake_run_local(
        command: list[str], *, timeout: float, text: bool = False
    ) -> SimpleNamespace:
        seen.update(command=command, timeout=timeout, text=text)
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(liveness_module, "run_local", fake_run_local)

    assert liveness_module._ping("10.0.0.11") is True
    assert seen["command"][0] == "ping"
    assert "10.0.0.11" in seen["command"]


def test_ipmi_power_status_delegates_to_the_oob_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    """主控带外读电源态统一走 core/oob_power.probe_power_state（pyghmi 优先）。

    2026-10-19 迁移：原先这里用**主控本机 ipmitool**，而现场主控是 Windows、根本没有
    ipmitool —— 于是"机器仍带电"这条证据在主控上**恒为空**，WAIT_REBOOT 的带外判据
    形同虚设。本用例只钉"确实委托给了唯一那处实现"；口令不进 argv 等约束由
    tests/test_oob_power.py 覆盖。
    """
    from firmware_manager.core import oob_power

    monkeypatch.setenv("BMC_SRV001", "secret")
    seen: dict[str, Any] = {}

    def fake_probe(**kwargs: Any) -> oob_power.OobPowerResult:
        seen.update(kwargs)
        return oob_power.OobPowerResult(attempted=True, ok=True, power_state="on", reason="ok")

    monkeypatch.setattr(oob_power, "probe_power_state", fake_probe)
    prober = LivenessProber(Settings())
    host = _host(bmc_address="10.0.0.111", bmc_credentials_env="BMC_SRV001")

    assert prober.ipmi_power_status(host) is True
    assert seen["bmc_address"] == "10.0.0.111"
    assert seen["password"] == "secret"


def test_ipmi_power_status_is_none_when_the_channel_cannot_read(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """只读通道取不到电源态时返回 None（未配 BMC / 无凭据 / 读不到），不猜。"""
    from firmware_manager.core import oob_power

    monkeypatch.setattr(
        oob_power,
        "probe_power_state",
        lambda **kwargs: oob_power.OobPowerResult(attempted=True, ok=False, reason="不通"),
    )
    prober = LivenessProber(Settings())
    assert prober.ipmi_power_status(_host(bmc_address="10.0.0.111")) is None
    assert prober.ipmi_power_status(_host()) is None  # 未配 BMC 直接 None
