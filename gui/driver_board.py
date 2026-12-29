"""「驱动」页签的任务执行看板 —— 与固件『任务执行』页同构。

左栏：步骤条（读取仓库 → 扫描主机 → 制定计划 → 安装驱动 → 生成报告）+ 任务表
（主机 / 厂商 / 模块 / 当前版本 / 目标版本 / 阶段 / 状态 / 进度）+ 底部指标；
右栏：环形图（成功 / 跳过 / 进行中 / 失败）+ 事件流（状态概览 / 命令与输出）。

**纯展示**：判定一律在 ``firmware_manager.drivers.planner``；本模块只累加
``DriverWorker`` 发来的 roster / stage / log 三类事件并画出来 —— 看板坏了不能
影响安装（``drivers/executor.py`` 的观察点回调把异常都吞掉）。
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Any

from PySide6.QtCore import Qt
from PySide6.QtGui import QColor
from PySide6.QtWidgets import (
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QListWidget,
    QListWidgetItem,
    QPlainTextEdit,
    QProgressBar,
    QSplitter,
    QTableWidget,
    QTableWidgetItem,
    QTabWidget,
    QVBoxLayout,
    QWidget,
)

from gui.theme import COLORS, set_role
from gui.widgets import CircularProgressChart, WorkflowStepper

__all__ = ["DriverBoard", "DRIVER_BOARD_COLUMNS", "DRIVER_BOARD_STEPS"]

#: 任务表列（与固件『任务执行』同一套口径：版本对账在前，阶段/状态/进度在后）。
DRIVER_BOARD_COLUMNS: tuple[str, ...] = (
    "主机",
    "厂商",
    "模块",
    "当前版本",
    "目标版本",
    "阶段",
    "状态",
    "进度",
)

#: 步骤条 —— 顺序与 ``DriverWorker`` 真实执行顺序一致（先读仓库/矩阵，再探主机）。
DRIVER_BOARD_STEPS: tuple[str, ...] = ("读取仓库", "扫描主机", "制定计划", "安装驱动", "生成报告")

_C_HOST, _C_VENDOR, _C_MODULE, _C_INSTALLED, _C_TARGET, _C_STAGE, _C_STATE, _C_PERCENT = range(8)

_WAIT_STAGE = "等待中"
_WAIT_STATE = "等待"

#: 状态码（``drivers/executor.PROGRESS_*``）→ 看板中文状态。
_STATE_LABELS: dict[str, str] = {
    "RUNNING": "进行中",
    "DONE": "完成",
    "FAILED": "失败",
    "SKIPPED": "跳过",
}

#: 事件流按状态着色（与表内状态列同一份中文）。
_STATE_COLORS: dict[str, str] = {
    "完成": "success",
    "失败": "danger",
    "跳过": "warn",
    "进行中": "primary",
}

#: 命令列表保留上限：长跑（几十台 × 多驱动）不该把界面拖垮。
_MAX_COMMAND_ROWS = 2000


def _result_state_label(text: str) -> str:
    """结果列（``INSTALLED`` / ``FAILED（…）`` / ``SKIPPED`` / ``UP_TO_DATE``）→ 状态中文。"""
    head = (text or "").strip()
    if head.startswith("INSTALLED"):
        return "完成"
    if head.startswith("FAILED"):
        return "失败"
    return "跳过"


class DriverBoard(QWidget):
    """驱动任务执行看板。``new_table`` 由页面注入（复用主窗口的表格工厂/样式）。"""

    def __init__(
        self,
        new_table: Callable[[Sequence[str]], QTableWidget],
        *,
        parent: QWidget | None = None,
    ) -> None:
        super().__init__(parent)
        self._new_table = new_table
        self._rows: dict[tuple[str, str, str], int] = {}
        self._snapshots: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._event_order: list[tuple[str, str, str]] = []
        self._build()

    # ------------------------------------------------------------------ #
    # 建界面
    # ------------------------------------------------------------------ #
    def _build(self) -> None:
        outer = QHBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(splitter)

        # ===== 左：驱动任务执行 ===== #
        center = QWidget()
        center_layout = QVBoxLayout(center)
        center_layout.setContentsMargins(12, 12, 12, 12)
        center_layout.setSpacing(10)

        title = QLabel("驱动任务执行")
        set_role(title, "title")
        center_layout.addWidget(title)

        self.stepper = WorkflowStepper(DRIVER_BOARD_STEPS)
        center_layout.addWidget(self.stepper)

        self.table = self._new_table(DRIVER_BOARD_COLUMNS)
        # 排序必须关掉：行号 → (主机,厂商,模块) 的映射由 _rows 记住，表一排序就错位。
        self.table.setSortingEnabled(False)
        self.table.verticalHeader().setDefaultSectionSize(30)
        # 看板列内容都短：逐列等分铺满（默认「末列拉伸」会把「进度」撑成半张表）。
        header = self.table.horizontalHeader()
        header.setStretchLastSection(False)
        header.setSectionResizeMode(QHeaderView.ResizeMode.Stretch)
        center_layout.addWidget(self.table, 1)

        metrics = QHBoxLayout()
        metrics.setSpacing(10)
        par_box, self.parallel_label = _stat_field("并行度")
        metrics.addLayout(par_box, 1)
        reboot_box, self.reboot_label = _stat_field("安装后重启")
        metrics.addLayout(reboot_box, 1)
        metrics.addStretch(1)
        center_layout.addLayout(metrics)

        progress_row = QHBoxLayout()
        progress_row.setSpacing(10)
        self.progress_bar = QProgressBar()
        self.progress_bar.setRange(0, 100)
        self.progress_bar.setValue(0)
        progress_row.addWidget(self.progress_bar, 1)
        self.summary_label = QLabel("尚未执行")
        progress_row.addWidget(self.summary_label)
        center_layout.addLayout(progress_row)

        splitter.addWidget(center)

        # ===== 右：驱动编排 ===== #
        self.right_panel = QFrame()
        self.right_panel.setProperty("role", "right-panel")
        self.right_panel.setMinimumWidth(300)
        rp_layout = QVBoxLayout(self.right_panel)
        rp_layout.setContentsMargins(12, 12, 12, 12)
        rp_layout.setSpacing(10)

        rp_title = QLabel("驱动编排")
        set_role(rp_title, "title")
        rp_layout.addWidget(rp_title)

        chart_box = QFrame()
        chart_box.setProperty("role", "card")
        cb_layout = QVBoxLayout(chart_box)
        cb_layout.setContentsMargins(8, 8, 8, 8)
        cb_layout.setSpacing(4)
        self.chart = CircularProgressChart()
        # 看板右栏没固件那边高：环别把「事件流」挤没了（130~150 足够看清数字与图例）。
        self.chart.setMinimumHeight(130)
        self.chart.setMaximumHeight(150)
        self.chart.set_data(success=0, in_progress=0, failed=0, skipped=0)
        cb_layout.addWidget(self.chart)

        legend = QHBoxLayout()
        legend.setSpacing(6)
        for label, color_attr in (
            ("成功", "success"),
            ("跳过", "warn"),
            ("进行中", "primary"),
            ("失败", "danger"),
        ):
            dot = QLabel("●")
            dot.setStyleSheet(f"color: {COLORS[color_attr]}; font-size: 11pt;")
            legend.addWidget(dot)
            legend.addWidget(QLabel(label))
            legend.addSpacing(8)
        legend.addStretch(1)
        cb_layout.addLayout(legend)
        rp_layout.addWidget(chart_box)

        ev_title = QLabel("事件流")
        set_role(ev_title, "title")
        rp_layout.addWidget(ev_title)

        self.event_tabs = QTabWidget()
        self.event_tabs.setDocumentMode(True)

        # 状态概览：每 (主机×驱动) 一条最新快照（覆盖式），按最近推进时间倒序。
        self.event_list = QListWidget()
        self.event_list.setUniformItemSizes(False)
        self.event_list.setWordWrap(True)
        self.event_tabs.addTab(self.event_list, "状态概览")

        # 命令与输出：journal 流水（只增不减）+ 选中项完整输出。
        command_page = QWidget()
        cp_layout = QVBoxLayout(command_page)
        cp_layout.setContentsMargins(0, 0, 0, 0)
        cp_layout.setSpacing(6)
        self.command_list = QListWidget()
        self.command_list.setWordWrap(True)
        self.command_list.currentItemChanged.connect(self._on_command_selected)
        cp_layout.addWidget(self.command_list, 1)
        self.command_detail = QPlainTextEdit()
        self.command_detail.setReadOnly(True)
        self.command_detail.setMaximumHeight(100)
        self.command_detail.setPlaceholderText("选中一条命令查看完整输出")
        cp_layout.addWidget(self.command_detail)
        self.event_tabs.addTab(command_page, "命令与输出")

        rp_layout.addWidget(self.event_tabs, 1)
        splitter.addWidget(self.right_panel)

        splitter.setStretchFactor(0, 1)  # 左栏吃窗口增量
        splitter.setStretchFactor(1, 0)
        splitter.setCollapsible(0, False)
        splitter.setChildrenCollapsible(False)
        splitter.setHandleWidth(8)
        splitter.setSizes([760, 420])
        self.splitter = splitter

    # ------------------------------------------------------------------ #
    # 对外接口
    # ------------------------------------------------------------------ #
    def reset(self, note: str = "尚未执行") -> None:
        """清空看板（新一次扫描 / 安装开始前调用）：表、图、事件流、步骤条一起归零。"""
        self._rows = {}
        self._snapshots = {}
        self._event_order = []
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        self.event_list.clear()
        self.command_list.clear()
        self.command_detail.clear()
        self.chart.set_data(success=0, in_progress=0, failed=0, skipped=0)
        self.progress_bar.setValue(0)
        self.summary_label.setText(note)
        self.stepper.set_steps(DRIVER_BOARD_STEPS)

    def refresh_summary(self) -> None:
        """按表内当前各行重算进度条与计数（兼容旧 ``_refresh_progress_summary``）。"""
        self._refresh_chart()

    def set_phase(self, index: int) -> None:
        """步骤条推到第 ``index`` 步（``[0,index)`` 标 done —— 重跑会自然往回走）。"""
        total = len(DRIVER_BOARD_STEPS)
        self.stepper.set_current(max(0, min(int(index), total - 1)))

    def finish(self) -> None:
        """最后一步「生成报告」也画成已完成（报告已由 ``write_summary`` 落盘）。"""
        self.stepper.set_step_state(len(DRIVER_BOARD_STEPS) - 1, WorkflowStepper.DONE)

    def set_metrics(self, *, parallel: Any = "—", reboot: Any = "—") -> None:
        """底部两个指标位：并行度（settings 的 ``max_hosts``）/ 本机是否会重启。"""
        self.parallel_label.setText(str(parallel))
        self.reboot_label.setText(str(reboot))

    def set_roster(self, rows: Sequence[Any]) -> None:
        """安装点名：每个 (主机, 厂商, 模块) 铺成「等待中 / 0%」一行。"""
        self._rows = {}
        self._snapshots = {}
        self._event_order = []
        self.table.setSortingEnabled(False)
        self.table.setRowCount(0)
        self.progress_bar.setValue(0)
        for item in rows or ():
            if not isinstance(item, dict):
                continue
            key = (
                str(item.get("host_id") or ""),
                str(item.get("vendor") or ""),
                str(item.get("module") or ""),
            )
            index = self.table.rowCount()
            self.table.insertRow(index)
            cells = (
                key[_C_HOST],
                key[_C_VENDOR],
                key[_C_MODULE],
                str(item.get("installed_version") or "-") or "-",
                str(item.get("target_version") or "-") or "-",
                _WAIT_STAGE,
                _WAIT_STATE,
                "0%",
            )
            for column, value in enumerate(cells):
                self.table.setItem(index, column, QTableWidgetItem(value))
            self._rows[key] = index
        total = len(self._rows)
        self.summary_label.setText(f"排队中：共 {total} 条任务" if total else "尚未执行")
        self._refresh_chart(update_label=False)

    def apply_stage(self, payload: dict) -> None:
        """阶段推进：刷新对应行的 阶段 / 状态 / 进度，并同步环形图与事件流。"""
        if not isinstance(payload, dict):
            return
        key = (
            str(payload.get("host_id") or ""),
            str(payload.get("vendor") or ""),
            str(payload.get("module") or ""),
        )
        index = self._rows.get(key)
        if index is None:
            return
        state = str(payload.get("state") or "RUNNING")
        label = _STATE_LABELS.get(state, state)
        try:
            percent = max(0, min(100, int(payload.get("percent") or 0)))
        except (TypeError, ValueError):
            percent = 0
        stage = str(payload.get("stage") or "")
        self._set_cell(index, _C_STAGE, stage)
        self._set_cell(index, _C_STATE, label)
        self._set_cell(index, _C_PERCENT, f"{percent}%")
        self._remember_snapshot(key, stage=stage, state=state, state_label=label, percent=percent)
        self._refresh_chart()

    def apply_results(self, rows: Sequence[Sequence[Any]]) -> None:
        """安装结果（9 列：主机/厂商/模块/OS键/已装/目标/动作/结果/说明）回填最终版本与状态。"""
        changed = False
        for row in rows or ():
            cells = [str(value or "") for value in row]
            if len(cells) < 9:
                continue
            key = (cells[0], cells[1], cells[2])
            index = self._rows.get(key)
            if index is None:
                continue
            label = _result_state_label(cells[7])
            self._set_cell(index, _C_INSTALLED, cells[4] or "-")
            self._set_cell(index, _C_TARGET, cells[5] or "-")
            self._set_cell(index, _C_STAGE, label)
            self._set_cell(index, _C_STATE, label)
            self._set_cell(index, _C_PERCENT, "100%")
            self._remember_snapshot(key, stage=label, state="", state_label=label, percent=100)
            changed = True
        if changed:
            self._refresh_events()
            self._refresh_chart()

    def add_log(self, payload: dict) -> None:
        """命令流水一行（``{"time","host_id","stage","text"}``）→ 「命令与输出」列表。"""
        if not isinstance(payload, dict):
            return
        stamp = str(payload.get("time") or "")
        host_id = str(payload.get("host_id") or "")
        stage = str(payload.get("stage") or "")
        text = str(payload.get("text") or "")
        head = next((ln.strip() for ln in text.splitlines() if ln.strip()), "")
        item = QListWidgetItem(f"{stamp}  {host_id}  {stage}  {head}")
        detail = f"[{stamp}] {host_id} {stage}\n{text}"
        item.setData(Qt.ItemDataRole.UserRole, detail)
        item.setToolTip(detail)
        self.command_list.addItem(item)
        while self.command_list.count() > _MAX_COMMAND_ROWS:
            self.command_list.takeItem(0)
        self.command_list.scrollToBottom()

    # ------------------------------------------------------------------ #
    # 内部
    # ------------------------------------------------------------------ #
    def _set_cell(self, index: int, column: int, value: str) -> None:
        self.table.setItem(index, column, QTableWidgetItem(value))

    def _remember_snapshot(
        self,
        key: tuple[str, str, str],
        *,
        stage: str,
        state: str,
        state_label: str,
        percent: int,
    ) -> None:
        self._snapshots[key] = {
            "stage": stage,
            "state": state,
            "state_label": state_label,
            "percent": percent,
        }
        if key in self._event_order:
            self._event_order.remove(key)
        self._event_order.insert(0, key)
        self._refresh_events()

    def _refresh_events(self) -> None:
        """状态概览：每 (主机×驱动) 一条最新快照，最新推进的在最上面。"""
        self.event_list.clear()
        for key in self._event_order:
            snap = self._snapshots.get(key)
            if not snap:
                continue
            item = QListWidgetItem(
                f"{key[0]}  {key[1]}/{key[2]}  {snap['stage']} · "
                f"{snap['state_label']} {snap['percent']}%"
            )
            color = _STATE_COLORS.get(str(snap["state_label"]))
            if color:
                item.setForeground(QColor(COLORS[color]))
            self.event_list.addItem(item)

    def _refresh_chart(self, *, update_label: bool = True) -> None:
        """按表内各行状态汇总：环形图（成功/跳过/进行中/失败）+ 总进度条 + 计数标签。

        等待件计入「进行中」—— 与固件页同一口径（环形图总数 = 全部条目）；
        跳过单独成段：混进成功会骗人，混进进行中会看起来永远卡住。
        """
        rows = self.table.rowCount()
        if not rows:
            self.chart.set_data(success=0, in_progress=0, failed=0, skipped=0)
            self.progress_bar.setValue(0)
            return
        counts: dict[str, int] = {"完成": 0, "失败": 0, "跳过": 0, "进行中": 0, "等待": 0}
        percents: list[int] = []
        for index in range(rows):
            status_item = self.table.item(index, _C_STATE)
            status = status_item.text() if status_item is not None else _WAIT_STATE
            counts[status] = counts.get(status, 0) + 1
            pct_item = self.table.item(index, _C_PERCENT)
            text = pct_item.text() if pct_item is not None else "0"
            try:
                percents.append(int(text.rstrip("%")))
            except ValueError:
                percents.append(0)
        self.chart.set_data(
            success=counts["完成"],
            skipped=counts["跳过"],
            in_progress=counts["进行中"] + counts["等待"],
            failed=counts["失败"],
        )
        self.progress_bar.setValue(int(sum(percents) / len(percents)))
        if update_label:
            self.summary_label.setText(
                f"完成 {counts['完成']} · 失败 {counts['失败']} · 跳过 {counts['跳过']} · "
                f"进行中 {counts['进行中']} · 等待 {counts['等待']}（共 {rows}）"
            )

    def _on_command_selected(self, current, _previous=None) -> None:
        """选中一条命令 → 下方详情框显示它的完整输出（含多行 rc 尾巴）。"""
        if current is None:
            self.command_detail.clear()
            return
        self.command_detail.setPlainText(
            str(current.data(Qt.ItemDataRole.UserRole) or current.text())
        )


def _stat_field(caption: str) -> tuple[QVBoxLayout, QLabel]:
    """底部指标位（标题小字 + 数值大字），与固件『任务执行』页同一套写法。"""
    box = QVBoxLayout()
    box.setSpacing(2)
    cap = QLabel(caption)
    set_role(cap, "caption")
    box.addWidget(cap)
    val = QLabel("—")
    set_role(val, "metric")
    box.addWidget(val)
    return box, val
