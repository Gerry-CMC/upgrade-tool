"""批量升级能力预检 —— 回答"一次刷 1000 台到底行不行"（PRD §16 / §23）。

**为什么需要它**：§16 只规定了"主机并行、单机设备串行"，没说"最多能并多少台"。
而现场最容易出事的正是这一步 —— 用户把 1000 台一次性丢进来，工具不会拒绝，
于是主控的内存、文件句柄、SSH 会话数、SQLite 写锁在同一分钟里一起到达上限，
表现是"跑到第 400 台突然全挂"，且**已经刷过的那些无法回退**。

本模块在**下发之前**把这几项挨个量一遍，给出：

1. 逐项体检结论（通过 / 注意 / 不通过 + 处置建议）；
2. **单次并发上限** —— 由这台主控的**实测能力**推出，共六项取最小：
   CPU 核数 / 可用内存 / 文件句柄 / **磁盘写带宽** / **SQLite 提交速率** / **网络带宽**。
   **既与用户当前的 ``execution.max_hosts`` 无关，也没有任何写死的绝对上限**
   （换一台主控，这个数字就跟着变）；并明确告诉用户"现在设的是几台、**最多**能设几台"。
   再据此给分批建议（批数 × 每批台数），把失败半径限制在一批之内；
   ⚠️ 这是**上限**不是"建议值/目标值"（2026-10-10 用户口径：不能让用户超过它）：
   它是六项能力的**承受极限**，贴着极限跑并不更快（整批墙钟还受传输窗口约束），
   现场条件只要比体检时差一点就会过载。所有文案一律只说"不要超过"，不再写"调大到 N 台"。
3. 整批墙钟耗时估算（口径见 :mod:`firmware_manager.estimates`，按**并发上限**算）。

**体检项的口径分三类，报告里必须区分开**（否则用户会拿一个"实测值"去对账，
却发现它是约定的经验值）：

* **实测类** —— CPU 核数、可用内存、工作区剩余磁盘、文件句柄上限、
  SQLite 的 journal_mode / busy_timeout、并发与超时配置。这些是**当前这台主控
  此刻的事实**，改一个数就能立刻重测出来。
* **实测探测类** —— **磁盘写带宽**与 **SQLite 提交速率**。这两项系统 API 读不到，
  只能往工作区写个临时文件测一下（测完必删，结果缓存一小时，见
  :data:`CAPABILITY_FILE_NAME`）。它们同样随机器变化，但**有测量开销**。
* **经验估计类** —— 并发会话的内存/句柄占用、目标机上空闲空间、
  传输窗口里的"每设备多少字节"。这些**读不到**（目标机还没连、单台占用只能估），
  一律用保守的经验值算，并在报告里写明"按 X 计"。

三类都摆出来，但**绝不把估计值写成实测值** —— 现场按错误前提做决定的代价，
比多读两行说明高得多。
"""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import sqlite3
import time
from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final

from .bandwidth import effective_kbps, load_samples
from .constants import DEFAULT_DEVICE_LOST_PROBE_WINDOW_SECONDS
from .estimates import (
    CONNECTIONS_PER_HOST,
    DEFAULT_NETWORK_KBPS,
    PER_DEVICE_MASTER_BYTES,
    PER_DEVICE_REMOTE_BYTES,
    BatchEstimate,
    estimate_batch,
    estimate_device_seconds,
    format_duration,
    format_kbps,
    suggest_batches,
)

__all__ = [
    "CapacityCheck",
    "CapacityReport",
    "LEVEL_FAIL",
    "LEVEL_OK",
    "LEVEL_WARN",
    "available_memory_bytes",
    "cpu_count",
    "disk_free_bytes",
    "disk_write_kbps",
    "master_io_capability",
    "open_file_limit",
    "preflight_capacity",
    "sqlite_write_rate",
]

LEVEL_OK: Final[str] = "ok"
LEVEL_WARN: Final[str] = "warn"
LEVEL_FAIL: Final[str] = "fail"

#: 每 CPU 核能"舒适"驱动的并发主机数 —— **按核数缩放**，所以上限会随主控配置变化。
#:
#: 依据（三条都指向"核数"这一个量，不是拍脑袋）：
#:
#: * 每台并发主机占 :data:`CONNECTIONS_PER_HOST` = 4 条连接（SSH + SFTP + 执行通道 + 探测）；
#: * 调度器是 ``ThreadPoolExecutor(max_workers=主机数)``（``core/orchestrator.py``），
#:   **一台主机一个线程**；会话加解密走 ``cryptography`` 的 C 扩展（释放 GIL），
#:   但 Paramiko 的分帧 / 解析是纯 Python，仍受 GIL 约束 —— 所以瓶颈落在核数上；
#: * 现场口径：8~16 核主控跑 200 台并发时主控侧已明显吃力（≈ 12~25 台/核），
#:   取 8 作为"舒适"值（留一倍以上余量）。
#:
#: 它是**系数**不是上限：主控越强，算出来的上限越大。要改就只改这一个数字。
CONCURRENT_HOSTS_PER_CORE: Final[int] = 8

# --- 2026-10-03 停用：写死的绝对并发上限 ---
# COMFORTABLE_MAX_HOSTS: Final[int] = 50
#   原注释：单主控建议的并发主机上限。超过它，SSH 会话建立风暴与 SQLite 写竞争会
#   先于目标机成为瓶颈；实测 200 台并发时主控侧已明显吃力，取 50 作为"舒适上限"。
#   ⚠️ 为什么停用：它是**与机器无关的绝对值** —— 4 核 / 8 GB 的主控和 32 核 / 128 GB
#   的主控都被砍到 50，"上限随主控配置变化"就成了一句空话（现场实测：本机硬件口径
#   能支撑 256 台，被这个 50 一刀砍掉 80%）。它想表达的"SSH 会话风暴 / 写锁竞争"
#   本来就与核数正相关，现在由 ``CONCURRENT_HOSTS_PER_CORE × 核数`` 表达（随机器缩放），
#   风险提示改为文案，见体检项 ③。

#: 主控侧每设备产物的经验占用（日志 + 报告 + 备份副本），用于磁盘体检。
_MASTER_BYTES_PER_DEVICE: Final[int] = PER_DEVICE_MASTER_BYTES

#: 主控内存的经验占用（每并发主机约 6 MB：Paramiko 会话 + 缓冲）。
_MASTER_BYTES_PER_HOST: Final[int] = 6 * 1024 * 1024

#: 一份刷写产物（转储镜像 + 备份）留在**目标机**上的经验占用。用于"目标机空不空得下"
#: 这一项 —— 它读不到（要连上去才知道），所以是按经验值的估计，报告里必须写明。
_REMOTE_BYTES_PER_DEVICE: Final[int] = PER_DEVICE_REMOTE_BYTES

#: 网络占用达到这个比例就告警：链路上还有其它业务时，把带宽吃满会波及别人。
_NETWORK_CONCERN_RATIO: Final[float] = 0.5

