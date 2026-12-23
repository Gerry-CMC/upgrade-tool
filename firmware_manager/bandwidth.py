"""内网带宽：**实测**、留档与估算口径（只用于估算，不参与任何执行逻辑）。

**为什么需要它**：:mod:`firmware_manager.capacity` 的「传输窗口」与
:mod:`firmware_manager.estimates` 的上传阶段都靠一个带宽数字估算。
主控在连上目标机之前无从知道链路有多快，**手填**又必然填不准
（填错一个量级，"整批要 4 小时"就会变成"40 分钟"，用户据此排的变更窗口就是错的）。

所以这里的口径是：**实测优先，绝不依赖手填**。一条路，零额外打扰：

* **顺带实测**（:func:`record_samples`）：「固件及工具传送」本来就要把几十 MB 的
  镜像送到目标机，顺手记下每个文件**纯传输**的字节数与耗时即可，零额外流量。
  样本落盘在 ``<工作区>/bandwidth.json``，:func:`effective_kbps` 直接取用。

> 2026-10-02：原先还有第二条路「主动测速」（:func:`probe_hosts`，参数设置里点
> 「测一下」）。那个按钮连同「内网带宽」参数项一起移除了 —— 传送顺手记的那份
> 数据足够准，不必让用户再手动点一次。函数保留以备复用。

**三条口径（改这里前先读）**：

* **只计 ``sftp.put()`` 的时间**。SSH 握手、``mkdir -p``、远端 ``sha256sum`` 复校都
  要排除在外，否则测出来的是"链路 + 目标机磁盘 + 校验"的混合值，数字没有意义
  （这也正是 :meth:`~firmware_manager.transport.sftp.SFTPManager.upload` 只在
  ``put`` 前后打点的原因）。
* **样本太小的不算**。传 200 KB 的东西测出来的速率由握手与 TCP 慢启动主导，
  会比真实吞吐高出好几倍。
* **取值宁慢勿快**（:func:`conservative_kbps`）。估算偏保守的代价是"窗户口径偏长"，
  偏乐观的代价是用户按"两小时能完"排窗口、结果跑到半夜。所以取**较慢档**的
  分位数，而不是平均值，也不是最大值。

落盘位置：``<workspace>/bandwidth.json``（:meth:`~firmware_manager.paths.Layout.bandwidth_path`）。
它是运行期留档，**删掉不影响功能**，只会让估算退回保守兜底值。
"""

from __future__ import annotations

import contextlib
import json
import os
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Final

from .constants import BANDWIDTH_FILE_NAME
from .estimates import DEFAULT_NETWORK_KBPS, format_kbps

__all__ = [
    "DEFAULT_PROBE_BYTES",
    "MAX_SAMPLES",
    "BandwidthSample",
    "conservative_kbps",
    "effective_kbps",
    "kbps_of",
    "load_samples",
    "probe_host",
    "probe_hosts",
    "recorder",
    "record_samples",
    "sample_of",
    "sample_path",
]

#: 主动测速时传多少字节。太小测不准（握手占比过高），太大又白白占用链路；
#: 16 MB 在千兆内网约 0.2 秒、在 4 MB/s 的慢链路上约 4 秒，两个极端都可接受。
DEFAULT_PROBE_BYTES: Final[int] = 16 * 1024 * 1024

#: 留档样本上限（只保留最近这么多条）。链路会变，老样本留着反而把估算拖向旧值。
MAX_SAMPLES: Final[int] = 200

#: 样本有效性下限：小于 1 MB 的传输由握手主导，不反映链路吞吐。
MIN_SAMPLE_BYTES: Final[int] = 1024 * 1024

#: 样本有效性下限（秒）：耗时趋零说明文件极小或走了缓存，算出来的速率没有意义。
MIN_SAMPLE_SECONDS: Final[float] = 0.05

