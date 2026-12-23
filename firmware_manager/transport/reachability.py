"""建连短路：批次开跑前先把**明确不通**的主机剔掉（V1.27）。

``SSHManager.connect()`` 的 ``connect_timeout`` 默认 15s。一台"根本没监听 / 丢包"的地址
会把这 15s **完整**耗掉 —— 批量扫描 50 台里若有 10 台不可达，就是 10 次 15s 的白等；
跨主机并发虽然能盖住一部分，但那些死等会**占着并发额度**，把本来能跑完的主机一起拖慢。

所以在进线程池之前先做一轮**并发 TCP 端口探测**（默认 2s 超时），只把"TCP 都握不上手"
的主机直接标成不可达、不进池。

**判据是安全的**：SSH 本身跑在 TCP 上，TCP 连不上就不可能建立 SSH 会话 ——
这一短路**不可能**把一台本来连得上的主机误判掉。

**刻意不做的反向优化**：TCP 通就跳过 SSH。TCP 通只说明端口在听，认证仍可能失败，
那件事只有 SSH 层知道（见 ``SSHManager`` 的 ``AUTH_FAILED`` 分支）。

**失败结果的形状与 SSH 层一致**：``ErrorCode.SSH_CONNECT_FAILED`` +
``payload["diagnosis"] = "ssh_unreachable"`` —— 与 ``DiscoveryEngine`` 判定"SSH 连不上"
时给的是同一个值，所以展示层（主机页的 `SSH 状态` / 设备页的空表指引）
**不需要为短路路径加任何特例**。
"""

from __future__ import annotations

import socket
from collections.abc import Iterable
from concurrent.futures import ThreadPoolExecutor
from typing import Final

from ..constants import DEFAULT_TCP_PROBE_TIMEOUT_SECONDS, ErrorCode

__all__ = [
    "probe_hosts",
    "probe_tcp",
    "unreachable_result",
]

#: 探测的并发度。TCP 握手是纯等待，可以比 `execution.max_hosts` 放得开 ——
#: 它不建 SSH 会话、不占目标机的 `MaxSessions`，对目标机的负担可以忽略。
_PROBE_CONCURRENCY: Final[int] = 32


def probe_tcp(address: str, port: int, *, timeout: float) -> str | None:
    """对 ``address:port`` 做一次 TCP 握手。

    返回 ``None`` = **通**；返回一句中文原因 = 不通。任何异常都收敛成"不通"，
    **绝不抛出**（这一步坏掉不该让整批扫描失败）。
    """
    try:
        with socket.create_connection((str(address), int(port)), timeout=float(timeout)):
            return None
    except TimeoutError:
        return f"TCP 连接超时（{timeout:g}s 内没有握手成功：地址不可达或被防火墙丢包）"
    except ConnectionRefusedError:
        return "连接被拒绝（目标机 sshd 未监听该端口）"
    except OSError as exc:
        return f"TCP 连接失败：{exc}"
    except Exception as exc:
        return f"TCP 探测异常：{exc}"


def probe_hosts(
    hosts: Iterable[object],
    *,
    timeout: float = DEFAULT_TCP_PROBE_TIMEOUT_SECONDS,
    workers: int = _PROBE_CONCURRENCY,
) -> dict[str, str]:
    """并发探测一批主机，返回 ``{host_id: 不通的原因}``。

    **只包含明确不通的那些**：通的、以及探测本身没给出结论的，都不在返回值里 ——
    调用方据此把"没被点名的"一律交给正常的 SSH 路径，语义上等价于"不做短路"。
    """
    candidates: list[tuple[str, str, int]] = []
    for host in hosts:
        host_id = getattr(host, "id", None)
        if not host_id:
            continue
        candidates.append(
            (
                str(host_id),
                str(getattr(host, "address", "") or ""),
                int(getattr(host, "port", 22) or 22),
            )
        )
    if not candidates:
        return {}
    pool_size = max(1, min(int(workers) or 1, len(candidates)))

    def _one(item: tuple[str, str, int]) -> tuple[str, str | None]:
        host_id, address, port = item
        try:
            return host_id, probe_tcp(address, port, timeout=timeout)
        except Exception:
            return host_id, None

    unreachable: dict[str, str] = {}
    with ThreadPoolExecutor(max_workers=pool_size) as pool:
        for host_id, detail in pool.map(_one, candidates):
            if detail is not None:
                unreachable[host_id] = detail
    return unreachable


def unreachable_result(host: object, detail: str):
    """把"TCP 端口不通"合成一条**与 SSH 层同形**的失败结果。

    形状刻意对齐 ``DiscoveryEngine`` 的 SSH 连不上分支：错误码 ``SSH_CONNECT_FAILED``、
    ``diagnosis="ssh_unreachable"``、``payload`` 里有空的 ``adapter_errors``。
    这样主机页/设备页的既有文案（"SSH 不可达 → 下一步修网络"）原样适用。
    """
    from ..core.models.adapter_result import AdapterResult

    address = getattr(host, "address", "")
    port = getattr(host, "port", 22)
    return AdapterResult.failed(
        ErrorCode.SSH_CONNECT_FAILED,
        f"主机 {getattr(host, 'id', '')} 不可达（{address}:{port}）：{detail}",
        payload={
            "diagnosis": "ssh_unreachable",
            "adapter_errors": [],
            "unsupported_device_types": [],
            "adapter_raw": {},
            "ssh_warnings": [],
        },
    )