#: 磁盘写入探测的字节数（8 MiB）。够跨过文件系统缓存抖动，又不至于在慢盘上把预检卡住。
_DISK_PROBE_BYTES: Final[int] = 8 * 1024 * 1024

#: SQLite 写入探测的条数。逐条 commit（**最保守**：真实路径是每台设备一次状态变更写一条，
#: 不是批量提交），所以测出来的是"最坏情况下的提交速率"。
_SQLITE_PROBE_ROWS: Final[int] = 300

#: 探测临时文件/库的前缀（都落在工作区根，**用完必删**）。
_PROBE_PREFIX: Final[str] = ".fwmanager-capacity-probe-"

#: 主控 I/O 能力（磁盘写带宽 / SQLite 提交速率）的**缓存文件**与有效期。
#:
#: 为什么要缓存：这两项是唯一读不到、只能靠"写个临时文件测一下"的量，而"写文件再删掉"
#: 在开了杀软、或目录被工具监听的机器上单次要 1~2 秒（实测同一份 ``unlink`` 在
#: ``%TEMP%`` 是 0.1s，在本项目目录是 1.8s —— 差别全在目录监听/实时扫描上）。
#: 盘速不会每分钟变，缓存一小时足够，也让"升级前自动预检"这条路径不会莫名多等几秒。
CAPABILITY_FILE_NAME: Final[str] = "master_capability.json"
_CAPABILITY_TTL_SECONDS: Final[int] = 3600


@dataclass(frozen=True, slots=True)
class CapacityCheck:
    """一项体检结论。"""

    name: str
    level: str
    message: str
    advice: str = ""

    @property
    def ok(self) -> bool:
        return self.level != LEVEL_FAIL

    def render(self) -> str:
        icon = {LEVEL_OK: "✓", LEVEL_WARN: "!", LEVEL_FAIL: "✗"}.get(self.level, "?")
        text = f"  {icon} {self.name}：{self.message}"
        if self.advice:
            text += f"\n      → {self.advice}"
        return text


