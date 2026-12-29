"""远端命令输出在**界面回放**这一侧的裁剪规则（只动展示，不动落盘与流程判定）。

背景（2026-12-29 现场反馈）：``ps3cli /cN show termlog type=config``（RAID）与
``ps3cli /pswN show termlog``（Switch）是**配置变更日志** —— 备份阶段的旁证，
一次几百到上千行。原文已经一字不少地写进 ``logs/<job>/<host_id>/host.log`` 与
``logs/<job>/<host_id>/<device_id>/<stage>.log``（见 ``TaskRunner._write_remote_log``）；
再把它整段回放进界面日志页，只会把"刷到哪一步、为什么失败"那一屏冲掉。

因此这里只做一件事：命中 :data:`QUIET_OUTPUT_COMMAND_MARKERS` 的命令，交给界面
观察点的那份记录把 ``output`` 换成**一行去向说明**（行数 + 落盘路径），并在
``meta["output_elided_lines"]`` 留一个可追溯的计数。判据只看命令字面量，不猜
输出内容，也不设通用行数阈值 —— ``show all`` / ``lsblk`` 之类同样长的输出
刻意保留原样（要不要一起收，得由现场点单）。

放在 ``core`` 而不是 GUI：这是一条"落盘 vs 回放"的口径，与
``TaskRunner._write_remote_log`` 同属一处决策，所有消费者拿到的都该是同一份。
"""

from __future__ import annotations

from dataclasses import replace
from typing import TYPE_CHECKING

if TYPE_CHECKING:  # 仅类型引用：避免 core.executor <-> paths/models 的运行时耦合
    from ...paths import Layout
    from ..models.remote_event import RemoteRecord

#: "整段只落盘、界面只留一行"的命令标记。
QUIET_OUTPUT_COMMAND_MARKERS: tuple[str, ...] = ("show termlog",)


def quiet_display_record(
    record: RemoteRecord,
    *,
    layout: Layout | None,
    job_id: str,
) -> RemoteRecord:
    """回放给界面观察点的那份记录：命中长旁证命令时把 ``output`` 换成一行去向说明。

    ``record`` 本身不被修改（dataclass 不可变，返回 :func:`~dataclasses.replace`
    的新实例）；不命中标记、或本来就没有输出时原样返回。
    """
    command = record.command or ""
    if not any(marker in command for marker in QUIET_OUTPUT_COMMAND_MARKERS):
        return record
    output = record.output if isinstance(record.output, str) else ""
    lines = len(output.splitlines())
    if not lines:
        return record
    where = _log_hint(layout, job_id, record.host_id)
    note = (
        f"（输出共 {lines} 行，已完整写入 {where}，界面不展开）"
        if where
        else f"（输出共 {lines} 行，已完整写入日志文件，界面不展开）"
    )
    return replace(record, output=note, meta={**record.meta, "output_elided_lines": lines})


def _log_hint(layout: Layout | None, job_id: str, host_id: str) -> str:
    """界面那一行里指路的日志文件（相对工作区根的 posix 路径）；拿不到布局时返回空串。"""
    if layout is None or not host_id or not job_id:
        return ""
    target = layout.host_dir(job_id, host_id) / "host.log"
    try:
        return target.relative_to(layout.root).as_posix()
    except ValueError:
        return target.as_posix()
