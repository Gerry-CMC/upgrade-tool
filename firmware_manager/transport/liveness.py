"""``LivenessProber`` —— 主机存活探测（PRD §5 / §14 / §17.3）。

**带外通道边界（决策 D3，2026-10-14 修订 / 2026-10-19 迁移 pyghmi）**：本模块只做
**只读**探测（ping、BMC 电源态），用于区分"OS 未起来但机器活着"与"整机死机"。
平台**不管理 BIOS/BMC 固件**。带外**写**命令的唯一归属是 core/oob_power.py：
固件声明 power_cycle_required 且操作员选了重启时，由**主控机带外**下发一次
chassis power cycle（被控机本地 KCS 为兜底）—— **本模块的只读白名单不受影响**，
仍然是只读电源态，且自 2026-10-19 起与写通道共用 oob_power 的 pyghmi 实现
（现场主控是 Windows，本机没有 ipmitool）。未配置 BMC 的主机退化为 Ping 单通道。

``WAIT_REBOOT`` / ``RECONNECT`` 阶段采用 **SSH + 带内 Ping + 带外（BMC）多通道**判定，
超时上限取 ``reboot_timeout``（默认 900s），持续失联 → ``HOST_UNREACHABLE``
（**区别于** ``ROLLBACK_FAILED``：前者是"主机联系不上"，后者是"固件刷不回去"，
处置手段与责任人完全不同）。

**两个地址，两个语义（易错点）**：

* ``host.address`` —— **带内**地址（OS 的 IP）。探它能回答"OS 网络栈起来了吗"，
  这是判断"主机已回环、可以重连 SSH"的依据；
* ``host.bmc_address`` —— **带外**地址（BMC 的 IP）。探它能回答"机器还带电吗"，
  这是判断"主机没死、只是在启动"的依据（→ ``POWER_ON_OS_DOWN``，继续等）。

把两者混为一谈是危险的：只探 BMC 会把"OS 永远起不来"误判成"已回环"；
只探带内地址则会在 OS 启动窗口内把"正在重启"误判成"整机失联"（``ALL_DOWN``）。
"""

from __future__ import annotations

import os
import subprocess
import time
from dataclasses import dataclass

from ..config import Settings
from ..constants import LivenessState
from ..core.models.host import Host
from ..local_process import run_local
from ..transport.ssh import SSHManager

__all__ = ["LivenessProbeResult", "LivenessProber"]


@dataclass(frozen=True, slots=True)
class LivenessProbeResult:
    """一次探测的三通道原始结论与综合判定。"""

    host_id: str
    state: LivenessState
    #: 带内：``host.address`` 的 SSH 可用（OS 已起来到能登录）
    ssh_up: bool
    #: 带内：``host.address`` 的 ICMP 可达（OS 网络栈已起，sshd 可能还没起）
    ping_up: bool
    #: 带外：``host.bmc_address`` 的 ICMP 可达。``None`` = 未配置 BMC（无带外通道）
    oob_ping_up: bool | None = None
    power_on: bool | None = None  # None = 未取到电源态（未配 BMC / 无凭据 / 读不到）
    probed_at_epoch: float = 0.0

    @property
    def unreachable(self) -> bool:
        """``ALL_DOWN`` 才允许判 ``HOST_UNREACHABLE``；``POWER_ON_BUT_OS_DOWN`` 须继续等待。"""
        return self.state is LivenessState.ALL_DOWN

    @property
    def need_outbound_channel(self) -> bool:
        """提示改用带外/现场介入（§20 CRITICAL 项"一跳信息"）。"""
        return self.state is LivenessState.POWER_ON_OS_DOWN

    @property
    def reachable(self) -> bool:
        """是否可判定"主机已回环"（供 :meth:`LivenessProber.wait_until_reachable` 收敛）。

        只有带内通道能证明 OS 起来了：SSH 可用，或带内 ICMP 通。
        带外（BMC）可达**不算**回环 —— 那只能说明机器没断电。
        """
        return (
            self.ssh_up or self.state is LivenessState.SSH_UP or self.state is LivenessState.PING_UP
        )