@dataclass(frozen=True, slots=True)
class CapacityReport:
    """整批能力预检报告。"""

    checks: tuple[CapacityCheck, ...] = ()
    estimate: BatchEstimate | None = None
    batches: int = 1
    hosts_per_batch: int = 0
    #: **单次并发上限（台数）** —— 现场最想知道的那个数字，也是这份报告的核心产出。
    #:
    #: ⚠️ 它是**上限**（六项能力取最小的承受极限），不是"建议值/目标值" ——
    #: 所有文案只说"不要超过"（2026-10-10 用户口径）。贴着极限跑并不更快，
    #: 而现场条件比体检时差一点就会过载。
    #: ⚠️ 它**只由主控这台机器的实测配置推导**（CPU 核数 / 可用内存 / 文件句柄 /
    #: 磁盘写带宽 / SQLite 提交速率 / 网络带宽），**不受** ``execution.max_hosts`` 影响
    #: —— 那个值恰恰是让用户"根据它去改"的对象。把配置值掺进来会让上限变成
    #: "你现在设了几台就是几台"，等于没有结论。
    #: 也没有任何**写死的绝对上限**：换一台主控，这个数字就跟着变（见 :attr:`master_limits`）。
    safe_max_hosts: int = 0
    #: 用户**当前**在 settings 里设的 ``execution.max_hosts``。只用于和
    #: :attr:`safe_max_hosts` 做对比，给出"该不该改、改成多少"的那句话。
    configured_max_hosts: int = 0
    #: :attr:`safe_max_hosts` 是**被谁卡住的**（"CPU 核数" / "主控可用内存" / "文件句柄上限"）。
    #: 没有它，"建议 12 台"就是个无法解释的数字 —— 用户不知道该信不信。
    limiting_factor: str = ""
    #: 主控上限**明细**：``[(算法说明, 该算法算出的台数), …]``，如
    #: ``("CPU 32 核 × 8/核", 256)``。写进报告是为了让"建议 N 台"可复核 ——
    #: 用户能自己看出这个数字是**按这台机器的什么配置**算出来的（换台机器就会变）。
    master_limits: tuple[tuple[str, int], ...] = ()
    #: 本次范围（与 ``estimate`` 同源，供报告首行与弹窗直接引用）。
    host_count: int = 0
    device_count: int = 0
    memory_bytes: int | None = None
    disk_free_bytes: int | None = None
    file_limit: int | None = None
    cpu_count: int | None = None
    #: 估算所用的上传带宽（KB/s）—— 写进报告让"传输窗口"可复核。
    network_kbps: int = DEFAULT_NETWORK_KBPS
    #: 这个带宽**是怎么来的**（实测 N 个样本 / 尚无样本的保守兜底）。没有它，报告里的
    #: "传输窗口 ≈ 4 小时"就是个无法复核的数字：用户不知道该信它还是该怀疑它。
    bandwidth_source: str = ""
    #: 升级期间是否可能涉及设备重启（影响"变更窗口"这一项）。
    reboot_required: bool = False

    @property
    def recommended_max_hosts(self) -> int:
        """兼容旧名：等同于 :attr:`safe_max_hosts`（"单次并发上限台数"）。"""
        return self.safe_max_hosts

    @property
    def failures(self) -> tuple[CapacityCheck, ...]:
        return tuple(item for item in self.checks if item.level == LEVEL_FAIL)

    @property
    def warnings(self) -> tuple[CapacityCheck, ...]:
        return tuple(item for item in self.checks if item.level == LEVEL_WARN)

    @property
    def one_shot(self) -> bool:
        """本次范围能否**一次跑完**（不超上限就不需要分批）。"""
        return self.host_count > 0 and self.host_count <= max(self.safe_max_hosts, 1)

    @property
    def concurrency_advice(self) -> str:
        """ "当前设置 vs 上限"那一句 —— 用户看完就知道该不该改、**最多**能设多少。

        ⚠️ 这里给的是**上限**，不是"目标值"（2026-10-10 用户口径：不能让用户超过它）。
        旧文案是"当前设置 M 台（偏保守）；主控还能再快，可到「参数设置」把「同时刷几台
        机器」调大到 N 台" —— 那是在**催**用户把并发拉到 N。而 N 是六项能力取最小得出的
        **承受极限**，不是甜点值：贴着极限跑并不会更快（整批墙钟由传输窗口决定，
        见 :mod:`firmware_manager.estimates`），但现场条件只要比体检时差一点就会过载
        （SSH 会话风暴 / SQLite 写锁竞争 / 主控内存吃紧）。所以现在一律只说"不超过"。

        四种情形（**没有一种会给出大于上限的数字**）：

        * 没设过 → "设为不超过 N 台"；
        * 正好等于上限 → "不用改"；
        * **大于**上限 → 必须调小（这才是真会出事的那个方向）；
        * 小于上限 → 只在"本次规模确实更大"时才提一句，且一律带"不要超过 N 台"。
          本次只有 3 台而当前设 10 台时，答案是"已够，不用改" —— 用户没有任何理由
          把并发设得比"要刷的机器数"还大。
        """
        rec = max(self.safe_max_hosts, 1)
        cur = self.configured_max_hosts
        if cur <= 0:
            return f"建议把「同时刷几台机器」设为不超过 {rec} 台"
        if cur == rec:
            return f"当前设置 {cur} 台，正好在上限，不用改"
        if cur > rec:
            return (
                f"当前设置 {cur} 台超过上限 {rec} 台；"
                f"请到「参数设置」把「同时刷几台机器」调到不超过 {rec} 台"
            )
        # cur < rec：没超上限，**绝不催用户往上加**（旧文案就是这么把并发推到极限的）。
        if self.host_count <= 0:
            return f"当前设置 {cur} 台未超过上限 {rec} 台"
        if self.host_count <= cur:
            return f"当前设置 {cur} 台已够本次 {self.host_count} 台，不用改"
        if self.host_count <= rec:
            return (
                f"本次只有 {self.host_count} 台，设到 {self.host_count} 台就够"
                f"（上限 {rec} 台，不要超过）"
            )
        return f"当前设置 {cur} 台未超过上限 {rec} 台，要提速也别超过 {rec} 台"

    @property
    def batch_line(self) -> str:
        """一句话说清"并发上限几台、本次要分几批、当前设置要不要改"。

        报告、弹窗首行、执行前日志共用同一句 —— 三处口径必须一致，
        否则用户会拿两个不同的数字去对账。

        刻意不用 Markdown 强调符：这句话会同时进 ``QMessageBox``（纯文本）与「日志」页，
        星号只会原样显示出来。
        """
        if self.host_count <= 0:
            return "本次没有待处理的主机"
        head = f"单次并发不要超过 {self.safe_max_hosts} 台主机（受「{self.limiting_factor}」限制）"
        if self.one_shot:
            tail = f"本次 {self.host_count} 台可一次跑完"
        else:
            tail = (
                f"本次 {self.host_count} 台按上限分 {self.batches} 批、"
                f"每批 {self.hosts_per_batch} 台"
            )
        return f"{head}；{tail}；{self.concurrency_advice}。"

    @property
    def verdict(self) -> str:
        """一句话结论（界面状态栏与弹窗首行都用它）。"""
        if self.failures:
            return (
                f"不建议直接执行：{len(self.failures)} 项硬性问题需先处理"
                f"（已刷过的设备无法自动回退）"
            )
        if self.host_count <= 0:
            return "无可执行对象：先扫描并选中产品型号"
        head = f"可以执行：单次并发不要超过 {self.safe_max_hosts} 台主机"
        if self.one_shot:
            head += f"，本次 {self.host_count} 台可一次跑完"
        else:
            head += f"，本次 {self.host_count} 台需分 {self.batches} 批"
        if self.warnings:
            head += f"（另有 {len(self.warnings)} 项需注意）"
        return head

    @property
    def overall_level(self) -> str:
        """整批的总体等级（供界面着色）：任一硬问题 → fail，否则有注意项 → warn。"""
        if self.failures:
            return LEVEL_FAIL
        if self.warnings:
            return LEVEL_WARN
        return LEVEL_OK

    def render(self, *, hint: str = "") -> str:
        """可读报告（GUI「日志」页 / CLI 原样打印）。

        ``hint`` 是调用方追加的一句上下文（如"升级前自动预检"），放在结论下方 ——
        同一份报告在"手动点按钮"与"执行前自动跑"两条路径上都会出现，读的人需要
        知道它此刻是在拦谁。
        """
        lines = ["【批量升级能力预检】"]
        if self.estimate is not None:
            lines.append(f"  规模：{self.estimate.summary}")
            if self.estimate.serial_seconds:
                lines.append(
                    f"  串行上限（并发=1）：{format_duration(self.estimate.serial_seconds)}"
                    f"　并发不超过 {self.safe_max_hosts} 台时可压到 "
                    f"{format_duration(self.estimate.total_seconds)}"
                )
        lines.append(
            f"  主控：CPU {self.cpu_count or '未知'} 核，"
            f"内存可用 {_mb(self.memory_bytes)}，"
            f"工作区剩余 {_mb(self.disk_free_bytes)}，"
            f"文件句柄上限 {self.file_limit or '不适用'}"
        )
        # "建议 N 台"必须可复核：把**每一项上限的算法**摊开，用户才看得出它随这台机器怎么变、
        # 以及到底是哪一项先把台数卡住的（逐行列出，不挤成一行）。
        if self.master_limits:
            lines.append(f"  主控并发上限明细（逐项折算，取最小 = {self.safe_max_hosts} 台）：")
            lines.extend(f"      · {how} → {count} 台" for how, count in self.master_limits)
        lines.append(
            f"  带宽口径：{format_kbps(self.network_kbps)}"
            f"（{self.bandwidth_source or '口径未标注'}；只用于估算传输窗口）"
        )
        # 现场最关心的那个数字放在体检项之前 —— 它是这份报告的结论本身。
        lines.append(f"  并发上限：{self.batch_line}")
        lines.append("  体检项：")
        lines.extend(item.render() for item in self.checks)
        lines.append(f"  分批建议：{self._batch_advice()}")
        lines.append(f"  结论：{self.verdict}")
        if hint:
            lines.append(f"  （{hint}）")
        return "\n".join(lines)

    def _batch_advice(self) -> str:
        if self.host_count <= 0:
            return "本次没有待处理主机"
        if self.batches <= 1:
            return f"本次 {self.host_count} 台在并发上限内，可一次跑完"
        return (
            f"并发不超过 {self.safe_max_hosts} 台时，"
            f"本次 {self.host_count} 台分 {self.batches} 批，每批 {self.hosts_per_batch} 台"
            f"（受「{self.limiting_factor}」限制）"
        )


# ====================================================================== #
# 资源探针（不依赖 psutil：交付物必须开箱即用，多一个依赖就多一个装不上的现场）
# ====================================================================== #
def disk_free_bytes(path: str | Path) -> int | None:
    """工作区所在卷的剩余空间（字节）；取不到返回 ``None``。"""
    target = Path(path)
    while not target.exists() and target.parent != target:
        target = target.parent
    try:
        return int(shutil.disk_usage(target).free)
    except OSError:
        return None


def available_memory_bytes() -> int | None:
    """主控可用内存（字节）。依次尝试 ``psutil`` → ``/proc/meminfo`` → Windows API。

    三条路径都失败就返回 ``None``（报告里写"未知"），**绝不猜一个数字** ——
    猜错的内存值会让用户按错误的前提决定要不要分批。
    """
    try:  # 1) 装了 psutil 就用它（可选依赖，不存在也不影响）
        import psutil  # type: ignore[import-not-found]

        return int(psutil.virtual_memory().available)
    except Exception:
        pass

    proc = Path("/proc/meminfo")  # 2) Linux
    if proc.is_file():
        try:
            for line in proc.read_text(encoding="utf-8").splitlines():
                if line.startswith("MemAvailable:"):
                    return int(line.split()[1]) * 1024
        except (OSError, ValueError, IndexError):
            return None

    if os.name == "nt":  # 3) Windows
        return _windows_available_memory()
    return None


