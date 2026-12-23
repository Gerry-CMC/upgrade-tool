"""UI 装配（"build" 簇）—— 从 :class:`~gui.main.MainWindow` 抽出的方法集合。

与 :mod:`gui.wizard` 同理：Mixin 只换归属、不改行为，17 个方法体一行未改；
``MainWindow(BuildMixin, WizardMixin, QMainWindow)`` 之后 ``self._build_xxx`` 照旧可用。

模块头整段取自 main.py（含 try/except 可选 PySide6 块）：Qt 缺失时要给可执行指引
而不是裸 ImportError，这段必须原样跟着走。
"""
# ruff: noqa

from __future__ import annotations

import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any


if TYPE_CHECKING:  # 仅类型引用：真正的 import 放在用到它的函数里（对话框按需加载）
    from firmware_manager.firmware_repo import FirmwareDraft, PackageInfo

# PySide6 是可选依赖（Linux CLI 场景不装），失败时给可执行的指引而不是 ImportError 栈。
try:
    from PySide6.QtCore import Qt, QThread, QTimer, QUrl
    from PySide6.QtGui import QAction, QColor, QDesktopServices, QFont, QKeySequence
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QFileDialog,
        QFrame,
        QGridLayout,
        QGroupBox,
        QHBoxLayout,
        QHeaderView,
        QLabel,
        QLineEdit,
        QListWidget,
        QListWidgetItem,
        QMainWindow,
        QMenu,
        QMessageBox,
        QPlainTextEdit,
        QProgressBar,
        QPushButton,
        QSizePolicy,
        QSpinBox,
        QSplitter,
        QStatusBar,
        QTableWidget,
        QTableWidgetItem,
        QTabWidget,
        QTextEdit,
        QVBoxLayout,
        QWidget,
    )
    # 注：向导对话框（NewVendorDialog / NewFirmwareDialog）在**函数内**按需 import
    # QDialog / QFormLayout —— 顶层再 import 一次会被静态检查判为未使用。
except ImportError as exc:  # pragma: no cover - 环境不完整路径
    # PySide6 是**运行时必需**依赖，正常安装后必然存在；走到这里说明安装被中断过、
    # 用了错的 Python（PATH 里第一个 python 与装包时不是同一个），或环境被改动。
    # 让用户去 pip install 只会让他陷入配环境的泥潭 —— 正确处置是把**当前 Python**
    # 路径原样打出来，让用户精准判断"是不是这个解释器"。
    from firmware_manager.deps import reinstall_hint

    sys.stderr.write(
        "运行环境不完整：缺少图形界面组件 PySide6。\n" + reinstall_hint(("PySide6",)) + "\n"
        "Linux 主控还需 Qt 系统运行库（libxcb-cursor0 / libgl1 等），见手册 §2.1。\n"
        f"原始错误：{exc}\n"
    )
    raise SystemExit(2) from exc

from gui.theme import COLORS, apply_theme, set_role, set_variant
from gui.ui_threads import run_ui_background
from gui.widgets import (
    CircularProgressChart,
    CollapsibleGroup,
    LogHighlighter,
    MultiSelectComboBox,
    StatCard,
    WorkflowStepper,
    hint_label,
    log_line_matches,
    parse_search_tokens,
)
from gui.fonts import _monospace_font, _pick_monospace_family
from gui.workers import (
    DistributeWorker,
    JobRunWorker,
    JobSnapshotWorker,
    ScanWorker,
    TaskOutcomeRelay,
    _device_row,
    as_path,
    plan_row_of,
)

__all__ = ["MainWindow", "launch"]


# ---------------------------------------------------------------------- #
# 展示层（词表 + 纯格式化函数）—— 实现已抽到 gui/presentation.py，
# 这里只做**重新导出**：既有的 `from gui.main import _exec_state_label` 调用点
# 与 tests/ 下的用例一个都不用改（见 gui/presentation.py 的模块 docstring）。
# **新增展示逻辑一律写进 gui/presentation.py**，不要再滚回本文件。
# ---------------------------------------------------------------------- #
from gui.driver_tab import DriverTab
from gui.presentation import (  # noqa: F401
    _ACTION_LABEL,
    _CONNECT_ERROR_CODES,
    _DASHBOARD_JOBS_FETCH_LIMIT,
    _DASHBOARD_RECENT_JOBS,
    _DEFAULT_FIRMWARE,
    _DEFAULT_INVENTORY,
    _DEFAULT_SETTINGS,
    _DEVICE_ACTION_COLUMN,
    _DEVICE_HEADERS,
    _DEVICE_HOST_COLUMN,
    _DEVICE_IP_COLUMN,
    _EDITABLE_ACTIONS,
    _EXEC_RIGHT_PANE_DEFAULT_RATIO,
    _EXEC_RIGHT_PANE_MAX_RATIO,
    _FAIL_REASON_NO_DEVICE,
    _FAIL_REASON_NO_HARDWARE,
    _FAIL_REASON_PARTIAL_TOOL,
    _FAIL_REASON_TOOL_MISSING,
    _FAIL_REASON_TYPE_MISMATCH,
    _FAIL_REASON_UNREACHABLE,
    _FLASH_DONE_PERCENT,
    _FORWARD_CHAIN,
    _FSM_STATE_LABEL,
    _JOB_STATUS_LABEL,
    _JOB_TONE_LABEL,
    _JOB_TONE_ORDER,
    _LOG_COMMAND_RULE,
    _LOG_GLOBAL,
    _LOG_STAMP_RE,
    _LOG_TAIL_LINES,
    _MANUAL_FINAL_LABELS,
    _MANUAL_FINAL_STATES,
    _NO_DEVICE_HINT,
    # 回滚功能已停用（2026-09-29）：_NO_ROLLBACK_LABEL 不再使用。
    # _NO_ROLLBACK_LABEL,
    _PENDING_PLAN,
    _POST_FLASH_STATES,
    _READONLY_ACTIONS,
    _REBOOT_ISSUED_STATES,
    _RISK_LABEL,
    # _ROLLBACK_PATH_LABEL,
    _STAGE_EVENT_LABEL,
    _STATE_LABEL,
    _TAB_DASHBOARD,
    _TAB_DEVICES,
    _TAB_DRIVER,
    _TAB_EXECUTION,
    _TAB_HOSTS,
    _TAB_JOBS,
    _TAB_LOG,
    _TAB_WIZARD,
    _VERSION_IN_NAME,
    _action_label,
    _cell_or_dash,
    _device_row_matches,
    _device_type_label,
    _error_code_label,
    _estimate_text,
    _exec_state_label,
    _format_kinds,
    _guess_version,
    _history_line_stamp,
    _job_status_label,
    _job_status_tone,
    _project_roots,
    _remote_verdict,
    _risk_label,
    # _rollback_path_label,
    _scan_failure_tooltip,
    _scan_failure_verdict,
    _tail_lines,
    _tooltip_follows_text,
    resolve_default_path,
)

#: 表格项里"看不见但要带走"的数据位：``device_id`` 不再占一列，
#: 可「保存计划」必须按 ``(host_id, device_id)`` 回写条目，只能挂在单元格上。
#: 用 UserRole 而不是隐藏列 —— 隐藏列会出现在"复制全部"的导出里，反而更乱。
#: **留在本文件**（不放 presentation.py）：它的取值依赖 Qt 枚举，而 presentation 是
#: 可以脱离 Qt 直接 import 的纯模块。
_ROLE_HOST_ID = Qt.ItemDataRole.UserRole
_ROLE_DEVICE_ID = Qt.ItemDataRole.UserRole + 1
#: 「命令与输出」列表项上的完整回显（命令 + 输出）。**必须另占一个 role**：
#: 早先它与 ``_ROLE_HOST_ID`` 同用 UserRole，后写的把先写的覆盖掉 —— 于是点一条命令，
#: 详情面板显示的是 ``srv001`` 而不是那条命令的输出（下方 ``_on_exec_command_selected``
#: 读同一个 role，正好读到主机 ID）。
_ROLE_COMMAND_DETAIL = Qt.ItemDataRole.UserRole + 2

#: 日志视图最多保留的行数（``QPlainTextEdit`` block 数）。现场一次执行可能上万行，
#: 不设上限文档会无限增长；只留最近的部分 —— 排障要看的"卡在哪一步"一定在尾部。
_LOG_VIEW_MAX_BLOCKS = 20000


