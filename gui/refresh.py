"""视图刷新（"refresh" 簇）—— 从 :class:`~gui.main.MainWindow` 抽出的方法集合。

与 :mod:`gui.wizard` / :mod:`gui.build` 同理：Mixin 只换归属、不改行为，
18 个方法体一行未改；这些方法彼此互调、同簇调用一律经由 ``self``，
跨簇调用（``self._build_*`` / ``self._wizard_*``）经 MRO 解析，照旧可用。
"""

# ruff: noqa

from __future__ import annotations

import sys
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING, Any

from .fonts import _MONOSPACE_CANDIDATES, _monospace_font, _pick_monospace_family
from .exec_row_state import (  # 行级累加器 / 事件流渲染的实现见该模块 docstring
    _record_exec_row,  # noqa: F401
    _render_execution_event_list,
    _reset_exec_rows,  # noqa: F401
    _refresh_execution_row,
)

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


#: 单个日志分桶保留的最大行数。现场一次执行可能上万行、每台主机各一桶，
#: 无界列表会把内存吃光；只留最近的行（与历史日志只读末 ``_LOG_TAIL_LINES`` 同口径）。
_LOG_BUCKET_MAX_LINES = 5000


def _new_log_bucket() -> deque[tuple[str, str]]:
    """新建一个有界日志分桶（``deque(maxlen=...)``，最旧的行自动丢弃）。"""
    return deque(maxlen=_LOG_BUCKET_MAX_LINES)


def _close_quietly(ctx) -> None:
    """关闭一个**临时** :class:`AppContext`（``None`` 时是空操作）。

    启动路径上为了只读扫一次库而现建的 context（未闭环任务扫描 / 清空设备台账）
    用完必须显式关掉，否则每次都漏一份 engine + 连接池 + SQLite 句柄。
    关闭失败只吞不抛：调用点都在"不拦住界面可用"的启动早退路径上。
    """
    if ctx is None:
        return
    try:
        ctx.close()
    except Exception:  # noqa: BLE001 - 关闭失败不影响界面可用
        pass