#: 测速临时文件的前缀（落在分发目录内，测完必删）。
PROBE_REMOTE_PREFIX: Final[str] = ".fwmanager-bwprobe-"

#: 保守分位：样本升序后的这个位置（``n // 4`` = 较慢的四分之一处）。
#: 取最小值会被一次偶发的磁盘抖动带偏，取平均又会被最快的那台拉高。
CONSERVATIVE_QUANTILE_DIVISOR: Final[int] = 4


@dataclass(frozen=True, slots=True)
class BandwidthSample:
    """一次真实传输的实测结果。"""

    host_id: str
    bytes: int
    seconds: float
    #: 折算速率（KB/s）。为 0 表示这次测量无效（除零 / 极短耗时）。
    kbps: int
    #: 采样时刻（本地时间，秒精度）。只用于留档与排序，不参与判定。
    at: str = ""


def kbps_of(nbytes: int, seconds: float) -> int:
    """``字节数 ÷ 秒数`` → KB/s。非正输入一律返回 0（**绝不**返回 inf）。"""
    if nbytes <= 0 or seconds <= 0:
        return 0
    return int(nbytes / seconds / 1024)


def sample_path(root: str | Path) -> Path:
    """样本文件路径（``<工作区>/bandwidth.json``）。"""
    return Path(root) / BANDWIDTH_FILE_NAME


def load_samples(root: str | Path) -> tuple[BandwidthSample, ...]:
    """读留档样本；文件不存在 / 坏了 → 空元组（**不抛**，估算退回配置值即可）。"""
    path = sample_path(root)
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return ()
    if not isinstance(payload, dict):
        return ()
    raw = payload.get("samples")
    if not isinstance(raw, list):
        return ()
    samples: list[BandwidthSample] = []
    for entry in raw:
        if not isinstance(entry, dict):
            continue
        try:
            samples.append(
                BandwidthSample(
                    host_id=str(entry.get("host_id") or ""),
                    bytes=int(entry.get("bytes") or 0),
                    seconds=float(entry.get("seconds") or 0.0),
                    kbps=int(entry.get("kbps") or 0),
                    at=str(entry.get("at") or ""),
                )
            )
        except (TypeError, ValueError):
            continue
    return tuple(samples)


def record_samples(root: str | Path, samples: Sequence[BandwidthSample]) -> Path | None:
    """把新样本并进留档（去重排序后只留最近 :data:`MAX_SAMPLES` 条）。

    无效样本（``kbps == 0`` 或过小/过短，见 :func:`_usable`）**直接丢弃** ——
    留着它们只会在取值时被过滤掉，却占着留档的额度。

    返回写入的路径；没有可写入的有效样本时返回 ``None``（**不创建空文件**）。
    写盘走 tmp + ``os.replace`` 原子替换，并发分发时不会读到写了一半的 JSON。
    """
    usable = [item for item in samples if _usable(item)]
    if not usable:
        return None
    path = sample_path(root)
    merged = [*_drop_unusable(load_samples(root)), *usable]
    merged.sort(key=lambda item: item.at)
    merged = merged[-MAX_SAMPLES:]
    payload = {
        "version": 1,
        "samples": [
            {
                "host_id": item.host_id,
                "bytes": item.bytes,
                "seconds": round(item.seconds, 4),
                "kbps": item.kbps,
                "at": item.at,
            }
            for item in merged
        ],
    }
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    # ``newline=""``：与全仓约定一致（Windows 上不能写出 CRLF，见 H2）。
    tmp.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8", newline="")
    os.replace(tmp, path)
    return path


def _usable(sample: BandwidthSample) -> bool:
    """这次测量能不能代表链路吞吐。"""
    return (
        sample.kbps > 0
        and sample.bytes >= MIN_SAMPLE_BYTES
        and sample.seconds >= MIN_SAMPLE_SECONDS
    )


def _drop_unusable(samples: Sequence[BandwidthSample]) -> list[BandwidthSample]:
    return [item for item in samples if _usable(item)]


