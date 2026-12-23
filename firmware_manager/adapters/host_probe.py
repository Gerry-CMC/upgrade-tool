"""主机级只读探测缓存（V1.27）：**同一台机器、同一次发现里，每件事只问一遍**。

发现期的 SSH 往返次数是扫描耗时的主要来源之一，而其中一大半是**重复问同一件事**：

* 一次全量扫描要构造 8 个 Adapter（Broadcom RAID/HBA、Linkdata RAID/HBA/Switch、
  Sugon IB、SXE NIC×2），每个都各自去问"我的工具在不在 PATH / 在不在分发目录" ——
  ``test -x`` 与 ``command -v`` 各一次，合计 **16 次往返**；而不同的工具其实只有
  **5 个**（``storcli64`` 被 2 个 Adapter 共用、``ps3cli`` 被 3 个共用）。
* 启动盘 BDF 反查更是**主机属性**（"这台机器从哪块盘启动"），却被 RAID / HBA 各问一遍。

本模块把这两类"与厂商无关"的只读探测收成**一次**：

* 工具存在性 —— 一条纯 shell 命令问完所有候选工具（:meth:`HostProbe.locate`）；
* 启动盘 BDF —— 一次 ``lsblk`` 反查（:meth:`HostProbe.boot_device_bdfs`）。

**全部惰性**：构造 :class:`HostProbe` 本身**不发任何命令、也不建连** ——
只有第一次真的被问到某件事时才跑那一条命令。理由有两层：① 没有 Adapter 需要时不该付这个钱；
② 建连推迟到真正要用的时候，"连不上"的路径不会因为探测而多一次建连尝试。

**为什么把存在性探测合并成一条命令是安全的**：它只用 shell 内建
（``command`` / ``test`` / ``printf``），不会像厂商 CLI 那样挂住；整条命令另有
``timeout.discovery_timeout`` 兜底。**版本命令（``<tool> -v``）刻意不合并进来** ——
那要真的启动厂商 CLI，一个挂住就会拖垮整条命令、让所有工具都拿不到结论；
它由 :meth:`HostProbe.tool_version` 按**工具名**缓存（同一工具只跑一次）。

**答不上来一律返回"未知"**（``ToolLocation.known is False`` / ``boot_device_bdfs() is None``），
调用方据此回落"自己发命令"的老路径 —— 宁可多花一次往返，也不能把"没探过"当成
"不存在"，那会让已经分发过去的工具被当成没传，设备一台都扫不出来。
"""

from __future__ import annotations

import re
import shlex
import threading
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from typing import Final, TypeVar

_T = TypeVar("_T")

__all__ = [
    "TOOL_PROBE_LINE_PREFIX",
    "HostProbe",
    "ToolLocation",
    "parse_bdf_tokens",
    "parse_tool_probe_output",
    "prime_command",
]

#: 存在性探测输出的行前缀 —— 用来把结论与 shell banner / motd 之类的噪声分开。
TOOL_PROBE_LINE_PREFIX: Final[str] = "FWPROBE"

#: 一行结论：``FWPROBE <工具名> <在PATH里> <在分发目录里>``。
_PROBE_LINE_RE: Final[re.Pattern[str]] = re.compile(
    rf"^{TOOL_PROBE_LINE_PREFIX}\s+(\S+)\s+([01])\s+([01])\s*$"
)

#: BDF（``dddd:bb:dd.f``）。
_BDF_TOKEN_RE: Final[re.Pattern[str]] = re.compile(
    r"[0-9a-fA-F]{4}:[0-9a-fA-F]{2}:[0-9a-fA-F]{2}\.[0-7]"
)

#: 启动盘反查命令。与 :data:`firmware_manager.adapters.base._BOOT_DEVICE_BDFS_COMMAND`
#: **必须逐字一致**（那边是"没注入缓存时自己发命令"的回落路径，两条路读同一件事）。
BOOT_DEVICE_BDFS_COMMAND: Final[str] = (
    "for b in $(lsblk -ndo NAME,TYPE | awk '$2==\"disk\"{print $1}'); do "
    "readlink -f /sys/block/$b/device 2>/dev/null "
    "| grep -oE '[0-9a-f]{4}:[0-9a-f]{2}:[0-9a-f]{2}\\.[0-7]'; done"
)