# ---------------------------------------------------------------------- #
# 展示层（词表 + 纯格式化函数）—— 实现已抽到 gui/presentation.py，
# 这里只做**重新导出**：既有的 `from gui.main import _exec_state_label` 调用点
# 与 tests/ 下的用例一个都不用改（见 gui/presentation.py 的模块 docstring）。
# **新增展示逻辑一律写进 gui/presentation.py**，不要再滚回本文件。
# ---------------------------------------------------------------------- #
from gui.presentation import (  # noqa: F401
    _ACTION_LABEL,
    _AC_BOOT_STATES,
    _AC_WAIT_STATES,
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
    _TAB_EXECUTION,
    _TAB_HOSTS,
    _TAB_JOBS,
    _TAB_LOG,
    _VERSION_IN_NAME,
    _action_label,
    _ac_power_off_elapsed_text,
    _ac_power_off_wait_hint,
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



def _table_item(text: str) -> QTableWidgetItem:
    """单元格 ``QTableWidgetItem`` 的**唯一**构造处（整表填充与增量更新共用）。

    两条填表路径（``_fill_table`` 整表 / ``_write_execution_row`` 就地）必须给出
    逐字一致的单元格：悬浮全文、需要人工介入的终态标红都在这里一次定死。
    """
    item = QTableWidgetItem(text)
    # 列宽不够时单元格会显示成 "broadcom 9…" —— 悬浮看全文（需求 8）。
    if text and text != "—":
        item.setToolTip(text)
    # 需要人工介入的终态标红：比对的是**展示文本** —— 单元格里已经是中文，
    # 拿英文原值比会永远不成立（与状态列上色同一个坑，见 :data:`_MANUAL_FINAL_LABELS`）。
    if text in _MANUAL_FINAL_LABELS:
        item.setForeground(Qt.GlobalColor.red)
    return item


class RefreshMixin:
    if TYPE_CHECKING:
        # ---- 跨类属性（由 MainWindow / 兄弟 Mixin 在运行时装配）------------
        # 本 Mixin 单独分析时看不到这些属性，mypy 会逐条报 attr-defined。
        # 这里先把「存在」显式声明出来；类型统一用 Any，逐项收紧见
        # docs/类型欠账.md 的「第二阶段」。
        _catalog: Any
        _chosen_products: Any
        _ctx: Any
        _device_empty_hint: Any
        _device_state_since: Any
        _display_firmware_repos: Any
        _distribute_dir_default: Any
        _exec_device_row: Any
        _exec_events: Any
        _exec_percent: Any
        _exec_rows: Any
        _execution_lookup_device_labels: Any
        _execution_lookup_hostnames: Any
        _fill_device_table: Any
        _fill_table: Any
        _filter_devices: Any
        _firmware_bytes: Any
        _goto_tab: Any
        _hidden_unregistered_note: Any
        _hide_unregistered: Any
        _host_address: Any
        _host_labels: Any
        _inventory_path: Any
        _is_terminal_failure: Any
        _is_terminal_success: Any
        _job_device_labels: Any
        _last_scan_rows: Any
        _log: Any
        _log_buckets: Any
        _log_filter_key: Any
        _manual_entries_for_job: Any
        _manual_entries_from_exec_rows: Any
        _manual_scope_job: Any
        _new_table: Any
        _on_reboot_picked: Any
        _on_version_picked: Any
        _overall_progress_percent: Any
        _pending_tail_hosts: Any
        _plan_document: Any
        _plan_rows: Any
        _reboot_after_any: Any
        _reboot_state_overrides: Any
        _render_log_view: Any
        _require_ctx: Any
        _scan_scope: Any
        _selected_component: Any
        _selected_products: Any
        _selected_reboot: Any
        _selected_versions: Any
        _selected_versions_cpld: Any
        _set_progress_state: Any
        _set_stats: Any
        _set_status: Any
        _thread: Any
        _update_manual_table: Any
        _inventory_count_cache: Any
        _versions_memo: Any
        _firmware_table_stamp: Any
        _warn: Any
        _workspace_root: Any
        dashboard_jobs_more: Any
        dashboard_jobs_summary: Any
        dashboard_jobs_table: Any
        dashboard_text: Any
        devices_empty_hint: Any
        devices_only_planned: Any
        distribute_dir_label: Any
        estimate_label: Any
        exec_parallel_label: Any
        execution_chart: Any
        execution_empty_label: Any
        execution_event_list: Any
        execution_server_table: Any
        firmware_edit: Any
        firmware_group: Any
        firmware_summary: Any
        firmware_table: Any
        inventory_edit: Any
        log_source_combo: Any
        progress: Any
        ready_label: Any
        settings_edit: Any
        status_info: Any
        workspace_label: Any

    def _refresh_ready_line(self) -> None:
        """向导页顶部那一行"现在能不能干活"摘要。

        只做**存在性 + 清单台数**这类零成本检查：这里每次改路径都会被调，
        不能顺手把整个固件仓库读一遍（那是「体检」按钮的活）。

        **台数走缓存**（:meth:`_inventory_host_count`）：这一行每次勾选产品型号都会重画，
        而 ``InventoryEditor(...)`` 会把整份 ``hosts.yaml`` 解析一遍 —— 现场清单有
        几十上百台时，单次 21 ms，勾选时的手感就是"点一下卡一下"（2026-10-29 实测）。
        缓存以 ``(mtime_ns, size)`` 为守卫，编辑清单 / 导入 Excel 后自然失效。
        """
        items: list[tuple[str, Path, str]] = (
            ("配置", as_path(self.settings_edit.text()), "file"),
            ("主机清单", as_path(self.inventory_edit.text()), "file"),
            ("固件仓库", as_path(self.firmware_edit.text()), "dir"),
        )
        parts: list[str] = []
        for label, path, kind in items:
            ok = bool(path) and (path.is_file() if kind == "file" else path.is_dir())
            mark = "✓" if ok else "✗"
            parts.append(f"{label} {mark}")
            if ok and label == "主机清单":
                count = self._inventory_host_count(path)
                if count is not None:
                    parts[-1] = f"{label} ✓（{count} 台）"
        # 分母必须是**启用**的行数：分子来自下拉，而下拉只给启用的行（见
        # ``MainWindow._reload_catalog``）。用 ``len(self._catalog)`` 会读出配置表的
        # 总行数，于是"全选"也永远凑不满 —— 出厂表 37 行里有 16 行 enabled: false，
        # 界面会一直显示「21/37 已选」，看着像漏选了 16 个。
        catalog = self._catalog
        products = len(catalog.enabled_products) if catalog is not None else 0
        chosen = self._selected_products
        parts.append(f"产品型号 {'✓' if chosen else '✗'}（{len(chosen)}/{products} 已选）")
        # 「机器是否重启」是逐产品必选项（在下面表格里逐行选），故按"已选产品里有几个
        # 还没选"报状态 —— 漏选时这行会一直显红，不必等生成计划才被拦下。
        if chosen:
            missing = sum(1 for key in chosen if key not in self._selected_reboot)
            reboot_ok = missing == 0
            parts.append(f"机器是否重启 {'✓' if reboot_ok else f'✗（还差 {missing} 个）'}")

        missing = [p.split()[0] for p in parts if "✗" in p]
        self.ready_label.setText("　".join(parts))
        self.ready_label.setStyleSheet(
            f"color: {COLORS['danger']};" if missing else f"color: {COLORS['success']};"
        )
        self.ready_label.setToolTip(
            "下列项未就绪，按提示处理后重试：" + "、".join(missing)
            if missing
            else "路径与产品型号都已就位，可以直接开始"
        )

    def _inventory_host_count(self, path: Path) -> int | None:
        """主机清单里的台数；读不到返回 ``None``（摘要行不值得为它弹窗）。

        **为什么带缓存**：摘要行每勾选一个产品型号就重画一次，而 ``InventoryEditor``
        每次都要把整份 YAML 解析一遍 —— 几十台清单时 21 ms / 次（2026-10-29 实测）。
        实现委托 :func:`gui.firmware_table_state.inventory_host_count`，它把新缓存一并
        返回，这里只负责存回字段。
        """
        from gui.firmware_table_state import inventory_host_count

        count, cache = inventory_host_count(path, self._inventory_count_cache)
        self._inventory_count_cache = cache
        return count

    def _refresh_status_info(self) -> None:
        import sys as _sys

        from firmware_manager import __version__ as version

        workspace = ""
        if self._ctx is not None:
            workspace = str(self._ctx.layout.root)
        parts = [f"v{version}"]
        if workspace:
            parts.append(workspace)
        parts.append(f"Python {_sys.version_info.major}.{_sys.version_info.minor}")
        self.status_info.setText("　|　".join(parts))
        self.status_info.setToolTip(
            f"FirmwareManager {version}\n工作区：{workspace or '（尚未加载）'}\n解释器：{_sys.executable}"
        )

    def _refresh_all(self) -> None:
        """刷新列表：清单台数 / 统计 / 历史 Job / 设备表，一次刷全。"""
        self._refresh_ready_line()
        self._refresh_distribute_label()
        self._refresh_log_jobs()
        self._refresh_dashboard()
        self._refresh_device_table()
        self._refresh_status_info()
        self._log("已刷新列表。")

    def _refresh_workspace_label(self) -> None:
        """一行只读说明：当前用的是哪套工作区 + 三个路径（V1.5 取代「工作路径」开关）。

        **为什么要留这行字**：路径虽然自动识别、也不给改的入口，但"我现在到底用的
        哪套 config/清单/仓库"必须在界面上看得见 —— 排障时第一个要确认的就是它，
        而让用户去猜工具"大概装在哪个目录"是最难查的一类问题。
        """
        settings = as_path(self.settings_edit.text())
        inventory = as_path(self.inventory_edit.text())
        firmware = as_path(self.firmware_edit.text())
        root = ""
        if settings is not None:
            # 工作区根只有一处规则（--workspace 优先，否则是"不在 config/ 里"的默认值）：
            # 这里要显示的是**实际用的那个**，不能在这儿再推一遍"config 的父目录"。
            root = str(self._workspace_root(settings))
        text = f"工作区：{root}" if root else "工作区：（尚未识别到 config/settings.yaml）"
        self.workspace_label.setText(f"{text}　—　三个路径已自动识别，换机器自动跟随")
        self.workspace_label.setToolTip(
            "配置文件：{}\n主机清单：{}\n固件仓库：{}\n\n"
            "这三个路径由工具自己的位置算出（先找当前目录，再找安装目录），"
            "整包拷到别的机器会自动对上，无需手工填写。".format(
                settings or "（空）", inventory or "（空）", firmware or "（空）"
            )
        )

    def _refresh_step2_title(self) -> None:
        """把第 2 步的当前选择写进分组标题（选多了截断，完整清单看表）。

        第 2 步已常显（不再可折叠），标题摘要仍然有用：滚动到第 3 步时不用卷回去
        就能看出"这轮选了哪几款"。
        """
        products = self._chosen_products()
        if not products:
            # 不选型不是"不能干活"：扫描会搜全部设备类型（只是生成计划时仍要点名产品）。
            suffix = "尚未选择产品型号（不指定＝扫描全部设备类型）"
        else:
            labels = "、".join(item.label for item in products)
            suffix = f"已选 {len(products)} 款：{labels}"
        if len(suffix) > 60:
            suffix = suffix[:58] + "…"
        self.firmware_group.setTitle(f"第 2 步 · 选择产品与固件（要刷成什么版本）　—　{suffix}")

    def _refresh_device_table_for_selection(self) -> None:
        """产品选择一变就**重算**设备表：设备页必须跟着"用户选了什么"走。

        以前只在**扫描结束时**过滤一次：先不选型号扫一遍（表里是全部卡），再改选
        2230-18i —— 表里还是全部卡，用户就会以为"选了 2230-18i 却扫不到它"。
        原始扫描行由 :meth:`_on_scan_done` 存进 :attr:`_last_scan_rows`，
        这里只做重过滤，**不重扫**（重扫要连目标机，不该由一次下拉改动触发）。

        计划已生成时**不动**：那张表此刻是"计划视图"（含 BLOCK / UNSUPPORTED 等
        逐条结论），换回扫描行等于把用户刚看到的结论抹掉。
        """
        hint = getattr(self, "devices_empty_hint", None)
        if hint is None or self._plan_document is not None:
            return
        if not self._last_scan_rows:
            return
        rows = self._filter_devices(self._last_scan_rows)
        rows = self._hide_unregistered(rows)
        self._fill_device_table(rows)
        if rows:
            hint.setVisible(False)
            return
        note = self._hidden_unregistered_note()
        hint.setText(
            f"当前「产品型号」选择下没有设备。本次扫描共发现 {len(self._last_scan_rows)} 台 —— "
            "清空或改选「第 2 步」的产品型号即可看到全部（不会自动重扫）。"
            + (f"\n{note}" if note else "")
        )
        hint.setVisible(True)

    def _refresh_device_page(self) -> None:
        """设备页重算的**分派口**：按计划是否已生成选那一条路径（不重扫）。

        两条既有路径各管一个视图，且都对另一视图设了守卫：计划视图走
        :meth:`_refresh_device_table`（读 ``_plan_rows()``），扫描视图走
        :meth:`_refresh_device_table_for_selection`（读 ``_last_scan_rows``，且
        **有计划时刻意不动**）。“显示未登记设备”这种只改显示的开关，要的是
        “当前这个视图按新条件重画一遍” —— 直接连其中任一条，另一视图就会
        要么没反应、要么被清空。
        """
        if self._plan_document is None:
            self._refresh_device_table_for_selection()
            return
        self._refresh_device_table()

    #: 第 2 步表格的列序（表头固定 7 列，不随组件增删）。用常量而不是字面量：
    #: 列号写错在 Qt 里**不会报错**，只会把数据静默放进别的列。
    _COL_PRODUCT = 0
    _COL_DIR = 1
    _COL_FIRMWARE_VERSION = 2
    _COL_CPLD_VERSION = 3
    _COL_REBOOT = 4
    _COL_ACTIVATION = 5
    _COL_STATUS = 6

    def _selected_component_versions(self, product) -> tuple[tuple, ...]:
        """该产品**当前要刷**的组件及其已选版本（顺序恒为 CPLD → 固件）。

        同升时返回两项。它是"这一行到底刷什么"的唯一口径 —— 表格、门禁、生成计划
        都从这里取；三处各算一遍，算岔了就是错刷。

        实现委托 :func:`gui.firmware_table_state.selected_component_versions`。
        """
        from gui.firmware_table_state import selected_component_versions

        return selected_component_versions(
            product,
            self._selected_component,
            self._selected_versions,
            self._selected_versions_cpld,
        )

    def _versions_for(self, product, component) -> tuple[str, ...]:
        """该产品目录下**属于该组件**的已入库版本（最新的在前）。

        必须按组件过滤：同一产品目录里固件包与 CPLD 包各是一个版本目录，混在一起
        会让用户选到"另一个组件的包"，直到「生成计划」才报 manifest 不匹配 —— 错误
        发生在离选择很远的地方。仓库读不到（索引没建 / 被删）时退回未过滤列表：这是
        **只读展示**，不得反噬刷新（与 ``_activation_of`` 同一口径）。

        **一次刷新内走备忘**：同一 (型号, 组件) 会被问三遍（两列下拉 + 状态格），而
        ``versions_of`` 要列目录、``manifest_of_product`` 要解析路径 —— 24 个型号合计
        48 次调用实测 123 ms，全落在主线程上（2026-10-29）。备忘由
        :meth:`_refresh_firmware_table` 在 try/finally 里建立与销毁，所以上传固件之后
        必然重新算，不会读到旧结果。
        """
        root = as_path(self.firmware_edit.text())
        if root is None:
            return ()
        memo = self._versions_memo
        if memo is not None:
            hit = memo.get((product.key, component))
            if hit is not None:
                return hit
        from firmware_manager.catalog import versions_of
        from firmware_manager.product_scope import manifest_of_product

        versions = tuple(versions_of(root, product))
        if not versions:
            result: tuple[str, ...] = ()
        else:
            try:
                repo = self._display_firmware_repo(root)
                result = tuple(
                    version
                    for version in versions
                    if manifest_of_product(repo, root, product, version, component=component)
                    is not None
                )
            except Exception:  # noqa: BLE001 - 只读展示，读不到就不过滤
                result = versions
        # 一份都没匹配上 = 该组件确实没包 → 返回空（**不退回全列表**：那会让人以为能选）
        if memo is not None:
            memo[(product.key, component)] = result
        return result

    def _version_combo(self, product, component):
        """某一组件的「目标版本」下拉；不属于当前组件时**禁用并写明原因**。

        控件构造委托 :func:`gui.firmware_table_view.version_combo`（无状态、可单独测）。
        """
        from firmware_manager.constants import Component, components_of_selection

        from gui.firmware_table_view import version_combo

        store = (
            self._selected_versions_cpld if component is Component.CPLD else self._selected_versions
        )
        return version_combo(
            product,
            component,
            enabled=component in components_of_selection(self._selected_component),
            versions=self._versions_for(product, component),
            store=store,
            root=as_path(self.firmware_edit.text()),
            on_picked=lambda text: self._on_version_picked(product.key, text, component=component),
        )

    def _set_activation_cell(self, table, row: int, product) -> None:
        """写「生效方式」格：单组件 → 只读 item；同升 → 两个只读标签**并排**。

        控件构造委托 :func:`gui.firmware_table_view.set_activation_cell`（无状态、可单独测）。
        """
        from gui.firmware_table_view import set_activation_cell

        set_activation_cell(
            table,
            row,
            self._COL_ACTIVATION,
            picked=self._selected_component_versions(product),
            activation_of=lambda component, version: self._activation_of(
                product, version, component=component
            ),
            activation_item_factory=self._activation_item,
        )

    def _refresh_firmware_table(self) -> None:
        """第 2 步的表格：一行一个选中产品，下拉选「目标版本」与「机器是否重启」。

        * **目标版本**：该产品目录下已入库的版本（最新的在最上面），必选。
        * **机器是否重启**：操作员的决策（执行期唯一口径）。
        * **生效方式**：固件声明的（``hot_apply`` / ``reboot_required`` /
          ``power_cycle_required``），**只读展示**。它回答的是另一个问题 ——
          "选「是」到底够不够"：声明 ``power_cycle_required`` 的卡普通重启不生效，
          刷完版本照样不变，必须在 BMC 上断电冷启动（见
          :mod:~firmware_manager.core.activation）。两列并排，刷之前就看得见。

        版本下拉的内容来自"该产品目录下已入库的版本"，所以上传完固件它就会变长 ——
        这正是"固件版本选择（上传后显示）"的落地方式。**每组件一列**（2026-10-16 同升）：
        固件与 CPLD 是两份独立的包、两个独立版本号，一列装不下两件事。
        """
        from gui.firmware_table_state import can_append_rows, table_stamp

        root = as_path(self.firmware_edit.text())
        products = self._chosen_products()
        table = self.firmware_table
        stamp = table_stamp(
            products,
            self._selected_component,
            root,
            self._selected_versions,
            self._selected_versions_cpld,
        )

        # **只追加新行**的快路径（判定条件见 firmware_table_state.can_append_rows）。
        # 勾第 N 个型号时不必把前 N-1 行推倒重来：重建的代价按行数线性上涨
        # （每行 3 个 setCellWidget 实测约 3.6 ms），勾到第 24 个型号时单次点击
        # 要 237 ms，全是主线程卡顿（2026-10-29 实测）。
        previous = self._firmware_table_stamp
        if can_append_rows(previous, stamp, table.rowCount()):
            todo = products[len(previous[0]) :]
        else:
            table.setRowCount(0)
            # 行号映射每刷新一次重建：改「目标版本」时据此**只重画那一行的生效方式格**，
            # 不整表重建（见 ``_update_activation_cell``）。
            self._firmware_row_of = {}
            todo = products
        # 备忘只在本次刷新内有效：try/finally 保证建表中途抛异常也不会把它留在字段上
        # （否则下一次刷新会读到旧版本）。
        outer_memo = self._versions_memo
        self._versions_memo = {}
        try:
            self._fill_firmware_rows(todo)
        finally:
            self._versions_memo = outer_memo
        self._firmware_table_stamp = stamp

        if products:
            self.firmware_summary.setText(f"已选 {len(products)} 个产品型号")
        else:
            self.firmware_summary.setText("尚未选择产品型号")
        self._refresh_step2_title()

    def _fill_firmware_rows(self, products) -> None:
        """逐行铺第 2 步的表格（由 :meth:`_refresh_firmware_table` 调用）。

        拆出来的唯一理由是让上面那个方法**只有一个入口**：备忘的建立与销毁要包住
        整段建表逻辑（含中途抛异常），混在同一个函数里就得把整段再缩进一层。
        """
        from firmware_manager.constants import Component
        from gui.firmware_table_state import activation_severity, reboot_tooltip

        table = self.firmware_table

        for product in products:
            row = table.rowCount()
            table.insertRow(row)
            self._firmware_row_of[product.key] = row
            table.setItem(row, self._COL_PRODUCT, QTableWidgetItem(product.label))
            # 「固件目录」是**客户可见**列：真实厂商名烙在路径段里（``ib/Sugon/…``），
            # 而它不经日志出口（正则洗不到），必须用展示层 ``firmware_dir_display`` 换掉厂商段。
            table.setItem(row, self._COL_DIR, QTableWidgetItem(product.firmware_dir_display))

            # 两列版本并排：哪一列可编辑由「升级组件」决定，不适用的那列灰显 + 占位符。
            table.setCellWidget(
                row, self._COL_FIRMWARE_VERSION, self._version_combo(product, Component.FIRMWARE)
            )
            table.setCellWidget(
                row, self._COL_CPLD_VERSION, self._version_combo(product, Component.CPLD)
            )

            # 回滚功能已停用（2026-09-29）：不再提供「回滚版本」下拉列。
            # ---- 回滚版本（可空）----
            # rollback_combo = QComboBox()
            # rollback_combo.addItem(_NO_ROLLBACK_LABEL)
            # if versions:
            #     rollback_combo.addItems(list(versions))
            #     chosen_rb = self._selected_rollback.get(product.key, "")
            #     if chosen_rb and chosen_rb in versions:
            #         rollback_combo.setCurrentText(chosen_rb)
            #     else:
            #         rollback_combo.setCurrentText(_NO_ROLLBACK_LABEL)
            #         self._selected_rollback.pop(product.key, None)
            #     rollback_combo.setToolTip(
            #         "可留空。选中某一版 = 刷失败时用仓库里的这一版把卡刷回去；\n"
            #         "留空 = 按目标固件自带的回滚声明走（§10.3）。\n"
            #         "⚠ 只有当这一版**等于设备当前版本**时才会被采用，"
            #         "否则仍按决策表退化（防止把卡刷成第三个版本）。"
            #     )
            # else:
            #     rollback_combo.setEnabled(False)
            #     rollback_combo.setToolTip("还没有已入库固件，无法指定回滚版本")
            # rollback_combo.currentTextChanged.connect(
            #     lambda text, key=product.key: self._on_rollback_version_picked(key, text)
            # )
            # table.setCellWidget(row, 3, rollback_combo)

            # ---- 机器是否重启（逐产品，**必选**，不放回退默认）----
            # 它与该行的固件/版本同属"这批刷什么"的决策，故做成**每行一选**而不是全局开关：
            # 不同产品的固件对"刷完要不要重启才生效"的要求本就不同（有的刷完即生效，
            # 有的必须重启）。不给默认值 —— 猜错两个方向都有代价（该重启不重启 → 新固件
            # 不生效；不该重启却重启 → 白停一次机），故必须由人显式选。
            reboot_combo = QComboBox()
            reboot_combo.addItem("请选择…（必选）", None)
            reboot_combo.addItem("是", True)
            reboot_combo.addItem("否", False)
            chosen_reboot = self._selected_reboot.get(product.key)
            if chosen_reboot is not None:
                reboot_combo.setCurrentIndex(reboot_combo.findData(chosen_reboot))
            # 生效方式 = **本行固件声明的**（只读展示）。它与「机器是否重启」
            # （操作员选的）是同一次决策的两个面：刷之前就要让人看见"普通重启够不够"。
            # 生效方式按**本次要刷的组件**取，同升时取最严的那个：这一列要回答的是
            # "普通重启够不够"，只要有一个组件要断电冷启动，答案就是不够。
            picked = self._selected_component_versions(product)
            # 生效方式取**最严**的那个：这一列要回答的是"普通重启够不够"，只要有一个
            # 组件要断电冷启动，答案就是不够（档位定义见 firmware_table_state）。
            activation = (
                max((act for _, act in picked), key=activation_severity) if picked else None
            )
            reboot_combo.setToolTip(
                reboot_tooltip(
                    activation,
                    ac_power_off_timeout=self._ac_power_off_timeout_seconds(),
                    reboot_timeout=self._reboot_timeout_seconds(),
                )
            )
            reboot_combo.currentIndexChanged.connect(
                lambda _index, key=product.key, box=reboot_combo: self._on_reboot_picked(
                    key, box.currentData()
                )
            )
            table.setCellWidget(row, self._COL_REBOOT, reboot_combo)

            # ---- 生效方式（只读）---- 同升时并排两个（每组件一格）
            self._set_activation_cell(table, row, product)

            if picked:
                if len(picked) == 1:
                    text = f"✓ 可选 {len(self._versions_for(product, picked[0][0]))} 个版本"
                else:
                    from firmware_manager.constants import COMPONENT_LABELS

                    text = "✓ 同升：" + "，".join(
                        f"{COMPONENT_LABELS[item]} {len(self._versions_for(product, item))} 个"
                        for item, _ in picked
                    )
                table.setItem(row, self._COL_STATUS, QTableWidgetItem(text))
            else:
                item = QTableWidgetItem("✗ 未上传固件")
                item.setForeground(Qt.GlobalColor.red)
                item.setToolTip("先点「上传固件」把 .bin 入库")
                table.setItem(row, self._COL_STATUS, item)

    # ------------------------------------------------------------------ #
    # 第 2 步「生效方式」：把"普通重启够不够"在动手之前说清楚
    # ------------------------------------------------------------------ #
    def _activation_of(self, product, version: str, component=None):
        """该产品在**选定版本 + 组件**下声明的生效方式；读不到返回 ``None``（不猜、不弹框）。

        与"生成计划"共用 :func:~firmware_manager.product_scope.manifest_of_product
        按 ``source_path`` 精确取 —— 界面选了哪一版，就按哪一版的 manifest 说生效方式。

        **刻意不调 ``_require_ctx``**：这是表格重画上的只读查询，而它会建库并弹框；
        仓库索引坏了应由「生成计划 / 上传固件」那条明确的路径去报。
        """
        root = as_path(self.firmware_edit.text())
        if root is None or not version:
            return None
        from firmware_manager.product_scope import manifest_of_product

        try:
            repo = self._display_firmware_repo(root)
            manifest = manifest_of_product(repo, root, product, version, component=component)
        except Exception:  # noqa: BLE001 - 展示层读不到就少一列信息，不得反噬刷新
            return None
        return None if manifest is None else manifest.effective_activation

    def _display_firmware_repo(self, root):
        """展示用的固件仓库：有 ``AppContext`` 就用它的分键缓存，否则现建一个并缓存。

        没有 ctx 也得能读：用户常在**扫描之前**就先挑产品型号，而 ``AppContext``
        要到扫描 / 生成计划才建。这里既不能走 ``_require_ctx``（建库 + 弹框），
        也不能每刷一行就整仓 ``rglob`` 一遍 —— 故按仓库根缓存。
        """
        ctx = self._ctx
        if ctx is not None:
            return ctx.firmware_repo_at(root)
        key = Path(root)
        cached = self._display_firmware_repos.get(key)
        if cached is None:
            from firmware_manager.config import load_settings
            from firmware_manager.firmware_repo import FirmwareRepository

            cached = FirmwareRepository(
                key, settings=load_settings(as_path(self.settings_edit.text()))
            )
            self._display_firmware_repos[key] = cached
        return cached

    def _activation_item(self, activation) -> QTableWidgetItem:
        """「生效方式」格（只读）。断电冷启动标红：它决定刷完还要不要再来一趟。

        控件构造委托 :func:`gui.firmware_table_view.activation_item`（无状态、可单独测）。
        """
        from gui.firmware_table_view import activation_item

        return activation_item(
            activation,
            ac_power_off_timeout=self._ac_power_off_timeout_seconds(),
            reboot_timeout=self._reboot_timeout_seconds(),
        )

    def _update_activation_cell(self, product_key: str) -> None:
        """「目标版本」改了 → **只重画那一行**的生效方式格（同升两列都要重算）。

        不能整表重建：调用者是版本下拉**自己的信号处理函数**
        （``_on_version_picked``），在信号里 ``setRowCount(0)`` 会把正在发信号的
        控件删掉。
        """
        row = self._firmware_row_of.get(product_key)
        product = self._catalog.get(product_key) if self._catalog is not None else None
        if row is None or product is None or row >= self.firmware_table.rowCount():
            return
        self._set_activation_cell(self.firmware_table, row, product)

    def _refresh_distribute_label(self) -> None:
        """把"传送到哪个目录"写在勾选框旁边 —— 用户不该为了确认目录去翻配置文件。"""
        self.distribute_dir_label.setText(
            f"（目标机目录：{self._distribute_dir_default()}　可在「参数设置」里改）"
        )

    def _refresh_estimate_label(self, ctx=None, *, devices: list[dict] | None = None) -> None:
        """刷新第 3 步的"预估"一行（选好产品 / 扫描完就会给出数字）。

        ``firmware_bytes`` 与 ``network_kbps`` **必须一起传**：``estimate_batch`` 的墙钟取
        ``max(并发模型, 传输窗口)``，漏掉这两个参数就等于把传输窗口当 0 —— 标签上会显示
        "整批约 27 分"，而同一批字节在链路上要传 1 小时 56 分，与预检报的数字自相矛盾
        （2026-10-03 现场）。带宽口径与预检同源（自动实测优先）。
        """
        from firmware_manager.bandwidth import effective_kbps, load_samples
        from firmware_manager.estimates import (
            estimate_batch,
            estimate_device_seconds,
            format_duration,
            format_kbps,
        )

        ctx = ctx or self._ctx
        root = as_path(self.firmware_edit.text())
        if ctx is None or root is None:
            return
        if devices is None:
            try:
                _, devices = self._scan_scope(ctx)
            except Exception:  # noqa: BLE001 - 估算失败不该影响主流程
                return

        settings = ctx.settings
        reboot = self._reboot_after_any()
        size = self._firmware_bytes(ctx, root)
        single = estimate_device_seconds(
            firmware_bytes=size, reboot_required=reboot, settings=settings
        )
        kbps, _source = effective_kbps(
            configured=getattr(settings.execution, "network_kbps", 0) or 0,
            samples=load_samples(ctx.layout.root),
        )
        per_host: dict[str, int] = {}
        for row in devices:
            per_host[row["host_id"]] = per_host.get(row["host_id"], 0) + single.total
        batch = estimate_batch(
            per_device_seconds=[single.total] * max(len(devices), 1),
            per_host_device_counts=list(per_host.values()) or None,
            max_hosts=getattr(settings.execution, "max_hosts", 10),
            max_devices_per_host=getattr(settings.execution, "max_devices_per_host", 1),
            firmware_bytes=size,
            network_kbps=kbps,
        )
        if not devices:
            self.estimate_label.setText("预估：当前范围内没有待升级设备")
            return
        text = (
            f"预估：{len(per_host)} 台主机 / {len(devices)} 台设备，"
            f"单台约 {format_duration(single.total)}，整批约 {format_duration(batch.total_seconds)}"
            f"（并发 {batch.max_hosts} 台 × 单机 {batch.max_devices_per_host} 设备）"
        )
        # 传输窗口压过并发模型时，必须说清"这批活是被带宽卡住的" ——
        # 否则用户看到"并发 10 台却要 2 小时"会以为工具算错了。
        if batch.transfer_seconds >= batch.waves * batch.longest_host_seconds:
            text += f"；其中传输约 {format_duration(batch.transfer_seconds)}，瓶颈是带宽"
        self.estimate_label.setText(text)
        self.estimate_label.setToolTip(
            f"单台口径：{single.render()}\n"
            f"带宽口径：{format_kbps(kbps)}（自动实测优先；只影响整批耗时里的传输部分）\n"
            "估算只用于排队与分批，实际耗时受目标机负载与网络影响；"
            "改「参数设置」里的超时/并发会同步影响这里的数字。"
        )

    def _refresh_log_host_filter(self) -> None:
        """主机过滤器选项跟随日志内容增长（只在集合变化时重建，避免每行都刷）。"""
        if not hasattr(self, "log_host_combo"):
            return
        keys = tuple(self._log_buckets.keys())
        if keys == getattr(self, "_log_filter_keys", None):
            return
        self._log_filter_keys = keys
        previous = self._log_filter_key()
        self.log_host_combo.blockSignals(True)
        self.log_host_combo.clear()
        self.log_host_combo.addItem("全部主机 / 设备", "")
        for key in keys:
            if key == _LOG_GLOBAL:
                self.log_host_combo.addItem("(全局：配置 / 仓库 / 汇总)", key)
                continue
            label = self._host_labels.get(key) or key
            self.log_host_combo.addItem(f"{label}（{key}）", key)
        index = self.log_host_combo.findData(previous)
        self.log_host_combo.setCurrentIndex(index if index >= 0 else 0)
        self.log_host_combo.blockSignals(False)

    def _refresh_log_jobs(self) -> None:
        """刷新"查看"下拉：实时 + ``logs/`` 下的历史 Job。"""
        if not hasattr(self, "log_source_combo"):
            return
        previous = self.log_source_combo.currentData()
        jobs: list[str] = []
        if self._ctx is not None:
            logs_root = self._ctx.layout.root / "logs"
            if logs_root.is_dir():
                jobs = sorted(
                    (child.name for child in logs_root.iterdir() if child.is_dir()),
                    reverse=True,
                )
        self.log_source_combo.blockSignals(True)
        self.log_source_combo.clear()
        self.log_source_combo.addItem("（本次运行 · 实时）", "")
        for job_id in jobs:
            self.log_source_combo.addItem(f"历史 Job：{job_id}", job_id)
        index = self.log_source_combo.findData(previous)
        self.log_source_combo.setCurrentIndex(index if index >= 0 else 0)
        self.log_source_combo.blockSignals(False)

    def _refresh_log_filter_options(self) -> None:
        """日志页的手动刷新：重扫历史 Job 列表 + 重建主机过滤器。"""
        self._refresh_log_jobs()
        self._log_filter_keys = None
        self._refresh_log_host_filter()
        self._render_log_view()
        self._set_status("日志列表已刷新")

    def _refresh_execution_view_from_rows(self) -> None:
        """用累加器 ``_exec_rows`` 重画『任务执行』页与底部进度条。

        **为什么不再走 ``progress.json`` 轮询**：Job 级快照只在**收口时**
        （``Core.finalize_job``）整份落盘，执行**进行中**它并不存在
        （设备级快照虽由 ``StateManager`` 每次推进实时写，但 GUI 另有更快的信号可用）；
        而信号是**事件驱动**的，不必等下一个轮询周期，也不会在并行写期去争 WAL 锁（§23）。
        三路信号（``roster`` 初始点名 / ``task_progress`` 每一步 / ``task_done`` 闭环）
        共同喂 ``_exec_rows``，足以驱动"哪些设备、到哪一步、完成几台"。
        """
        devices = [self._exec_device_row(row) for row in self._exec_rows.values()]
        total = len(devices)
        if not total:
            self._refresh_execution_view({})
            return
        # 分子按**已越过 flash 的台数**算，不是按终态算。
        #
        # 现场口径："第一张卡刷写结束后，应该显示 1/2 完成"。而一张卡 flash 成功之后
        # 通常还要等本机其他设备一起重启、再校验版本 —— 那段时间里它既不是终态、
        # 也没在"刷写"，按终态计就会一直停在 0/2，看起来像进度条坏了。
        # 用 `_exec_percent >= _FLASH_DONE_PERCENT` 一刀切：flash 成功（含之后的
        # 等待重启/重启中/校验中）都算"已刷写完成"，与「进度」列显示的百分比同源。
        flushed = sum(
            1
            for d in devices
            if self._exec_percent(str(d.get("state") or "")) >= _FLASH_DONE_PERCENT
        )
        settled = sum(
            1
            for d in devices
            if self._is_terminal_success(str(d.get("state") or ""))
            or self._is_terminal_failure(str(d.get("state") or ""))
        )
        in_progress = max(total - settled, 0)
        remaining = max(total - flushed, 0)
        tail_hosts = self._pending_tail_hosts(devices)
        # 进度条按**逐设备百分比汇总**，不再按"已越过 flash 的台数"。
        #
        # 旧口径在只有 1 台设备时整段前置阶段（连接/预检/备份/传送/刷写）
        # 都停在 0/1 = 0%，直到 flash 返回才瞬间跳到 100% —— 现场反馈
        # "一键升级过程中进度条一直为 0%"正是这个。改用与「进度」列同源的
        # :meth:`_exec_percent` 求平均：单台设备也能看到 33%→53%→73%→80%→100%
        # 平滑推进。"N/M 已刷写"的台数口径不变（另存 `_progress_counts`）。
        self.progress.setRange(0, 100)
        self.progress.setValue(self._overall_progress_percent(devices))
        self._progress_counts = (flushed, total)
        self._set_progress_state(
            prefix=f"进度：{flushed}/{total} 已刷写，{in_progress} 进行中　",
            finished=flushed,
            total=total,
            unflashed=remaining,
            tail_hosts=tail_hosts,
            devices=devices,
        )
        self._refresh_execution_view(
            {
                "devices": devices,
                "devices_total": total,
                "finished": settled,
                "flushed": flushed,
                "in_progress": in_progress,
                "manual_actions": [],
            }
        )
        # 待人工处置清单也从同一份内存态刷新：日志里打了"转人工介入"，
        # 「升级 Job」页的清单与 Dashboard 的计数就必须同时有数（口径见
        # ``_manual_entries_from_exec_rows``）。
        self._update_manual_table(self._manual_entries_from_exec_rows())

    #: 执行期汇总刷新的去抖间隔（毫秒）：一次刷写里进度信号成串到达，合并突发。
    _EXEC_REFRESH_DEBOUNCE_MS = 200

    def _schedule_exec_view_refresh(self) -> None:
        """去抖地安排一次『任务执行』页**汇总**刷新。

        逐设备行由 ``_on_task_progress`` 就地增量更新（见 :meth:`_refresh_execution_row`）；
        进度条 / 环形图 / 事件流 / 待人工处置这些汇总每次都要全量算，成串信号各刷一次
        是纯浪费（还会每步打两条 label 查询），合并成一次。
        """
        timer = getattr(self, "_exec_refresh_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setSingleShot(True)
            timer.timeout.connect(self._refresh_execution_view_from_rows)
            self._exec_refresh_timer = timer
        timer.start(self._EXEC_REFRESH_DEBOUNCE_MS)

    def _cached_execution_hostnames(self, host_ids) -> dict[str, tuple[str, str]]:
        """``host_id → (展示名, IP)`` 的**会话级缓存**（只补查缺失的 id）。"""
        wanted = {str(h) for h in host_ids if h}
        if self._ctx is None:
            return self._execution_lookup_hostnames(wanted)
        cache = getattr(self, "_exec_hostname_cache", None)
        if cache is None:
            cache = self._exec_hostname_cache = {}
        missing = {h for h in wanted if h not in cache}
        if missing:
            cache.update(self._execution_lookup_hostnames(missing))
        return {h: cache.get(h, (h, "—")) for h in wanted}

    def _cached_execution_device_labels(self, device_ids) -> dict[str, str]:
        """``device_id → 产品型号`` 的**会话级缓存**（只补查缺失的 id）。"""
        wanted = {str(d) for d in device_ids if d}
        if self._ctx is None:
            return self._execution_lookup_device_labels(wanted)
        cache = getattr(self, "_exec_device_label_cache", None)
        if cache is None:
            cache = self._exec_device_label_cache = {}
        missing = {d for d in wanted if d not in cache}
        if missing:
            cache.update(self._execution_lookup_device_labels(missing))
        return {d: cache.get(d, "") for d in wanted}

    def _execution_display_records(
        self, devices: list[dict], hostnames: dict, device_models: dict
    ) -> list[dict]:
        """设备快照 → 每台一条**展示记录**（纯计算，不碰控件）。

        整表重建与就地增量更新共用这一套单元格口径 —— 分两条路各写一份格式化，
        迟早出现"增量更新后这一列和整表刷新不一样"。

        ``ac_hosts``（本批按 AC 完全掉电走的主机）在这里算**一次**再逐台下发：
        它是计划级判据，不该在每台设备的渲染里各查一遍。
        """
        reboot_overrides = self._reboot_state_overrides(devices)
        ac_hosts = self._ac_power_cycle_host_ids()
        return [
            self._execution_display_record(
                d, hostnames, device_models, reboot_overrides, ac_hosts=ac_hosts
            )
            for d in devices
        ]

    def _execution_display_record(
        self,
        d: dict,
        hostnames: dict,
        device_models: dict,
        reboot_overrides: dict,
        *,
        ac_hosts: set[str] | None = None,
    ) -> dict:
        """单台设备 → 展示记录（cells / 原始状态 / 原因 / 事件流条目）。

        ``ac_hosts=None`` 时现查（就地增量更新那一路只画一行，没必要让调用方先算整批）；
        查询结果按计划对象缓存，见 :meth:``_ac_power_cycle_host_ids``。
        """
        host_id = str(d.get("host_id") or "-")
        host_name, host_address = hostnames.get(host_id) or (host_id, "—")
        device_id = str(d.get("device_id") or "-")
        state = reboot_overrides.get(device_id) or str(d.get("state") or "—")
        # 本机按「AC 完全掉电」走时，重启三态要显示成「等待AC掉电」（见
        # ``presentation._AC_WAIT_STATES``）：平台对 AC 不下发任何命令，
        # 状态说"重启中"与事实相反 —— 现场会坐在工位等一个永远不会来的重启。
        if ac_hosts is None:
            ac_hosts = self._ac_power_cycle_host_ids()
        ac_wait = str(d.get("host_id") or "") in ac_hosts and str(state).upper() in _AC_WAIT_STATES
        state_cn = _exec_state_label(state, ac_power_off=ac_wait)
        error_code = str(d.get("error_code") or "")
        reason = str(d.get("error_message") or "")
        stage_started = str(d.get("stage_started_at") or "")
        # 产品型号按 device_id 精确取（一台主机多卡时 host 粒度的归并会张冠李戴）。
        model = device_models.get(device_id) or self._job_device_labels.get(device_id) or device_id
        # 「当前版本」= 更新前实测（original_version 基准，回退 current_version）；
        # 「目标版本」= 更新后实测（验证阶段回写进 current_version）。验证尚未回写时
        # current_version 仍等于更新前，此时「目标版本」回退为计划目标，避免进行中误读。
        pre_version = str(d.get("original_version") or d.get("current_version") or "")
        cur_version = str(d.get("current_version") or "")
        planned_version = str(d.get("target_version") or "")
        # 已回写实测（与更新前不同）→ 用实测；否则回退计划目标。
        post_version = (
            cur_version if cur_version and cur_version != pre_version else planned_version
        )
        cells = (
            host_name,
            host_address,
            model,
            pre_version or "—",
            post_version or "—",
            state_cn,
            # 这一列原先渲染的是 attempt（升级尝试次数），于是整个执行期间恒为 0；
            # 它该回答的是"这台到哪一步了"，所以直接给状态百分比。
            f"{self._exec_percent(state)}%",
        )
        # 事件流取 stage_started_at + state + error_code + 原因（最新倒序）。
        detail = " ".join(part for part in (_error_code_label(error_code), reason) if part)
        return {
            "key": (str(d.get("host_id") or ""), str(d.get("device_id") or "")),
            "cells": cells,
            "raw_state": state,
            "state_label": state_cn,
            "reason": reason,
            "ac_wait": ac_wait,
            "event": (stage_started, state, f"{host_name} · {model} {detail}".strip()),
        }

    def _write_execution_table(self, records: list[dict]) -> None:
        """把展示记录写进『任务执行』表：**行集合未变时只改变化的行**。"""
        table = self.execution_server_table
        keys = [rec["key"] for rec in records]
        # 渲染签名带上 ``ac_wait``：它只改状态色与 tooltip、不改 cells，
        # 不带上就会漏刷（计划换成 AC 之后，那一行看着还是旧的「重启中」）。
        sigs = [(rec["cells"], rec["raw_state"], rec["reason"], rec["ac_wait"]) for rec in records]
        if getattr(self, "_exec_render_keys", None) == keys and table.rowCount() == len(keys):
            previous = getattr(self, "_exec_render_sigs", None) or []
            for index, sig in enumerate(sigs):
                if index < len(previous) and previous[index] == sig:
                    continue
                rec = records[index]
                self._write_execution_row(
                    table, index, rec["cells"], rec["raw_state"], rec["reason"], rec["ac_wait"]
                )
            self._exec_render_sigs = sigs
            return
        # 行集合变了（首个 roster / 重置 / 追加设备）：整表重建一次，并记住渲染签名。
        self._fill_table(table, [rec["cells"] for rec in records])
        for index, rec in enumerate(records):
            self._color_execution_row(table, index, rec["raw_state"], rec["reason"], rec["ac_wait"])
        self._exec_render_keys = keys
        self._exec_render_sigs = sigs
        # 行级就地更新按 key 查行号：与 ``_exec_render_keys`` 同生命周期一起维护，
        # 免得每条进度事件线性 ``index()``。
        self._exec_render_index = {render_key: number for number, render_key in enumerate(keys)}

    def _write_execution_row(
        self, table, index: int, cells, raw_state: str, reason: str, ac_wait: bool = False
    ) -> None:
        """就地重画一行：整行替换单元格 + 重上状态色 / tooltip。"""
        for column, value in enumerate(cells):
            table.setItem(index, column, _table_item(str(value)))
        self._color_execution_row(table, index, raw_state, reason, ac_wait)

    def _color_execution_row(
        self, table, index: int, raw_state: str, reason: str, ac_wait: bool = False
    ) -> None:
        """状态列上色 + tooltip（**按原始状态名判定**，翻译名永不等于英文常量）。

        ``ac_wait=True``：这一行正在等现场 AC 掉电 —— tooltip 换成**等待口径说明**
        （平台不下发命令 + 两段预算），而不是只贴一句错误原因（此时通常还没有原因）。
        """
        item = table.item(index, 5)
        if item is None:
            return
        if ac_wait:
            hint = _ac_power_off_wait_hint(
                self._ac_power_off_timeout_seconds(), self._reboot_timeout_seconds()
            )
            item.setToolTip(f"{hint}\n\n{reason}" if reason else hint)
        elif reason:
            item.setToolTip(f"{_exec_state_label(raw_state)}：{reason}")
        if self._is_terminal_success(raw_state):
            item.setForeground(QColor(COLORS["success"]))
        elif self._is_terminal_failure(raw_state):
            item.setForeground(QColor(COLORS["danger"]))
        elif ac_wait:
            # "要现场去拔电"是**需要动作**的状态，用提醒色：灰色会让人以为在自动等待。
            item.setForeground(QColor(COLORS["warn"]))
        elif _exec_state_label(raw_state) in {"刷写中", "执行中"}:
            item.setForeground(QColor(COLORS["primary"]))
        else:
            item.setForeground(QColor(COLORS["muted"]))

    def _refresh_execution_row(self, key: tuple[str, str]) -> bool:
        """只重画累加器里 key 对应的一行（实现见 :mod:`gui.exec_row_state`）。"""
        return _refresh_execution_row(self, key)

    def _refresh_execution_view(self, payload: dict) -> None:
        """把一份设备快照写入『任务执行』页签。

        数据来源是 ``payload["devices"]``。历史设计上它来自 :class:`ProgressWriter`
        写的 ``progress.json``；现由 :meth:`_refresh_execution_view_from_rows` 用
        ``task_done`` / ``roster`` 信号累加出的行构造。设备行只显示快照里有的字段；
        主机名/型号由会话级缓存补齐（见 :meth:`_cached_execution_hostnames`）。
        """
        devices = list(payload.get("devices") or [])
        if not devices:
            # 空态：清空表格 / 环形图 / 事件流 / 侧栏，让上一次快照不留残影
            self.execution_server_table.setRowCount(0)
            self.execution_event_list.clear()
            if hasattr(self, "execution_command_list"):
                self.execution_command_list.clear()
            self._exec_events.clear()
            self.execution_chart.set_data(success=0, in_progress=0, failed=0)
            self.execution_empty_label.setVisible(True)
            # 行集合已清空：增量渲染缓存一并作废，下一批设备必须走整表重建。
            self._exec_render_keys = None
            self._exec_render_sigs = []
            self._exec_render_index = {}
            return
        self.execution_empty_label.setVisible(False)

        # 三段计数
        success = failed = in_progress = 0
        for d in devices:
            state = str(d.get("state") or "")
            if self._is_terminal_success(state):
                success += 1
            elif self._is_terminal_failure(state):
                failed += 1
            else:
                in_progress += 1
        self.execution_chart.set_data(success=success, in_progress=in_progress, failed=failed)

        # 主机名 / IP / 型号补齐：会话级缓存，重复刷新不再各打一次查询（见
        # :meth:`_cached_execution_hostnames` / :meth:`_cached_execution_device_labels`）。
        hostnames = self._cached_execution_hostnames({d.get("host_id") for d in devices})
        device_models = self._cached_execution_device_labels(
            {str(d.get("device_id") or "") for d in devices}
        )

        # 每台设备 → 一条展示记录；整表重建与就地增量更新共用同一套单元格口径
        # （见 :meth:`_execution_display_records`）。``events`` 与记录同源，供事件流列表。
        records = self._execution_display_records(devices, hostnames, device_models)
        # 事件流与状态列**同一份翻译**：AC 等待显示「等待AC掉电」，不再回落到「重启中」。
        events = [(rec["event"], rec["state_label"]) for rec in records]
        # **就地增量**：行集合与上次一致时只改真正变了的行，不再 setRowCount(0)
        # 逐行重建（一次刷写里 ``task_progress`` 会把同一台设备推进几十步）。
        self._write_execution_table(records)

        # 事件流列表（倒序，最新在上）：**按内容签名跳过无变化重建**。
        _render_execution_event_list(
            self.execution_event_list, events, self._is_terminal_success, self._is_terminal_failure
        )

    def _refresh_execution_settings_strip(self) -> None:
        """把 settings 里的并行度 + 当前计划的重启决策写到页签底部状态行。

        并行度来自 settings；「验证重启」反映**当前计划**是否会在刷写后重启
        （计划条目 ``reboot_after_upgrade``，操作员在第 2 步逐产品盖章，与执行期同源）。
        计划变更（生成 / 重置）后需重调本方法刷新。
        """
        if self._ctx is None:
            return
        if not hasattr(self, "exec_verify_label"):
            return
        s = self._ctx.settings
        exec_cfg = getattr(s, "execution", None)
        max_hosts = getattr(exec_cfg, "max_hosts", None) if exec_cfg else None
        if max_hosts:
            self.exec_parallel_label.setText(str(max_hosts))
        # 回滚功能已停用：不再显示「自动回滚」状态。
        # max_rb = getattr(exec_cfg, "max_rollback_attempts", None) if exec_cfg else None
        # if max_rb is not None:
        #     self.exec_rollback_label.setText("已启用" if max_rb > 0 else "关闭")
        #     self.exec_rollback_label.setStyleSheet(
        #         f"color: {COLORS['success']};" if max_rb > 0 else f"color: {COLORS['muted']};"
        #     )
        # 变更窗口指标位已随 build.py 一并移除，不再展示占位。
        # 验证重启：任一条计划条目要重启即算「重启」；尚未生成计划时显示占位「—」，
        # 不假装「不重启」（避免把"还没定"误读成"确定不重启"）。
        document = getattr(self, "_plan_document", None)
        if document is None:
            self.exec_verify_label.setText("—")
            self.exec_verify_label.setStyleSheet(f"color: {COLORS['muted']};")
        else:
            needs_reboot = any(
                getattr(entry, "reboot_after_upgrade", False) for entry in document.plans
            )
            self.exec_verify_label.setText("重启" if needs_reboot else "不重启")
            self.exec_verify_label.setStyleSheet(
                f"color: {COLORS['warn']};" if needs_reboot else f"color: {COLORS['muted']};"
            )
        # 「AC掉电等待」指标位与上面同一个刷新时机：计划变了（新增/去掉 AC 条目），
        # 等待口径与提示文案也要跟着变，不能等下一次状态推进才更新。
        self._refresh_ac_wait_strip()

    def _timeout_seconds(self, field_name: str, default: int) -> int:
        """从 ``settings.timeout.<field_name>`` 取秒数；读不到退回 Core 默认值。

        **不在这里另写数字**：数值的唯一归属是 ``constants``（settings.yaml 只做覆盖）。
        界面显示的每一段上限必须与 ``runner._wait_until_reachable`` 真正等的那个数
        **同源**，否则就是两个真相。
        """
        ctx = self._ctx
        settings = getattr(ctx, "settings", None) if ctx is not None else None
        value = getattr(getattr(settings, "timeout", None), field_name, None)
        try:
            return int(value) if value is not None else int(default)
        except (TypeError, ValueError):
            return int(default)

    def _reboot_timeout_seconds(self) -> int:
        """``timeout.reboot_timeout`` —— **确认断电之后**等回环上电的预算（默认 900 秒）。

        它**只**管第二段：等现场拔电那一段用 :meth:`_ac_power_off_timeout_seconds`
        （2026-10-27 拆分）。两者不可混用 —— 混用会把“等拔电”报成 15 分钟，
        而实际允许 60 分钟。
        """
        from firmware_manager.constants import DEFAULT_REBOOT_TIMEOUT_SECONDS

        return self._timeout_seconds("reboot_timeout", DEFAULT_REBOOT_TIMEOUT_SECONDS)

    def _ac_power_off_timeout_seconds(self) -> int:
        """``timeout.ac_power_off_timeout`` —— **等现场拔电**的预算（默认 3600 秒 = 60 分钟）。

        与 ``reboot_timeout`` 是两段独立预算：拔电是人的动作（慢），回环是机器的事；
        调大本项**不会**放宽确认离线后的回环等待。界面上必须把两段的数分别报出来。
        """
        from firmware_manager.constants import DEFAULT_AC_POWER_OFF_TIMEOUT_SECONDS

        return self._timeout_seconds("ac_power_off_timeout", DEFAULT_AC_POWER_OFF_TIMEOUT_SECONDS)

    def _ac_power_cycle_host_ids(self) -> set[str]:
        """本批次**按「AC 完全掉电」走**的主机集合（计划期盖章，执行期只读计划）。

        判据复用 Core 的 :func:``host_ac_power_cycle_hosts``（同机取并集：一台机器只要有
        一张卡声明 AC，整机按 AC 走）—— **不在这里另写一份**，"哪台机器要拔电"只有
        一个真源，界面与执行器必须给同一个答案。

        结果按**计划对象身份**缓存：``_plan_document`` 每次生成 / 编辑都是新对象，缓存
        随之失效，不会把上一版计划的重启决策留到这一版。
        """
        document = getattr(self, "_plan_document", None)
        if document is None:
            return set()
        cached = getattr(self, "_ac_host_ids_cache", None)
        if cached is not None and cached[0] is document:
            return cached[1]
        from firmware_manager.core.planner.reboot_policy import host_ac_power_cycle_hosts

        try:
            hosts = host_ac_power_cycle_hosts(list(getattr(document, "plans", ()) or ()))
        except (AttributeError, TypeError):
            # 计划对象缺字段（测试替身 / 未成形的历史快照）：按"没有 AC 主机"处理 ——
            # 退回既有的「重启中」文案，绝不凭空断言某台机器要拔电。
            return set()
        self._ac_host_ids_cache = (document, hosts)
        return hosts

    def _ac_wait_hosts(self) -> dict[str, tuple[float, str]]:
        """正在等 AC 掉电的主机 → （**本段起点墙钟**, 段别）。

        段别按设备**自身状态**分：``REBOOTING`` = ``"down"``（等现场拔电），
        ``WAIT_REBOOT`` / ``RECONNECT`` = ``"up"``（已确认断电，等系统起来）。Core 的
        下行门观测到离线才换挡，界面据此把两段分开说、并让秒表按新一段重新起算 ——
        两段共用一个"已等待"时（2026-10-24 现场 JOB-20261024T010313），现场拔完电只看到
        一个不断增长的数，分不清"工具还没看见掉电"与"已经看见、正在等系统起来"。

        只认设备**自身**的状态，不看同机展示态覆盖（``_reboot_state_overrides``）：
        AC 等待的起点是本机第一条 Task 走进 ``REBOOTING`` / ``WAIT_REBOOT`` 的那一刻；
        同机兄弟卡被覆盖成同一文案时，它们自己的状态还停在 ``REBOOT_PENDING`` ——
        拿它们的打表时刻会把"等拔电"的起点算早好几步（错报成"已经等很久了"）。
        """
        ac_hosts = self._ac_power_cycle_host_ids()
        if not ac_hosts:
            return {}
        waiting: dict[str, tuple[float, str]] = {}
        for (host_id, device_id), row in self._exec_rows.items():
            if host_id not in ac_hosts:
                continue
            payload = row or {}
            state = str(payload.get("final_state") or payload.get("state") or "").upper()
            if state not in _AC_WAIT_STATES:
                continue
            since = self._device_state_since.get((host_id, device_id))
            if since is None:
                continue
            segment = "up" if state in _AC_BOOT_STATES else "down"
            current = waiting.get(host_id)
            if current is None or since < current[0]:
                waiting[host_id] = (since, segment)
        return waiting

    def _refresh_ac_wait_strip(self, *, idle: bool = False) -> None:
        """执行页底部「AC掉电等待」指标位：正在等拔电 / 等回环时**每秒走表**（按段说清在等什么）。

        由 ``_tick_elapsed`` 驱动（与「已用 / 预计剩余」同一块表）。

        显示"**已等待** + 当前那一段的上限"而**不显示剩余**：第二段预算的起点是
        "观测到主机离线"，那一刻发生在执行器内部（``_wait_until_reachable`` 的下行门），
        界面在此之前无从得知 —— 硬编倒计时会在拔电后立刻算错。两段的预算**不同额**
        （等拔电默认 60 分钟 / 等回环默认 15 分钟），口径见
        ``presentation._ac_power_off_elapsed_text``。

        ``idle=True``：**无条件**归零。执行收口时最后一帧很可能仍停在 ``WAIT_REBOOT``
        （超时 / 取消都走这条路径），那时读出来的 host 状态已经是旧账 —— 秒表停了还留着
        "已等待 N 分"会让现场以为工具仍在等拔电。
        """
        label = getattr(self, "exec_ac_wait_label", None)
        if label is None:
            return
        down_timeout = self._ac_power_off_timeout_seconds()
        reboot_timeout = self._reboot_timeout_seconds()
        label.setToolTip(_ac_power_off_wait_hint(down_timeout, reboot_timeout))
        waiting = {} if idle else self._ac_wait_hosts()
        if not waiting:
            label.setText("—")
            label.setStyleSheet(f"color: {COLORS['muted']};")
            return
        import time as _time

        elapsed = max(_time.monotonic() - min(since for since, _seg in waiting.values()), 0.0)
        down = sum(1 for _since, seg in waiting.values() if seg == "down")
        label.setText(
            _ac_power_off_elapsed_text(
                elapsed,
                down_timeout,
                reboot_timeout,
                hosts=len(waiting),
                down=down,
                booting=len(waiting) - down,
            )
        )
        label.setStyleSheet(f"color: {COLORS['warn']};")

    def _refresh_dashboard(self) -> None:
        """刷新 Dashboard：四张卡片 + 待人工处置明细 + 「最近 Job」表。

        **启动即可用**：``_ctx`` 原本要等扫描 / 生成计划才建，于是刚打开软件时
        这里只能显示“尚未加载配置”，库里明明有历史 Job 却一片空白。现在没有上下文
        就静默装配一个（``quiet=True``，装配失败不弹框）—— 历史 Job 直接来自 SQLite，
        没有历史时表格与汇总行显示“暂无 Job”。
        """
        if self._ctx is None:
            self._require_ctx(quiet=True)
        ctx = self._ctx
        if ctx is None:
            self.dashboard_text.setPlainText("（尚未加载配置，暂无 Job 历史）")
            self._set_stats({})
            self._fill_dashboard_jobs([])
            return
        try:
            # 两张卡片只要**两个数字**（设备总数 / Job 总数）：设备走聚合 COUNT，
            # 不再 `all_devices()` 全表逐行转 22 字段的领域模型 —— 一次仪表盘刷新
            # 是手点/执行收尾时跑的，全表拉取让它在清库/大清单机器上可感知地停顿。
            device_count = ctx.repo.count_devices()
            jobs = ctx.repo.list_jobs(limit=_DASHBOARD_JOBS_FETCH_LIMIT)
        except Exception as exc:  # noqa: BLE001 - 统计失败不该崩界面
            self.dashboard_text.setPlainText(f"统计读取失败：{exc}")
            self._set_stats({})
            self._fill_dashboard_jobs([])
            return

        hosts: list = []
        # 启动时 ``_inventory_path`` 尚未被扫描流程赋值，但清单路径已自动填好 ——
        # 卡片上的“主机（启用 / 总数）”不该因此恒为 0 / 0。路径框是只读展示输入，
        # 读不到就退回空表（不影响其他功能）。
        inventory_path = self._inventory_path or as_path(self.inventory_edit.text())
        if inventory_path is not None:
            try:
                hosts = list(ctx.inventory(inventory_path).hosts)
            except Exception:  # noqa: BLE001 - 清单可能已被移走
                hosts = []

        # 「待人工处置」按**库里的终态**算，而不是按界面上那张清单表的行数 ——
        # 详见 :meth:`_manual_entries_for_job` 的 docstring（旧口径恒为 0）。
        manual_job = self._manual_scope_job(jobs)
        manual_items = self._manual_entries_for_job(manual_job)
        self._update_manual_table(manual_items, announce=False)

        self._set_stats(
            {
                "hosts": f"{sum(1 for h in hosts if h.enabled)} / {len(hosts)}",
                "devices": str(device_count),
                # 取数封顶时卡片不能谎报"共 200 个 Job" —— 加个"+"说清这是下限。
                "jobs": (
                    f"{len(jobs)}+" if len(jobs) >= _DASHBOARD_JOBS_FETCH_LIMIT else str(len(jobs))
                ),
                "manual": str(len(manual_items)),
            }
        )

        lines = [
            f"主机总数      : {len(hosts)}（启用 {sum(1 for h in hosts if h.enabled)}）",
            f"设备总数      : {device_count}",
            f"Job 总数      : {len(jobs)}（明细见下方「最近 Job」表）",
            "",
            "「待人工处置」口径：最近一个 Job 里，终态属"
            "（设备丢失 / 主机不可达 / 失败），"
            "或错误码属（配置漂移 / 设备丢失 / 主机不可达 …）的设备数。"
            "与报告、进度快照用的是同一个判定函数。",
        ]
        if manual_job:
            lines.append(f"统计范围      : {manual_job}（{len(manual_items)} 台待人工处置）")
            for item in manual_items:
                lines.append(
                    f"  · {item.get('host_id') or '-'} / {item.get('device_id') or '-'}"
                    f"　{item.get('final_state') or '-'}"
                    f"　{item.get('error_code') or '-'}"
                    + (f"　{item.get('next_command')}" if item.get("next_command") else "")
                )
        elif not jobs:
            lines.append("统计范围      : （暂无 Job）")
        self.dashboard_text.setPlainText("\n".join(lines))
        self._fill_dashboard_jobs(jobs)

    def _fill_dashboard_jobs(self, jobs: list) -> None:
        """把 Job 历史喂进「最近 Job」表（旧实现是整页文本倾泻）。

        只显示最近 :data:`_DASHBOARD_RECENT_JOBS` 条，更早的折进一行提示；
        同时把全量缓存到 :attr:`_dashboard_jobs` 供「查看全部」对话框复用 ——
        对话框不再另读一次库（"刷新统计"是唯一取数点，避免与执行器争 WAL 锁）。
        """
        self._dashboard_jobs = list(jobs)
        # 聚合按色桶计（与表格上色同源 —— 汇总行的词和表里看到的颜色对得上）。
        tones: dict[str, int] = {}
        for job in jobs:
            tone = _job_status_tone(job.status.value)
            tones[tone] = tones.get(tone, 0) + 1
        if jobs:
            parts = [
                f"{_JOB_TONE_LABEL[tone]} {count}"
                for tone in _JOB_TONE_ORDER
                if (count := tones.get(tone))
            ]
            self.dashboard_jobs_summary.setText(f"共 {len(jobs)} 条：" + " · ".join(parts))
        else:
            self.dashboard_jobs_summary.setText("（暂无 Job）")
        self._fill_jobs_table(self.dashboard_jobs_table, jobs[:_DASHBOARD_RECENT_JOBS])
        hidden = max(len(jobs) - _DASHBOARD_RECENT_JOBS, 0)
        more = f"… 另有 {hidden} 条更早记录（点右上「查看全部」）" if hidden else ""
        if len(jobs) >= _DASHBOARD_JOBS_FETCH_LIMIT:
            more += ("　" if more else "") + f"统计仅取最近 {_DASHBOARD_JOBS_FETCH_LIMIT} 条"
        self.dashboard_jobs_more.setText(more)

    def _fill_jobs_table(self, table: QTableWidget, jobs: list) -> None:
        """Job 行 → 4 列表格；状态列按色桶上色，job_id 存 UserRole 供双击跳转。

        时间戳解析失败只降级这一格（坏一条不该拖垮整张表）。

        填表期间临时关排序：开着排序时每插一行都会立刻重排，
        中途读到的行号与内容会错位（与 :meth:`_fill_table` 同一个坑）。
        """
        sorting = table.isSortingEnabled()
        if sorting:
            table.setSortingEnabled(False)
        table.setRowCount(len(jobs))
        for row, job in enumerate(jobs):
            try:
                created = job.created_at.astimezone().strftime("%Y-%m-%d %H:%M:%S")
            except Exception:  # noqa: BLE001 - 展示层兜底：坏时间戳显示原值
                created = str(job.created_at or "")
            cells = (
                str(job.job_id),
                _job_status_label(job.status.value),
                created,
                str(len(job.host_ids or [])),
            )
            tone = _job_status_tone(job.status.value)
            for column, text in enumerate(cells):
                item = QTableWidgetItem(text)
                if column == 0:
                    item.setData(Qt.ItemDataRole.UserRole, str(job.job_id))
                    item.setToolTip("双击：到「日志」页回看该 Job")
                if column == 1:
                    item.setForeground(QColor(COLORS[tone]))
                table.setItem(row, column, item)
        if sorting:
            table.setSortingEnabled(True)

    def _on_dashboard_job_activated(self, row: int, _column: int) -> None:
        """「最近 Job」表双击 → 跳日志页回看该 Job。"""
        item = self.dashboard_jobs_table.item(row, 0)
        if item is not None:
            self._view_job_log(str(item.data(Qt.ItemDataRole.UserRole) or ""))

    @staticmethod
    def _style_jobs_table(table: QTableWidget) -> None:
        """给「最近 Job」/「查看全部」两张 4 列表（Job / 状态 / 创建时间 / 主机数）
        统一分配列宽，修掉旧口径"小数字列吃掉全部余宽"的失衡。

        **为什么之前不协调**（2026-10-03 现场反馈）：旧配置把最后一列（主机数，
        内容只是一个两位数）设成 Stretch，于是它吃掉整行剩余宽度，而真正最长、
        最需要看清的 Job ID 列反而被压在固定宽度里 —— 屏上一眼看到的是一大片空白
        挤着一个看不全的长 ID。现在反过来：Job ID 列拉伸吃余宽（它才是主角），
        其余三列按内容给固定窄宽。
        """
        header = table.horizontalHeader()
        header.setStretchLastSection(False)
        # 状态 / 创建时间 / 主机数 三列给固定宽；主机数只需容下"两位数 + 表头"。
        for column, width in ((1, 120), (2, 170), (3, 80)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
            table.setColumnWidth(column, width)
        # Job ID：内容最长（JOB-<时间戳>-<主控>-<序号> 30+ 字符），让它吸收剩余宽度。
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Stretch)
        table.setColumnWidth(0, 360)  # Stretch 模式下作最小铺底宽，窗口缩小时不至于挤没

    def _on_clear_job_history(self) -> None:
        """Dashboard「清空 Job 历史」按钮：删库里全部 Job + 连带删产物目录。

        **口径**（用户 2026-10-03 拍板："删库并连带产物目录"）：删
        ``upgrade_jobs`` 及其级联子表（任务 / 事件 / 计划，见
        :meth:`Repository.clear_jobs`），并据此删掉每个 Job 的
        ``logs/<job_id>`` 与 ``reports/<job_id>`` 目录 —— 库行删了磁盘目录
        不会自己消失，留着就是孤儿。**不碰**主机清单 / 设备台账 / 固件仓库。

        **安全闸门**：
        1) 有后台任务在跑 → 直接拒绝（不与执行器争 WAL 写锁，也不让它往
           已删 Task 上追加事件）；这里选"整体拒绝"而非"跳过运行中的 Job"，
           因为本按钮语义是"清空历史"，与执行期并存毫无意义。
        2) 二次确认（不可恢复）。

        目录删除失败不回滚已提交的库删除 —— 库是真相源，残留目录是可比手动
        清理更轻的代价；失败数会如实回执，不假装删干净了。
        """
        import shutil

        ctx = self._ctx if self._ctx is not None else self._require_ctx()
        if ctx is None:
            return
        if self._thread is not None and self._thread.isRunning():
            self._warn("正在执行后台任务，无法清空 Job 历史。请等待其结束或先取消。")
            return

        # 先数一下要清掉多少（existing_job_ids 只取 job_id，开销可忽略），
        # 好让确认框说出"这次要删 N 个" —— 一句泛泛的"确定删除？"配不上不可恢复。
        total = len(ctx.repo.existing_job_ids(limit=_DASHBOARD_JOBS_FETCH_LIMIT))
        if not total:
            self._log("Job 历史本就是空的，无需清空")
            return
        answer = QMessageBox.question(
            self,
            "清空 Job 历史",
            f"将删除全部 {total} 个 Job 记录（含其任务 / 事件 / 计划），\n"
            "并连带删掉每个 Job 的 logs/ 与 reports/ 产物目录。\n\n"
            "此操作不可恢复，且不碰主机清单 / 设备台账 / 固件仓库。\n确定清空？",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return

        try:
            deleted_ids = ctx.repo.clear_jobs()
        except Exception as exc:  # noqa: BLE001 - 删库失败要说清原因，界面不该崩
            self._warn(f"清空 Job 历史失败：{exc}")
            return
        # 清空后回收空间：删掉几千行事件后 SQLite 的页并不自动缩小（免费页会留住
        # 待重用），VACUUM 是唯一显式回收 —— 手动清空是用户显式希望的"瘦身"点，
        # 在这里收尾一次（代价：全库重写一遍；极少发生且此刻正空闲）。
        try:
            ctx.repo.vacuum()
        except Exception:  # noqa: BLE001 - 回收失败只提示，不影响清空已完成的事实
            self._log("  ⚠ 库空间回收（VACUUM）未完成，下次清空历史时再试")

        removed = 0
        failed: list[str] = []
        for job_id in deleted_ids:
            for path in (ctx.layout.job_dir(job_id), ctx.layout.reports_dir(job_id)):
                try:
                    if path.is_dir():
                        shutil.rmtree(path)
                        removed += 1
                except OSError:  # noqa: PERF203 - 逐目录容错，坏一个不该中断其余
                    failed.append(str(path))

        # 库与目录都变了，Dashboard（最近 Job 表 / 统计）与日志页"查看"下拉都要重取。
        self._refresh_dashboard()
        self._refresh_log_jobs()
        message = f"✓ 已清空 Job 历史：删除 {len(deleted_ids)} 个 Job，清理 {removed} 个产物目录"
        if failed:
            message += f"；{len(failed)} 个目录未能删除（可手动清理）"
        self._log(message)
        for path in failed:
            self._log(f"  ⚠ 残留目录：{path}")

    def _view_job_log(self, job_id: str) -> None:
        """跳到「日志」页并把"查看"下拉切到该 Job（Dashboard/对话框的共同落点）。

        下拉选项来自 ``logs/`` 目录（:meth:`_refresh_log_jobs`），库里有的 Job
        未必有日志目录（被清理策略删过）—— 找不到就明说，不静默停在原地。
        """
        if not job_id:
            return
        self._refresh_log_jobs()
        index = self.log_source_combo.findData(job_id)
        if index < 0:
            self._warn(f"未找到该 Job 的日志目录（logs/{job_id}），无法回看")
            return
        if str(self.log_source_combo.currentData() or "") != job_id:
            # 切换下拉即触发 _on_log_source_changed → 载入并渲染；
            # 已经选中时设索引不发信号，只需切页签。
            self.log_source_combo.setCurrentIndex(index)
        self._goto_tab(_TAB_LOG)

    def _show_all_jobs_dialog(self) -> None:
        """「查看全部」对话框：状态过滤 + 完整列表（取数范围内），双击跳日志。

        数据用最近一次刷新缓存的 :attr:`_dashboard_jobs`，不重新读库。
        """
        from PySide6.QtWidgets import QDialog

        jobs = list(self._dashboard_jobs)
        dialog = QDialog(self)
        dialog.setWindowTitle(f"全部 Job（本次统计共 {len(jobs)} 条）")
        dialog.resize(920, 620)
        layout = QVBoxLayout(dialog)

        bar = QHBoxLayout()
        bar.addWidget(QLabel("状态："))
        combo = QComboBox()
        combo.addItem("全部", "")
        for tone in _JOB_TONE_ORDER:
            combo.addItem(_JOB_TONE_LABEL[tone], tone)
        bar.addWidget(combo)
        bar.addStretch(1)
        hint = QLabel("双击任意一行跳到「日志」页回看该 Job")
        set_role(hint, "caption")
        bar.addWidget(hint)
        layout.addLayout(bar)

        table = self._new_table(("Job", "状态", "创建时间", "主机数"))
        # 与 Dashboard「最近 Job」表用同一套列宽（旧对话框未定宽 → 末列拉伸，与屏上不协调）。
        self._style_jobs_table(table)

        def apply_filter() -> None:
            wanted = str(combo.currentData() or "")
            shown = [
                job for job in jobs if not wanted or _job_status_tone(job.status.value) == wanted
            ]
            self._fill_jobs_table(table, shown)

        combo.currentIndexChanged.connect(lambda _i: apply_filter())

        def on_activate(row: int, _column: int) -> None:
            item = table.item(row, 0)
            if item is None:
                return
            job_id = str(item.data(Qt.ItemDataRole.UserRole) or "")
            dialog.accept()
            self._view_job_log(job_id)

        table.cellDoubleClicked.connect(on_activate)
        apply_filter()
        layout.addWidget(table, 1)

        close = QPushButton("关闭")
        close.clicked.connect(dialog.reject)
        bottom = QHBoxLayout()
        bottom.addStretch(1)
        bottom.addWidget(close)
        layout.addLayout(bottom)
        dialog.exec()

    def _refresh_host_labels(self) -> None:
        """（重新）载入「主机 ID → 地址」对照表；只读失败就沿用旧表。"""
        if self._ctx is None or self._inventory_path is None:
            return
        try:
            document = self._ctx.inventory(self._inventory_path)
        except Exception:  # noqa: BLE001 - 展示用只读：清单坏了不该拖垮出表
            return
        for host in document.hosts:
            self._host_labels[host.id] = host.address

    def _refresh_device_table(self) -> None:
        """按当前过滤条件重填设备表；空表时给出**下一步该做什么**而不是一片空白。"""
        rows = self._plan_rows()
        if rows and self.devices_only_planned.isChecked():
            rows = [row for row in rows if row["action"] == "UPGRADE"]
        # 未在册的行先摘掉（与扫描视图同一口径）；放在查询过滤**之前**，
        # 这样“藏了多少”说的是本次视图的真实总数，而不是过滤后的零头。
        rows = self._hide_unregistered(rows)
        query = self.device_filter.text().strip().lower() if hasattr(self, "device_filter") else ""
        # 过滤要能按 IP 找：IP 不在行字典里（它来自清单），出表前补上。
        for row in rows:
            row.setdefault("host_address", self._host_address(str(row.get("host_id") or "")))
        if query:
            rows = [row for row in rows if _device_row_matches(row, query)]
        self._fill_device_table(rows)
        if rows:
            self.devices_empty_hint.setVisible(False)
            return
        self.devices_empty_hint.setText(self._device_empty_hint(query))
        self.devices_empty_hint.setVisible(True)