class BuildMixin:
    if TYPE_CHECKING:
        # ---- 跨类属性（由 MainWindow / 兄弟 Mixin 在运行时装配）------------
        # 本 Mixin 单独分析时看不到这些属性，mypy 会逐条报 attr-defined。
        # 这里先把「存在」显式声明出来；类型统一用 Any，逐项收紧见
        # docs/类型欠账.md 的「第二阶段」。
        _action_button: Any
        _bucket_label: Any
        _button: Any
        _catalog: Any
        _clear_log: Any
        _copy_text: Any
        _export_log_view: Any
        _filter_devices: Any
        _goto_tab: Any
        _inventory_path: Any
        _log_history_job: Any
        _log_hit_jump: Any
        _manifest_of: Any
        _menu_action: Any
        _new_table: Any
        _on_cancel: Any
        _on_clear_job_history: Any
        _on_clear_products_and_reset: Any
        _on_component_picked: Any
        _on_dashboard_job_activated: Any
        _on_exec_command_selected: Any
        _on_execution_splitter_moved: Any
        _on_export_raw: Any
        _on_log_line_selected: Any
        _on_log_search_changed: Any
        _on_log_source_changed: Any
        _on_paths_edited: Any
        _on_plan: Any
        _on_products_changed: Any
        _on_report: Any
        _on_save_plan: Any
        _on_scan: Any
        _on_tab_changed: Any
        _on_upgrade: Any
        _open_doc: Any
        _open_firmware_dir: Any
        _open_job_dir: Any
        _open_log_dir: Any
        _open_report_dir: Any
        _open_workspace: Any
        _paint_execution_splitter_handles: Any
        _pick_firmware: Any
        _pick_inventory: Any
        _pick_settings: Any
        _rebalance_execution_splitter: Any
        _refresh_all: Any
        _refresh_dashboard: Any
        _refresh_device_page: Any
        _refresh_device_table: Any
        _refresh_distribute_label: Any
        _refresh_log_filter_options: Any
        _refresh_status_info: Any
        _refresh_workspace_label: Any
        _render_log_view: Any
        _restart_snapshot_timer: Any
        _scroll_log_to_bottom: Any
        _selected_component: Any
        _selected_versions: Any
        _selected_versions_cpld: Any
        _set_execution_column_widths: Any
        _set_status: Any
        _show_about: Any
        _show_all_jobs_dialog: Any
        _show_retention_info: Any
        _style_jobs_table: Any
        _table_all_text: Any
        _toggle_auto_refresh: Any
        _unplanned_reason: Any
        _version_plan: Any
        _wizard_capacity: Any
        _wizard_distribute: Any
        _wizard_doctor: Any
        _wizard_export_hosts: Any
        _wizard_export_template: Any
        _wizard_flash: Any
        _wizard_hosts: Any
        _wizard_import_excel: Any
        _wizard_log: Any
        _wizard_settings: Any
        _wizard_tool_library: Any
        _wizard_upload_firmware: Any
        _wizard_view_products: Any
        addAction: Any
        close: Any
        setCentralWidget: Any
        setStatusBar: Any
        statusBar: Any

    def _build_ui(self) -> None:
        """整窗布局：**只有页签 + 进度条**，没有顶部操作条（见类 docstring）。"""
        central = QWidget()
        self.setCentralWidget(central)
        root = QVBoxLayout(central)
        root.setContentsMargins(10, 10, 10, 10)
        root.setSpacing(8)

        self.tabs = QTabWidget()
        self.tabs.addTab(self._build_wizard_tab(), _TAB_WIZARD)
        self.tabs.addTab(self._build_dashboard(), _TAB_DASHBOARD)
        self.tabs.addTab(self._build_hosts_tab(), _TAB_HOSTS)
        self.tabs.addTab(self._build_devices_tab(), _TAB_DEVICES)
        self.tabs.addTab(self._build_jobs_tab(), _TAB_JOBS)
        self.tabs.addTab(self._build_execution_tab(), _TAB_EXECUTION)
        self.tabs.addTab(DriverTab(self), _TAB_DRIVER)
        self.tabs.addTab(self._build_log_tab(), _TAB_LOG)
        # 切到「任务执行」页时补一次分栏重算：建界面那一刻该页是隐藏的，
        # splitter 拿不到真实宽度，:meth:`_rebalance_execution_splitter` 会早期 return；
        # 而**切页签不会触发窗口 resizeEvent**，于是默认比例永远算不出来（右栏卡在窄宽）。
        # 用 singleShot(0) 推迟到本轮布局算完（tab 已可见、宽度真实）再重算。
        self.tabs.currentChanged.connect(self._on_tab_changed)
        root.addWidget(self.tabs, 1)

        root.addWidget(self._build_progress_bar())

        self._build_actions()
        self.setStatusBar(QStatusBar())
        self._build_status_bar()
        self._set_status("就绪")

    def _build_actions(self) -> None:
        """快捷键动作（V1.5：**整条菜单栏撤掉了**，动作直接挂在窗口上）。

        **为什么不要菜单栏**：界面上的按钮已经按「第 1 步 → 第 3 步」排好，
        菜单里再列一遍同样的 20 个动作，只给小白多一层"我到底该看哪里"的困惑
        （文件 / 工具 / 视图 / 帮助这四个词也没告诉他下一步刷什么）。
        快捷键则相反 —— 熟练用户离不开，所以动作照建，只是 ``addAction`` 到
        窗口上：**不可见，但 Ctrl+1..7 切页签、Ctrl+R 刷新这些照旧生效**。

        文档入口不靠菜单（见升级配置页右上角的「快速上手」按钮），
        「关于」保留 F1。
        """
        actions = [
            self._menu_action(
                "刷新列表", self._refresh_all, "Ctrl+R", "重新读清单 / 统计 / 历史 Job"
            ),
            self._menu_action(
                "打开工作区目录", self._open_workspace, "", "logs / reports / backup 都在这里"
            ),
            self._menu_action(
                "体检", self._wizard_doctor, "Ctrl+D", "仓库索引 / 镜像哈希 / 清单 / 环境"
            ),
            self._menu_action(
                "参数设置…", self._wizard_settings, "Ctrl+,", "并发 / 超时 / 保留策略"
            ),
            self._menu_action(
                "上传固件", self._wizard_upload_firmware, "Ctrl+I", "随时可用，不依赖前面的步骤"
            ),
            self._menu_action(
                "固件及工具传送",
                self._wizard_distribute,
                "Ctrl+T",
                "把选中产品对应的镜像与工具送到目标机的默认目录",
            ),
            self._menu_action(
                "上传升级工具",
                self._wizard_tool_library,
                "Ctrl+U",
                "上传/删除 storcli64 等厂商 CLI",
            ),
            self._menu_action(
                "批量能力预检", self._wizard_capacity, "Ctrl+K", "这批机器能不能一次刷完"
            ),
            self._menu_action("编辑主机清单…", self._wizard_hosts, "Ctrl+E"),
            self._menu_action("查看产品型号与固件", self._wizard_view_products, "Ctrl+L"),
            self._menu_action("关于 FirmwareManager", self._show_about, "F1"),
            self._menu_action("退出", self.close, "Ctrl+Q"),
        ]
        for name, key in (
            (_TAB_WIZARD, "Ctrl+1"),
            (_TAB_DASHBOARD, "Ctrl+2"),
            (_TAB_HOSTS, "Ctrl+3"),
            (_TAB_DEVICES, "Ctrl+4"),
            (_TAB_JOBS, "Ctrl+5"),
            (_TAB_EXECUTION, "Ctrl+6"),
            (_TAB_DRIVER, "Ctrl+8"),
            (_TAB_LOG, "Ctrl+7"),
        ):
            actions.append(
                self._menu_action(
                    f"{name}页签", lambda _checked=False, n=name: self._goto_tab(n), key
                )
            )
        for action in actions:
            # 挂到窗口上：不出现在任何菜单栏里，但快捷键仍然有效。
            self.addAction(action)
        self._shortcut_actions = tuple(actions)

    def _build_status_bar(self) -> None:
        """状态栏右侧常驻信息：版本 / 工作区 / 解释器。

        这三样是现场排障时最常被问到的（"你装的哪个版本""工作区在哪""用的哪个 Python"），
        常驻显示比藏在日志里强 —— 截图就能说清楚。
        """
        self.status_info = QLabel("")
        set_role(self.status_info, "caption")
        self.statusBar().addPermanentWidget(self.status_info)
        self._refresh_status_info()

    def _build_progress_bar(self) -> QWidget:
        box = QWidget()
        layout = QHBoxLayout(box)
        layout.setContentsMargins(0, 0, 0, 0)
        self.progress_label = QLabel("未开始")
        self.progress_label.setMinimumWidth(420)
        self.progress = QProgressBar()
        self.progress.setRange(0, 1)
        self.progress.setValue(0)
        layout.addWidget(self.progress_label)
        layout.addWidget(self.progress, 1)
        return box

    def _build_wizard_tab(self) -> QWidget:
        """升级配置页（V1.1 起是**默认页签**，也是全工具的主入口）。

        **为什么把动作按钮都收进这一页**：§22 的五个仪表盘页是"给会用的人看的"，
        而日常真正高频的五件事（改清单 / 加厂商 / 换固件 / 改参数 / 刷机器）
        原先一半在顶部操作条、一半在这一页，同一件事有两个入口且编号还打架
        （顶部是"①扫描 ②计划 ③执行"，这里是"①编辑清单 … ⑤参数设置"）。
        现在统一成三步分组，编号只有一套。

        **V1.2 的交互主线**：现场通常只升少数几种卡，于是把"选产品型号"提升为主线 ——
        第 2 步选产品（可多选）与固件版本，第 3 步的扫描 / 计划 / 执行**都只处理
        选中的产品**，不再让工具按版本高低自行决定刷谁（V1.5 起扫描例外：
        不指定型号＝搜全部设备类型）。
        """
        page = QWidget()
        page.setObjectName("Page")
        layout = QVBoxLayout(page)
        layout.setSpacing(10)

        head = QHBoxLayout()
        self.ready_label = QLabel("正在检查工作区 …")
        self.ready_label.setWordWrap(True)
        set_role(self.ready_label, "title")
        head.addWidget(self.ready_label, 1)
        doctor = self._button("体检", self._wizard_doctor)
        doctor.setToolTip("检查固件仓库索引、镜像哈希、主机清单与运行环境是否可用")
        head.addWidget(doctor)
        # 菜单栏撤掉之后，文档得有个落脚点：打开的是 **HTML 版**（现场机器不一定装了
        # Markdown 阅读器，``.md`` 双击常被丢进记事本；HTML 用浏览器就能看、还能打印成 PDF）。
        # 《快速上手》在界面上只打开 GUI 那份（``docs/_build_quickstart.py`` 生成），CLI 那份不随包。
        guide = self._button("快速上手", lambda: self._open_doc("快速上手_GUI.html"))
        guide.setToolTip("打开《快速上手 · GUI 界面操作》（HTML，浏览器直接看，可打印成 PDF）。")
        head.addWidget(guide)
        # 《GUI 用户手册》原先只能靠提示语里写死的相对路径自己去翻 —— 那条路径在交付包里相对的是
        # `_app/`，现场照提示找不到；现在有自己的按钮，定位同样走 `_open_doc` → `_doc_candidates`。
        manual = self._button("用户手册", lambda: self._open_doc("docs/GUI用户手册.html"))
        manual.setToolTip("打开《GUI 用户手册》（HTML，浏览器直接看，可打印成 PDF）。逐个页签 / 对话框 / 参数的完整说明。")
        head.addWidget(manual)
        layout.addLayout(head)

        # V1.5：**三个路径全自动识别，界面上不再给"改路径"的入口**。
        # resolve_default_path() 按"当前目录 → 工具所在目录"找第一个真实存在的
        # config/ inventory/ firmware/，整包拷到哪台机器就跟到哪儿；
        # 给一个"工作路径"开关只会让人怀疑"我是不是该先填什么"。
        # 但"我现在用的是哪套工作区"必须看得见 —— 否则排障时说不清。
        self.paths_group = self._build_paths_group()
        # 三个路径框仍作为**值容器**存在（代码里都从它们取值），只是永远不显示。
        self.paths_group.setVisible(False)
        layout.addWidget(self.paths_group)

        # 只读那行要等三个路径框建好才有值可读（它们才是真相源）。
        self.workspace_label = QLabel("")
        set_role(self.workspace_label, "caption")
        self.workspace_label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(self.workspace_label)
        self._refresh_workspace_label()

        layout.addWidget(self._build_step_hosts())
        # 第 2 步拿 stretch=1：本页**只有产品表会随选择变长**，窗口多出来的高度
        # 全给它（见 ``_build_step_firmware`` 里表格的 Expanding + stretch）。
        # 页尾不再 ``addStretch(1)`` —— 那笔留白正是第 3 步下面那块空框。
        layout.addWidget(self._build_step_firmware(), 1)
        layout.addWidget(self._build_step_flash())

        # V1.9（2026-10-26）：**本页不再单独留一块「向导输出」文本框**。
        # 结果只保留一个出口（「日志」页），理由有两条：
        # ① 同一份文本在两个面上各写一遍，两个面的过滤口径却不同（向导框不过滤、
        #    日志页按主机 / 内容过滤），用户看到的"同一件事"迟早不一样；
        # ② 那块框在长任务里会持续变长，把第 3 步的四步主线挤成两行。
        # 这里也**不放"查看日志"按钮 / 提示**：页签本身就是入口（Ctrl+7），
        # 结论由 ``_wizard_log`` 写进日志并把首行回执到状态栏。
        # 页尾不 addStretch：多出来的高度由第 2 步的产品表吃掉（见上）。
        return page

    def _build_paths_group(self) -> CollapsibleGroup:
        """三个路径框 —— **V1.5 起界面上永远不显示**，只作为值容器存在。

        代码里到处在读 ``self.firmware_edit.text()`` / ``self.inventory_edit.text()``，
        所以这三个框还得建；但它们不再出现在界面上：默认值是**跟着工具自己的位置
        算出来的**（:func:`resolve_default_path`），不管装在哪台机器、哪个目录，第一次
        启动就能找到自带的 ``config/`` ``inventory/`` ``firmware/`` —— "换机器"本身
        **不需要**改路径。给人一个"改路径"的入口只会让人怀疑"我是不是该先填点什么"。

        主机清单尤其刻意做成"不用选"：它的**内容**靠「编辑主机清单」/「上传 Excel」
        改，路径本身是稳定的（它是 SQLite 主键与 backup/logs 的目录键，§7 R46）。
        """
        group = CollapsibleGroup("工作路径（已自动识别，不显示）", expanded=False)
        grid = QGridLayout()
        grid.setContentsMargins(8, 6, 8, 6)
        grid.setHorizontalSpacing(8)

        self.settings_edit = QLineEdit(str(resolve_default_path(_DEFAULT_SETTINGS)))
        self.inventory_edit = QLineEdit(str(resolve_default_path(_DEFAULT_INVENTORY)))
        self.firmware_edit = QLineEdit(str(resolve_default_path(_DEFAULT_FIRMWARE)))
        for edit in (self.settings_edit, self.inventory_edit, self.firmware_edit):
            edit.setMinimumWidth(420)
            edit.setClearButtonEnabled(True)
            # 路径必然比输入框长 —— 悬浮显示完整路径（需求 8）。
            _tooltip_follows_text(edit)
            edit.editingFinished.connect(self._on_paths_edited)

        grid.addWidget(QLabel("配置文件："), 0, 0)
        grid.addWidget(self.settings_edit, 0, 1)
        grid.addWidget(self._button("更改…", self._pick_settings), 0, 2)

        grid.addWidget(QLabel("主机清单："), 1, 0)
        grid.addWidget(self.inventory_edit, 1, 1)
        grid.addWidget(self._button("编辑主机清单", self._wizard_hosts), 1, 2)
        grid.addWidget(self._button("上传 Excel", self._wizard_import_excel), 1, 3)
        grid.addWidget(self._button("更改…", self._pick_inventory), 1, 4)
        grid.setColumnStretch(1, 1)

        grid.addWidget(QLabel("固件仓库："), 2, 0)
        grid.addWidget(self.firmware_edit, 2, 1)
        grid.addWidget(self._button("更改…", self._pick_firmware), 2, 2)

        grid.addWidget(
            hint_label(
                "什么时候才需要改这里：\n"
                "　① 工作区（config / inventory / firmware）被拷到了别处，工具找不到它们；\n"
                "　② 一台主控上要轮流用几套工作区（多套清单、多个固件仓库）；\n"
                "　③ 固件仓库放在别的盘或网络共享上。\n"
                "除此之外都不用动 —— 换机器时这三个路径会跟着工具自己的位置自动对上。\n"
                "主机清单的路径是稳定的（它同时是数据库主键与 backup/logs 的目录键，§7 R46），"
                "日常要改的是里面的机器 —— 用「编辑主机清单」或「上传主机清单(Excel)」。"
            ),
            3,
            0,
            1,
            5,
        )

        group.body_layout(grid)
        #: 供测试/后续调用方拿到的句柄（布局断言不该靠 ``findChildren`` 猜层级）。
        self.paths_group = group
        self.paths_body = group.body
        return group

    def _build_step_hosts(self) -> QGroupBox:
        """第 1 步：主机清单 + 参数（要升级哪些机器、按什么参数刷）。

        「参数设置」从第 2 步挪到这里（V1.2）：它调的是并发 / 超时 / 保留策略 ——
        全都属于"**这批机器怎么刷**"，与"刷成什么固件"无关。放在第 2 步会让用户
        以为改并发要先选固件。
        """
        group = QGroupBox("第 1 步 · 准备主机清单与参数（要升级哪些机器）")
        set_role(group, "step")
        outer = QVBoxLayout(group)

        row = QHBoxLayout()
        for text, slot, tip in (
            ("编辑主机清单", self._wizard_hosts, "在表格里增/改/删测试机；保存前校验并备份"),
            (
                "上传主机清单(Excel)",
                self._wizard_import_excel,
                "选 .xlsx / .csv 批量导入；整批校验，一行有问题就一行都不写",
            ),
            ("下载清单模板", self._wizard_export_template, "下载带说明的 Excel 模板，填好再上传"),
            (
                "导出当前清单",
                self._wizard_export_hosts,
                "导出成 Excel/CSV 改完再传回来（密码列永远为空）",
            ),
            (
                "参数设置",
                self._wizard_settings,
                "点选式改 settings.yaml：并发台数、超时、保留策略等；只写改动项、保留全部注释",
            ),
        ):
            row.addWidget(self._button(text, slot, tip, height=38))
        row.addStretch(1)
        outer.addLayout(row)
        outer.addWidget(
            hint_label(
                "主机清单决定“刷哪些机器”（清单里 enabled=否 的不参与）；"
                "「参数设置」决定“怎么刷”（并发台数、超时、日志保留），改完立即生效。"
            )
        )
        return group

    def _build_step_firmware(self) -> QGroupBox:
        """第 2 步：产品型号 + 固件（要刷成什么）。

        **不再可折叠**（V2.0）：折叠的唯一好处是"先不看这一段"，但第 2 步是本页唯一
        随选择增长的表格，收起后多出来的高度只能变成一片空白。现在整组常显，且把
        本页剩余高度**全部分给产品表**（见 ``_build_wizard_tab`` 的 stretch）。

        **V1.5：不选型不再拦住扫描** —— 可以直接去第 3 步扫描，工具会搜全部设备类型；
        只有生成计划 / 执行升级时才必须点名型号。

        **V1.2 起这里不再让人手敲厂商 / 型号**：型号来自「产品型号配置表」
        （``config/products.yaml``），上传的固件自动落到表里写好的目录，
        版本下拉列出该目录下**已入库**的版本。

        **查看 ≠ 编辑**（需求 3）：主路径上只保留**只读**的「查看产品型号与固件」
        （含「检查固件仓库」）。改仓库结构 / 开发者工具的入口**界面上不显示**
        （V1.5 需求：隐藏高级）——现场刷机的人不需要它们，误点却会改坏仓库。
        """
        group = QGroupBox("第 2 步 · 选择产品与固件（要刷成什么版本）")
        set_role(group, "step")
        outer = QVBoxLayout(group)
        outer.setSpacing(8)

        row = QHBoxLayout()
        # 「升级组件」放在最前：它决定后面两列的**语义** —— 同一型号的固件包与
        # CPLD 包是两份不同的包（不同版本目录、不同 manifest），组件选错就是
        # "选了 CPLD 却刷了固件"，本仓最不可接受的静默失败（2026-10-15）。
        from PySide6.QtWidgets import QComboBox

        from firmware_manager.constants import COMPONENT_LABELS, PAIR_SELECTION, Component

        row.addWidget(QLabel("升级组件："))
        self.component_combo = QComboBox()
        # 第三项是**同升**（2026-10-16）：一份计划里先刷 CPLD、再刷固件，最后掉电
        # 冷启动一次激活。它不是 Component 的成员（是"刷哪几个"的范围），见
        # constants.components_of_selection。
        for _value, _label in (
            (Component.FIRMWARE.value, COMPONENT_LABELS[Component.FIRMWARE]),
            (Component.CPLD.value, COMPONENT_LABELS[Component.CPLD]),
            (
                PAIR_SELECTION,
                f"{COMPONENT_LABELS[Component.CPLD]} + {COMPONENT_LABELS[Component.FIRMWARE]}"
                "（同升）",
            ),
        ):
            self.component_combo.addItem(_label, _value)
        self.component_combo.setToolTip(
            "本次要刷的**组件**。\n\n"
            "固件：卡的主体固件（FW Package Version），最常刷的那个。\n"
            "CPLD：卡上的 CPLD 逻辑（CPLD Version），与固件主体是两份独立镜像、"
            "两个独立版本号，必须分别刷新。\n"
            "CPLD + 固件（同升）：先刷 CPLD、再刷固件，中间**不复位**，最后掉电冷启动"
            "一次激活（顺序固定，不能调）。\n\n"
            "切换组件会**作废上一轮生成的计划** —— 条目上盖的是旧组件，必须重新点"
            "「生成计划」；表格里不适用的版本列会灰显并写明原因。"
        )
        self.component_combo.currentIndexChanged.connect(self._on_component_picked)
        row.addWidget(self.component_combo)
        row.addSpacing(16)
        row.addWidget(QLabel("产品型号："))
        self.products_combo = MultiSelectComboBox(
            placeholder="点这里选产品型号（可多选，下拉顶部可输入关键字搜索）"
        )
        self.products_combo.setMinimumWidth(460)
        self.products_combo.selection_changed.connect(self._on_products_changed)
        row.addWidget(self.products_combo, 1)
        row.addWidget(
            self._button("全选", self.products_combo.check_all, "选中配置表里的全部产品型号")
        )
        row.addWidget(
            self._button(
                "清空",
                self._on_clear_products_and_reset,
                "取消所有已选产品，并重置本轮会话（清掉计划与设备表）、删除持久设备台账：\n"
                "设备台账只增不删，主机上次可达、这次已拔卡或失联时旧行会残留并被"
                "生成计划当作当前设备读出。清空后需重新扫描才会再有设备数据。",
            )
        )
        row.addWidget(
            self._button(
                "查看产品型号与固件",
                self._wizard_view_products,
                "只读查看：配置表里的产品型号、它们在仓库里的固件目录、已入库的版本；"
                "也能一键把固件仓库里的新内容同步进来",
            )
        )
        outer.addLayout(row)

        # 「生效方式」紧跟「机器是否重启」：两列回答的是同一次决策的两个面 ——
        # 前者是**固件声明的**（刷完要不要重启才生效），后者是**操作员选的**。
        # 声明为「断电冷启动」时，选「是」只做到普通重启，不足以激活（2026-10-13）。
        # 版本列**每组件一列**（2026-10-16 同升）：固件与 CPLD 是两份独立的包、两个
        # 独立版本号，同升时两列都要选。列序固定 7 列（不随组件增删）—— 不适用的列
        # 灰显 + 占位符，而不是消失：消失的列会让人以为"这里本来就不能选"。
        self.firmware_table = self._new_table(
            (
                "产品型号",
                "固件目录",
                "目标版本",
                "CPLD 目标版本",
                "机器是否重启",
                "生效方式",
                "状态",
            ),
            sortable=False,
        )
        # 高度**吃掉本组剩余空间**：这是本页唯一随选择变长的控件，窗口多出来的
        # 高度全给它（不再设上限），否则选完产品后第 3 步下面会留一大块空白。
        # 下限只保底几行可选，窗口变矮时表先被压到这里，不至于把按钮行挤没。
        self.firmware_table.setMinimumHeight(180)
        self.firmware_table.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding
        )
        # 逐列定宽：默认的"全部 Interactive + 末列拉伸"会让状态列吃掉整行宽度，
        # 前面几列被压到只剩 "broadcom 9…"，用户根本看不出选的是哪张卡。
        fw_header = self.firmware_table.horizontalHeader()
        fw_header.setStretchLastSection(False)
        for column in range(self.firmware_table.columnCount()):
            fw_header.setSectionResizeMode(column, QHeaderView.ResizeMode.ResizeToContents)
        # 产品型号 / 固件目录两列吃满剩余宽度（它们最长，也最需要看清）
        fw_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        fw_header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        # stretch=1：本组内多出来的高度全部给表格（其余行按 sizeHint 走）。
        outer.addWidget(self.firmware_table, 1)

        foot = QHBoxLayout()
        upload = self._button(
            "上传固件",
            self._wizard_upload_firmware,
            "随时可用，不依赖前面任何步骤：先弹「导入固件镜像」对话框 → 挑产品型号"
            "（可现选）+ 选「升级组件」（固件 / CPLD）→ 再点「选择文件…」选 .bin → "
            "自动带出厂商/型号/目录/工具等参数 → 自动建目录归类 → 写 manifest → "
            "算 sha256 → 刷新索引。同名文件会被覆盖（即“重新上传同一版本”）",
            height=38,
        )
        set_variant(upload, "primary")
        foot.addWidget(upload)
        foot.addWidget(
            self._button(
                "上传升级工具",
                self._wizard_tool_library,
                "把 storcli64 / ps3cli 等厂商 CLI 上传到主控的工具库"
                "（<固件仓库>/tools/）。\n"
                "上传一次即可：「固件及工具传送」会把它送到目标机，扫描/升级时 Adapter 也会"
                "自动优先用目标机上这份工具 —— 目标机自己没装厂商 CLI 也能扫出设备。\n"
                "也可以在「上传固件」里点「导入工具…」，那样会顺手把工具与该产品型号关联起来。",
            )
        )
        foot.addWidget(
            self._button(
                "打开固件目录", self._open_firmware_dir, "在文件管理器里打开选中产品的固件目录"
            )
        )
        foot.addStretch(1)
        self.firmware_summary = QLabel("尚未选择产品型号")
        set_role(self.firmware_summary, "caption")
        foot.addWidget(self.firmware_summary)
        outer.addLayout(foot)

        outer.addWidget(
            hint_label(
                "选好产品型号后，下面「目标版本」列出该产品目录下已入库的版本（上传固件后立即出现）。\n"
                "**不选产品型号也能扫描** —— 那就是搜全部设备类型（想先看看机器上有哪些卡时用）；"
                "生成计划 / 执行升级仍然要点名型号，因为计划必须写明刷成哪一版。"
            )
        )
        #: 供测试与标题摘要（:meth:`_refresh_step2_title`）使用的句柄。
        self.firmware_group = group
        return group

    def _build_step_flash(self) -> QGroupBox:
        """第 3 步：扫描 → 计划 → 传送 → 执行（四步主线）。

        **四步的顺序是有因果的，不是排版偏好**：``② 生成计划`` 才知道"要刷成哪一版"，
        而 ``③ 固件及工具传送`` 送的就是那些版本的镜像与对应的厂商 CLI —— 计划没出
        就没有可送的东西；``④ 执行升级`` 又依赖 ③ 已经把工具铺到目标机（目标机默认
        没装 storcli64 / ps3cli，工具不到位时执行会逐台报 ``TOOL_MISSING``）。
        因此传送**不是**可以随便点的独立按钮，而是夹在计划与执行之间的一步。

        「一键升级」按同一条主线跑完：扫描 → 计划 → **自动传送** → 能力预检 →
        二次确认 → 执行。传送失败**不静默跳过**：它会明确说出来并停下来，
        因为"没有工具"会让后面的执行整批失败，那时已经晚了。
        """
        group = QGroupBox("第 3 步 · 扫描 → 计划 → 传送 → 执行")
        set_role(group, "step")
        outer = QVBoxLayout(group)

        row = QHBoxLayout()
        self.one_click_button = self._action_button(
            "flash",
            "★ 一键升级（① 扫描 → ② 计划 → ③ 传送 → ④ 执行）",
            self._wizard_flash,
            "一键跑完四步：\n"
            "  ① 扫描设备（按选中型号；未选＝全类型搜索）\n"
            "  ② 生成计划（自动落盘到 workspace）\n"
            "  ③ 固件及工具传送（把镜像与厂商 CLI 铺到目标机）\n"
            "  ④ 执行升级（能力预检 → 二次确认 → 真刷）\n"
            "传送失败会停下来告诉原因 —— 目标机没有厂商 CLI 时，"
            "第 ④ 步会整批报 TOOL_MISSING。",
            height=42,
        )
        set_variant(self.one_click_button, "primary")
        row.addWidget(self.one_click_button)
        row.addSpacing(12)
        self.scan_button = self._action_button(
            "scan",
            "① 扫描设备",
            self._on_scan,
            "SSH 连上每台纳管主机，发现并入库设备。\n"
            "第 2 步选了产品型号就只找这几款；没选＝搜全部设备类型",
            height=42,
        )
        self.plan_button = self._action_button(
            "plan",
            "② 生成计划",
            self._on_plan,
            "按选中产品与固件版本生成计划文件（执行的唯一依据）",
            height=42,
        )
        self.distribute_button = self._action_button(
            "distribute",
            "③ 固件及工具传送",
            self._wizard_distribute,
            "把**计划里那些目标版本**的固件镜像与对应厂商工具"
            "（storcli64 / arcconf / ps3cli…）送到目标机的默认目录。\n"
            "工具来自主控的工具库（<固件仓库>/tools/）；没有就点第 2 步的"
            "「上传升级工具」上传，或在「导入固件镜像」里点「导入工具…」。\n"
            "⚠ 传送只发生文件拷贝，设备一个字节都不会被写 —— 它也不代表设备可以刷。\n"
            "⚠ 反过来说：只有**走过这一步**，目标机上跑的才是主控这一份；没铺过工具的"
            "机器上，执行的仍是它自带的同名命令。\n"
            "为什么排在计划之后：送什么由计划决定；为什么排在执行之前：目标机没装"
            "厂商 CLI 的话，执行期会逐台报 TOOL_MISSING。",
            height=42,
        )
        self.upgrade_button = self._action_button(
            "upgrade",
            "④ 执行升级",
            self._on_upgrade,
            "按计划刷写；会先跑能力预检与二次确认",
            height=42,
        )
        set_variant(self.upgrade_button, "primary")
        self.upgrade_button.setEnabled(False)
        row.addWidget(self.scan_button)
        row.addWidget(self.plan_button)
        row.addWidget(self.distribute_button)
        row.addWidget(self.upgrade_button)
        row.addStretch(1)
        self.cancel_button = self._action_button(
            "cancel",
            "取消执行",
            self._on_cancel,
            "只在**设备之间**生效；进行中的刷写永不打断（§13.1）",
            height=42,
        )
        set_variant(self.cancel_button, "danger")
        self.cancel_button.setEnabled(False)
        row.addWidget(self.cancel_button)
        outer.addLayout(row)

        # 第二行 = 铺料位置说明。传送按钮已经上移到主线①~④里，
        # 这里只留"传到哪儿"。
        # ⚠️「批量能力预检」按钮**不在这里** —— 它已挪进「参数设置」对话框，
        # 紧跟在「同时刷几台机器」那一格后面（它给出的正是那一格该填多少）。
        # 快捷键 Ctrl+K 仍然可用（见 ``_build_actions``）。
        mid = QHBoxLayout()
        self.distribute_dir_label = QLabel("")
        set_role(self.distribute_dir_label, "caption")
        mid.addWidget(self.distribute_dir_label)
        mid.addSpacing(12)
        mid.addStretch(1)
        # 回滚功能已停用（2026-09-29）：不再提供「人工回滚」按钮。
        # self.rollback_button = self._action_button(
        #     "rollback", "人工回滚…", self._on_rollback, "回滚是高危动作，V1.0 由命令行完成（§21）"
        # )
        # set_variant(self.rollback_button, "danger")
        # self.rollback_button.setEnabled(False)
        # mid.addWidget(self.rollback_button)
        outer.addLayout(mid)
        self._refresh_distribute_label()

        self.estimate_label = QLabel("预估：选好产品型号并扫描后给出")
        set_role(self.estimate_label, "caption")
        outer.addWidget(self.estimate_label)

        outer.addWidget(
            hint_label(
                "主线四步：① 扫描设备 → ② 生成计划 → ③ 固件及工具传送 → ④ 执行升级。"
                "顺序不可颠倒 —— 送什么由计划（目标版本）决定；"
                "不先传送，目标机没有厂商 CLI，④ 会逐台报 TOOL_MISSING。\n"
                "「★ 一键升级」按同一条主线自动跑完这四步（传送失败会停下来说明原因）。"
                "计划生成后可在「设备」页把不升的卡改成 SKIP 再执行；"
                "取消只在设备之间生效，进行中的刷写不会被打断。\n"
                "工具从主控的工具库里取：第 2 步「上传升级工具」上传，"
                "或在「导入固件镜像」里点「导入工具…」并自动关联到该产品型号。"
            )
        )
        return group

    def _build_dashboard(self) -> QWidget:
        page = QWidget()
        page.setObjectName("Page")
        layout = QVBoxLayout(page)
        layout.setSpacing(10)

        bar = QHBoxLayout()
        title = QLabel("汇总统计（数据来自 SQLite 与进度快照）")
        set_role(title, "title")
        bar.addWidget(title)
        bar.addStretch(1)
        bar.addWidget(self._button("刷新统计", self._refresh_dashboard))
        layout.addLayout(bar)

        # 四张指标卡：数字比"读一段文本找主机数"快得多。
        # 每张卡是"灰色小标题 + 加粗大数字"，只有数字没有标题的卡片等于没信息。
        strip = QHBoxLayout()
        strip.setSpacing(10)
        self.stat_labels: dict[str, QLabel] = {}
        self.stat_cards: dict[str, StatCard] = {}
        for key, title_text in (
            ("hosts", "主机（启用 / 总数）"),
            ("devices", "设备"),
            ("jobs", "Job"),
            ("manual", "待人工处置"),
        ):
            card = StatCard(title_text)
            self.stat_cards[key] = card
            self.stat_labels[key] = card.value
            strip.addWidget(card, 1)
        # 「待人工处置」的口径必须写在卡片上：数字来自**库里的终态/错误码**，
        # 不是界面上那张清单的行数（旧口径恒为 0，现场以为漏统计）。
        manual_card = self.stat_cards.get("manual")
        if manual_card is not None:
            manual_card.setToolTip(
                "统计范围：最近一个 Job（或当前 Job）里，\n"
                "· 终态为 设备丢失 / 主机不可达 / 失败，或\n"
                "· 错误码为 配置漂移 / 设备丢失 / 主机不可达 等\n"
                "的设备数。与报告、进度快照用的是同一个判定函数；\n"
                "明细见「升级 Job」页的『待人工处置清单』。"
            )
        layout.addLayout(strip)

        self.dashboard_text = QTextEdit()
        self.dashboard_text.setReadOnly(True)
        self.dashboard_text.setFont(_monospace_font(10))
        self.dashboard_text.setPlainText("（正在读取统计 …）")
        # 文本区只留"总数 + 待人工处置明细"：Job 历史挪到下方表格 ——
        # 旧实现把最多 200 条 Job 全文本倾泻在这里，滚不完、不能点、没颜色。
        self.dashboard_text.setMaximumHeight(180)
        layout.addWidget(self.dashboard_text)

        # ---- 最近 Job 表（取代旧的全量文本倾泻，2026-10-03）---- #
        jobs_bar = QHBoxLayout()
        jobs_title = QLabel("最近 Job")
        set_role(jobs_title, "title")
        jobs_bar.addWidget(jobs_title)
        # 聚合行："共 65 条：成功 23 · 失败 38 · …"——数行数不如看聚合快。
        self.dashboard_jobs_summary = QLabel("")
        set_role(self.dashboard_jobs_summary, "caption")
        jobs_bar.addWidget(self.dashboard_jobs_summary)
        jobs_bar.addStretch(1)
        jobs_bar.addWidget(
            self._button(
                "查看全部",
                self._show_all_jobs_dialog,
                "打开完整 Job 列表（可按状态过滤）；双击任意一行跳到「日志」页回看该 Job",
            )
        )
        jobs_bar.addWidget(
            self._button(
                "清空 Job 历史",
                self._on_clear_job_history,
                "删除库里全部 Job 记录，并连带删掉每个 Job 的 logs/ 与 reports/ 产物目录（不可恢复）；\n"
                "正在执行时不可清。不碰主机清单 / 设备台账 / 固件仓库。",
            )
        )
        layout.addLayout(jobs_bar)

        self.dashboard_jobs_table = self._new_table(
            ("Job", "状态", "创建时间", "主机数"),
            sortable=False,  # 行序 = 新→旧是"最近"口径的权威排序，不让表头打乱
        )
        # Job ID 本身就有 30+ 字符，是唯一需要看清的主角列；列宽分配走
        # :meth:`_style_jobs_table`（与「查看全部」对话框同源，避免两边漂开）。
        self._style_jobs_table(self.dashboard_jobs_table)
        self.dashboard_jobs_table.cellDoubleClicked.connect(self._on_dashboard_job_activated)
        self.dashboard_jobs_table.setToolTip("双击任意一行：跳到「日志」页回看该 Job")
        layout.addWidget(self.dashboard_jobs_table, 1)

        # "还有多少更早的被折叠了"必须说出来，否则用户会以为列表只有这些。
        self.dashboard_jobs_more = QLabel("")
        set_role(self.dashboard_jobs_more, "caption")
        layout.addWidget(self.dashboard_jobs_more)
        return page

    def _build_hosts_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)

        bar = QHBoxLayout()
        hint = QLabel("两列分开看：「SSH 状态」= 连没连上，「发现结果」= 连上后认出了什么")
        hint.setToolTip(
            "扫描后显示每台纳管主机的发现结果。\n"
            "「SSH 状态」只回答连没连上，「发现结果」回答连上之后认出了什么 ——\n"
            "两列分开看，才知道该去修网络还是该先传送厂商工具"
        )
        bar.addWidget(hint)
        bar.addStretch(1)
        bar.addWidget(self._button("编辑主机清单", self._wizard_hosts, "改清单后重新扫描即可生效"))
        bar.addWidget(
            self._action_button("scan", "① 扫描设备", self._on_scan, "SSH 发现并入库设备")
        )
        layout.addLayout(bar)

        self.hosts_table = self._new_table(
            (
                "主机",
                "地址",
                "纳管",
                "设备数",
                "识别到的设备类型",
                "最近扫描",
                "SSH 状态",
                "发现结果",
            )
        )
        # 逐列定宽：默认的"全部 Interactive + 末列拉伸"会把「识别到的设备类型」
        # 压成 "识别到的设备类…"，而它恰恰是用户最想看的一列。
        # 最后一列（发现结果）留给拉伸 —— 那句话本来就最长。
        hosts_header = self.hosts_table.horizontalHeader()
        hosts_header.setStretchLastSection(False)
        for column, width in enumerate((150, 140, 60, 70, 150, 150, 90)):
            self.hosts_table.setColumnWidth(column, width)
        hosts_header.setSectionResizeMode(7, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(self.hosts_table, 1)
        return page

    def _build_devices_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("仅显示计划内设备"))
        self.devices_only_planned = QCheckBox()
        self.devices_only_planned.setChecked(True)
        self.devices_only_planned.stateChanged.connect(self._refresh_device_table)
        bar.addWidget(self.devices_only_planned)
        bar.addSpacing(12)
        # 「显示未登记设备」：注释掉或停用 ``products.yaml`` 里某型号，**扫描并不会因此不去探它**
        # （发现层看硬件与 Adapter，不读配置表），于是设备表长期留着几行
        # "目标版本永远是 —"的条目。默认把它们藏起来，表里只剩"这张表管得着的卡"；
        # 排障时勾一下就全回来（BDF / 当前版本 / 导出原始输出都不丢）。
        # 它只改显示：生成计划、能力预检、补铺工具都不看这个勾选（见 ``_hide_unregistered``）。
        bar.addWidget(QLabel("显示未登记设备"))
        self.devices_show_unregistered = QCheckBox()
        self.devices_show_unregistered.setChecked(False)
        self.devices_show_unregistered.setToolTip(
            "「未登记」= 这张卡在 config/products.yaml 里对不到一个可升级的产品行。\n"
            "这类卡扫描照样扫得到（发现看硬件，不看配置表），但永远匹配不到固件。\n"
            "默认不显示；勾上即全部列出，可看它们的 BDF / 当前版本。\n"
            "（「主机」页的「设备数」与生成计划、能力预检均不受这里影响。）"
        )
        self.devices_show_unregistered.stateChanged.connect(self._refresh_device_page)
        bar.addWidget(self.devices_show_unregistered)
        bar.addSpacing(12)
        # 过滤框：卡多的时候（一台机器 8 张卡 × 上百台）"找某一张卡"只能靠它。
        bar.addWidget(QLabel("过滤："))
        self.device_filter = QLineEdit()
        self.device_filter.setObjectName("device_filter")
        self.device_filter.setPlaceholderText("BDF / 型号 / 主机 / 版本 / 动作…（留空显示全部）")
        self.device_filter.setClearButtonEnabled(True)
        # 最小宽保持小 + Expanding：窗口拉大时它会跟着变宽，缩小时可以压到最小
        # —— 写死 280 会把整个设备页的最小宽度抬起来，害得主窗口拖不小。
        self.device_filter.setMinimumWidth(160)
        self.device_filter.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.device_filter.textChanged.connect(lambda _text: self._refresh_device_table())
        bar.addWidget(self.device_filter, 1)
        bar.addWidget(
            self._button(
                "复制全部",
                lambda: self._copy_text(self._table_all_text(self.devices_table), what="设备表"),
                "把整张设备表（含表头）复制到剪贴板，方便贴给厂商或存档",
            )
        )
        # 「导出原始输出」是**排障专用**：某一列显示得不对（BDF / 型号 / 版本）时，
        # 界面上的值已经是被解析过的二手信息，只有厂商工具的原始输出能说清真相。
        # 存成一个 txt 交给厂商或维护方，不必让使用者去目标机上敲 storcli。
        self.export_raw_button = self._button(
            "导出原始输出…",
            self._on_export_raw,
            "把本次扫描各厂商工具的原始输出存成一个 txt（排障用：某一列显示不对时发给维护方）",
        )
        self.export_raw_button.setEnabled(False)
        bar.addWidget(self.export_raw_button)
        bar.addStretch(1)
        action_hint = QLabel("动作列可改为 UPGRADE / SKIP")
        action_hint.setToolTip("动作列可直接改为 UPGRADE / SKIP（§11.3）")
        bar.addWidget(action_hint)
        bar.addWidget(
            self._action_button(
                "plan", "② 生成计划", self._on_plan, "重新匹配固件仓库并生成计划文件"
            )
        )
        save = self._action_button(
            "save_plan",
            "保存计划文件",
            self._on_save_plan,
            "改动写回同一份 plan.yaml，并重算 summary（单一真相源）",
        )
        save.setEnabled(False)
        self.save_plan_button = save
        bar.addWidget(save)
        layout.addLayout(bar)

        self.devices_table = self._new_table(_DEVICE_HEADERS, sortable=False)
        # 设备表列多且内容长（BDF / 厂商型号 / 版本 / 原因），默认等宽会把关键列挤没。
        # 这里给一组经验宽度，用户仍可自行拖拽。（项数必须与 _DEVICE_HEADERS 对齐）
        for column, width in enumerate((110, 130, 120, 60, 180, 110, 110, 92, 96, 70, 220)):
            self.devices_table.setColumnWidth(column, width)
        layout.addWidget(self.devices_table, 1)

        self.devices_empty_hint = hint_label("")
        self.devices_empty_hint.setVisible(False)
        layout.addWidget(self.devices_empty_hint)
        return page

    def _build_jobs_tab(self) -> QWidget:
        page = QWidget()
        layout = QVBoxLayout(page)

        bar = QHBoxLayout()
        self.auto_refresh = QCheckBox("自动刷新（只读 progress.json）")
        self.auto_refresh.setChecked(True)
        self.auto_refresh.stateChanged.connect(self._toggle_auto_refresh)
        bar.addWidget(self.auto_refresh)
        bar.addWidget(QLabel("间隔(ms)"))
        self.refresh_interval = QSpinBox()
        self.refresh_interval.setRange(500, 30000)
        self.refresh_interval.setSingleStep(500)
        self.refresh_interval.setValue(2000)
        self.refresh_interval.valueChanged.connect(self._restart_snapshot_timer)
        bar.addWidget(self.refresh_interval)
        bar.addStretch(1)
        bar.addWidget(self._action_button("upgrade", "④ 执行升级", self._on_upgrade, "按计划刷写"))
        self.manual_button = self._button("生成报告", self._on_report)
        self.manual_button.setEnabled(False)
        bar.addWidget(self.manual_button)
        bar.addWidget(self._action_button("cancel", "取消执行", self._on_cancel))
        layout.addLayout(bar)

        splitter = QSplitter(Qt.Orientation.Vertical)
        self.jobs_table = self._new_table(
            ("任务", "主机", "设备", "BDF", "当前版本", "目标版本", "状态", "最终态", "错误码"),
            sortable=False,  # 执行期不断追加行；开着排序会让行在执行中乱跳
        )
        splitter.addWidget(self.jobs_table)

        manual_box = QWidget()
        manual_layout = QVBoxLayout(manual_box)
        manual_layout.setContentsMargins(0, 0, 0, 0)
        manual_layout.addWidget(QLabel("待人工处置清单（§29 干预入口：可直接照命令执行）"))
        self.manual_table = self._new_table(("主机", "设备", "BDF", "最终态", "错误码", "建议命令"))
        manual_layout.addWidget(self.manual_table, 1)
        splitter.addWidget(manual_box)
        splitter.setSizes([420, 260])
        layout.addWidget(splitter, 1)
        return page

    def _build_execution_tab(self) -> QWidget:
        """『任务执行』页签 —— 参照 PRD §22 示意图的『NetFirm Upgrade Center』风格。

        两栏布局：
        * 中央「批量升级任务」（步骤条 + 服务器表 + 底部动作行）；
        * 右侧「升级编排」（环形进度图 + 事件流日志）。

        左侧「测试主机」（按集群/型号归类）已移除：机器少时它几乎没用却固定占掉 220px，
        把主角"服务器表"挤窄。归类信息可由表内的服务器 / 产品型号两列直接读出。

        **数据流**：与 :meth:`_on_snapshot` 共用同一个快照流（不另开线程）；
        没有活跃 Job 时显示空态，**不读 SQLite** 以避免与执行器争 WAL 锁。

        **为什么是只读视图**：执行控制（开始/取消）依旧归『升级 Job』，
        这里只承担"看一眼执行现场"。**功能入口不重复** —— 真正控制还是去
        升级 Job 页。
        """
        page = QWidget()
        page.setObjectName("Page")
        outer = QHBoxLayout(page)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(0)

        splitter = QSplitter(Qt.Orientation.Horizontal)
        outer.addWidget(splitter)

        # ===== 中央：批量升级任务 ===== #
        center = QWidget()
        center_layout = QVBoxLayout(center)
        center_layout.setContentsMargins(12, 12, 12, 12)
        center_layout.setSpacing(10)

        center_title = QLabel("批量升级任务")
        set_role(center_title, "title")
        center_layout.addWidget(center_title)

        # 步骤条
        # **不再是装饰**：以前这里写死 ``set_current(3)``，于是无论 Job 处在扫描、
        # 生成计划还是刚点开始，顶部永远高亮「执行升级」。现在初始为全灰，
        # 由真实事件推进（见 :meth:`_exec_set_step` 与其调用点）。
        self.execution_stepper = WorkflowStepper(
            ("扫描设备", "匹配版本", "制定计划", "执行升级", "生成报告"),
        )
        center_layout.addWidget(self.execution_stepper)

        # 服务器表（7 列：服务器 / 机器 IP / 产品型号 / 当前版本 / 目标版本 / 状态 / 进度）
        self.execution_server_table = self._new_table(
            ("服务器", "机器 IP", "产品型号", "当前版本", "目标版本", "状态", "进度"),
            sortable=False,
        )
        self.execution_server_table.verticalHeader().setDefaultSectionSize(30)
        # 列宽：状态 / 进度只放中文短词与百分比，固定窄一点，把宽度让给**产品型号**
        # （如「Linkdata 3260-10i」这是本表最长的信息列，挤窄会显示成 "Linkdata 3260-…"）。
        self._set_execution_column_widths()
        center_layout.addWidget(self.execution_server_table, 1)

        # 底部动作行
        action_bar = QHBoxLayout()
        action_bar.setSpacing(10)

        def _stat_field(caption: str) -> tuple[QVBoxLayout, QLabel]:
            box = QVBoxLayout()
            box.setSpacing(2)
            cap = QLabel(caption)
            set_role(cap, "caption")
            box.addWidget(cap)
            val = QLabel("—")
            set_role(val, "metric")
            box.addWidget(val)
            return box, val

        # 变更窗口指标位已移除：settings 无对应字段、预检窗口估算也未回流，
        # 占位「未配置」会误导操作员以为漏配，故不再展示。
        par_box, self.exec_parallel_label = _stat_field("并行度")
        action_bar.addLayout(par_box, 1)
        # 回滚功能已停用（2026-09-29）：不再显示「自动回滚」统计。
        # rb_box, self.exec_rollback_label = _stat_field("自动回滚")
        # action_bar.addLayout(rb_box, 1)
        vr_box, self.exec_verify_label = _stat_field("验证重启")
        action_bar.addLayout(vr_box, 1)
        # AC 完全掉电等待：正在等现场拔电时每秒走表（见 ``_refresh_ac_wait_strip``）。
        # 独立一个指标位，不挤进「验证重启」——"要不要拔电"与"已经等了多久"是两件事，
        # 合成一格会让本来就不宽的底部行两样都看不清。
        ac_box, self.exec_ac_wait_label = _stat_field("AC掉电等待")
        action_bar.addLayout(ac_box, 1)

        action_bar.addStretch(1)
        start_btn = QPushButton("开始升级")
        set_variant(start_btn, "primary")
        start_btn.setMinimumWidth(110)
        start_btn.clicked.connect(self._on_upgrade)
        action_bar.addWidget(start_btn)
        export_btn = QPushButton("导出报告")
        export_btn.setMinimumWidth(110)
        export_btn.clicked.connect(self._on_report)
        action_bar.addWidget(export_btn)

        center_layout.addLayout(action_bar)
        splitter.addWidget(center)

        # ===== 右侧：升级编排（默认与中间按 55/45 分 + 可拖动） ===== #
        # 默认宽度由 :meth:`_rebalance_execution_splitter` 按 _EXEC_RIGHT_PANE_DEFAULT_RATIO
        # 算（未拖动时）；现场拖分隔条就能按屏幕自己定，拖后窗口缩放也会保住该宽。
        # 下限 300：再窄会把"事件流"里的命令输出挤成一条竖线。
        self.execution_right_panel = QFrame()
        self.execution_right_panel.setProperty("role", "right-panel")
        self.execution_right_panel.setMinimumWidth(300)
        right_panel = self.execution_right_panel
        rp_layout = QVBoxLayout(right_panel)
        rp_layout.setContentsMargins(12, 12, 12, 12)
        rp_layout.setSpacing(10)

        rp_title = QLabel("升级编排")
        set_role(rp_title, "title")
        rp_layout.addWidget(rp_title)

        # 环形图
        chart_box = QFrame()
        chart_box.setProperty("role", "card")
        cb_layout = QVBoxLayout(chart_box)
        cb_layout.setContentsMargins(8, 8, 8, 8)
        cb_layout.setSpacing(4)
        self.execution_chart = CircularProgressChart()
        self.execution_chart.setMinimumHeight(180)
        self.execution_chart.set_data(success=0, in_progress=0, failed=0)
        cb_layout.addWidget(self.execution_chart)

        # 三段图例
        legend = QHBoxLayout()
        legend.setSpacing(6)
        for label, color_attr in (
            ("成功", "success"),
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

        # 事件流标题
        ev_title = QLabel("事件流")
        set_role(ev_title, "title")
        rp_layout.addWidget(ev_title)

        # 两类事件**不能混成一张表**：状态概览是"每台到哪一步了"的快照（每台一行，
        # 最新态覆盖），命令流是"这台机器上执行过什么"的流水（只增不减）。混在一起时
        # 前者会把后者刷掉 —— 现场表现就是"事件流里永远只有最后那几台的状态"。
        self.execution_event_tabs = QTabWidget()
        self.execution_event_tabs.setDocumentMode(True)

        self.execution_event_list = QListWidget()
        self.execution_event_list.setUniformItemSizes(True)
        self.execution_event_list.setWordWrap(False)
        self.execution_event_tabs.addTab(self.execution_event_list, "状态概览")

        self.execution_command_list = QListWidget()
        self.execution_command_list.setWordWrap(False)
        self.execution_command_list.currentItemChanged.connect(self._on_exec_command_selected)
        self.execution_event_tabs.addTab(self.execution_command_list, "命令与输出")

        rp_layout.addWidget(self.execution_event_tabs, 1)

        splitter.addWidget(right_panel)
        # 两栏默认按 _EXEC_RIGHT_PANE_DEFAULT_RATIO 分（中间批量升级任务 / 右侧升级编排），
        # 用户可拖动分隔条改宽并在窗口缩放后保住（见 :meth:`_rebalance_execution_splitter`）。
        # ``splitter`` 存成属性是给 resize / 拖动维护栏宽用的。
        # 拉伸因子（stretch）控制在**窗口缩放时**谁吃掉增量；未拖动时由 resize 事件
        # 里的 :meth:`_rebalance_execution_splitter` 重新按默认比例分，拖动后则由它保住右栏。
        self.execution_splitter = splitter
        splitter.setStretchFactor(0, 1)  # 中间：窗口变宽的部分都给它
        splitter.setStretchFactor(1, 0)  # 右栏：随用户拖动，不自动长
        splitter.setCollapsible(0, False)  # 中间那张表是主角，不允许被拖到 0
        # 拖动条给足宽度**并且画出来**：默认 4px 且无把手时，用户根本看不出
        # 这里能拖（需求：升级编排面板要能手动调宽）。
        splitter.setHandleWidth(8)
        splitter.setChildrenCollapsible(False)
        self._paint_execution_splitter_handles()
        splitter.splitterMoved.connect(self._on_execution_splitter_moved)
        self._rebalance_execution_splitter()

        # 空态提示：有快照时隐藏，没快照时显示引导。
        self.execution_empty_label = QLabel(
            "暂无正在执行的 Job。\n前往「升级配置」生成计划与执行，"
            "或从「升级 Job」选一条历史 Job 查看其状态。"
        )
        self.execution_empty_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.execution_empty_label.setStyleSheet(
            f"color: {COLORS['muted']}; background: {COLORS['panel']};"
            f"border: 1px dashed {COLORS['border']}; border-radius: 8px;"
            f"padding: 24px; font-size: 13px;"
        )
        # 插在 center_layout 顶部（步骤条之上），无快照时独占视感
        center_layout.insertWidget(0, self.execution_empty_label)
        self.execution_empty_label.setVisible(True)

        return page

    def _build_log_tab(self) -> QWidget:
        """日志页：**按主机 / IP 归类**查看，实时与历史 Job 都能看。

        归类方式：在每条日志里找**主机标识**（host_id / IP / 显示名）—— 找到就归到那台
        主机，找不到的归入「(全局)」（配置、仓库、汇总类消息）。用"文本里找标识"而不是
        给 Core 每条日志都加一个 host 字段，好处是**既有日志同样有效**（历史 Job 的
        ``job.log`` 也能按 IP 拆开看），代价是标识串与日志文本同现时可能误判 ——
        所以匹配用的是完整 host_id 或完整 IP，而不是模糊子串。
        """
        page = QWidget()
        page.setObjectName("Page")
        layout = QVBoxLayout(page)
        layout.setSpacing(8)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("当前 Job："))
        self.log_job_label = QLabel("(无)")
        set_role(self.log_job_label, "title")
        bar.addWidget(self.log_job_label)
        bar.addStretch(1)
        bar.addWidget(
            self._button(
                "打开 Job 目录",
                self._open_job_dir,
                "当前 Job 的产物目录 logs/<JOB_ID>/；还没有 Job 时打开工作区根"
                "（logs / reports / backup 与数据库都在这里）",
            )
        )
        bar.addWidget(
            self._button(
                "打开报告目录",
                self._open_report_dir,
                "当前 Job 的报告目录 reports/<JOB_ID>/；还没有 Job 时打开 reports/（全部历史报告）",
            )
        )
        bar.addWidget(
            self._button(
                "打开日志目录",
                self._open_log_dir,
                "打开 logs/<JOB_ID>/：里面按目标机（host_id）分了子目录，"
                "每台机一个 host.log，每张卡另有自己的阶段日志（扫描/预检/传送/刷写/校验）；"
                "还没有 Job 时打开 logs/（全部历史 Job）",
            )
        )
        bar.addWidget(
            self._button(
                "产物留存说明", self._show_retention_info, "Job / 日志 / 报告 / 备份存在哪、留多久"
            )
        )
        bar.addWidget(self._button("导出当前视图", self._export_log_view))
        bar.addWidget(self._button("清空", self._clear_log))
        layout.addLayout(bar)

        # 筛选/查看控件分**两行**摆放：以前十几控件挤在一行，
        # QHBoxLayout 的最小宽 = 子控件最小宽之和，日志页因此把整个主窗口的
        # 最小宽度抬到 2000px 量级 —— 窗口拖不小（"不能缩放"的真正成因）。
        # 下拉框用 AdjustToMinimumContentsLengthWithIcon 限宽：不再按最长条目
        # （历史 Job 名很长）自动撑宽，而是按内容字符数封顶。
        filt = QHBoxLayout()
        filt.addWidget(QLabel("查看："))
        self.log_source_combo = QComboBox()
        self.log_source_combo.setMinimumWidth(120)
        self.log_source_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.log_source_combo.setMinimumContentsLength(16)
        self.log_source_combo.currentIndexChanged.connect(self._on_log_source_changed)
        filt.addWidget(self.log_source_combo)
        filt.addSpacing(10)
        filt.addWidget(QLabel("按主机 / IP："))
        self.log_host_combo = QComboBox()
        self.log_host_combo.setMinimumWidth(110)
        self.log_host_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.log_host_combo.setMinimumContentsLength(12)
        self.log_host_combo.currentIndexChanged.connect(self._render_log_view)
        filt.addWidget(self.log_host_combo)
        filt.addSpacing(10)
        filt.addWidget(QLabel("内容："))
        self.log_kind_combo = QComboBox()
        # 「只看命令与输出」是这份日志页最核心的用法：长任务跑起来后，用户要的是
        # "这台机器上执行了什么、回了什么"，而不是夹杂其中的配置与汇总行。
        self.log_kind_combo.addItem("全部", "")
        self.log_kind_combo.addItem("只看命令与输出", "command")
        self.log_kind_combo.setSizeAdjustPolicy(
            QComboBox.SizeAdjustPolicy.AdjustToMinimumContentsLengthWithIcon
        )
        self.log_kind_combo.setMinimumContentsLength(8)
        self.log_kind_combo.currentIndexChanged.connect(self._render_log_view)
        filt.addWidget(self.log_kind_combo)
        filt.addStretch(1)
        layout.addLayout(filt)

        # 第二行：搜索与浏览控制（关键字模糊搜索 + 跳转 + 自动滚动/字号）。
        # 关键字模糊搜索：日志动辄上万行，"找某台机器上那句报错"只能靠它。
        # 模糊（字符按序出现即命中）是刻意的 —— 现场记不住日志里的完整措辞，
        # 输"重启超时"也要能搜到"重启后 900s 内主机未恢复…超时"。
        view_row = QHBoxLayout()
        view_row.addWidget(QLabel("搜索："))
        self.log_search = QLineEdit()
        self.log_search.setObjectName("log_search")
        self.log_search.setPlaceholderText("关键字定位（保留原文，回车跳下一处）")
        self.log_search.setClearButtonEnabled(True)
        self.log_search.setMinimumWidth(120)
        self.log_search.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)
        self.log_search.setToolTip(
            "模糊定位：字符按序出现即算命中（「重启超时」能定位到「重启后…超时」）。\n"
            "空格分隔多个关键字 = 全部命中才算一处；命中的字符会在日志里高亮。\n"
            "原文全部保留（便于看上下文），用「上一处/下一处」或回车在命中行之间跳转。\n"
            "清空搜索框即取消定位与高亮。"
        )
        self.log_search.textChanged.connect(self._on_log_search_changed)
        self.log_search.returnPressed.connect(lambda: self._log_hit_jump(1))
        view_row.addWidget(self.log_search)
        view_row.addWidget(self._button("上一处", lambda: self._log_hit_jump(-1)))
        view_row.addWidget(self._button("下一处", lambda: self._log_hit_jump(1)))
        view_row.addWidget(self._button("刷新列表", self._refresh_log_filter_options))
        view_row.addSpacing(10)
        # 自动滚动 / 字号 / 跳到底部：日志页的三个"看长日志必备"的开关。
        # 关掉自动滚动是为了"往上翻着看历史，新日志别把我拽回底部"——
        # 这是长任务执行期间最常见的打断。
        self.log_autoscroll = QCheckBox("自动滚动")
        self.log_autoscroll.setChecked(True)
        self.log_autoscroll.setToolTip("勾上时新日志会自动滚到底部；想往上翻历史就先取消勾选")
        view_row.addWidget(self.log_autoscroll)
        view_row.addWidget(QLabel("字号"))
        self.log_font_size = QSpinBox()
        self.log_font_size.setRange(8, 20)
        self.log_font_size.setValue(9)
        self.log_font_size.valueChanged.connect(
            lambda value: self.log_view.setFont(_monospace_font(int(value)))
        )
        view_row.addWidget(self.log_font_size)
        view_row.addWidget(self._button("跳到底部", self._scroll_log_to_bottom))
        view_row.addStretch(1)
        self.log_count_label = QLabel("")
        set_role(self.log_count_label, "caption")
        view_row.addWidget(self.log_count_label)
        layout.addLayout(view_row)

        self.log_view = QPlainTextEdit()
        self.log_view.setReadOnly(True)
        self.log_view.setFont(_monospace_font(9))
        self.log_view.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        # 内存上限：长任务里日志只增不减，不封顶会把整个进程的内存吃光。
        self.log_view.setMaximumBlockCount(_LOG_VIEW_MAX_BLOCKS)
        # 行着色（命令行醒目色 / 失败红 / 前缀压暗）+ 搜索命中高亮：挂在文档上，
        # 视图重排（setPlainText）之后依然生效。
        self._log_highlighter = LogHighlighter(self.log_view.document())

        # 「命令与输出」详情：选中日志页的一行，这里给出那条远程命令的完整回显。
        # 为什么单独一块而不是全塞进日志流：厂商 CLI 的输出动辄几十行，混进流水里
        # 会把"哪台机器在做什么"冲散；而现场真正要整段复制给厂商的恰恰是这一段。
        detail = QSplitter(Qt.Orientation.Vertical)
        self.log_detail = QPlainTextEdit()
        self.log_detail.setReadOnly(True)
        self.log_detail.setFont(_monospace_font(9))
        self.log_detail.setLineWrapMode(QPlainTextEdit.LineWrapMode.NoWrap)
        self.log_detail.setPlaceholderText(
            "选中上方任意一行日志，这里显示该行的完整内容与对应的远端命令回显。"
        )
        self.log_view.cursorPositionChanged.connect(self._on_log_line_selected)
        detail.addWidget(self.log_view)
        detail.addWidget(self.log_detail)
        detail.setSizes([600, 240])
        layout.addWidget(detail, 1)
        return page

    def _build_log_export_text(self) -> str:
        """当前视图（含未显示的其它分组）→ 一份可贴给厂商的文本。

        **为什么不是直接导出 ``log_view.toPlainText()``**：那是**过滤后的当前
        分组**。现场点"导出日志"时的意图几乎总是"把这次的日志给我一份"，
        导出来只有一台机器的几十行，人被误导一次才会发现 —— 而那时已经把文件
        发出去了。这里按"当前 Job / 实时"的完整分桶导出，每台机器一段，
        并在头部写清本次导出的是哪个范围。
        """
        from datetime import datetime

        buckets = getattr(self, "_log_buckets", {}) or {}
        job_id = self._log_history_job or "（本次运行 · 实时）"
        header = [
            "# FirmwareManager —— 执行日志导出",
            f"# 导出时间：{datetime.now().isoformat(timespec='seconds')}",
            f"# Job：{job_id}",
            "# 下列内容按目标机（host_id / IP）分组，与 logs/<JOB_ID>/ 里的目录结构一致。",
            "",
        ]
        chunks = list(header)
        for key, lines in buckets.items():
            chunks.append(f"===== {self._bucket_label(key)} =====")
            for stamp, line in lines:
                chunks.append(f"[{stamp}] {line}" if stamp else line)
            chunks.append("")
        return "\n".join(chunks)

    def _unreachable_host_ids(self) -> set[str]:
        """最近一次扫描里"压根没连上"（SSH 连接 / 认证失败）的主机 ID 集合。

        **为什么计划要按它剔主机**：主机不可达时，库内留着的是**上次成功扫描**的旧
        设备台账（``upsert_devices`` 只在扫到设备时写入，从不删除既有行，见
        :meth:`Repository.upsert_devices`）。这台机器现在连不上，本就无法刷写（执行期
        预检会以 ``SSH_CONNECT_FAILED`` 硬阻断），把旧卡留在计划里只会让「设备」页显示
        一张"看着可升、其实连不上"的行（现场反馈：机柜 A-03 SSH 不可达却仍进计划）。

        判定复用 :func:`_scan_failure_verdict` 的 SSH 状态口径，与「主机」页那一列
        完全一致，避免两处各判各的。**只收"不可达"**，不含"可达但没认出设备 / 类型
        不匹配"—— 后两者库内设备反映的是当前真实状态，不该被剔除。

        没有扫描结果时（``_scan_failures`` 为空）返回空集 —— 不剔除任何主机，离线
        ``--from-inventory`` 规划路径与"未扫描就生成计划"的行为都不受影响。

        **实现委托** :func:`firmware_manager.product_scope.unreachable_host_ids`
        —— 判据（``CONNECT_ERROR_CODES``）与「主机」页那一列同源，CLI 也走同一份。
        """
        from firmware_manager.product_scope import unreachable_host_ids

        return unreachable_host_ids(getattr(self, "_scan_failures", ()))

    def _build_plan(self, ctx, firmware_root, *, reboot_by_product: dict[str, bool]):
        """按**用户选定的产品与版本**生成计划（V1.2：不再做版本判断）。

        与 CLI ``plan`` 的差异只在"目标从哪来"：CLI 走 Matcher 按硬件身份找到唯一
        固件包，这里由用户在「第 2 步」点名 —— 现场往往明确知道要刷哪一版，
        再让工具按版本高低拦一道，只会逼人去改仓库或改计划文件。
        **动作判定两边一致**（V1.14：同版本 / 降级一样刷，不再有 SKIP / BLOCK）。

        **安全约束一条都没少**：条目仍由 :class:`UpgradePlanner` 生成（risk_level
        §11.4、order_hint §16.2），执行期仍走同一份编排，
        预检 / FLASH_BOUNDARY / 计数守恒 / 升级后版本验证全部照旧 ——
        它们校验的是"实际有没有刷成目标版本"，与目标从哪来无关。
        降级场景会写 ``force_override`` 留痕（见 ``build_selected_entry``）。

        **只处理选中的产品**：不匹配任何选中产品的设备**不进计划**，
        因此不可能被刷写（§11.3 的"未入选设备绝不被碰"）。
        """
        from firmware_manager.constants import (
            COMPONENT_LABELS,
            Component,
            PlanAction,
            components_of_selection,
        )
        from firmware_manager.core.planner.planner import UpgradePlanner

        repo = ctx.firmware_repo_at(firmware_root)
        # 清单变更后的首次 load_all 是全仓 rglob + 逐包哈希（变化包数十 MB 起步），
        # 素来是"生成计划点了没反应"的主线程长尾 —— 挪后台线程、调用点保持同步
        # （异常与后续入库顺序不变，见 gui/ui_threads.py）。
        manifests = run_ui_background(self, lambda: list(repo.load_all()))
        ctx.repo.upsert_firmware_packages(manifests)

        document = ctx.inventory(self._inventory_path)
        hosts = [host for host in document.hosts if host.enabled]
        host_by_id = {host.id: host for host in hosts}

        # 设备取自库内：计划必须基于**当次 scan 快照**（§11.3），而 scan 已完成入库；
        # 此处重新发现会让"计划里的设备"与"用户刚看到的设备"不一致。
        # 但"上次扫描残留"要排除：本次扫描 SSH 不可达的主机，库内留着的是它上一次
        # 可达时的旧设备台账 —— 连不上就无法刷写，不该进计划（见 _unreachable_host_ids）。
        unreachable = self._unreachable_host_ids()
        skipped_unreachable = [host for host in hosts if host.id in unreachable]
        if skipped_unreachable:
            self._wizard_log(
                f"  ⓘ 已排除 {len(skipped_unreachable)} 台本次扫描 SSH 不可达的主机"
                f"（{'、'.join(host.id for host in skipped_unreachable)}）："
                "其库内设备为上次扫描残留，连不上无法刷写"
            )

        devices_by_host: dict[str, list] = {}
        raw: list[dict] = []
        for host in hosts:
            if host.id in unreachable:
                continue
            items = list(ctx.repo.devices_of(host.id))
            devices_by_host[host.id] = items
            raw.extend(_device_row(item) for item in items)

        selected = self._filter_devices(raw)
        if not selected:
            extra = ""
            if skipped_unreachable:
                extra = (
                    f"\n\n另有 {len(skipped_unreachable)} 台主机因本次扫描 SSH 不可达被排除"
                    f"（{'、'.join(host.id for host in skipped_unreachable)}）—— "
                    "它们库内的设备是上次扫描的残留，连不上就无法刷写；"
                    "请修复其网络 / 账号后重新扫描。"
                )
            raise RuntimeError(
                "库内没有属于所选产品的设备：请先执行【① 扫描设备】，"
                "并确认「产品型号」选的就是目标机上那些卡（型号不一致时可在「管理产品型号…」里加别名）"
                + extra
            )

        planner = UpgradePlanner(settings=ctx.settings, firmware_repo_hash=repo.repo_hash())
        entries = []
        planned_devices: list = []
        # 回滚功能已停用：不再需要「回滚版本未被采用」的去重集合。
        # warned: set[str] = set()
        for row in selected:
            product = self._catalog.get(row["product_key"]) if self._catalog is not None else None
            if product is None:
                continue
            # 本次要刷的组件（同升时两个）：版本从**各自的列**取。缺一个就不排这台
            # 设备 —— 缺选在「生成计划」前已被 _require_component_versions 拦下，
            # 这里是兜底；同升只刷一半比不刷更糟。
            manifests: list = []
            for component in components_of_selection(self._selected_component):
                version = (
                    self._selected_versions_cpld.get(product.key)
                    if component is Component.CPLD
                    else self._selected_versions.get(product.key)
                )
                if not version:
                    continue
                manifest = self._manifest_of(
                    ctx, firmware_root, product, version, component=component
                )
                if manifest is None:
                    raise RuntimeError(
                        f"{product.label} 的 {version} 版在仓库里找不到"
                        f"「{COMPONENT_LABELS[component]}」组件的 manifest："
                        f"{Path(firmware_root) / product.firmware_dir_display / version}\n"
                        "可能原因：该版本目录里的 manifest.yaml 声明的是另一个组件，"
                        "或者该组件的包还没入库。请确认「升级组件」与仓库里的包一致。"
                    )
                manifests.append(manifest)
            if not manifests:
                continue
            host = host_by_id.get(row["host_id"])
            device = next(
                (
                    item
                    for item in devices_by_host.get(row["host_id"], [])
                    if item.device_id == row["device_id"]
                ),
                None,
            )
            if host is None or device is None:
                continue
            # 回滚功能已停用（2026-09-29）：不再把「回滚版本」交给 Planner。
            # rollback_target = self._rollback_source(ctx, firmware_root, product)
            entry = (
                planner.build_pair_entry(host=host, device=device, manifests=tuple(manifests))
                if len(manifests) > 1
                else planner.build_selected_entry(host=host, device=device, manifest=manifests[0])
            )
            # 把第 2 步表格里**该产品**的「机器是否重启」盖到它的每条设备条目上：
            # 执行期以它为准（覆盖 Manifest）。不同产品可以选不同值 —— 重启与否本就
            # 由固件决定，故这是逐产品的选择，不是全局开关。
            entry = entry.model_copy(
                update={"reboot_after_upgrade": bool(reboot_by_product.get(product.key, False))}
            )
            # 回滚功能已停用：不再有「回滚版本未被采用」的提示。
            entries.append(entry)
            planned_devices.append(device)
            # 排不进刷写的条目必须**逐条说清为什么**：一键升级只按
            # `summary.upgrade_planned` 决定走不走下一步，不说原因的话用户只看到
            # "待刷写=0、流程结束"，无从判断是选错了型号还是卡本身不可刷。
            if entry.action is PlanAction.UPGRADE:
                continue
            self._wizard_log(
                f"  ⚠ {host.id} / {device.device_id} 不排入刷写（{entry.action.value}）："
                + self._unplanned_reason(entry.action, product, device)
            )

        if not entries:
            raise RuntimeError("没有生成任何计划条目：请检查产品型号与固件版本的选择")

        # 同卡多控制器合并为**一条**条目（§11.3，2026-09-30）：一张卡在 PCI 上可能是
        # 多个 function（如 Linkdata 2230-18i 的 81:00.0 / 81:00.1，同 Serial、同
        # Bus/Device），而厂商刷写是**整卡生效**的 —— 拆成两条 Task 时，前一条刷完
        # 复位后整卡固件都变了，后一条执行前的计划一致性校验必然判 STALE_PLAN。
        # 合并后 `summary` 仍按设备数加权统计，覆盖率指标不受影响。
        entries = planner.merge_same_card_entries(entries, planned_devices)
        merged_cards = [entry for entry in entries if len(entry.card_members) > 1]
        if merged_cards:
            self._wizard_log(
                f"  · {len(merged_cards)} 张卡上存在多个控制器，已合并为一条任务"
                "（整卡一起刷、一起验版本）"
            )

        # 机器级重启裁决的**现场告知**（2026-10-09 用户口径）：第 2 步的「机器是否重启」
        # 是**逐产品**选的，同一台机器上两行可以选相反的值 —— 而重启是主机级动作，
        # 一台机器不可能"只为其中一张卡重启"，故**只要有产品选了「不重启」，整机都不重启**。
        # 必须明说：否则用户看到某行写着「是」、执行完却发现机器没重启，只会以为工具没执行选择。
        # （真正的裁决由 ``UpgradePlanner.build_document`` 落到条目上，这里只负责说清楚。）
        from firmware_manager.core.planner.reboot_policy import host_reboot_vetoes

        vetoes = host_reboot_vetoes(entries)
        if vetoes:
            self._wizard_log(
                f"  ⚠ {len(vetoes)} 台机器上有产品选择了「不重启」，按规则**整机都不重启**："
                + "；".join(
                    f"{host_id}（{'、'.join(device_ids)}）"
                    for host_id, device_ids in vetoes.items()
                )
                + "。该机上其余产品即使选了「是」也不会重启 —— "
                "要让这台机器重启，请把**它上面的全部产品**都改成「是」。"
            )

        # 全是 NO_MATCH ⇒ 库内**没有一台设备**属于所选型号（型号对不上）。
        # 这种计划没有任何意义：一键升级会一路走到第 ③ 步才说"没有任何主机有这款卡"，
        # 第 ④ 步执行还会整批失败（2026-09-28 现场反馈）。与其那样，不如在这里说清楚。
        # 混着 UNSUPPORTED 时不拦 —— 那是"卡在、但没有可刷写的 Adapter"，
        # 计划文件本身仍有价值，走既有的"待刷写=0 → 流程结束"路径。
        if all(item.action is PlanAction.NO_MATCH for item in entries):
            raise RuntimeError(
                "所选产品的固件与库内设备**一台都对不上**，没有可刷写的目标：\n"
                + "\n".join(
                    f"  · {item.host_id} / {item.device_id}"
                    f"（{item.reason.value if item.reason else item.action.value}）"
                    for item in entries
                )
                + "\n\n最常见的原因是「第 2 步选的型号」与目标机上实际的卡不一致 —— "
                "PCI ID 相同的不同型号（例如 9560-8i / 9560-16i）只能按型号区分。\n"
                "请先点「① 扫描设备」，对照「设备」页的「厂商型号」列核对后重选型号。"
            )

        return planner.build_document(
            entries=entries,
            snapshot_hash=planner.snapshot_hash(planned_devices),
            scope_include=tuple(
                f"product={product.key}@{version}" for product, version in self._version_plan()
            ),
            scope_exclude=(),
            scope_hosts=tuple(host.id for host in hosts),
        )
