"""「驱动」页签的后台 Worker —— 把 ``firmware_manager.drivers`` 的同步调用搬离 Qt 主线程。

单独成文件（不放 ``gui/workers.py``）：后者已 950+ 行，行数预算 1000
（见 ``tests/test_module_size_budget.py``）。本模块只做参数透传与行格式化，
判定一律走 ``firmware_manager.drivers.planner``（与 CLI 同一张表）。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject

from gui.workers import _BaseWorker

__all__ = ["DriverWorker", "_driver_plan_row", "_driver_repo_problem_rows", "_driver_result_row"]


class DriverWorker(_BaseWorker):
    """「驱动」页签 Worker：扫描（只读探针 + 计划）或安装（探针 + 计划 + 执行）。

    * ``mode="scan"``：``vendor=None`` 时扫仓库里全部厂商（只读，不装不传）；
    * ``mode="install"``：必须点名一个 ``vendor``，探针 → 计划 → 上传 → 安装 → 校验。

    决策全部走 :func:`firmware_manager.drivers.planner.plan_entry`（与 CLI 同一张表）；
    本 Worker 只做参数透传与把结果整理成界面行。
    """

    def __init__(
        self,
        *,
        ctx,
        hosts: list,
        drivers_root: str,
        vendor: str | None = None,
        mode: str = "scan",
        target_version: str | None = None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self._hosts = list(hosts)
        self._drivers_root = str(drivers_root)
        self._vendor = vendor
        self._mode = mode
        self._target_version = target_version

    def run(self) -> None:
        from socket import gethostname

        from firmware_manager.drivers.repository import DriverRepository
        from firmware_manager.drivers.service import (
            modules_for,
            new_driver_job_id,
            plan_hosts,
            probe_hosts,
            vendor_pci_addresses,
        )

        def _scan() -> dict:
            repo = DriverRepository(Path(self._drivers_root))
            problems = repo.verify()
            if problems:
                # 仓库不可用 ≠ 主机连不上：仍要探测主机侧（OS 键 / 包管理器 / 启动盘），
                # 只是给不出“该装哪个版本”的结论 —— 不抛异常（否则界面只剩 traceback）。
                problem = "；".join(problems[:2])
                self.progress.emit(
                    f"驱动仓库不可用（{problem}）；仍探测 {len(self._hosts)} 台主机的主机侧现状"
                )
                probes = probe_hosts(self._hosts, modules=(), settings=self._ctx.settings)
                return {
                    "vendors": [],
                    "entries": [],
                    "probes": probes,
                    "repo_problem": problem,
                }
            vendors = [self._vendor] if self._vendor else list(repo.vendors())
            modules = modules_for(repo, vendors)
            if not modules:
                problem = f"驱动仓库里没有可用的驱动包：{self._drivers_root}"
                self.progress.emit(problem)
                probes = probe_hosts(self._hosts, modules=(), settings=self._ctx.settings)
                return {"vendors": [], "entries": [], "probes": probes, "repo_problem": problem}
            self.progress.emit(f"探测 {len(self._hosts)} 台主机（模块：{'、'.join(modules)}）…")
            probes = probe_hosts(self._hosts, modules=modules, settings=self._ctx.settings)
            entries = []
            for vendor in vendors:
                pci_by_host = {
                    host.id: vendor_pci_addresses(self._ctx.repo.devices_of(host.id), vendor)
                    for host in self._hosts
                }
                entries.extend(
                    plan_hosts(
                        self._hosts,
                        vendor=vendor,
                        repository=repo,
                        probes=probes,
                        pci_by_host=pci_by_host,
                        explicit_version=self._target_version,
                    )
                )
            return {"vendors": vendors, "entries": entries}

        scanned = self._guard("驱动扫描", _scan)
        if scanned is None:
            return

        if scanned.get("repo_problem"):
            rows = _driver_repo_problem_rows(
                self._hosts, scanned.get("probes") or {}, scanned["repo_problem"]
            )
            self._send_terminal(
                {
                    "ok": True,
                    "rows": rows,
                    "vendors": [],
                    "repo_problem": scanned["repo_problem"],
                    "summary": (
                        f"驱动仓库不可用：{scanned['repo_problem']}"
                        "。把驱动包放到 <驱动仓库>/<厂商>/<os_key>/<版本>/（driver.yaml + 包文件）后"
                        "运行 python scripts/build_driver_index.py <驱动仓库>"
                    ),
                }
            )
            return

        vendors = scanned["vendors"]
        entries = scanned["entries"]

        if self._mode != "install":
            rows = [_driver_plan_row(entry) for entry in entries]
            self._send_terminal(
                {
                    "ok": True,
                    "rows": rows,
                    "vendors": vendors,
                    "summary": f"扫描完成：{len(entries)} 条（{len(vendors)} 个厂商）",
                }
            )
            return

        from firmware_manager.drivers.executor import run_driver_job

        job_id = new_driver_job_id(layout=self._ctx.layout, controller_host=gethostname())

        def _install():
            self.progress.emit(f"开始安装/升级：{self._vendor}（任务 {job_id}）")
            return run_driver_job(
                job_id=job_id,
                entries=entries,
                hosts={host.id: host for host in self._hosts},
                settings=self._ctx.settings,
                layout=self._ctx.layout,
            )

        job = self._guard("驱动安装", _install)
        if job is None:
            return

        by_host = {task.host_id: task for task in job.tasks}
        rows = [_driver_result_row(entry, by_host.get(entry.host_id)) for entry in entries]
        self.progress.emit(f"完成：安装 {job.installed}，失败 {job.failed}，跳过 {job.skipped}")
        self._send_terminal(
            {
                "ok": True,
                "rows": rows,
                "vendors": vendors,
                "job_id": job_id,
                "summary": (
                    f"驱动任务 {job_id}：安装 {job.installed}，失败 {job.failed}，"
                    f"跳过 {job.skipped}（产物见 logs/{job_id}/）"
                ),
            }
        )


def _driver_action_text(entry) -> str:
    """计划条目的「动作」列文案：``INSTALL``/``SKIP`` + 中文阻断码。"""
    from firmware_manager.drivers.models import DRIVER_CODE_LABELS

    if entry.code is None:
        return entry.action
    label = DRIVER_CODE_LABELS.get(entry.code, entry.code.value)
    return f"{entry.action}（{label}）"


def _driver_plan_row(entry) -> tuple[str, ...]:
    """计划条目 → 界面行（列序与 ``gui.driver_tab._DRIVER_COLUMNS`` 一致）。"""
    return (
        entry.host_id,
        entry.vendor,
        entry.os_key or "-",
        entry.installed_version or "-",
        entry.target_version or "-",
        _driver_action_text(entry),
        "-",
        entry.reason,
    )


def _driver_result_row(entry, task) -> tuple[str, ...]:
    """执行结果 → 界面行（无对应 task 时退回计划行）。"""
    from firmware_manager.drivers.models import DRIVER_CODE_LABELS

    if task is None:
        return _driver_plan_row(entry)
    code_label = DRIVER_CODE_LABELS.get(task.code, task.code.value) if task.code else ""
    result = f"{task.result}（{code_label}）" if code_label else task.result
    return (
        entry.host_id,
        entry.vendor,
        entry.os_key or "-",
        task.installed_version or entry.installed_version or "-",
        entry.target_version or "-",
        _driver_action_text(entry),
        result,
        task.message,
    )


def _driver_repo_problem_rows(hosts, probes: dict, problem: str) -> list[tuple[str, ...]]:
    """驱动仓库不可用时的界面行：**仍给主机侧事实**（OS 键），说明列写清怎么修。"""
    rows: list[tuple[str, ...]] = []
    for host in hosts:
        probe = probes.get(host.id)
        os_key = (getattr(probe, "os_key", "") or "") or "-"
        rows.append(
            (
                host.id,
                "-",
                os_key,
                "-",
                "-",
                "-",
                "-",
                f"驱动仓库不可用：{problem}",
            )
        )
    return rows
