"""「驱动」页签 —— 产品卡内核驱动（rpm/deb）的主机级扫描与安装。

**独立 QWidget（不走 Mixin）**：``docs/复杂度欠账.md`` 明确「新页签按真正的
QWidget 子类实现，不要再加 Mixin」——``MainWindow`` 只负责装配。

与固件流程**刻意不共用**：不写 Job/Task、不进 SQLite、不碰固件 FSM。
两个动作：

* **① 扫描驱动状态**：只读探针（OS 键 / 包管理器 / 已装版本 / 启动盘归属）+ 计划；
* **② 安装/升级驱动**：同一份决策表 → 上传包 → 包管理器安装 → 模块版本校验。

所有判定都在 ``firmware_manager.drivers.planner``（纯函数）里，本模块只负责
取参数、起 Worker（:class:`gui.driver_worker.DriverWorker`）、把结果填回表格。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QProgressBar,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

_DRIVER_COLUMNS: tuple[str, ...] = (
    "主机",
    "厂商",
    "模块",
    "OS 键",
    "已装版本",
    "目标版本",
    "动作",
    "结果",
    "说明",
)

#: 「进度看板」的列（仿『任务执行』页的每行状态 + 百分比，按 主机 × 驱动 一行）。
_PROGRESS_COLUMNS: tuple[str, ...] = ("主机", "厂商", "模块", "阶段", "状态", "进度")

#: 进度状态码（``executor.PROGRESS_*``）→ 看板中文状态。
_PROGRESS_STATE_LABELS: dict[str, str] = {
    "RUNNING": "进行中",
    "DONE": "完成",
    "FAILED": "失败",
    "SKIPPED": "跳过",
}


def _row_problem_line(row: Any) -> str | None:
    """结果/计划表里「用户必须知道原因」的行（失败 / 阻断跳过）→ 一行可读文本；其余 None。

    失败原因在表格「说明」列里会被列宽截断 —— 把它首行抬进日志（本页签 + 主日志页）
    才看得全。列序与 :data:`_DRIVER_COLUMNS` 一致。
    """
    cells = [str(value or "") for value in row]
    while len(cells) < len(_DRIVER_COLUMNS):
        cells.append("")
    host_id, vendor, module, _os_key, _inst, _target, action, result, note = cells[:9]
    failed = "FAILED" in result or "失败" in result
    blocked = action.startswith("SKIP")
    if not (failed or blocked):
        return None
    head = f"驱动 {host_id} {vendor}/{module}：{action} → {result}"
    first_note = next((ln.strip() for ln in note.splitlines() if ln.strip()), "")
    return f"{head}｜{first_note}" if first_note else head


class DriverTab(QWidget):
    """「驱动」页签。``window`` 只用于取配置上下文 / 清单 / 起 Worker 的既有入口。"""

    def __init__(self, window) -> None:
        super().__init__()
        self._window = window
        self._build()

    # ------------------------------------------------------------------ #
    # 建界面
    # ------------------------------------------------------------------ #
    def _build(self) -> None:
        window = self._window
        layout = QVBoxLayout(self)

        bar = QHBoxLayout()
        hint = QLabel(
            "主机级驱动安装/升级（rpm/deb）：每主机每厂商一份；卡下系统直接阻断；"
            "默认不重启（可勾选「安装后重启主机」）"
        )
        hint.setToolTip(
            "驱动是「每主机每厂商一份」的内核模块包（如 ps3stor）。\n"
            "先点「① 扫描驱动状态」看结论，确认后再点「② 安装/升级驱动」。\n"
            "操作系统所在盘挂在受管卡下（卡下系统）时会被直接阻断。\n"
            "勾选「安装后重启主机」：装成后重启一次，回环后复验运行版本（运行版本=目标版本才算生效）。"
        )
        bar.addWidget(hint)
        bar.addStretch(1)

        bar.addWidget(QLabel("驱动仓库"))
        self.drivers_root_edit = QLineEdit("drivers")
        self.drivers_root_edit.setToolTip(
            "驱动包仓库根目录（含 DRIVERS.sha256）：<仓库根>/<厂商>/<模块>/<os_key>/<版本>/"
        )
        self.drivers_root_edit.setMinimumWidth(180)
        bar.addWidget(self.drivers_root_edit)

        bar.addWidget(QLabel("厂商"))
        self.driver_vendor_combo = QComboBox()
        self.driver_vendor_combo.setEditable(True)
        self.driver_vendor_combo.setMinimumWidth(120)
        self.driver_vendor_combo.setToolTip(
            "厂商键（小写，如 linkdata / broadcom）；点「① 扫描驱动状态」后自动填充"
        )
        bar.addWidget(self.driver_vendor_combo)

        bar.addWidget(QLabel("目标矩阵"))
        self.driver_matrix_combo = QComboBox()
        self.driver_matrix_combo.setMinimumWidth(150)
        self.driver_matrix_combo.setToolTip(
            "config/driver_targets/<名>.yaml：声明每个驱动在各 OS 键上装哪个版本；"
            "首项=仓库里全部驱动都装该 OS 的最高版本"
        )
        bar.addWidget(self.driver_matrix_combo)
        self._reload_matrices()

        self.driver_reboot_checkbox = QCheckBox("安装后重启主机")
        self.driver_reboot_checkbox.setChecked(False)
        self.driver_reboot_checkbox.setToolTip(
            "勾选：安装成功后重启主机一次，等回环后复验运行版本（运行版本必须等于目标版本）。\n"
            "不勾（默认）：只安装、不重启 —— 内核里跑的还是旧模块，再扫描仍显示旧版本。"
        )
        bar.addWidget(self.driver_reboot_checkbox)

        self.driver_upload_button = window._button(
            "上传驱动…",
            self._on_upload,
            "把本地 rpm/deb 驱动包入库：自动建目录、写 driver.yaml、重建 DRIVERS.sha256",
        )
        bar.addWidget(self.driver_upload_button)

        self.driver_scan_button = window._button(
            "① 扫描驱动状态", self._on_scan, "只读探测：不装、不传、不写硬件"
        )
        bar.addWidget(self.driver_scan_button)
        self.driver_install_button = window._button(
            "② 安装/升级驱动", self._on_install, "上传包 → 包管理器安装 → 模块版本校验"
        )
        bar.addWidget(self.driver_install_button)
        layout.addLayout(bar)

        self.driver_table = window._new_table(_DRIVER_COLUMNS)
        layout.addWidget(self.driver_table, 1)

        # 进度看板（主机 × 驱动一行）：安装/重启期间实时刷新「阶段 / 状态 / 进度」，
        # 数据来自 Worker 的 driver_roster（点名）+ driver_stage（逐段回调）。
        self._progress_rows: dict[tuple[str, str, str], int] = {}
        progress_title = QLabel("进度看板（每主机 × 每驱动一行，安装/重启期间实时刷新）")
        layout.addWidget(progress_title)
        self.driver_progress_table = window._new_table(_PROGRESS_COLUMNS)
        # 排序必须关掉：行号 → (主机,厂商,模块) 的映射由 _progress_rows 记住，表一排序就错位。
        self.driver_progress_table.setSortingEnabled(False)
        self.driver_progress_table.setMaximumHeight(150)
        layout.addWidget(self.driver_progress_table)
        progress_row = QHBoxLayout()
        self.driver_progress_bar = QProgressBar()
        self.driver_progress_bar.setRange(0, 100)
        self.driver_progress_bar.setValue(0)
        progress_row.addWidget(self.driver_progress_bar, 1)
        self.driver_progress_label = QLabel("尚未执行")
        progress_row.addWidget(self.driver_progress_label)
        layout.addLayout(progress_row)

        self.driver_log = QPlainTextEdit()
        self.driver_log.setReadOnly(True)
        self.driver_log.setMaximumHeight(140)
        layout.addWidget(self.driver_log)

    # ------------------------------------------------------------------ #
    # 公共
    # ------------------------------------------------------------------ #
    def _log_line(self, text: str) -> None:
        self.driver_log.appendPlainText(str(text))
        self._window._set_status(str(text).splitlines()[0] if text else "")

    def _broadcast(self, text: str) -> None:
        """一行同时写本页签日志框与主窗口「日志」页签（实时日志）。

        驱动任务不写固件 Job（独立 ``DRV-*`` 目录），主「日志」页签原来一条驱动
        日志都没有 —— 现场反馈「该日志界面没有任何打印输出，不方便用户了解失败
        原因」。结果、失败原因、完整输出去哪看，都从这里进主日志。
        """
        self._log_line(text)
        log = getattr(self._window, "_log", None)
        if callable(log):
            log(text)

    def _reload_matrices(self) -> None:
        """刷新「目标矩阵」下拉：``config/driver_targets/*.yaml``（用户自撰配置，不随包交付）。"""
        from firmware_manager.drivers.targets import DEFAULT_TARGETS_DIR, discover_matrices

        current = self.driver_matrix_combo.currentData() or ""
        names = [path.stem for path in discover_matrices(DEFAULT_TARGETS_DIR)]
        self.driver_matrix_combo.blockSignals(True)
        self.driver_matrix_combo.clear()
        self.driver_matrix_combo.addItem("（仓库全量 latest）", "")
        for name in names:
            self.driver_matrix_combo.addItem(name, name)
        index = self.driver_matrix_combo.findData(current)
        self.driver_matrix_combo.setCurrentIndex(index if index >= 0 else 0)
        self.driver_matrix_combo.blockSignals(False)

    def _common(self) -> tuple[Any, list, str, str, str] | None:
        """取 ctx / 启用主机 / 驱动仓库 / 厂商过滤 / 目标矩阵 —— 缺一就提示并返回 None。"""
        window = self._window
        ctx = window._require_inventory()
        if ctx is None:
            return None
        hosts = window._enabled_hosts(ctx)
        if not hosts:
            return None
        self._reload_matrices()
        drivers_root = (self.drivers_root_edit.text() or "").strip() or "drivers"
        vendor = (self.driver_vendor_combo.currentText() or "").strip().lower()
        matrix_ref = str(self.driver_matrix_combo.currentData() or "")
        return ctx, hosts, drivers_root, vendor, matrix_ref

    def _start(self, worker) -> None:
        """先在本线程把驱动模块导完（并发首次导入会触发导入锁死锁），再交给主窗口起线程。"""
        from firmware_manager.drivers import (  # noqa: F401
            executor,
            planner,
            probe,
            repository,
            service,
            targets,
        )

        worker.progress.connect(self._log_line)
        roster = getattr(worker, "driver_roster", None)
        if roster is not None:
            roster.connect(self._on_roster)
        stage = getattr(worker, "driver_stage", None)
        if stage is not None:
            stage.connect(self._on_stage)
        worker.failed.connect(self._window._on_failed)
        worker.finished_ok.connect(self._on_done)
        self._window._run_worker(worker)

    # ------------------------------------------------------------------ #
    # 动作
    # ------------------------------------------------------------------ #
    def _on_scan(self) -> None:
        from gui.driver_worker import DriverWorker

        common = self._common()
        if common is None:
            return
        ctx, hosts, drivers_root, vendor, matrix_ref = common
        self._reset_progress_board("扫描为只读操作，不产生安装进度")
        self._start(
            DriverWorker(
                ctx=ctx,
                hosts=hosts,
                drivers_root=drivers_root,
                vendor=vendor or None,
                mode="scan",
                matrix_ref=matrix_ref,
            )
        )

    def _on_install(self) -> None:
        from gui.driver_worker import DriverWorker

        common = self._common()
        if common is None:
            return
        ctx, hosts, drivers_root, vendor, matrix_ref = common
        reboot = bool(self.driver_reboot_checkbox.isChecked())
        reboot_note = (
            "已勾选「安装后重启主机」：有驱动装成的主机会重启一次（约 1~5 分钟），\n"
            "回环后复验运行版本（运行版本 = 目标版本才算生效）。\n"
            if reboot
            else "安装后需要重启主机才能加载新模块（当前未勾选「安装后重启主机」，本工具不会重启）。\n"
        )
        answer = QMessageBox.question(
            self,
            "安装/升级驱动",
            f"将对 {len(hosts)} 台已启用主机执行安装/升级"
            f"（范围：{matrix_ref or '仓库全量 latest'}{'，厂商 ' + vendor if vendor else ''}）。\n"
            f"{reboot_note}\n继续？",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._reset_progress_board("已提交，等待点名…")
        self._start(
            DriverWorker(
                ctx=ctx,
                hosts=hosts,
                drivers_root=drivers_root,
                vendor=vendor or None,
                mode="install",
                matrix_ref=matrix_ref,
                reboot=reboot,
            )
        )

    def _on_upload(self) -> None:
        """「上传驱动…」：本地 rpm/deb 批量入库（建目录 → 写 driver.yaml → 重建 DRIVERS.sha256）。"""
        from firmware_manager.drivers.publish import publish_drivers
        from firmware_manager.drivers.repository import DriverRepository, DriverRepositoryError
        from gui.driver_upload import DriverUploadDialog
        from gui.ui_threads import run_ui_background

        root = Path((self.drivers_root_edit.text() or "").strip() or "drivers")
        try:
            repo_vendors = DriverRepository(root).vendors()
        except DriverRepositoryError:
            repo_vendors = ()
        dialog = DriverUploadDialog(
            self,
            drivers_root=str(root),
            vendors=self._known_vendors(),
            repo_vendors=repo_vendors,
            cards_by_vendor=self._cards_by_vendor(),
        )
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return
        drafts = dialog.drafts()
        try:
            results = run_ui_background(self, lambda: publish_drivers(root, drafts))
        except Exception as exc:
            self._log_line(f"✗ 驱动入库失败：{exc}")
            self._window._warn(f"驱动入库失败：{exc}")
            return
        for result in results:
            self._log_line(
                f"✓ 驱动已入库：{result.manifest_path}\n"
                f"  包：{result.package_path}\n"
                f"  索引：{result.index_path}（{result.index_entries} 条，已重建）"
            )
            if result.overwritten:
                self._log_line("  同名版本已覆盖（旧包文件已清理）")
        first = drafts[0]
        vendor_key = first.vendor.strip().lower()
        self._remember_vendor(vendor_key)
        self._window._set_status(
            f"驱动已入库：{len(results)} 个包（{vendor_key} / {first.module}）"
        )

    def _cards_by_vendor(self) -> dict[str, tuple[tuple[str, tuple[str, ...]], ...]]:
        """``products.yaml`` 里每个厂商的产品卡（型号 + PCI 身份）—— 上传对话框的勾选项。"""
        catalog = getattr(self._window, "_catalog", None)
        if catalog is None:
            return {}
        grouped: dict[str, list[tuple[str, tuple[str, ...]]]] = {}
        for product in catalog.enabled_products:
            vendor_key = str(getattr(product, "vendor", "")).strip().lower()
            if not vendor_key:
                continue
            model = str(getattr(product, "model", "")).strip()
            pci_ids = tuple(getattr(product, "pci_ids", ()) or ())
            grouped.setdefault(vendor_key, []).append((model, pci_ids))
        return {key: tuple(value) for key, value in grouped.items()}

    def _known_vendors(self) -> tuple[str, ...]:
        """产品配置表里的厂商键（小写去重）—— 只作下拉候选，不强制。"""
        catalog = getattr(self._window, "_catalog", None)
        if catalog is None:
            return ()
        names = (
            str(getattr(product, "vendor", "")).strip().lower()
            for product in catalog.enabled_products
        )
        return tuple(dict.fromkeys(name for name in names if name))

    # ------------------------------------------------------------------ #
    # 进度看板
    # ------------------------------------------------------------------ #
    def _reset_progress_board(self, note: str = "尚未执行") -> None:
        """清空进度看板（新一次安装/扫描开始前调用）。"""
        self._progress_rows = {}
        self.driver_progress_table.setRowCount(0)
        self.driver_progress_bar.setValue(0)
        self.driver_progress_label.setText(note)

    def _on_roster(self, rows: list) -> None:
        """安装点名：把每个 (主机, 厂商, 模块) 铺成「等待中 / 0%」一行。"""
        self._progress_rows = {}
        self.driver_progress_table.setSortingEnabled(False)
        self.driver_progress_table.setRowCount(0)
        self.driver_progress_bar.setValue(0)
        for item in rows or []:
            if not isinstance(item, dict):
                continue
            key = (
                str(item.get("host_id") or ""),
                str(item.get("vendor") or ""),
                str(item.get("module") or ""),
            )
            index = self.driver_progress_table.rowCount()
            self.driver_progress_table.insertRow(index)
            cells = (key[0], key[1], key[2], "等待中", "等待", "0%")
            for column, value in enumerate(cells):
                self.driver_progress_table.setItem(index, column, QTableWidgetItem(value))
            self._progress_rows[key] = index
        total = len(self._progress_rows)
        self.driver_progress_label.setText(f"排队中：共 {total} 条任务" if total else "尚未执行")

    def _on_stage(self, payload: dict) -> None:
        """阶段推进：刷新对应行的 阶段 / 状态 / 进度，并更新总进度条与计数。"""
        if not isinstance(payload, dict):
            return
        key = (
            str(payload.get("host_id") or ""),
            str(payload.get("vendor") or ""),
            str(payload.get("module") or ""),
        )
        index = self._progress_rows.get(key)
        if index is None:
            return
        state = str(payload.get("state") or "RUNNING")
        try:
            percent = max(0, min(100, int(payload.get("percent") or 0)))
        except (TypeError, ValueError):
            percent = 0
        self.driver_progress_table.setItem(
            index, 3, QTableWidgetItem(str(payload.get("stage") or ""))
        )
        self.driver_progress_table.setItem(
            index, 4, QTableWidgetItem(_PROGRESS_STATE_LABELS.get(state, state))
        )
        self.driver_progress_table.setItem(index, 5, QTableWidgetItem(f"{percent}%"))
        self._refresh_progress_summary()

    def _refresh_progress_summary(self) -> None:
        """按看板当前各行汇总：进度条 = 各行百分比均值，标签 = 各状态计数。"""
        rows = self.driver_progress_table.rowCount()
        if not rows:
            return
        counts: dict[str, int] = {"进行中": 0, "完成": 0, "失败": 0, "跳过": 0, "等待": 0}
        percents: list[int] = []
        for index in range(rows):
            status_item = self.driver_progress_table.item(index, 4)
            status = status_item.text() if status_item is not None else "等待"
            counts[status] = counts.get(status, 0) + 1
            pct_item = self.driver_progress_table.item(index, 5)
            try:
                percents.append(int((pct_item.text() if pct_item else "0").rstrip("%")))
            except ValueError:
                percents.append(0)
        self.driver_progress_bar.setValue(int(sum(percents) / len(percents)))
        self.driver_progress_label.setText(
            f"完成 {counts['完成']} · 失败 {counts['失败']} · 跳过 {counts['跳过']} · "
            f"进行中 {counts['进行中']} · 等待 {counts['等待']}（共 {rows}）"
        )

    def _remember_vendor(self, vendor_key: str) -> None:
        """入库成功后把厂商放进页签的厂商下拉并选中（下一步就是扫描/安装）。"""
        if not vendor_key:
            return
        existing = {
            self.driver_vendor_combo.itemText(i) for i in range(self.driver_vendor_combo.count())
        }
        if vendor_key not in existing:
            self.driver_vendor_combo.addItem(vendor_key)
        self.driver_vendor_combo.setCurrentText(vendor_key)

    def _on_done(self, payload: dict) -> None:
        # 失败路径的 finished_ok 只有 {"ok": False, "error": ...} —— 不能当「完成」写日志
        # （旧实现 payload 里没 summary 就回落成「完成」，失败也会在日志里刷一行「完成」）。
        if payload.get("ok") is False:
            self.driver_progress_label.setText(f"失败：{payload.get('error') or '驱动任务未完成'}")
            self._broadcast(f"失败：{payload.get('error') or '驱动任务未完成'}")
            return
        rows = payload.get("rows") or []
        if rows:
            self._window._fill_table(
                self.driver_table, [tuple(str(v or "") for v in row) for row in rows]
            )
        vendors = payload.get("vendors") or []
        if vendors:
            current = self.driver_vendor_combo.currentText().strip().lower()
            existing = {
                self.driver_vendor_combo.itemText(i)
                for i in range(self.driver_vendor_combo.count())
            }
            for name in vendors:
                if name and name not in existing:
                    self.driver_vendor_combo.addItem(name)
            if current:
                self.driver_vendor_combo.setCurrentText(current)
            elif self.driver_vendor_combo.count():
                self.driver_vendor_combo.setCurrentIndex(0)
        self._broadcast(str(payload.get("summary") or "完成"))
        job_id = str(payload.get("job_id") or "")
        if job_id:
            self._broadcast(
                f"完整命令输出：「日志」页 →「查看」下拉选「历史 Job：{job_id}」"
                f"（产物目录 logs/{job_id}/）"
            )
        for row in rows:
            line = _row_problem_line(row)
            if line:
                self._broadcast(line)
        self._refresh_progress_summary()


__all__ = ["DriverTab", "_DRIVER_COLUMNS"]