def _windows_available_memory() -> int | None:
    """``GlobalMemoryStatusEx`` 读可用物理内存（纯 ctypes，无第三方依赖）。"""
    import ctypes

    class _MemoryStatusEx(ctypes.Structure):
        _fields_ = [
            ("dwLength", ctypes.c_ulong),
            ("dwMemoryLoad", ctypes.c_ulong),
            ("ullTotalPhys", ctypes.c_ulonglong),
            ("ullAvailPhys", ctypes.c_ulonglong),
            ("ullTotalPageFile", ctypes.c_ulonglong),
            ("ullAvailPageFile", ctypes.c_ulonglong),
            ("ullTotalVirtual", ctypes.c_ulonglong),
            ("ullAvailVirtual", ctypes.c_ulonglong),
            ("ullAvailExtendedVirtual", ctypes.c_ulonglong),
        ]

    try:
        status = _MemoryStatusEx()
        status.dwLength = ctypes.sizeof(_MemoryStatusEx)
        if not ctypes.windll.kernel32.GlobalMemoryStatusEx(ctypes.byref(status)):  # type: ignore[attr-defined]
            return None
        return int(status.ullAvailPhys)
    except Exception:
        return None


def open_file_limit() -> int | None:
    """当前进程的文件句柄上限；Windows 无该概念（返回 ``None``，报告写"不适用"）。"""
    if os.name == "nt":
        return None
    try:
        import resource

        soft, _hard = resource.getrlimit(resource.RLIMIT_NOFILE)
        return None if soft in (-1, resource.RLIM_INFINITY) else int(soft)
    except Exception:
        return None


def cpu_count() -> int | None:
    """主控的逻辑 CPU 核数；取不到返回 ``None``（报告写"未知"）。

    单独包一层而不是直接调 ``os.cpu_count()``：并发上限由它推导，
    测试必须能把这一项**钉成固定值**，否则"上限 50 台"会随跑测试的机器变来变去。
    """
    return os.cpu_count()


def _probe_root(root: str | Path | None) -> Path | None:
    """把探测目标规整到一个**已存在**的目录；拿不到返回 ``None``（探测项不参与取值）。"""
    if root is None:
        return None
    target = Path(root)
    while not target.exists() and target.parent != target:
        target = target.parent
    return target if target.is_dir() else None


