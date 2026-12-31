"""「驱动」页签的后台 Worker —— 把 ``firmware_manager.drivers`` 的同步调用搬离 Qt 主线程。

单独成文件（不放 ``gui/workers.py``）：后者已 950+ 行，行数预算 1000
（见 ``tests/test_module_size_budget.py``）。本模块只做参数透传与行格式化，
判定一律走 ``firmware_manager.drivers.planner``（与 CLI 同一张表）；
范围走 ``drivers.targets.build_scope``（目标矩阵，缺省=仓库全量 latest）。
"""

from __future__ import annotations

from pathlib import Path

from PySide6.QtCore import QObject, Signal

from gui.workers import _BaseWorker

__all__ = ["DriverWorker", "_driver_plan_row", "_driver_repo_problem_rows", "_driver_result_row"]


class DriverWorker(_BaseWorker):
    """「驱动」页签 Worker：扫描（只读探针 + 计划）或安装（探针 + 计划 + 执行）。

    * ``vendor``：可选过滤（``None`` = 矩阵里的全部厂商）；
    * ``matrix_ref``：目标矩阵名或路径，空 = 仓库全量 latest；
    * ``reboot``：安装成功后重启主机并复验运行版本（默认 ``False`` = 不重启）；
    * ``product_scope``：升级配置里选中的产品型号范围（``ProductScope``；空 = 不过滤，
      只保留这些型号所属厂商的驱动，且主机上必须真有选中型号的卡）。

    决策全部走 :func:`firmware_manager.drivers.planner.plan_entry`（与 CLI 同一张表）；
    本 Worker 只做参数透传与把结果整理成界面行。
    """

    #: 进度看板初始点名：每 ``(主机, 厂商, 模块)`` 一行，安装前先铺出「等待中」。
    driver_roster = Signal(list)
    #: 进度看板阶段推进：``{"host_id","vendor","module","stage","state","percent","message"}``
    #: （来自由 ``run_driver_job(on_progress=...)`` 逐段回调）。
    driver_stage = Signal(dict)
    #: 步骤条推进：0=读取仓库 1=扫描主机 2=制定计划 3=安装驱动 4=生成报告
    #: （扫描只走到 2；3/4 由安装段推进 —— 顺序与 ``run`` 里真实执行顺序一致）。
    driver_phase = Signal(int)
    #: 命令流水：``{"time","host_id","stage","text"}``（``run_driver_job(on_log=...)`` 逐行回调）
    #: —— 看板『命令与输出』用它，与 ``logs/<DRV-ID>/<host>__<vendor>_<module>.log`` 同源。
    driver_log = Signal(dict)

    def __init__(
        self,
        *,
        ctx,
        hosts: list,
        drivers_root: str,
        vendor: str | None = None,
        mode: str = "scan",
        matrix_ref: str = "",
        reboot: bool = False,
        product_scope=None,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._ctx = ctx
        self._hosts = list(hosts)
        self._drivers_root = str(drivers_root)
        self._vendor = vendor
        self._mode = mode
        self._matrix_ref = matrix_ref
        self._reboot = bool(reboot)
        # 升级配置里选中的产品型号范围（``ProductScope``；``None``/空 = 不过滤）。
        self._product_scope = product_scope

    def run(self) -> None:
        from socket import gethostname

        from firmware_manager.drivers.repository import DriverRepository
        from firmware_manager.drivers.service import (
            modules_for_specs,
            new_driver_job_id,
            package_names_for_specs,
            pci_by_host,
            probe_hosts,
        )
        from firmware_manager.drivers.targets import DriverTargetsError, build_scope

        def _scan() -> dict:
            # 步骤条：0=读取仓库 1=扫描主机 2=制定计划（3/4 由安装段推进）。
            self.driver_phase.emit(0)
            repo = DriverRepository(Path(self._drivers_root))
            problems = repo.verify()
            if problems:
                # 仓库不可用 ≠ 主机连不上：仍要探测主机侧（OS 键 / 包管理器 / 启动盘），
                # 只是给不出“该装哪个版本”的结论 —— 不抛异常（否则界面只剩 traceback）。
                problem = "；".join(problems[:2])
                self.progress.emit(
                    f"驱动仓库不可用（{problem}）；仍探测 {len(self._hosts)} 台主机的主机侧现状"
                )
                self.driver_phase.emit(1)
                probes = probe_hosts(self._hosts, modules=(), settings=self._ctx.settings)
                return {
                    "vendors": [],
                    "entries": [],
                    "probes": probes,
                    "repo_problem": problem,
                }
            try:
                matrix = build_scope(
                    repo,
                    matrix_ref=self._matrix_ref,
                    vendors=(self._vendor,) if self._vendor else (),
                    product_scope=self._product_scope,
                )
            except DriverTargetsError as exc:
                # 矩阵不合法 = 整份拒用（不碰主机安装），但仍探测主机侧给事实。
                self.progress.emit(f"驱动目标矩阵不可用：{exc}")
                self.driver_phase.emit(1)
                probes = probe_hosts(self._hosts, modules=(), settings=self._ctx.settings)
                return {
                    "vendors": [],
                    "entries": [],
                    "probes": probes,
                    "repo_problem": f"目标矩阵不可用：{exc}",
                }
            modules = modules_for_specs(repo, matrix.specs)
            from firmware_manager.drivers.planner import (
                narrow_hosts,
                plan_matrix,
                prescreen_hosts,
            )
            from firmware_manager.drivers.service import pci_ids_by_host

            # 选了产品型号：先用设备台账预筛 —— 台账里明明没有该型号卡的主机不再开 SSH
            # （否则「扫描 1 台」背后其实把全部已启用主机都探了一遍）；台账判不了照旧探。
            scope_active = self._product_scope is not None and self._product_scope.active
            device_pci = (
                pci_ids_by_host(self._hosts, self._ctx.repo.devices_of) if scope_active else {}
            )
            probe_targets, prescreened = prescreen_hosts(
                self._hosts, device_pci, self._product_scope
            )
            if prescreened:
                self.progress.emit(
                    f"按设备台账排除 {len(prescreened)} 台没有该型号卡的主机（未探测）："
                    f"{'、'.join(prescreened)}"
                )
            self.progress.emit(f"探测 {len(probe_targets)} 台主机（模块：{'、'.join(modules)}）…")
            self.driver_phase.emit(1)
            probes = probe_hosts(
                probe_targets,
                modules=modules,
                settings=self._ctx.settings,
                package_names=package_names_for_specs(repo, matrix.specs, modules),
            )
            self.driver_phase.emit(2)

            # 选了产品型号：探测后按真机 PCI 表复核，确定没有该型号卡的主机不进表。
            hosts, dropped_hosts = narrow_hosts(probe_targets, probes, self._product_scope)
            if dropped_hosts:
                self.progress.emit(
                    f"按选中的产品型号排除 {len(dropped_hosts)} 台没有该型号卡的主机："
                    f"{'、'.join(dropped_hosts)}"
                )
            pci_by = pci_by_host(hosts, matrix.vendors(), self._ctx.repo.devices_of)
            entries = plan_matrix(
                hosts,
                specs=matrix.specs,
                repository=repo,
                probes=probes,
                pci_by=pci_by,
                product_scope=self._product_scope,
            )
            return {"vendors": list(matrix.vendors()), "entries": entries}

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
                        "。把驱动包放到 <驱动仓库>/<厂商>/<模块>/<os_key>/<版本>/"
                        "（driver.yaml + 包文件）后"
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
            reboot_note = "，安装成功后重启并复验" if self._reboot else "（不重启）"
            self.progress.emit(
                f"开始安装/升级：{self._vendor or '矩阵范围'}{reboot_note}（任务 {job_id}）"
            )
            self.driver_roster.emit(
                [
                    {
                        "host_id": e.host_id,
                        "vendor": e.vendor,
                        "module": e.module,
                        "action": e.action,
                        "os_key": e.os_key or "",
                        "installed_version": e.installed_version or "",
                        "target_version": e.target_version or "",
                    }
                    for e in entries
                ]
            )
            self.driver_phase.emit(3)
            job = run_driver_job(
                job_id=job_id,
                entries=entries,
                hosts={host.id: host for host in self._hosts},
                settings=self._ctx.settings,
                layout=self._ctx.layout,
                reboot=self._reboot,
                on_progress=self.driver_stage.emit,
                on_log=self.driver_log.emit,
            )
            # 报告由 run_driver_job 末尾 write_summary 落盘 —— 到这里第 5 步才算当前。
            self.driver_phase.emit(4)
            return job

        job = self._guard("驱动安装", _install)
        if job is None:
            return

        by_key = {(task.host_id, task.vendor, task.module): task for task in job.tasks}
        rows = [_driver_result_row(entry, by_key.get(entry.task_key)) for entry in entries]
        self.progress.emit(f"完成：安装 {job.installed}，失败 {job.failed}，跳过 {job.skipped}")
        reboot_note = ""
        if self._reboot and job.installed == 0:
            # 勾了「安装后重启」但一条都没装成 → 不会重启。必须说出来，否则像开关没生效。
            reboot_note = "；已勾选「安装后重启」，但没有安装成功的驱动，未执行重启"
        self._send_terminal(
            {
                "ok": True,
                "rows": rows,
                "vendors": vendors,
                "job_id": job_id,
                "reboot_requested": bool(self._reboot),
                "summary": (
                    f"驱动任务 {job_id}：安装 {job.installed}，失败 {job.failed}，"
                    f"跳过 {job.skipped}（产物见 logs/{job_id}/）{reboot_note}"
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
        entry.module,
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
        entry.module,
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
