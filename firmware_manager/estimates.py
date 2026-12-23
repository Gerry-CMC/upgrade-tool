"""升级耗时估算（纯函数，PRD §15.3 / §17 的超时口径反推）。

**为什么要估**：批量升级最常被问的两个问题是"还要多久"和"一次刷 1000 台行不行"。
第一个问题靠进度条答不了 —— 进度只告诉你"已完成 12/1000"，用户真正要的是
**剩余时间**；第二个问题的答案必须先有单台耗时，才能算出整批的墙钟时间与
分批策略（见 :mod:`firmware_manager.capacity`）。

**估算口径**（刻意保守，宁可报长不报短）：

===================  ====================================================
阶段                  估算依据
===================  ====================================================
预检                  ``settings.timeout.preflight_timeout`` 的经验占比
备份                  与固件镜像大小同阶（转储镜像 + 配置快照）
上传                  ``固件字节数 ÷ 带宽``，带宽取实测吞吐（无样本时按 4 MB/s 保守估）
刷写                  厂商 CLI 的经验中位数（RAID 卡通常 2~5 分钟）
校验                  重新发现 + 版本比对 + 配置一致性
重启回环              ``settings.timeout.reboot_timeout`` 的 60%（仅在需要重启时计）
===================  ====================================================

**这不是性能预言，是排队依据**。真实耗时受目标机负载、厂商工具实现、网络抖动影响，
故界面上必须写"预估"二字，并把口径（哪个参数影响的）放在 tooltip 里 ——
用户看到"预估 3 小时"却两小时就结束是好事，反过来才是事故。
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any, Final

from firmware_manager.constants import (
    DEFAULT_PREFLIGHT_TIMEOUT_SECONDS,
    DEFAULT_REBOOT_TIMEOUT_SECONDS,
)

__all__ = [
    "DEFAULT_FLASH_SECONDS",
    "DEFAULT_NETWORK_KBPS",
    "DEFAULT_UPLOAD_KBPS",
    "BatchEstimate",
    "DeviceEstimate",
    "estimate_batch",
    "estimate_device_seconds",
    "format_duration",
    "format_kbps",
    "reboot_wait_seconds",
    "suggest_batches",
]

#: 上传带宽保守值（KB/s）。千兆内网实测通常 30~100 MB/s，但目标机磁盘与
#: BMC 转发会大幅拖慢，取 4 MB/s 让估算偏保守。
#:
#: **它同时是 ``execution.network_kbps`` 的默认值**（见 :mod:`firmware_manager.config`）：
#: 两者是同一个量，分成两个名字只因为它们在不同的地方被读到，注释里互相指一下，
#: 免得改了一处忘了另一处。
DEFAULT_UPLOAD_KBPS: Final[int] = 4096

#: 厂商 flash 命令的经验耗时（秒）。RAID/HBA 的 `download` 普遍在 2~5 分钟。
DEFAULT_FLASH_SECONDS: Final[int] = 180

#: 每个设备在目标机上占用的临时空间（字节）—— 上传镜像 + 备份产物。
#: 用于 :mod:`firmware_manager.capacity` 的目标机空间粗估。
PER_DEVICE_REMOTE_BYTES: Final[int] = 256 * 1024 * 1024

#: 主控侧每个 Job 的日志/报告/备份占用（字节，按每设备计）。
PER_DEVICE_MASTER_BYTES: Final[int] = 48 * 1024 * 1024

#: 每台被控机在主控侧占用的并发连接数（SSH + SFTP + 执行通道 + 探测）。
CONNECTIONS_PER_HOST: Final[int] = 4

#: 预检在**没有任何实测样本**时假定的带宽（KB/s）。
#:
#: 正常情况下这个值用不上：带宽来自「固件及工具传送」顺手记下的真实吞吐
#: （见 :mod:`firmware_manager.bandwidth` 的 :func:`~firmware_manager.bandwidth.effective_kbps`）。
#: 它只在全新工作区（还没跑过传送）时兜底，取 4 MB/s 是为了偏保守。
DEFAULT_NETWORK_KBPS: Final[int] = DEFAULT_UPLOAD_KBPS


def format_kbps(kbps: int) -> str:
    """``4096`` → ``"4.0 MB/s"``；``512`` → ``"512 KB/s"``（预检报告里的带宽展示）。"""
    value = max(int(kbps), 0)
    if value >= 1024:
        return f"{value / 1024:.1f} MB/s"
    return f"{value} KB/s"


@dataclass(frozen=True, slots=True)
class DeviceEstimate:
    """单台设备的阶段耗时估算（秒）。"""

    preflight: int
    backup: int
    upload: int
    flash: int
    verify: int
    reboot: int = 0

    @property
    def total(self) -> int:
        return self.preflight + self.backup + self.upload + self.flash + self.verify + self.reboot

    def render(self) -> str:
        parts = [
            f"预检 {self.preflight}s",
            f"备份 {self.backup}s",
            f"上传 {self.upload}s",
            f"刷写 {self.flash}s",
            f"校验 {self.verify}s",
        ]
        if self.reboot:
            parts.append(f"重启回环 {self.reboot}s")
        return " + ".join(parts) + f" = {format_duration(self.total)}"


@dataclass(frozen=True, slots=True)
class BatchEstimate:
    """整批估算（墙钟时间，含并发与分批）。"""

    host_count: int
    device_count: int
    max_hosts: int
    max_devices_per_host: int
    waves: int
    longest_host_seconds: int
    total_seconds: int
    slowest_device_seconds: int
    batches: int = 1
    #: 整批需要传输的字节数（每台设备一份镜像）。0 = 仓库里读不到镜像大小，
    #: 此时"传输窗口"一类按字节算的体检项会明确写"跳过"而不是猜一个数。
    transfer_bytes: int = 0
    #: 传输这些字节所需的时间（秒）＝ ``transfer_bytes ÷ 带宽``。它**与并发无关**：
    #: 无论并发多少台，主控出口的总字节数不变，所以它是整批时间的下界。
    transfer_seconds: int = 0
    #: 估算所用的带宽（KB/s），来自配置；报告里要写出来，否则用户没法判断这个数字是怎么来的。
    network_kbps: int = 0

    @property
    def serial_seconds(self) -> int:
        """完全串行（并发 = 1）时的墙钟估算。

        它是**重尾的量化口径**：一批里最慢的那台决定串行总时长，而"最慢的那台"
        取决于**单机设备数 × 单台耗时**。并发把总时长按波次压下去，但压不动传输窗口。
        """
        return self.host_count * self.longest_host_seconds

    @property
    def effective_hosts(self) -> int:
        """本次**实际**会用到的并发台数 = ``min(并发上限, 要刷的主机数)``。

        ⚠️ 报告里必须用这个而不是 :attr:`max_hosts`（2026-10-10 用户口径）：
        ``max_hosts`` 传进来的是**主控上限**（如 108 台），而本次只有 3 台主机时，
        真正并发起来的就是 3 台。直接印"并发 108 台"会让用户以为"要并 108 台"，
        进而照着把「同时刷几台机器」填成 108 —— 这正是"不得超过上限"要防的那一步。
        时间口径不受影响：``waves`` 已经是 ``ceil(主机数 ÷ max_hosts)``，
        3 台在 108 的上限下就是 1 轮，两者算出的墙钟一致。
        """
        return max(min(self.max_hosts, self.host_count), 1)

    @property
    def summary(self) -> str:
        base = (
            f"{self.host_count} 台主机 / {self.device_count} 台设备，"
            f"并发 {self.effective_hosts} 台 × 单机 {self.max_devices_per_host} 设备，"
            f"共 {self.waves} 轮，预估 {format_duration(self.total_seconds)}"
        )
        if self.transfer_seconds:
            base += (
                f"（其中传输约 {format_duration(self.transfer_seconds)}，"
                f"按 {format_kbps(self.network_kbps)} 计）"
            )
        return base


def _int_setting(settings: Any, path: str, default: int) -> int:
    """按 ``"execution.max_hosts"`` 形式取设置值；取不到就用默认（估算不该因配置崩）。"""
    node: Any = settings
    for part in path.split("."):
        node = getattr(node, part, None)
        if node is None:
            return default
    try:
        return int(node)
    except (TypeError, ValueError):
        return default


def reboot_wait_seconds(settings: Any = None) -> float:
    """重启回环的预估等待秒数 —— **重启耗时口径的唯一出处**。

    GUI 的"还剩多久"与单台估算都要用这个数。分开写的后果：2026-09-30 前
    ``estimate_device_seconds`` 用兜底 600、GUI 两处硬编码 600，而
    ``constants.DEFAULT_REBOOT_TIMEOUT_SECONDS`` 是 900 —— 同一份超时四个数字，
    用户没配置时两边估出来的时间对不上。现在两边都走这里。
    """
    reboot_timeout = _int_setting(
        settings, "timeout.reboot_timeout", DEFAULT_REBOOT_TIMEOUT_SECONDS
    )
    return reboot_timeout * 0.6


def estimate_device_seconds(
    *,
    firmware_bytes: int = 0,
    reboot_required: bool = False,
    upload_kbps: int = DEFAULT_UPLOAD_KBPS,
    flash_seconds: int = DEFAULT_FLASH_SECONDS,
    settings: Any = None,
) -> DeviceEstimate:
    """单台设备升级耗时估算。

    ``firmware_bytes`` 为 0（仓库里读不到镜像大小）时上传阶段按 30s 计 ——
    给一个非零的小值，而不是 0：界面上"上传 0s"会让人以为这一步被跳过了。
    """
    # ⚠️ 兜底值必须引 ``constants``，不要在这里另写数字：2026-09-30 时这里是
    #    120 / 600，而 constants 是 300 / 900 —— 同一份超时四个数字，
    #    用户没配置时 GUI 与 Core 估出来的时间对不上。
    preflight_timeout = _int_setting(
        settings, "timeout.preflight_timeout", DEFAULT_PREFLIGHT_TIMEOUT_SECONDS
    )

    kbps = max(int(upload_kbps), 64)
    upload = (
        max(int(math.ceil(max(int(firmware_bytes), 0) / 1024 / kbps)), 30) if firmware_bytes else 30
    )
    # 备份与镜像同阶：转储镜像大小 ≈ 固件大小，再加配置快照的固定开销。
    backup = 45 + (upload // 2 if firmware_bytes else 0)
    # 预检按超时配置的 1/4 计（正常路径远快于超时上限，但取它可让配置一改估算就跟着动）。
    preflight = max(preflight_timeout // 4, 15)
    reboot = int(reboot_wait_seconds(settings)) if reboot_required else 0

    return DeviceEstimate(
        preflight=preflight,
        backup=backup,
        upload=upload,
        flash=max(int(flash_seconds), 30),
        verify=60,
        reboot=reboot,
    )


def estimate_batch(
    *,
    per_device_seconds: Sequence[int],
    per_host_device_counts: Sequence[int] | None = None,
    max_hosts: int = 10,
    max_devices_per_host: int = 1,
    batches: int = 1,
    firmware_bytes: int = 0,
    network_kbps: int = DEFAULT_NETWORK_KBPS,
) -> BatchEstimate:
    """整批墙钟时间估算。

    调度模型与 :class:`~firmware_manager.core.executor.scheduler` 一致：
    **主机并行、单主机内设备按 ``max_devices_per_host`` 并行**。于是：

    1. 每台主机的耗时 = 其设备耗时之和 ÷ 单机并行度（设备耗时不等时用"和÷并行度"，
       与调度器的令牌式并发吻合）；
    2. 主机分批推进：``waves = ceil(主机数 ÷ max_hosts)``；
    3. 墙钟 = ``waves × 最慢那台主机的耗时``。

    这是**上界**估算（假设每轮都卡在最慢主机上），对"能不能行"的判断正合适。

    ``firmware_bytes`` / ``network_kbps`` 只用来算**传输窗口**（整批要过的字节数 ÷
    带宽）。它与并发无关，是墙钟的**下界**：并发再高也不能让这些字节少过一个。
    ``total_seconds`` 取 ``max(并发模型, 传输窗口)`` —— 所以它**永远不会小于传输窗口**，
    高并发场景下报出来的是"带宽决定的那个时间"，而不是一个乐观的假象。
    这两个数在 1000 台规模上恰恰是最硬的约束 —— 1000 台 × 64 MB 在 4 MB/s 下
    是 4.4 小时纯传输。
    """
    counts = list(per_host_device_counts or [])
    per_device = [max(int(item), 1) for item in per_device_seconds]
    size = max(int(firmware_bytes), 0)
    kbps = max(int(network_kbps), 64)
    if not per_device:
        return BatchEstimate(
            host_count=0,
            device_count=0,
            max_hosts=max(int(max_hosts), 1),
            max_devices_per_host=max(int(max_devices_per_host), 1),
            waves=0,
            longest_host_seconds=0,
            total_seconds=0,
            slowest_device_seconds=0,
            batches=max(int(batches), 1),
            transfer_bytes=0,
            transfer_seconds=0,
            network_kbps=kbps,
        )

    slowest = max(per_device)
    parallelism = max(int(max_devices_per_host), 1)

    if counts:
        host_seconds: list[int] = []
        cursor = 0
        for count in counts:
            chunk = per_device[cursor : cursor + max(int(count), 0)]
            cursor += max(int(count), 0)
            host_seconds.append(sum(chunk) // parallelism if chunk else 0)
        host_count = len(counts)
    else:
        # 没有主机分布信息：按"每台主机一张卡"退化，等价于设备数 = 主机数。
        host_seconds = list(per_device)
        host_count = len(per_device)

    longest_host = max(host_seconds) if host_seconds else 0
    concurrency = max(int(max_hosts), 1)
    waves = max(int(math.ceil(host_count / concurrency)), 1) if host_count else 0

    transfer_bytes = size * len(per_device)
    transfer_seconds = int(math.ceil(transfer_bytes / 1024 / kbps)) if size else 0
    # ⚠️ 墙钟**不能小于传输窗口**：并发能把"等待"叠起来，但叠不了**字节** ——
    # 整批要过的镜像总字节数是固定的，链路上限决定了时间下界。
    # 少了这个 max()，并发一调高（如 256 台）就会算出"整批 27 分钟"而传输实际要
    # 1 小时 56 分 —— 报告自相矛盾，用户会按错误的窗口排期（2026-10-03 现场）。
    wall_seconds = max(waves * longest_host, transfer_seconds)

    return BatchEstimate(
        host_count=host_count,
        device_count=len(per_device),
        max_hosts=concurrency,
        max_devices_per_host=parallelism,
        waves=waves,
        longest_host_seconds=longest_host,
        total_seconds=wall_seconds,
        slowest_device_seconds=slowest,
        batches=max(int(batches), 1),
        transfer_bytes=transfer_bytes,
        transfer_seconds=transfer_seconds,
        network_kbps=kbps,
    )


def suggest_batches(
    *,
    host_count: int,
    max_hosts: int,
    recommend_hosts_per_batch: int,
) -> tuple[int, int]:
    """分批建议：``(批数, 每批主机数)``。

    大批量（如 1000 台）一次性下发有三个真实风险：主控文件句柄与内存、
    SSH 会话被中间设备掐断、以及"刷到第 300 台才发现配置写错了"。
    分批把失败半径限制在一批之内，且每批之间可以人工看一眼报告。

    ``recommend_hosts_per_batch`` 由 :mod:`firmware_manager.capacity` 依主控资源给出。
    """
    total = max(int(host_count), 0)
    per_batch = max(int(recommend_hosts_per_batch), 1)
    concurrency = max(int(max_hosts), 1)
    per_batch = min(per_batch, concurrency) if concurrency else per_batch
    if total <= per_batch:
        return 1, total or per_batch
    return int(math.ceil(total / per_batch)), per_batch


def format_duration(seconds: float) -> str:
    """``3661`` → ``"1 小时 1 分"``；``95`` → ``"1 分 35 秒"``；``0`` → ``"0 秒"``。

    刻意不显示秒级精度以外的小数：估算本就粗糙，``"1 小时 1 分 3 秒"``
    只会制造"这数字很准"的错觉。
    """
    total = int(max(round(seconds), 0))
    if total < 60:
        return f"{total} 秒"
    minutes, sec = divmod(total, 60)
    if minutes < 60:
        return f"{minutes} 分 {sec} 秒" if sec else f"{minutes} 分"
    hours, minute = divmod(minutes, 60)
    if hours < 24:
        return f"{hours} 小时 {minute} 分" if minute else f"{hours} 小时"
    days, hour = divmod(hours, 24)
    return f"{days} 天 {hour} 小时" if hour else f"{days} 天"