@dataclass(frozen=True, slots=True)
class ToolLocation:
    """一个厂商工具在目标机上的位置结论。

    ``known=False`` 表示**答不上来**（还没探过 / 探测命令没跑通 / 输出没解析出来），
    调用方必须回落自己发命令 —— 它是"未知"，不是"不存在"。
    """

    known: bool
    on_path: bool = False
    in_dist_dir: bool = False


#: 「未知」结论的单例（不要用 ``None`` 表示未知：那会让"没探过"与"探不通"分不开）。
_UNKNOWN: Final[ToolLocation] = ToolLocation(known=False)


def prime_command(tools: Sequence[str], distribute_dir: str) -> str:
    """生成那条"一次问完所有工具存在性"的 shell 命令。

    只用 shell 内建与 ``test``，**不启动任何厂商 CLI** —— 所以它不会挂住。
    ``distribute_dir`` 为空时"在分发目录里"那一列恒为 0。
    """
    quoted = " ".join(shlex.quote(item) for item in tools)
    if distribute_dir:
        dist = shlex.quote(distribute_dir.rstrip("/"))
        dist_check = f'if [ -x {dist}/"$t" ]; then printf " 1\\n"; else printf " 0\\n"; fi; '
    else:
        dist_check = 'printf " 0\\n"; '
    return (
        f"for t in {quoted}; do "
        f'printf "{TOOL_PROBE_LINE_PREFIX} %s" "$t"; '
        f'if command -v "$t" >/dev/null 2>&1; then printf " 1"; else printf " 0"; fi; '
        f"{dist_check}"
        "done"
    )


def parse_tool_probe_output(text: str) -> dict[str, ToolLocation]:
    """解析 :func:`prime_command` 的输出；**只认带前缀的完整行**。

    解析不出任何一行时返回空字典 —— 调用方据此保持"未知"并回落老路径。
    """
    found: dict[str, ToolLocation] = {}
    for line in (text or "").splitlines():
        match = _PROBE_LINE_RE.match(line.strip())
        if match is None:
            continue
        tool, on_path, in_dist = match.groups()
        found[tool] = ToolLocation(
            known=True,
            on_path=on_path == "1",
            in_dist_dir=in_dist == "1",
        )
    return found


def parse_bdf_tokens(text: str) -> set[str]:
    """从 ``lsblk`` 反查输出里提取 BDF 集合（小写归一）。"""
    return {token.lower() for token in _BDF_TOKEN_RE.findall(text or "")}