class LivenessProber:
    def __init__(self, settings: Settings) -> None:
        self._settings = settings

    def probe(self, host: Host, ssh: SSHManager | None = None) -> LivenessProbeResult:
        """一次多通道探测（未配 BMC 时退化为带内两通道），产出综合判定。"""
        ssh_up = self.ssh_alive(host, ssh)
        ping_up = self.ping(host) if not ssh_up else True
        oob_ping_up = self.ping_bmc(host)
        power_on = self.ipmi_power_status(host)
        state = _classify(ssh_up=ssh_up, ping_up=ping_up, oob_up=oob_ping_up, power_on=power_on)
        return LivenessProbeResult(
            host_id=host.id,
            state=state,
            ssh_up=ssh_up,
            ping_up=ping_up,
            oob_ping_up=oob_ping_up,
            power_on=power_on,
            probed_at_epoch=time.time(),
        )

    def ping(self, host: Host) -> bool:
        """**带内** ICMP：探 ``host.address``（OS 的 IP）。

        不可达不等于死机（防火墙常封 ICMP），故只作为辅助通道之一；
        它回答的是"OS 网络栈起来了没"，不是"机器在不在"。
        """
        if not host.address:
            return False
        return _ping(host.address)

    def ping_bmc(self, host: Host) -> bool | None:
        """**带外** ICMP：探 ``host.bmc_address``。

        ``None`` = 未配置 BMC（无带外通道，退化为带内单/双通道判定）。
        BMC 可达只能证明"机器带电"，**不能**据此判定主机已回环，
        否则正在重启的机器会被误判成已恢复。
        """
        if not host.bmc_address:
            return None
        return _ping(host.bmc_address)

    def ssh_alive(self, host: Host, ssh: SSHManager | None = None) -> bool:
        if ssh is not None:
            return ssh.is_reachable()
        return SSHManager(host, self._settings).is_reachable()

    def ipmi_power_status(self, host: Host) -> bool | None:
        """主控**带外只读**读取 BMC 电源态；带外写只在 core/oob_power.py。

        2026-10-19 迁移：原先这里用**主控本机 ipmitool** + 口令临时文件，而现场主控是
        Windows、根本没有 ipmitool —— 于是"机器仍带电"这条关键证据在主控上**恒为 None**，
        WAIT_REBOOT 的带外判据形同虚设。现在统一走 core/oob_power.probe_power_state：
        pyghmi 优先（口令只在进程内存里），ipmitool 退为兜底，且只发只读
        Get Chassis Status —— 决策 D3 的只读白名单没有放宽，写入口仍只有 oob_power。

        返回 True/False/None（None = 未配置 BMC / 无凭据 / 读不到）。
        """
        if not host.has_bmc():
            return None
        username, password = host.bmc_login()
        if not username or not password:
            return None
        from ..core.oob_power import probe_power_state

        result = probe_power_state(
            bmc_address=host.bmc_address, username=username, password=password
        )
        if not result.ok:
            return None
        if result.power_state == "on":
            return True
        if result.power_state == "off":
            return False
        return None

    def wait_until_reachable(self, host: Host, *, timeout_seconds: int) -> LivenessProbeResult:
        """``WAIT_REBOOT`` / ``RECONNECT`` 用：轮询至可达或超时（超时 → ``REBOOT_TIMEOUT``）。

        ⚠️ 返回值是 :class:`LivenessProbeResult` **不是 bool**：调用方必须判
        ``result.reachable``，直接 ``if result:`` 恒为真（dataclass 都真），
        会让"重启超时"永远检测不到。
        """
        interval = max(5, int(self._settings.timeout.device_lost_rescan_interval))
        deadline = time.monotonic() + max(0, timeout_seconds)
        last = self.probe(host)
        while not _is_reachable(last):
            if time.monotonic() >= deadline:
                return last
            time.sleep(min(interval, max(0.0, deadline - time.monotonic())))
            last = self.probe(host)
        return last


def _is_reachable(result: LivenessProbeResult) -> bool:
    """是否可判定主机已回环（委托 :attr:`LivenessProbeResult.reachable`）。"""
    return result.reachable


def _classify(
    *,
    ssh_up: bool,
    ping_up: bool,
    oob_up: bool | None = None,
    power_on: bool | None = None,
) -> LivenessState:
    """多通道综合判定 —— 区分"OS 没起来但机器活着"与"整机死机"（§14）。

    ``oob_up``（探 ``bmc_address``）与 ``power_on`` 同属**带外**证据，
    只用于证明"机器还在"；它们成立时的结论是 ``POWER_ON_OS_DOWN``（继续等），
    绝不是"已回环"。
    """
    if ssh_up:
        return LivenessState.SSH_UP
    if ping_up:
        return LivenessState.PING_UP
    if power_on is True:
        # 电源在但 OS 无响应：绝不可判 HOST_UNREACHABLE，继续等待或转人工带外介入
        return LivenessState.POWER_ON_OS_DOWN
    if power_on is False:
        # IPMI 明确报电源 off：不是"OS 没起来"，是真没电（带外比带内更权威）
        return LivenessState.ALL_DOWN
    if oob_up:
        # BMC 还通着：机器没断电，OS 还在起 —— 继续等待
        return LivenessState.POWER_ON_OS_DOWN
    if oob_up is False:
        # 配了 BMC 但带外也不通 + 带内不通 → 真失联
        return LivenessState.ALL_DOWN
    # 未配 BMC：带内 ICMP 不通即判全断（单通道退化，§5 D3）
    return LivenessState.ALL_DOWN


def _ping(address: str) -> bool:
    """跨平台 Ping：Windows 用 ``-n 1 -w 2000``，类 Unix 用 ``-c 1 -W 2``。

    ``ping`` 是控制台程序，必须经 :func:`run_local` 起 —— 打包成 ``console=False``
    的 exe 后，裸 ``subprocess.run`` 会让主控机每隔半分钟闪一次 cmd 黑窗
    （2026-10-14 现场反馈）。
    """
    if os.name == "nt":
        command = ["ping", "-n", "1", "-w", "2000", address]
    else:
        command = ["ping", "-c", "1", "-W", "2", address]
    try:
        completed = run_local(command, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return False
    return completed.returncode == 0
