"""安装后重启主机（可选）：下发 ``shutdown -r now`` → 下行门 → 等回环。

只在用户**显式开启**「安装后重启」时调用（CLI ``--reboot`` / GUI 勾选框）——
默认仍是「不自动重启」（D9），结果里只回传 ``reboot_required=True``。

与固件链路的 ``WAIT_REBOOT`` **刻意分开**：驱动任务不写 Job/FSM/SQLite，
这里只做最小的一次「下发 → 确认真的掉线 → 等它回到 SSH 可连」：

* **下行门**：``shutdown -r now`` 是异步的 —— 命令返回后 SSH 还会通若干秒
  （内核在关服务、卸文件系统）。不先确认离线就直接等回环，第一次探测会立刻判
  「已回环」，于是工具在机器真正断电的那一刻去重连。预算取 ``reboot_timeout`` 的
  1/6，夹在 [30, 120] 秒（与 ``core/executor/runner.py`` 同口径）。
* **上行等待**：用 ``reboot_timeout`` 的**剩余**预算轮询回环（总预算从下发那一刻
  起算，不因多了一个下行门就翻倍）。轮询与判定直接复用
  :class:`~firmware_manager.transport.liveness.LivenessProber`（三通道：SSH / 带内
  Ping / 带外 BMC）。
* ⚠️ :meth:`LivenessProber.wait_until_reachable` 返回的是 ``LivenessProbeResult``
  dataclass，``if result:`` 恒真 —— 必须判 ``.reachable``，否则超时永远测不到。
"""

from __future__ import annotations

import contextlib
import time
from typing import Final

from ..config import Settings
from ..core.models.host import Host
from ..transport.executor import RemoteExecutor
from ..transport.liveness import LivenessProber
from ..transport.ssh import SSHManager
from . import commands

__all__ = ["down_gate_budget", "reboot_host"]

_DOWN_GATE_MIN_SECONDS: Final[int] = 30
_DOWN_GATE_MAX_SECONDS: Final[int] = 120


def down_gate_budget(settings: Settings) -> int:
    """下行门预算（秒）：``reboot_timeout`` 的 1/6，夹在 [30, 120]（与固件 runner 同口径）。"""
    budget = max(0, int(settings.timeout.reboot_timeout))
    return min(max(budget // 6, _DOWN_GATE_MIN_SECONDS), _DOWN_GATE_MAX_SECONDS)


def reboot_host(host: Host, settings: Settings) -> tuple[bool, str]:
    """下发 ``shutdown -r now`` 并等主机回到 SSH 可连。返回 ``(是否回环, 说明)``。

    模块级函数（不在 executor 里内联）：测试直接 monkeypatch 它即可，无需真主机。
    """
    started = time.monotonic()
    command_line = ""
    ssh = SSHManager(host, settings)
    try:
        connected = ssh.connect()
        if not connected.is_success:
            return False, f"重启命令未下发：SSH 建连失败（{connected.message or '未知原因'}）"
        executor = RemoteExecutor(ssh, settings)
        command_line = commands.render_reboot(ssh.privilege_prefix())
        result = executor.run_detached(command_line, timeout=60)
        # reboot 会切断会话：退出码不可期待，只要提交动作送达即算下发成功（与固件 runner 同口径）。
        submitted = bool(result.ok or result.timed_out or result.error_code is None)
        if not submitted:
            detail = (result.stderr or result.stdout or "").strip()
            return False, f"重启命令下发失败（rc={result.return_code}）：{detail[:200]}"
    except Exception as exc:  # noqa: BLE001 - 全链路不抛异常，失败转成 (False, 说明)
        return False, f"重启命令下发异常：{type(exc).__name__}: {exc}"
    finally:
        with contextlib.suppress(Exception):
            ssh.close()

    prober = LivenessProber(settings)
    interval = max(5, int(settings.timeout.device_lost_rescan_interval))
    gate = down_gate_budget(settings)
    down_deadline = started + gate
    went_down = not prober.probe(host).reachable
    while not went_down and time.monotonic() < down_deadline:
        time.sleep(min(interval, max(0.0, down_deadline - time.monotonic())))
        went_down = not prober.probe(host).reachable
    if not went_down:
        return False, f"已下发重启（{command_line}），但 {gate}s 内未观测到主机离线"

    remaining = int(max(0.0, float(settings.timeout.reboot_timeout) - (time.monotonic() - started)))
    last = prober.wait_until_reachable(host, timeout_seconds=remaining)
    if not last.reachable:
        return False, f"主机已离线，但等待 {remaining}s 未回环（最后探测状态：{last.state}）"
    elapsed = int(time.monotonic() - started)
    return True, f"主机已重启并回环（约 {elapsed}s，最后探测状态：{last.state}）"
