"""驱动任务（``DRV-*``）日志目录 → 「日志」页签分桶。

**为什么要单独一份读法**：固件 Job 的磁盘布局是 ``<job>/job.log`` + 每台
``<job>/<host_id>/host.log``（见 ``gui/main.py::_load_history_job``），而驱动任务
（``firmware_manager/drivers/executor.py::_Journal``）写的是**扁平的**
``<host_id>__<vendor>_<module>.log``，外加 ``result.json`` / ``summary.csv``。
主窗口历史回看只认固件布局 —— 于是「日志」页「查看」下拉里选 ``DRV-*`` 是一片
空白（目录列得出来、一行也读不到），安装失败时用户只能看见表格「说明」列那行
被截断的中文，实机反馈「日志界面没有任何打印输出」。

本模块把驱动目录读成与固件同形的分桶（``bucket -> [(stamp, line)]``），
全局汇总落 ``(全局)`` 桶（与 ``gui/presentation._LOG_GLOBAL`` 同一个字面量）。
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any, Final

#: 驱动日志每行形如 ``[16:08:09] 阶段 正文``（``_Journal.line`` 的写入格式）。
_STAMP_RE: Final[re.Pattern[str]] = re.compile(r"^\[(\d{2}:\d{2}:\d{2})\]\s*(.*)$")

#: 与 ``gui/presentation._LOG_GLOBAL`` 逐字一致（测试钉住）。
GLOBAL_BUCKET: Final[str] = "(全局)"

#: 单文件最多读末 N 行（与固件历史回看同口径：几十万行的文件不能整份进内存）。
_MAX_LINES: Final[int] = 2000


def _tail_lines(path: Path, limit: int = _MAX_LINES) -> list[str]:
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            lines = handle.readlines()
    except OSError:
        return []
    return [line.rstrip("\r\n") for line in lines[-limit:]]


def _split_stamp(line: str) -> tuple[str, str]:
    match = _STAMP_RE.match(line)
    if match:
        return match.group(1), match.group(2)
    return "", line


def driver_job_buckets(job_dir: Path) -> dict[str, list[tuple[str, str]]]:
    """把一个驱动任务目录读成分桶（纯数据、不碰 Qt、不写盘）。

    * ``<host_id>__<vendor>_<module>.log``：桶键取文件名 ``__`` 前的 host_id；
      每行前置 ``[文件名]``（同主机多模块时能分清是哪份日志）；
    * ``result.json``：每个任务补一条摘要行（result/code + 失败原因首行），
      多行原因逐行缩进展开 —— 这正是安装失败时最需要看到的内容。
    """
    buckets: dict[str, list[tuple[str, str]]] = {}
    for path in sorted(job_dir.glob("*.log")):
        # 固件 Job 的 job.log 有它自己的读法（``_load_history_job`` 全局桶）——
        # 这里只认驱动任务的扁平日志，别给它重复灌一份 ``[job.log]`` 副本。
        if path.name == "job.log":
            continue
        host_id = path.name.split("__", 1)[0] if "__" in path.name else GLOBAL_BUCKET
        rows = buckets.setdefault(host_id, [])
        last = ""
        for line in _tail_lines(path):
            stamp, body = _split_stamp(line)
            if stamp:
                last = stamp
            rows.append((last, f"[{path.name}] {body}"))

    result_path = job_dir / "result.json"
    if result_path.is_file():
        rows = buckets.setdefault(GLOBAL_BUCKET, [])
        try:
            payload = json.loads(result_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        job_id = str(payload.get("driver_job_id") or job_dir.name)
        rows.append(("", f"[驱动任务] {job_id}：任务 {payload.get('task_count', 0)} 条"))
        for task in payload.get("tasks") or ():
            if not isinstance(task, dict):
                continue
            code = str(task.get("code") or "")
            head = (
                f"[结果] {task.get('host_id')} {task.get('vendor')}/{task.get('module')} "
                f"{task.get('action')} → {task.get('result')}" + (f"（{code}）" if code else "")
            )
            body_lines = [
                ln.strip() for ln in str(task.get("message") or "").splitlines() if ln.strip()
            ]
            rows.append(("", f"{head}：{body_lines[0]}" if body_lines else head))
            for extra in body_lines[1:]:
                rows.append(("", f"    {extra}"))
    return buckets


def merge_driver_job_logs(window: Any, job_dir: Path) -> int:
    """把驱动任务日志并进主窗口当前的日志分桶（历史回看用）；返回并入的行数。

    ``window`` = ``MainWindow``：读 ``_log_buckets`` / ``_host_labels`` /
    ``_log_vendor_mask``（与固件历史回看同一份脱敏口径）。
    """
    if not job_dir.is_dir():
        return 0
    # 只认驱动任务目录：``DRV-*`` 命名，或带驱动任务表 result.json。
    # 固件 Job 目录（job.log + <host_id>/host.log）不归这里管 —— 否则会被灌进
    # 一份带 ``[job.log]`` 前缀的重复行。
    if not (job_dir.name.startswith("DRV-") or (job_dir / "result.json").is_file()):
        return 0
    from .presentation import _mask_vendor_names
    from .refresh import _new_log_bucket

    mask = getattr(window, "_log_vendor_mask", None)
    labels = getattr(window, "_host_labels", None)
    added = 0
    for bucket, rows in driver_job_buckets(job_dir).items():
        target = window._log_buckets.get(bucket)
        if target is None:
            if bucket != GLOBAL_BUCKET and isinstance(labels, dict):
                labels.setdefault(bucket, bucket)
            target = window._log_buckets[bucket] = _new_log_bucket()
        for stamp, body in rows:
            target.append((stamp, _mask_vendor_names(body, mask)))
            added += 1
    return added


__all__ = ["GLOBAL_BUCKET", "driver_job_buckets", "merge_driver_job_logs"]