def disk_write_kbps(root: str | Path | None) -> int | None:
    """实测主控工作区所在盘的**顺序写**带宽（KB/s）；写不了 → ``None``。

    为什么必须实测而不是查表：日志 / 报告 / 备份都落在工作区，而这块盘可能是
    NVMe（数 GB/s）、机械盘（~150 MB/s）或**网络盘**（几十 MB/s 甚至更低）——
    差两三个数量级，写死一个值等于没算。这也正是"磁盘写能力"该进并发模型的理由：
    并发 N 台时，主控侧的产物写入速率 ≈ ``N × 每设备产物 ÷ 单台耗时``。

    写 8 MiB 随机内容 + ``fsync``，测完**立刻删**。随机内容是刻意的：全零文件会被
    文件系统 / 存储的压缩去重"加速"，测出来的数字虚高。
    """
    target = _probe_root(root)
    if target is None:
        return None
    tmp = target / f"{_PROBE_PREFIX}{os.urandom(6).hex()}.bin"
    try:
        block = os.urandom(1024 * 1024)
        start = time.perf_counter()
        with open(tmp, "wb") as handle:
            for _ in range(max(_DISK_PROBE_BYTES // len(block), 1)):
                handle.write(block)
            handle.flush()
            os.fsync(handle.fileno())
        seconds = time.perf_counter() - start
        if seconds <= 0:
            return None
        return int(_DISK_PROBE_BYTES / seconds / 1024)
    except OSError:
        return None
    finally:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def sqlite_write_rate(root: str | Path | None) -> int | None:
    """实测该盘上 **SQLite(WAL) 每秒能提交多少条事件**；失败 → ``None``。

    口径：建一个与运行期**同目录**的临时库（所以磁盘特性一致），开 WAL，
    逐条 ``INSERT`` + 逐条 ``commit``（最保守 —— 真实路径是每次状态变更一条事件），
    测出提交速率后把库连同 ``-wal`` / ``-shm`` 一起删掉。

    为什么要实测：SQLite 的提交速率几乎完全由底层磁盘的 fsync 决定 ——
    SSD 上几万条/秒，网络盘 / 慢盘上可能只有几十条/秒。并发 N 台时事件写入速率
    ≈ ``N ÷ 轮询间隔``（提交-轮询模型，每轮每台最多一条事件），两者一比就是
    "数据库这一项允许的并发台数"。
    """
    target = _probe_root(root)
    if target is None:
        return None
    db = target / f"{_PROBE_PREFIX}{os.urandom(6).hex()}.db"
    try:
        conn = sqlite3.connect(str(db))
        try:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("CREATE TABLE probe (id INTEGER PRIMARY KEY, payload TEXT)")
            conn.commit()
            start = time.perf_counter()
            for index in range(_SQLITE_PROBE_ROWS):
                conn.execute("INSERT INTO probe (payload) VALUES (?)", (f"event-{index}",))
                conn.commit()
            seconds = time.perf_counter() - start
        finally:
            conn.close()
        if seconds <= 0:
            return None
        return int(_SQLITE_PROBE_ROWS / seconds)
    except sqlite3.Error:
        return None
    finally:
        for suffix in ("", "-wal", "-shm"):
            with contextlib.suppress(OSError):
                Path(f"{db}{suffix}").unlink(missing_ok=True)


def master_io_capability(root: str | Path | None) -> tuple[int | None, int | None]:
    """主控工作区的 I/O 能力 ``(磁盘写 KB/s, SQLite 提交条/秒)``；测不到 → ``None``。

    结果缓存在 ``<工作区>/master_capability.json``（TTL :data:`_CAPABILITY_TTL_SECONDS`），
    理由见 :data:`CAPABILITY_FILE_NAME` 的注释 —— 不缓存的话每次预检都要往工作区
    写/删临时文件，在开杀软的机器上要白等好几秒。

    **任何异常都吞掉**（该项返回 ``None``，不参与并发折算）：一个探测失败绝不能把
    预检带走。缓存坏了 / 过期 / 写不进去也都只影响"这一次要不要重测"。
    """
    path = _capability_cache_path(root)
    cached = _read_capability_cache(path)
    if cached is not None:
        return cached
    disk = disk_write_kbps(root)
    rate = sqlite_write_rate(root)
    _write_capability_cache(path, disk, rate)
    return disk, rate


def _capability_cache_path(root: str | Path | None) -> Path | None:
    target = _probe_root(root)
    return None if target is None else target / CAPABILITY_FILE_NAME


def _read_capability_cache(path: Path | None) -> tuple[int | None, int | None] | None:
    """读缓存；文件不在 / 过期 / 坏了 → ``None``（触发重新实测）。"""
    if path is None:
        return None
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
        if not isinstance(payload, dict):
            return None
        if time.time() - float(payload.get("at") or 0) > _CAPABILITY_TTL_SECONDS:
            return None
        return _optional_int(payload.get("disk_kbps")), _optional_int(payload.get("sqlite_rate"))
    except (OSError, ValueError, TypeError):
        return None


def _write_capability_cache(path: Path | None, disk: int | None, rate: int | None) -> None:
    """写缓存（tmp + ``os.replace`` 原子替换；写不进去就算了，不影响本次结果）。"""
    if path is None:
        return
    payload = {
        "version": 1,
        "at": time.time(),
        "disk_kbps": disk,
        "sqlite_rate": rate,
    }
    tmp = path.with_name(path.name + ".tmp")
    try:
        # ``newline=""``：与全仓约定一致（Windows 上不能写出 CRLF）。
        tmp.write_text(
            json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8", newline=""
        )
        os.replace(tmp, path)
    except OSError:
        with contextlib.suppress(OSError):
            tmp.unlink(missing_ok=True)


def _optional_int(value: Any) -> int | None:
    try:
        return int(value) if value is not None else None
    except (TypeError, ValueError):
        return None


def _mb(value: int | None) -> str:
    if value is None:
        return "未知"
    if value >= 1024**3:
        return f"{value / 1024**3:.1f} GB"
    return f"{value / 1024**2:.0f} MB"


# ====================================================================== #
# 预检主体
# ====================================================================== #
def preflight_capacity(
    *,
    host_count: int,
    per_host_device_counts: Sequence[int] = (),
    settings: Any = None,
    workspace_root: str | Path | None = None,
    firmware_bytes: int = 0,
    reboot_required: bool = False,
    device_count: int | None = None,
) -> CapacityReport:
    """跑一遍批量能力预检。

    体检项共 13 项，按"先拦硬问题、再报注意项"排（见各段注释）：

    ① 规模 / ② 并发度 / ③ 单主控并发上限 / ④ 文件句柄 / ⑤ 主控内存 /
    ⑥ 工作区磁盘 / ⑦ 任务超时 / ⑧ SQLite 并发写 / ⑨ CPU /
    ⑩ 网络带宽与传输窗口 / ⑪ 目标机磁盘（经验估计）/ ⑫ 变更窗口 /
    ⑬ 分批建议（按**并发上限**算）。

    其中 ④⑤⑨ 判的是"按你**当前设置**跑会不会出事"，而 :attr:`CapacityReport.safe_max_hosts`
    回答的是"这台主控**建议**一次并发几台" —— 两者是不同的问题，都有用：
    前者决定"现在能不能按下去"，后者决定"该把「同时刷几台机器」改成多少"。

    :param host_count: 本次要处理的主机数。
    :param per_host_device_counts: 每台主机上待刷设备数（用于算出"最慢主机"）。
        不给时退化为"每台主机 1 张卡"。
    :param device_count: 设备总数；不给时由 ``per_host_device_counts`` 求和。
    :param firmware_bytes: 单台设备的固件镜像大小（估上传耗时、传输窗口与磁盘占用）。
    """
    hosts = max(int(host_count), 0)
    counts = [max(int(item), 0) for item in per_host_device_counts]
    devices = int(device_count) if device_count is not None else sum(counts) or hosts

    configured_hosts = _setting_int(settings, "execution.max_hosts", 10)
    max_devices = _setting_int(settings, "execution.max_devices_per_host", 1)
    overall_timeout = _setting_int(settings, "timeout.overall_task_timeout", 3600)
    poll_interval = _setting_int(settings, "timeout.poll_interval", 5)
    journal_mode = str(_setting(settings, "database.journal_mode", "WAL") or "WAL")
    busy_timeout = _setting_int(settings, "database.busy_timeout_ms", 5000)
    configured_kbps = _setting_int(settings, "execution.network_kbps", DEFAULT_NETWORK_KBPS)
    if configured_kbps <= 0:  # 配置写成 0 时退回默认值：0 会让"传输窗口"除零
        configured_kbps = DEFAULT_NETWORK_KBPS
    # 实测优先：传送时顺手记下的真实吞吐，比手填的数字可信。
    # 留档在工作区根（``bandwidth.json``），没有就退回保守兜底值 —— 首轮必然如此。
    samples = load_samples(workspace_root) if workspace_root is not None else ()
    network_kbps, bandwidth_source = effective_kbps(configured=configured_kbps, samples=samples)

    # 探针先跑：**并发上限完全由这台主控的实测能力推导**，与
    # ``execution.max_hosts``（用户当前设置）无关 —— 那个值正是本报告要让用户去改的对象。
    memory = available_memory_bytes()
    disk = disk_free_bytes(workspace_root) if workspace_root is not None else None
    file_limit = open_file_limit()
    cpu = cpu_count()
    disk_kbps, sqlite_rate = master_io_capability(workspace_root)

    single = estimate_device_seconds(
        firmware_bytes=firmware_bytes,
        reboot_required=reboot_required,
        upload_kbps=network_kbps,
        settings=settings,
    )
    recommended, limiting, master_limits = _recommended_hosts(
        MasterCapability(
            cpu=cpu,
            memory=memory,
            file_limit=file_limit,
            disk_kbps=disk_kbps,
            sqlite_rate=sqlite_rate,
            network_kbps=network_kbps,
            device_seconds=single.total,
            upload_seconds=single.upload,
            overall_timeout=overall_timeout,
            poll_interval=poll_interval,
        )
    )
    # 墙钟预估按**并发上限**算：预检的用法就是"看上限 → 按上限去设置 → 执行"，
    # 所以它给出的应该是"采纳建议之后的样子"，而不是"维持现状会怎样"。
    estimate = estimate_batch(
        per_device_seconds=[single.total] * max(devices, 1),
        per_host_device_counts=counts or None,
        max_hosts=recommended,
        max_devices_per_host=max_devices,
        firmware_bytes=firmware_bytes,
        network_kbps=network_kbps,
    )

    checks: list[CapacityCheck] = []

    # ---- ① 规模：有没有东西可刷 ----
    if hosts <= 0:
        checks.append(
            CapacityCheck("规模", LEVEL_FAIL, "本次没有待处理的主机", "先扫描并选中产品型号")
        )

    # ---- ② 并发度：并发上限几台、本次要跑几轮 ----
    if hosts <= 0:
        pass  # 已在「规模」里报过，不重复
    else:
        rounds = (
            f"{hosts} 台按上限 {recommended} 台需 {estimate.waves} 轮"
            if hosts > recommended
            else f"{hosts} 台在 {recommended} 台上限内，一次就能跑完"
        )
        checks.append(
            CapacityCheck(
                "并发度",
                LEVEL_OK,
                f"单次并发上限 {recommended} 台（按这台主控的「{limiting}」折算，不要超过）；"
                f"{rounds}",
                "这个上限只按这台主控的配置算（明细见报告「主控并发上限明细」一行），"
                "与你现在设的台数无关 —— 换一台主控，这个数字就会变。\n"
                "它是「承受极限」不是「目标值」：并发越高，主控侧 SSH 会话建立与 SQLite "
                "写入压力越大，而整批墙钟还受传输窗口约束 —— 贴着上限跑通常并不更快。",
            )
        )

    # ---- ③ 单主控并发承受能力：当前设置有没有超过这台主控扛得住的量 ----
    # 判的是**用户当前设置**：上限本身已经是"主控能承受的量"，拿它跟自己比永远不会告警。
    # 真正会出事的是"用户把 max_hosts 调得比这台主控扛得住的还大"。
    if configured_hosts > recommended:
        checks.append(
            CapacityCheck(
                "单主控并发上限",
                LEVEL_WARN,
                f"当前设置并发 {configured_hosts} 台超过这台主控可承受的 {recommended} 台"
                f"（受「{limiting}」限制）",
                f"到「参数设置」把「同时刷几台机器」调到不超过 {recommended} 台。"
                "调过大会让主控侧的 SSH 会话建立与 SQLite 写入先成为瓶颈。",
            )
        )
    else:
        checks.append(
            CapacityCheck(
                "单主控并发上限",
                LEVEL_OK,
                f"当前设置并发 {configured_hosts} 台 ≤ 这台主控可承受的 {recommended} 台"
                f"（受「{limiting}」限制）",
                "并发越高，主控侧的 SSH 会话建立与 SQLite 写入压力越大；"
                f"首次放量建议先用小批（如 10 台）验证一轮，之后也不要超过 {recommended} 台。",
            )
        )

    # ---- ④ 文件句柄：并发连接数 × 每主机连接数 ----
    # 口径 = "按你**当前设置**跑，句柄够不够"。够不够这件事由上限来回答，
    # 但"现在就按下发按钮"的风险必须由当前设置来判 —— 两者回答的不是同一个问题。
    needed = configured_hosts * CONNECTIONS_PER_HOST + 64
    if file_limit is None:
        checks.append(
            CapacityCheck("文件句柄", LEVEL_OK, "当前平台无此上限（Windows 按句柄池管理）")
        )
    elif file_limit < needed:
        checks.append(
            CapacityCheck(
                "文件句柄",
                LEVEL_FAIL,
                f"上限 {file_limit}，按当前设置 {configured_hosts} 台预计需要约 {needed}",
                "先执行 ulimit -n 8192（或写进 /etc/security/limits.conf）再启动本工具；"
                f"也可先把「同时刷几台机器」降到不超过 {recommended} 台",
            )
        )
    else:
        checks.append(
            CapacityCheck(
                "文件句柄",
                LEVEL_OK,
                f"上限 {file_limit} ≥ 按当前设置 {configured_hosts} 台预计需要 {needed}",
            )
        )

    # ---- ⑤ 内存：并发会话 + 缓冲 ----
    memory_need = configured_hosts * _MASTER_BYTES_PER_HOST + 256 * 1024 * 1024
    if memory is None:
        checks.append(CapacityCheck("主控内存", LEVEL_OK, "无法读取（跳过该项，不影响执行）"))
    elif memory < memory_need:
        checks.append(
            CapacityCheck(
                "主控内存",
                LEVEL_FAIL,
                f"可用 {_mb(memory)}，按当前设置 {configured_hosts} 台预计需要约 {_mb(memory_need)}",
                "先关闭其它占内存的程序再重试；"
                f"也可先把「同时刷几台机器」降到建议的 {recommended} 台",
            )
        )
    else:
        checks.append(
            CapacityCheck(
                "主控内存",
                LEVEL_OK,
                f"可用 {_mb(memory)} ≥ 按当前设置 {configured_hosts} 台预计需要 {_mb(memory_need)}"
                f"（每并发主机按 {_mb(_MASTER_BYTES_PER_HOST)} 估）",
            )
        )

    # ---- ⑥ 磁盘：日志 / 报告 / 备份 ----
    disk_need = devices * _MASTER_BYTES_PER_DEVICE
    if disk is None:
        checks.append(CapacityCheck("工作区磁盘", LEVEL_OK, "无法读取（跳过该项，不影响执行）"))
    elif disk < disk_need:
        checks.append(
            CapacityCheck(
                "工作区磁盘",
                LEVEL_FAIL,
                f"剩余 {_mb(disk)}，本次预计产生约 {_mb(disk_need)} 产物",
                "先清理旧的 logs/reports/backup（fwmanager cleanup），或换一个更大的工作区",
            )
        )
    else:
        checks.append(
            CapacityCheck(
                "工作区磁盘",
                LEVEL_OK,
                f"剩余 {_mb(disk)} ≥ 预计产物 {_mb(disk_need)}"
                f"（每设备按 {_mb(_MASTER_BYTES_PER_DEVICE)} 估）",
            )
        )

    # ---- ⑦ 单任务超时 vs 单台预估耗时 ----
    if overall_timeout < single.total:
        checks.append(
            CapacityCheck(
                "任务超时",
                LEVEL_FAIL,
                f"overall_task_timeout={overall_timeout}s 小于单台预估 {single.total}s",
                "调大 timeout.overall_task_timeout，否则每台都会在刷写完成前被判超时",
            )
        )
    else:
        checks.append(
            CapacityCheck(
                "任务超时",
                LEVEL_OK,
                f"单台预估 {single.total}s，超时上限 {overall_timeout}s",
            )
        )

    # ---- ⑧ SQLite 并发写：WAL + busy_timeout ----
    if journal_mode.upper() != "WAL":
        checks.append(
            CapacityCheck(
                "数据库并发写",
                LEVEL_FAIL,
                f"journal_mode={journal_mode}（应为 WAL）",
                "并行执行必须开 WAL，否则高频写 TaskEvent 会 database is locked（§23）",
            )
        )
    elif busy_timeout < 5000:
        checks.append(
            CapacityCheck(
                "数据库并发写",
                LEVEL_WARN,
                f"WAL 已开，但 busy_timeout_ms={busy_timeout} 偏小",
                "建议设为 5000 以上，避免瞬时锁竞争直接失败",
            )
        )
    else:
        checks.append(
            CapacityCheck("数据库并发写", LEVEL_OK, f"WAL + busy_timeout {busy_timeout}ms")
        )

    # ---- ⑨ CPU：并发主机数远超核数时，主控自身会成为瓶颈 ----
    if cpu and configured_hosts > cpu * 8:
        checks.append(
            CapacityCheck(
                "CPU",
                LEVEL_WARN,
                f"当前设置并发 {configured_hosts} 台而 CPU 仅 {cpu} 核",
                f"并发主要受网络与目标机限制，但日志与哈希计算会占 CPU；"
                f"建议把「同时刷几台机器」降到 {recommended} 台并分批",
            )
        )
    else:
        checks.append(
            CapacityCheck(
                "CPU", LEVEL_OK, f"{cpu or '未知'} 核，当前设置并发 {configured_hosts} 台匹配"
            )
        )

    # ---- ⑩ 网络带宽与传输窗口：并发压不下去的那个下界 ----
    checks.append(_network_check(estimate=estimate))

    # ---- ⑪ 目标机磁盘（经验估计；读不到就说清是估计值） ----
    checks.append(_remote_disk_check(devices=devices, hosts=hosts))

    # ---- ⑫ 变更窗口：要重启就得留出重启回环 + 人工确认的时间 ----
    checks.append(
        _window_check(
            estimate=estimate, reboot_required=reboot_required, hosts=hosts, devices=devices
        )
    )

    # ---- ⑬ 分批建议：按**并发上限**算 ----
    # 预检的用法是"看建议 → 去设置里改 → 执行"，所以分批要按改完之后的并发算，
    # 而不是按用户此刻还没改的那个值算 —— 否则"分几批"与"建议几台"会互相打架。
    batches, per_batch = suggest_batches(
        host_count=hosts, max_hosts=recommended, recommend_hosts_per_batch=recommended
    )
    if any(item.level == LEVEL_FAIL for item in checks):
        # 有硬问题时不建议分批推进（分几批都一样会挂），但仍给出数字供参考。
        batches, per_batch = max(batches, 1), per_batch

    return CapacityReport(
        checks=tuple(checks),
        estimate=estimate,
        batches=batches,
        hosts_per_batch=per_batch,
        safe_max_hosts=recommended,
        configured_max_hosts=configured_hosts,
        limiting_factor=limiting,
        master_limits=master_limits,
        host_count=hosts,
        device_count=devices,
        memory_bytes=memory,
        disk_free_bytes=disk,
        file_limit=file_limit,
        cpu_count=cpu,
        network_kbps=network_kbps,
        bandwidth_source=bandwidth_source,
        reboot_required=reboot_required,
    )


@dataclass(frozen=True, slots=True)
class MasterCapability:
    """主控这台机器的**实测能力** —— 推"并发上限几台"的全部输入。

    每一条都来自实测（或由实测值直接换算），``None`` = 该平台/该环境读不到，
    该项**不参与**取值（不猜数字）。

    ⚠️ 这里**刻意没有** ``configured_max_hosts``：那个值是要用户去改的对象，
    掺进来会让建议退化成"你设了几台就建议几台"。
    """

    cpu: int | None = None
    memory: int | None = None
    file_limit: int | None = None
    #: 工作区所在盘的顺序写带宽（KB/s，实测）。
    disk_kbps: int | None = None
    #: 该盘上 SQLite(WAL) 每秒能提交多少条事件（实测）。
    sqlite_rate: int | None = None
    #: 上传带宽（KB/s，实测优先）。
    network_kbps: int | None = None
    #: ---- 以下几项不是"能力"，是折算时要用到的本次范围/配置 ----
    #: 单台设备的总耗时与其中的上传耗时（秒）。
    device_seconds: int = 0
    upload_seconds: int = 0
    #: 单任务总超时与命令轮询间隔（秒）。
    overall_timeout: int = 0
    poll_interval: int = 0


def _recommended_hosts(
    capability: MasterCapability,
) -> tuple[int, str, tuple[tuple[str, int], ...]]:
    """按主控的实测能力推"单次并发上限几台"，**取最保守者**。

    六条上限，每一条都对应一个真实会先到顶的资源：

    ==================  ==========================================================
    上限项               口径（全部由实测值 / 配置推出，没有写死的绝对上限）
    ==================  ==========================================================
    CPU 核数             ``核数 × CONCURRENT_HOSTS_PER_CORE``（一线程一台，GIL 约束）
    主控可用内存         ``(可用内存 − 256 MB) ÷ 6 MB/台``
    文件句柄上限         ``(ulimit − 64) ÷ 4``（Windows 读不到，不参与）
    主控磁盘写带宽       ``磁盘写 MB/s × 单台耗时 ÷ 每设备产物``（产物要落盘）
    SQLite 写入能力      ``实测提交速率 × 轮询间隔``（提交-轮询，每轮每台 ≤ 1 条事件）
    网络带宽             ``(单任务超时 − 单台其它阶段) ÷ 单台独占上传耗时``
                        —— 并发 N 台时链路被平分，单台上传会拉长到约 N 倍
    ==================  ==========================================================

    折算口径与体检项**同源**（句柄 ``台数×4+64``、内存 ``台数×6MB+256MB``），
    所以"并发上限 34 台"与"文件句柄：上限 200 < 预计需要 264"说的是同一件事。

    返回 ``(台数, 限制因子短名, 明细)``；明细是 ``(算法说明, 该算法算出的台数)``，
    直接进报告让用户复核"这个数字是按这台机器的什么配置算出来的"。
    六项全读不到时退化为 1 台并说明原因。
    """
    limits: list[tuple[str, int, str]] = []
    if capability.cpu:
        limits.append(
            (
                "CPU 核数",
                max(int(capability.cpu) * CONCURRENT_HOSTS_PER_CORE, 1),
                f"CPU {capability.cpu} 核 × {CONCURRENT_HOSTS_PER_CORE}/核",
            )
        )
    if capability.memory is not None:
        reserve = 256 * 1024 * 1024
        limits.append(
            (
                "主控可用内存",
                max((capability.memory - reserve) // _MASTER_BYTES_PER_HOST, 1),
                f"可用内存 {_mb(capability.memory)} ÷ {_mb(_MASTER_BYTES_PER_HOST)}/台",
            )
        )
    if capability.file_limit is not None:
        limits.append(
            (
                "文件句柄上限",
                max((capability.file_limit - 64) // CONNECTIONS_PER_HOST, 1),
                f"文件句柄 {capability.file_limit} ÷ {CONNECTIONS_PER_HOST}/台",
            )
        )
    if capability.disk_kbps and capability.device_seconds > 0:
        # 并发 N 台时，主控侧产物写入速率 ≈ N × 每设备产物 ÷ 单台耗时，不能超过盘速。
        # ⚠️ 单位：disk_kbps 是 **KB/s**，产物常量是 **字节**，必须 ×1024 对齐。
        per_second_bytes = capability.disk_kbps * 1024
        limits.append(
            (
                "主控磁盘写带宽",
                max(per_second_bytes * capability.device_seconds // _MASTER_BYTES_PER_DEVICE, 1),
                f"磁盘写 {format_kbps(capability.disk_kbps)} × 单台 {capability.device_seconds}s"
                f" ÷ 每设备 {_mb(_MASTER_BYTES_PER_DEVICE)}",
            )
        )
    if capability.sqlite_rate and capability.poll_interval > 0:
        # 提交-轮询模型：每轮每台最多写一条事件 ⇒ 事件速率 ≈ N ÷ 轮询间隔 ≤ 提交速率。
        limits.append(
            (
                "SQLite 写入能力",
                max(capability.sqlite_rate * capability.poll_interval, 1),
                f"SQLite {capability.sqlite_rate} 条/秒 × 轮询 {capability.poll_interval}s",
            )
        )
    if capability.network_kbps and capability.upload_seconds > 0 and capability.overall_timeout > 0:
        # 并发 N 台时链路被平分，单台上传 ≈ N × 独占上传耗时；单台总耗时不得超过任务超时。
        other = max(capability.device_seconds - capability.upload_seconds, 0)
        budget = capability.overall_timeout - other
        limits.append(
            (
                "网络带宽",
                max(budget // capability.upload_seconds, 1) if budget > 0 else 1,
                f"(超时 {capability.overall_timeout}s − 其它阶段 {other}s)"
                f" ÷ 单台独占上传 {capability.upload_seconds}s",
            )
        )
    if not limits:
        return 1, "无法读取主控配置", ()
    limiting, value, _detail = min(limits, key=lambda item: item[1])
    return max(int(value), 1), limiting, tuple((detail, count) for _, count, detail in limits)


# ====================================================================== #
# 体检项（读不到的量一律按经验值算，并在文案里写明"按什么计"）
# ====================================================================== #
def _network_check(*, estimate: BatchEstimate) -> CapacityCheck:
    """⑩ 带宽与传输窗口 —— 1000 台规模上最硬的约束，而且**并发压不下去**。

    并发能把"等待"叠起来，但叠不了**字节**：1000 台机器各自要过的固件镜像总字节数
    是固定的，链路上限决定了这批活的时间下界。这是"一次刷 1000 台"最常被忽略的一项
    —— 看起来并发 50 台很气派，实际卡在 1000 × 64 MB ÷ 4 MB/s ≈ 4.4 小时的纯传输上。

    带宽口径（实测 / 无样本时的保守兜底）由报告的"带宽口径"那一行统一交代，
    这里不重复，免得同一条信息在同一份报告里出现两次。
    """
    kbps = estimate.network_kbps
    if estimate.transfer_bytes <= 0:
        return CapacityCheck(
            "网络与传输窗口",
            LEVEL_WARN,
            "读不到固件镜像大小，无法估传输窗口",
            "仓库里没有可用的镜像（manifest 指向的文件缺失）时，"
            "这里的传输窗口与磁盘占用都只能跳过 —— 先去「查看产品型号与固件」确认镜像已入库",
        )
    window = estimate.transfer_seconds
    wall = estimate.total_seconds
    # 传输窗口占比 = 整批时间里有百分之多少是在等网络。占比过高说明瓶颈是带宽，
    # 此时"调大并发"完全没用 —— 必须把话说明白，否则用户会去调错参数。
    # ⚠️ ``total_seconds`` 已取 ``max(并发模型, 传输窗口)``，所以占比**不会超过 100%**；
    #    恰好等于 100% 就是"整批时间完全由传输决定"。
    ratio = (window / wall) if wall else 1.0
    message = (
        f"共 {_mb(estimate.transfer_bytes)} 需传输，按 {format_kbps(kbps)} 计约 "
        f"{format_duration(window)}（占整批预估 {format_duration(wall)}的 {ratio:.0%}）"
    )
    advice = (
        "这个带宽是实测出来的：每次「固件及工具传送」都会顺手记下真实吞吐，"
        "之后的估算自动改用实测值；只有全新工作区（还没跑过传送）才暂按保守值估。"
    )
    if ratio >= _NETWORK_CONCERN_RATIO:
        bottleneck = (
            " —— 整批时间完全由传输决定，并发再高也压不下去"
            if window >= wall
            else " —— 占比过半，瓶颈是带宽而不是并发"
        )
        return CapacityCheck(
            "网络与传输窗口",
            LEVEL_WARN,
            message + bottleneck,
            advice + " 此时调大「同时刷几台机器」（execution.max_hosts）没有意义，"
            "应减小批量或换更快的链路。",
        )
    return CapacityCheck("网络与传输窗口", LEVEL_OK, message, advice)


def _remote_disk_check(*, devices: int, hosts: int) -> CapacityCheck:
    """⑪ 目标机磁盘 —— **读不到，是按经验值的估计**（文案里不写"实测"）。

    刷写期间目标机上要落转储镜像 + 配置快照 + 上传的固件副本。空间不够时表现是
    "刷到一半 write error"，而那台设备已经越过了分界。所以宁可提前报一个粗估。
    """
    per_host = _REMOTE_BYTES_PER_DEVICE * max(devices // max(hosts, 1), 1)
    if devices <= 0:
        return CapacityCheck("目标机磁盘（估计）", LEVEL_OK, "本次无待刷设备")
    if per_host >= 1024**3:
        return CapacityCheck(
            "目标机磁盘（估计）",
            LEVEL_WARN,
            f"每台目标机峰值占用约 {_mb(per_host)}（按每设备 {_mb(_REMOTE_BYTES_PER_DEVICE)} 估）",
            "确认目标机 /tmp 与工作区所在分区有足够空间；目标机实际剩余空间本工具读不到，"
            "需要现场自行确认（df -h 看一眼即可）。",
        )
    return CapacityCheck(
        "目标机磁盘（估计）",
        LEVEL_OK,
        f"每台目标机峰值占用约 {_mb(per_host)}（按每设备 {_mb(_REMOTE_BYTES_PER_DEVICE)} 估）",
        "目标机实际剩余空间本工具读不到，需要现场用 df -h 确认。",
    )


def _window_check(
    *, estimate: BatchEstimate, reboot_required: bool, hosts: int, devices: int
) -> CapacityCheck:
    """⑫ 变更窗口 —— 要重启的批次必须留出重启回环与人工确认的时间。

    ``DEVICE_LOST_PROBE`` 的等待窗口（默认 600s）是这一项的真实依据：刷完一台要重启的
    机器，最坏情况要在探测窗口里等满。把它乘上"最慢主机的设备数"，才是这批活
    真正要占用的变更窗口。
    """
    if devices <= 0:
        return CapacityCheck("变更窗口", LEVEL_OK, "本次无待刷设备")
    per_host_devices = max(devices // max(hosts, 1), 1)
    if not reboot_required:
        return CapacityCheck(
            "变更窗口",
            LEVEL_OK,
            f"无需重启激活，整批预估 {format_duration(estimate.total_seconds)} 内完成",
            "不含重启的批次随时可执行；取消在设备之间生效，进行中的刷写不会被打断。",
        )
    probe_window = _setting_int(
        None, "timeout.device_lost_probe_window", DEFAULT_DEVICE_LOST_PROBE_WINDOW_SECONDS
    )
    reboot_budget = per_host_devices * probe_window
    return CapacityCheck(
        "变更窗口",
        LEVEL_WARN,
        f"含需重启设备：整批预估 {format_duration(estimate.total_seconds)}，"
        f"最慢主机还要额外预留约 {format_duration(reboot_budget)}"
        f"（{format_duration(probe_window)}/台 × {per_host_devices} 台，按设备丢失探测窗口计）",
        "要重启的批次请安排在有回退余量的维护窗口内执行；"
        "重启回环受目标机固件激活速度影响，实际可能更长。"
        "（本工具无法预读目标机重启耗时，这一项按超时配置估算。）",
    )


def _setting(settings: Any, path: str, default: Any) -> Any:
    node: Any = settings
    for part in path.split("."):
        node = getattr(node, part, None)
        if node is None:
            return default
    return node


def _setting_int(settings: Any, path: str, default: int) -> int:
    try:
        return int(_setting(settings, path, default))
    except (TypeError, ValueError):
        return default