def conservative_kbps(samples: Sequence[BandwidthSample]) -> int | None:
    """从样本里取一个**偏保守**的速率（KB/s）；没有可用样本返回 ``None``。

    取升序后 ``n // 4`` 位置的那个值 —— 也就是"较慢的四分之一处"：

    * 取**最小值**会让一次偶发的磁盘抖动（某台机器正好在重建阵列）把整批估算
      拖成几个小时，用户看到的是"根本跑不完"的假警报；
    * 取**平均值 / 最大值**又会被最快的那台拉高，而估算的意义恰恰是给最慢的情况
      留余地（整批墙钟由最慢的那台决定）。
    """
    usable = sorted(_drop_unusable(samples), key=lambda item: item.kbps)
    if not usable:
        return None
    return usable[len(usable) // CONSERVATIVE_QUANTILE_DIVISOR].kbps


def effective_kbps(
    *,
    configured: int,
    samples: Sequence[BandwidthSample],
) -> tuple[int, str]:
    """估算该用哪个带宽，以及**为什么**（口径要能写进报告让人复核）。

    **实测优先**（2026-10-02 起的唯一口径）：只要有可用样本就用**实测值** ——
    那是「固件及工具传送」时顺手记下的真实吞吐，比任何手填数字可信。
    取 :func:`conservative_kbps` 的"较慢一档"，所以它本身就偏保守。

    没有可用样本时（新装的工作区、还没跑过传送）才退回一个保守的兜底值：
    ``configured`` 若被显式配置过就用它，否则用 :data:`DEFAULT_NETWORK_KBPS`（4 MB/s）。
    这条退路必须写明"尚无实测样本"，否则报告里的"传输窗口 ≈ 4 小时"会被当成实测结论。

    ⚠️ 旧实现是"配置值与实测取更小的那个"。那会让**手填的一个偏乐观数字**反过来
    把实测压住（例如默认 4096 一直盖住实测的 10000），"按实际带宽估算"就成了空话。
    现在手填值不再参与取值，只作为无样本时的兜底。
    """
    measured = conservative_kbps(samples)
    if measured is not None:
        count = len(_drop_unusable(samples))
        # 具体数值由调用方（报告里的"带宽口径"行）展示，这里只说清它是怎么来的。
        return measured, f"实测 {count} 个样本，取较慢一档（自动探测）"
    value = int(configured) if configured and configured > 0 else DEFAULT_NETWORK_KBPS
    return value, (
        f"尚无实测样本，暂按保守值 {format_kbps(value)} 估算；"
        "跑一次「固件及工具传送」会自动记录真实吞吐，之后这里就改用实测值"
    )


# ====================================================================== #
# 主动测速
# ====================================================================== #
def probe_host(
    host: Any,
    settings: Any,
    *,
    remote_dir: str,
    probe_bytes: int = DEFAULT_PROBE_BYTES,
    ssh_factory: Callable[[Any], Any] | None = None,
) -> BandwidthSample | None:
    """对一台主机测一次上传速率；连不上 / 目录不可用 → ``None``（**不抛**）。

    流程：建连 → 确保分发目录存在 → 传一个随机内容的临时文件（**只计 ``put``**）
    → **无论成败都删掉**远端与本地的临时文件。

    随机内容是刻意的：全零文件会被链路上的压缩/去重设备"加速"，测出来的数字
    能高出真实吞吐好几倍。
    """
    from .hashing import sha256_file
    from .transport.sftp import SFTPManager
    from .transport.ssh import SSHManager

    ssh = ssh_factory(host) if ssh_factory is not None else SSHManager(host, settings)
    local: str | None = None
    remote_path = f"{remote_dir.rstrip('/')}/{PROBE_REMOTE_PREFIX}{os.urandom(8).hex()}"
    try:
        connected = ssh.connect()
        if not connected.is_success:
            return None
        sftp = SFTPManager(ssh, settings)
        sftp.set_whitelist_root(remote_dir)
        prepared = sftp.ensure_remote_dir(remote_dir)
        if not prepared.is_success:
            return None

        with tempfile.NamedTemporaryFile(delete=False, suffix=".bin") as handle:
            local = handle.name
            remaining = max(int(probe_bytes), MIN_SAMPLE_BYTES)
            while remaining > 0:
                chunk = min(remaining, 1024 * 1024)
                handle.write(os.urandom(chunk))
                remaining -= chunk

        measured: list[tuple[int, float]] = []
        result = sftp.upload(
            Path(local),
            remote_path,
            expected_sha256=sha256_file(Path(local)),
            on_measured=lambda nbytes, seconds: measured.append((nbytes, seconds)),
        )
        if not result.is_success or not measured:
            return None
        nbytes, seconds = measured[0]
        return BandwidthSample(
            host_id=str(getattr(host, "id", "") or ""),
            bytes=nbytes,
            seconds=seconds,
            kbps=kbps_of(nbytes, seconds),
            at=datetime.now().isoformat(timespec="seconds"),
        )
    except Exception:
        return None
    finally:
        if local:
            with contextlib.suppress(OSError):
                os.unlink(local)
        with contextlib.suppress(Exception):
            ssh_probe = ssh
            if ssh_probe is not None:
                SFTPManager(ssh_probe, settings).remove_file(remote_path)
        with contextlib.suppress(Exception):
            ssh.close()


def probe_hosts(
    hosts: Sequence[Any],
    settings: Any,
    *,
    remote_dir: str,
    limit: int = 3,
    probe_bytes: int = DEFAULT_PROBE_BYTES,
    ssh_factory: Callable[[Any], Any] | None = None,
) -> tuple[tuple[BandwidthSample, ...], tuple[str, ...]]:
    """抽样测若干台（默认 3 台，串行）。

    串行是刻意的：并发测速会让几台机器互相抢带宽，测出来的是"分摊后的速率"，
    比真实单机吞吐低 —— 而固件传送是并发的，这会导致估算**双重保守**。

    返回 ``(样本, 失败说明)``。失败说明直接给人看（"srv-002：SSH 连接失败…"）。
    """
    targets = [host for host in hosts if host is not None][: max(int(limit), 1)]
    samples: list[BandwidthSample] = []
    problems: list[str] = []
    for host in targets:
        sample = probe_host(
            host,
            settings,
            remote_dir=remote_dir,
            probe_bytes=probe_bytes,
            ssh_factory=ssh_factory,
        )
        if sample is None:
            problems.append(f"{getattr(host, 'id', host)}：测速失败（连接或分发目录不可用）")
            continue
        samples.append(sample)
    return tuple(samples), tuple(problems)


def recorder(root: str | Path) -> Callable[[str, Sequence[tuple[int, float]]], None]:
    """造一个留档回调，供 :class:`~firmware_manager.distribute.Distributor` 埋点。

    签名是 ``(host_id, [(字节数, 秒数), ...])`` —— **整台主机调一次**，
    不是每个文件调一次（少写几次盘，也少几次并发覆盖）。
    """

    def _sink(host_id: str, transfers: Sequence[tuple[int, float]]) -> None:
        record_samples(root, [sample_of(host_id, nbytes, seconds) for nbytes, seconds in transfers])

    return _sink


def _now() -> str:
    return datetime.now().isoformat(timespec="seconds")


def sample_of(host_id: str, nbytes: int, seconds: float) -> BandwidthSample:
    """把一次传输的（字节数, 秒数）包成样本（分发链路埋点用）。"""
    return BandwidthSample(
        host_id=host_id,
        bytes=nbytes,
        seconds=seconds,
        kbps=kbps_of(nbytes, seconds),
        at=_now(),
    )