class HostProbe:
    """一台主机、一次发现内的只读探测缓存。

    生命周期 = 一次 ``DiscoveryEngine.discover()``：设备可能热插拔，
    跨 Job **绝不复用**（工具位置与启动盘都可能变）。

    ``runner`` 是"怎么跑一条只读命令"的回调，由引擎提供（它才知道用哪条连接、
    用什么超时）。**构造时不调用它** —— 第一次真的被问到才跑。
    """

    def __init__(
        self,
        *,
        runner: Callable[[str], object | None],
        tools: Iterable[str] = (),
        distribute_dir: str = "",
    ) -> None:
        self._runner = runner
        #: 本次发现**可能会用到**的全部工具（各 Adapter 的 ``tool_binary`` 去重）。
        #: 它们就是那条合并探测命令的参数 —— 一次问完，而不是每个 Adapter 各问一遍。
        self._expected: tuple[str, ...] = tuple(dict.fromkeys(str(item) for item in tools if item))
        self._distribute_dir = str(distribute_dir or "").strip()
        #: 工具名 → 结论（只放**已探到答案**的）。
        self._tools: dict[str, ToolLocation] = {}
        #: 已经问过的工具名（无论成功与否）—— 防止探测失败后每个 Adapter 各重试一遍。
        self._requested: set[str] = set()
        #: 工具名 → 版本命令结果（含"工具不存在"这一结论）。
        self._versions: dict[str, object] = {}
        #: 启动盘 BDF：``None`` = 还没探到结论。
        self._boot: set[str] | None = None
        self._boot_probed = False
        self._primed = False
        #: 存在性探测的锁（**与下面那把分开**）。
        #:
        #: 为什么必须分开：:meth:`tool_version` 会持着 ``_lock`` 去跑 ``run()``，
        #: 而那条命令经 ``with_tool_path`` → ``_remote_tool_dir`` → :meth:`locate`
        #: **回过来**触发惰性预热。两件事共用一把锁就是自锁死。
        self._prime_lock = threading.Lock()
        #: 版本命令 / 启动盘反查的锁：Adapter 是**并发**探测的
        #: （``engine._ADAPTER_CONCURRENCY``），两个线程可能同时来问同一个工具的版本、
        #: 或同时要启动盘 BDF。没有锁的后果不是错答案（两边算出来一样），
        #: 而是**同一条命令被并发跑两遍** —— 正好把这一步要省的往返又花回去。
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ #
    # 工具存在性
    # ------------------------------------------------------------------ #
    def _ensure_primed(self) -> None:
        """惰性预热：一条命令问完所有预期工具的存在性（**只跑一次**）。"""
        if self._primed:
            return
        with self._prime_lock:
            if self._primed:
                return
            self._primed = True
            pending = sorted(set(self._expected) - self._requested)
            if not pending:
                return
            self._requested.update(pending)
            result = self._run(prime_command(pending, self._distribute_dir))
            if result is None or not getattr(result, "is_success", False):
                # 探测本身坏掉不该让发现也坏掉：这些工具保持"未知"，各 Adapter 回落自证。
                return
            self._tools.update(parse_tool_probe_output(str(getattr(result, "stdout", "") or "")))

    def locate(self, tool: str) -> ToolLocation:
        """该工具的位置结论；**答不上来返回 :data:`_UNKNOWN`**（调用方必须回落）。

        **可能触发一次命令**（第一次被问到时预热整批工具，见 :meth:`_ensure_primed`）。
        """
        self._ensure_primed()
        return self._tools.get(str(tool), _UNKNOWN)

    def tool_version(self, tool: str, run: Callable[[], _T]) -> _T | None:
        """跑一次 ``<tool> -v`` 并按**工具名**缓存。

        ``run`` 是"真的去跑一次"的回调，由 Adapter 提供（命令文本属厂商细节）。

        返回 ``None`` 表示**主机级探测已明确确认该工具既不在 PATH 也不在分发目录** ——
        调用方应据此直接走"工具缺失"分支，**不要再发命令**：那时发一条 ``<tool> -v``
        必然得到 shell 的 command-not-found，白花一次往返。注意 ``None`` 只在
        **已知不存在**时返回；"未知"（没探过 / 探测没跑通）走 ``run()``，绝不误判。
        """
        if tool in self._versions:
            return self._versions[tool]  # type: ignore[return-value]
        # 预热在拿 `_lock` **之前**做：预热要发命令，而发命令可能经适配器的
        # `_remote_tool_dir` 回到 `locate`（见 `_prime_lock` 的说明）。
        self._ensure_primed()
        with self._lock:
            # 二次检查：等锁期间可能已有别的线程把答案算出来了。
            if tool in self._versions:
                return self._versions[tool]  # type: ignore[return-value]
            location = self._tools.get(str(tool), _UNKNOWN)
            if location.known and not (location.on_path or location.in_dist_dir):
                self._versions[tool] = None
                return None
            result = run()
            self._versions[tool] = result
            return result

    # ------------------------------------------------------------------ #
    # 启动盘反查
    # ------------------------------------------------------------------ #
    def boot_device_bdfs(self) -> set[str] | None:
        """启动盘控制器的 BDF 集合；**``None`` 表示答不上来**（调用方回落自己发命令）。

        "空集"与"答不上来"必须分开：前者是"这台机器没有可识别的启动盘"
        （``is_boot_device`` 记 unknown），后者是"这次没探到"（该重试）。
        """
        if not self._boot_probed:
            with self._lock:
                if not self._boot_probed:
                    self._boot_probed = True
                    result = self._run(BOOT_DEVICE_BDFS_COMMAND)
                    if result is not None and getattr(result, "is_success", False):
                        self._boot = parse_bdf_tokens(str(getattr(result, "stdout", "") or ""))
        return self._boot

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    def _run(self, command: str):
        """跑一条只读探测命令；任何异常都收敛成 ``None``（= 答不上来）。"""
        try:
            return self._runner(command)
        except Exception:
            return None
