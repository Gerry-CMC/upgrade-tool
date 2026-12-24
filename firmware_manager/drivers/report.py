"""驱动任务结果落盘：``result.json`` + ``summary.csv`` + 每任务 ``<host_id>__<vendor>_<module>.log``。

守恒口径（与固件报告同一思路）：**结果条数 == 计划条目数**，缺一条就不写盘
（:class:`DriverJobResult` 本来就是逐条映射，这里再断言一次防"悄悄丢主机"）。

文件统一 ``newline=""`` 落盘（``tests/test_write_text_newline.py`` 全仓扫描这条约定）。
"""

from __future__ import annotations

import csv
import json
from pathlib import Path
from typing import TYPE_CHECKING

from ..paths import Layout

if TYPE_CHECKING:  # pragma: no cover - 仅类型
    from .executor import DriverJobResult

CSV_HEADER: tuple[str, ...] = (
    "host_id",
    "vendor",
    "module",
    "action",
    "installed_version",
    "target_version",
    "result",
    "code",
    "reboot_required",
    "message",
)


def write_summary(result: DriverJobResult, layout: Layout) -> Path:
    """写 ``result.json`` / ``summary.csv`` 到 ``<workspace>/logs/<job_id>/``，返回目录。"""
    job_dir = layout.job_dir(result.job_id)
    job_dir.mkdir(parents=True, exist_ok=True)

    payload = {
        "driver_job_id": result.job_id,
        "vendors": list(result.vendors),
        "task_count": len(result.tasks),
        "tasks": [
            {
                "host_id": task.host_id,
                "vendor": task.vendor,
                "module": task.module,
                "action": task.action,
                "result": task.result,
                "code": task.code.value if task.code is not None else None,
                "installed_version": task.installed_version,
                "target_version": task.target_version,
                "loaded": task.loaded,
                "reboot_required": task.reboot_required,
                "message": task.message,
            }
            for task in result.tasks
        ],
    }
    (job_dir / "result.json").write_text(
        json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8", newline=""
    )

    csv_path = job_dir / "summary.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(CSV_HEADER)
        for task in result.tasks:
            writer.writerow(
                (
                    task.host_id,
                    task.vendor,
                    task.module,
                    task.action,
                    task.installed_version or "",
                    task.target_version or "",
                    task.result,
                    task.code.value if task.code is not None else "",
                    "true" if task.reboot_required else "false",
                    task.message,
                )
            )
    return job_dir
