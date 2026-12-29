"""一键升级向导（"wizard" 簇）—— 从 :class:`~gui.main.MainWindow` 抽出的方法集合。

**为什么是 Mixin 而不是页面组件**：这批方法全程操作 ``self.<widget>``（向导的
标签页、表格、按钮都是 MainWindow 自己的成员），中途改成 QWidget 子类 + 信号通信
等于重写状态所有权。Mixin 只换归属、不改行为，是这里风险最低的一刀；
``MainWindow(WizardMixin, QMainWindow)`` 之后 ``self._wizard_xxx`` 照旧可用。

**模块头整段复制自 main.py**：Qt 是**可选依赖**（Linux CLI 场景可能不装），那边的
``try: import PySide6 ... except ImportError:`` 会给出可执行的指引而不是裸 ImportError。
这段必须原样跟着走，不能只挑顶层 import —— 早期版本就是这么漏的，结果向导里的
``QFileDialog`` / ``QVBoxLayout`` 全成了未定义名。

本簇覆盖：上传固件、查看/管理产品、容量估算、分发、工具库、主机、固件表单、
管理、设置、Excel 导入、模板/主机导出、刷写、一键规划、体检。
"""

from __future__ import annotations

# 本文件**整段复制**了 main.py 的模块头（Qt 是可选依赖，缺失时要给可执行指引而不是
# 裸 ImportError，那段 try/except 必须原样跟着走）。于是这里的 Qt 名字是"声明式"的：
# 搬移过程中按本文件实际用到的做了保留，但 ruff 仍会把只被 main.py 侧用到的那部分
# 报成 F401。逐个挂 noqa 太吵，裁剪又会让 try 块变形，故整文件关掉这一条。
import sys
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final

if TYPE_CHECKING:  # 仅类型引用：真正的 import 放在用到它的函数里（对话框按需加载）
    from firmware_manager.catalog import ProductCatalog
    from firmware_manager.firmware_repo import FirmwareDraft, PackageInfo  # noqa: F401

# PySide6 是可选依赖（Linux CLI 场景不装），失败时给可执行的指引而不是 ImportError 栈。
try:
    from PySide6.QtCore import Qt, QTimer, QUrl  # noqa: F401
    from PySide6.QtGui import QAction, QColor, QDesktopServices, QFont, QKeySequence  # noqa: F401
    from PySide6.QtWidgets import (
        QApplication,
        QCheckBox,
        QComboBox,
        QFileDialog,
        QFrame,  # noqa: F401
        QGridLayout,  # noqa: F401
        QGroupBox,  # noqa: F401
        QHBoxLayout,
        QHeaderView,
        QLabel,
        QLineEdit,
        QListWidget,  # noqa: F401
        QListWidgetItem,  # noqa: F401
        QMainWindow,  # noqa: F401
        QMenu,  # noqa: F401
        QMessageBox,
        QPlainTextEdit,  # noqa: F401
        QProgressBar,  # noqa: F401
        QPushButton,  # noqa: F401
        QSizePolicy,
        QSpinBox,
        QSplitter,  # noqa: F401
        QStatusBar,  # noqa: F401
        QTableWidget,
        QTableWidgetItem,
        QTabWidget,  # noqa: F401
        QTextEdit,  # noqa: F401
        QVBoxLayout,
        QWidget,  # noqa: F401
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

from gui.theme import COLORS, apply_theme, set_role, set_variant  # noqa: F401
from gui.ui_threads import run_ui_background
from gui.widgets import (
    CircularProgressChart,  # noqa: F401
    CollapsibleGroup,  # noqa: F401
    LogHighlighter,  # noqa: F401
    MultiSelectComboBox,  # noqa: F401
    StatCard,  # noqa: F401
    WorkflowStepper,  # noqa: F401
    hint_label,
    log_line_matches,  # noqa: F401
    parse_search_tokens,  # noqa: F401
)
from gui.workers import (
    DistributeWorker,  # noqa: F401
    JobRunWorker,  # noqa: F401
    JobSnapshotWorker,  # noqa: F401
    ScanWorker,  # noqa: F401
    TaskOutcomeRelay,  # noqa: F401
    _device_row,  # noqa: F401
    as_path,
    plan_row_of,  # noqa: F401
)

__all__ = ["WizardMixin"]


# ---------------------------------------------------------------------- #
# 展示层（词表 + 纯格式化函数）—— 实现已抽到 gui/presentation.py，
# 这里只做**重新导出**：既有的 `from gui.main import _exec_state_label` 调用点
# 与 tests/ 下的用例一个都不用改（见 gui/presentation.py 的模块 docstring）。
# **新增展示逻辑一律写进 gui/presentation.py**，不要再滚回本文件。
# ---------------------------------------------------------------------- #
from gui.presentation import (
    _ACTION_LABEL,  # noqa: F401
    _CONNECT_ERROR_CODES,  # noqa: F401
    _DEFAULT_FIRMWARE,  # noqa: F401
    _DEFAULT_INVENTORY,  # noqa: F401
    _DEFAULT_SETTINGS,  # noqa: F401
    _DEVICE_ACTION_COLUMN,  # noqa: F401
    _DEVICE_HEADERS,  # noqa: F401
    _DEVICE_HOST_COLUMN,  # noqa: F401
    _DEVICE_IP_COLUMN,  # noqa: F401
    _EDITABLE_ACTIONS,  # noqa: F401
    _EXEC_RIGHT_PANE_DEFAULT_RATIO,  # noqa: F401
    _EXEC_RIGHT_PANE_MAX_RATIO,  # noqa: F401
    _FAIL_REASON_NO_DEVICE,  # noqa: F401
    _FAIL_REASON_NO_HARDWARE,  # noqa: F401
    _FAIL_REASON_PARTIAL_TOOL,  # noqa: F401
    _FAIL_REASON_TOOL_MISSING,  # noqa: F401
    _FAIL_REASON_TYPE_MISMATCH,  # noqa: F401
    _FAIL_REASON_UNREACHABLE,  # noqa: F401
    _FLASH_DONE_PERCENT,  # noqa: F401
    _FORWARD_CHAIN,  # noqa: F401
    _FSM_STATE_LABEL,  # noqa: F401
    _LOG_COMMAND_RULE,  # noqa: F401
    _LOG_GLOBAL,  # noqa: F401
    _LOG_STAMP_RE,  # noqa: F401
    _LOG_TAIL_LINES,  # noqa: F401
    _MANUAL_FINAL_LABELS,  # noqa: F401
    _MANUAL_FINAL_STATES,  # noqa: F401
    _NO_DEVICE_HINT,  # noqa: F401
    # 回滚功能已停用（2026-09-29）：_NO_ROLLBACK_LABEL 不再使用。
    # _NO_ROLLBACK_LABEL,
    _PENDING_PLAN,  # noqa: F401
    _POST_FLASH_STATES,  # noqa: F401
    _READONLY_ACTIONS,  # noqa: F401
    _REBOOT_ISSUED_STATES,  # noqa: F401
    _RISK_LABEL,  # noqa: F401
    # _ROLLBACK_PATH_LABEL,
    _STAGE_EVENT_LABEL,  # noqa: F401
    _STATE_LABEL,  # noqa: F401
    _TAB_DASHBOARD,  # noqa: F401
    _TAB_DEVICES,  # noqa: F401
    _TAB_EXECUTION,  # noqa: F401
    _TAB_HOSTS,  # noqa: F401
    _TAB_JOBS,  # noqa: F401
    _TAB_LOG,
    _TAB_WIZARD,
    _VERSION_IN_NAME,  # noqa: F401
    _action_label,  # noqa: F401
    _cell_or_dash,  # noqa: F401
    _device_row_matches,  # noqa: F401
    _device_type_label,
    _error_code_label,  # noqa: F401
    _estimate_text,  # noqa: F401
    _exec_state_label,  # noqa: F401
    _format_kinds,  # noqa: F401
    _guess_version,
    _mask_vendor_names,
    _project_roots,  # noqa: F401
    _remote_verdict,  # noqa: F401
    _risk_label,  # noqa: F401
    # _rollback_path_label,
    _scan_failure_tooltip,  # noqa: F401
    _scan_failure_verdict,  # noqa: F401
    _tail_lines,  # noqa: F401
    _tooltip_follows_text,
    resolve_default_path,  # noqa: F401
)

#: 「参数设置」对话框里，**紧跟在哪一格后面**插入「批量能力预检」按钮。
#: 必须是 ``settings_editor.EXPOSED_FIELDS`` 里真实存在的字段 —— 这一格叫
#: 「同时刷几台机器」（``execution.max_hosts``），预检给出的**上限**正是给它用的。
#: 若哪天该字段从表单里挪走，按钮会**静默消失**（``iter_fields`` 里再也不会命中），
#: 所以 ``tests/test_gui_wizard_dialogs.py`` 有一条用例钉住"按钮真的在对话框里"。
_CAPACITY_ANCHOR_FIELD: Final[tuple[str, str]] = ("execution", "max_hosts")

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


class WizardMixin:
    """向导相关的方法集合；不持有任何状态，全部经由 ``self`` 访问主窗口成员。"""
    if TYPE_CHECKING:
        # ---- 跨类属性（由 MainWindow / 兄弟 Mixin 在运行时装配）------------
        # 本 Mixin 单独分析时看不到这些属性，mypy 会逐条报 attr-defined。
        # 这里先把「存在」显式声明出来；类型统一用 Any，逐项收紧见
        # docs/类型欠账.md 的「第二阶段」。
        __iter__: Any
        _build_plan: Any
        _button: Any
        _capacity_dialog_summary: Any
        _catalog_path: Any
        _check_catalog_dirs: Any
        _chosen_products: Any
        _coverage: Any
        _ctx: Any
        _delete_package: Any
        _distribute_dir_default: Any
        _drop_ctx: Any
        _echo_result_status: Any
        _edit_vendor_defaults: Any
        _empty_plan_hint: Any
        _enabled_hosts: Any
        _end_oneclick: Any
        _exec_set_step: Any
        _fill_device_table: Any
        _fill_table: Any
        _firmware_bytes: Any
        _firmware_distribution_items: Any
        _firmware_form: Any
        _goto_tab: Any
        _hide_unregistered: Any
        _log: Any
        _log_vendor_mask: Any
        _manage_tool_library: Any
        _maybe_auto_distribute: Any
        _modify_package: Any
        _new_table: Any
        _on_flash_distribute_done: Any
        _on_scan: Any
        _open_firmware_dir: Any
        _plan_rows: Any
        _product_tool_items: Any
        _publish_draft: Any
        _reboot_after_any: Any
        _refresh_dashboard: Any
        _refresh_distribute_label: Any
        _refresh_estimate_label: Any
        _refresh_execution_settings_strip: Any
        _refresh_firmware_table: Any
        _refresh_ready_line: Any
        _reload_catalog: Any
        _rename_vendor: Any
        _repair_repo_index_dialog: Any
        _require_component_versions: Any
        _require_firmware_dir: Any
        _require_inventory: Any
        _require_products: Any
        _require_reboot_choices: Any
        _reveal_log_result: Any
        _scan_scope: Any
        _scoped_distribution: Any
        _selected_component: Any
        _selected_versions: Any
        _selected_versions_cpld: Any
        _set_action_enabled: Any
        _set_status: Any
        _start_distribute: Any
        _unreachable_host_ids: Any
        _version_plan: Any
        _versions_for: Any
        _warn: Any
        _workspace_root: Any
        default: Any
        firmware_edit: Any
        inventory_edit: Any
        isChecked: Any
        item: Any
        products_combo: Any
        setChecked: Any
        setRange: Any
        setText: Any
        setValue: Any
        settings_edit: Any
        text: Any
        value: Any


    def _wizard_upload_firmware(self) -> None:
        """导入固件镜像：**随时可用，不依赖前面任何步骤**（需求 4）。

        与旧版的三个差别：

        1. **不再要求先在第 2 步选产品**。旧版走 :meth:`_require_products`，
           于是"先传固件再选产品"这条最自然的顺序反而走不通 —— 而第一次装工具的人
           正是这么干的（手里先有 .bin，才知道要选哪个型号）。现在下拉列出配置表里的
           **全部**型号，默认预选已选中的那个（若有）。
        2. **自动匹配参数**：厂商 / 类型 / 固件目录 / Adapter / 管理工具来自产品型号
           配置表；风险等级与"是否需要重启"从该产品**已入库的上一版**继承
           （同一张卡的行为不会因为换了个版本号就变）。用户只需确认。
        3. **自动建目录并归类**：落盘目录由 ``target_subdir`` 决定，
           :func:`firmware_manager.firmware_repo.publish` 会建好
           ``<仓库根>/<固件目录>/<版本>/`` 并把 .bin、manifest、索引一次写全。

        **对话框先开、文件后选**（2026-10-19 用户口径）。曾经是先弹系统文件框、再弹本对话框
        问「产品型号 / 升级组件」—— 顺序与现场的心智相反：工程师是先知道"这一轮要传的是哪一份
        镜像（固件还是 CPLD）"，再去目录里挑对应的那个 .bin；反过来等于让他在**还不知道这份
        镜像要归到哪一列**的时候就先做一次选择（文件框一关，整件事就得从头再来）。现在文件是
        表单里的一行、排在「升级组件」之后，视线顺序正好是"定组件 → 选文件 → 版本号自动带出"。
        """
        from PySide6.QtWidgets import QDialog, QFormLayout, QGroupBox

        from firmware_manager.catalog import versions_of
        from firmware_manager.constants import COMPONENT_LABELS, Component
        from firmware_manager.firmware_repo import FirmwareDraft, describe_packages, publish
        from firmware_manager.tool_library import list_tools, tool_library_dir

        root = self._require_firmware_dir(create=True)
        if root is None:
            return
        catalog = self._catalog
        if catalog is None or not len(catalog):
            # 配置表是空的（新装工具且仓库里也没东西）：不把用户堵在门口，
            # 先试着从仓库播种一次，仍然为空才给可执行的指引。
            self._reload_catalog(first_run=True)
            catalog = self._catalog
        if catalog is None or not catalog.enabled_products:
            # 这里只看**可用行**（用户 2026-10-15 口径）：表非空但全行被停时，与
            # 空表完全同后果（下拉会是空的），也走同一句话 —— 不解释“为什么行在表里
            # 却用不了”，因为那个原因本身就是不该出现在界面上的信息。
            self._warn(
                "产品型号配置表里没有可用的产品型号，导入固件不知道该归到哪个目录。\n"
                "请先展开「第 2 步 · 选择产品与固件」→ 点「查看产品型号与固件」→"
                "「检查固件仓库」看看仓库里有哪些型号，然后把它们手工写进 "
                "config/products.yaml（界面上不提供编辑入口），再回来导入。"
            )
            return

        # 该产品在仓库里已入库的包（用于"自动匹配其他参数信息"）：
        # 一次读取，失败也不挡流程（缺参数就用配置表里的值）。
        try:
            existing = list(describe_packages(root))
        except Exception:
            existing = []
        # 目录名统一按小写做键：Windows 文件系统不区分大小写，而 products.yaml 的
        # firmware_dir 是全小写、CLI 入库的目录段却保留型号原生大小写（"X100"）——
        # 大小写敏感地比会让"从上一版继承"静默失效（2026-10-14）。
        # 键带上**组件**（2026-10-16）：同一目录下固件包与 CPLD 包各占自己的版本
        # 目录，"从上一版继承"必须只认同组件的那一份，否则会把另一份镜像的
        # 生效方式 / 风险等级搬到这一份上。
        by_dir: dict[tuple[str, str], list] = {}
        for item in existing:
            try:
                key = item.package_dir.parent.relative_to(root).as_posix().lower()
            except ValueError:
                continue
            by_dir.setdefault((key, item.component.value), []).append(item)

        dialog = QDialog(self)
        dialog.setWindowTitle("导入固件镜像")
        # 表单多了一行「镜像文件」，高度跟着长一点（否则"自动匹配 / 将写入"两块被挤没）。
        dialog.resize(760, 560)
        outer = QVBoxLayout(dialog)
        outer.addWidget(
            hint_label(
                "顺序：先定「产品型号」与「升级组件」，再点「选择文件…」挑要入库的 .bin"
                "（版本号随后按文件名自动带出，可以改）。\n"
                "入库后会自动拷进「配置表里该产品型号的目录」，目录不存在会自动建好，"
                "随后由升级流程分发到被控机。\n"
                "同名文件会被**覆盖**（等于重新上传同一版本）。"
            )
        )
        #: 本次要入库的镜像。**在对话框里选**（不再在弹窗之前先弹系统文件框）；
        #: 用持有者而不是局部变量 —— ``_sync`` 与收尾校验都要读它。
        picked: dict[str, Path | None] = {"source": None}
        #: 用户是否**亲手**改过版本号（``QLineEdit.textEdited`` 只在用户输入时发，
        #: ``setText`` 不发）。改过之后换文件不许把版本号覆盖掉。
        version_typed = {"flag": False}

        form = QFormLayout()
        product_combo = QComboBox()
        product_combo.setMinimumWidth(460)
        for product in catalog.enabled_products:
            # **只列启用的行**（用户 2026-10-15 口径：“也不应该显示 enabled：false 的产品”，
            # 并且连“已停用”这句话也不出现）。本处以前按“仓库维护入口”的理由保留停用行
            # + 标注，已按用户决定改成隐藏：口径只留一条 —— 凡是列产品型号的出口都只认
            # 启用行，包括“备固件”；提示语里也不提它们为何不在这里（字段用法见用户手册）。
            product_combo.addItem(f"{product.label} → {product.firmware_dir_display}", product.key)
        # 预选：优先"第 2 步已经选中的产品"，否则第一项 —— 让常见路径零点击。
        chosen_keys = list(self.products_combo.selected_keys())
        if chosen_keys:
            index = product_combo.findData(chosen_keys[0])
            if index >= 0:
                product_combo.setCurrentIndex(index)
        form.addRow("产品型号*：", product_combo)
        _tooltip_follows_text(product_combo)

        # ---- 升级组件（2026-10-16）----
        # CPLD 与固件是两份独立的镜像、两个独立的版本号，manifest 靠 component 区分。
        # 选错的后果是"想传 CPLD 包、却写成了固件包"——CPLD 目标版本列永远看不到它，
        # 而升级时按固件口径刷。所以这里必须显式表态，且**本次表单是权威**
        # （见 FirmwareDraft.component 的三态说明）。
        component_combo = QComboBox()
        component_combo.setMinimumWidth(300)
        component_combo.addItem(COMPONENT_LABELS[Component.FIRMWARE], Component.FIRMWARE.value)
        component_combo.addItem(COMPONENT_LABELS[Component.CPLD], Component.CPLD.value)
        component_combo.setToolTip(
            "这次上传的是哪一份镜像：固件主体，还是卡上的 CPLD 逻辑。\n"
            "两者是独立的包、独立的版本号 —— 选错会让这个包出现在错误的版本列里。"
        )
        # 缺省**恒为「固件」**，不看第 2 步（用户 2026-10-19 14:10 口径）。
        #
        # 为什么不跟随第 2 步：固件包是绝大多数次上传，缺省它 = 最常传的那一种零点击；
        # 反过来把缺省押在 CPLD 上（本处 2026-10-16 ~ 10-19 曾如此），会让一份
        # 2.10.0.6.bin 很容易被写成 component: cpld —— 那是与 2026-10-16「CPLD 包
        # 写成固件包」**对称**的另一种错标：包落进「CPLD 目标版本」列，升级时按 CPLD
        # 的口径去刷一份固件镜像。两个方向都得由人显式表态，谁也不许沾谁的光
        # （用户手册的口径一直是"上传时自己在对话框里选"）。
        #
        # 显式写出来而不是靠"addItem 的先后顺序"：缺省值是需求，不是控件顺序的副产品。
        component_combo.setCurrentIndex(component_combo.findData(Component.FIRMWARE.value))
        form.addRow("升级组件*：", component_combo)

        # ---- 镜像文件（2026-10-19：从"进对话框之前先弹系统文件框"改成表单里的一行）----
        # 位置就在「升级组件」下面：先表态这份镜像归到哪一列，再去挑文件。
        source_edit = QLineEdit()
        source_edit.setReadOnly(True)
        source_edit.setMinimumWidth(300)
        # 占位文本刻意**不含**版本号的样式：版本那一栏靠 "2.10.0.6" / "V18" 被认出来。
        source_edit.setPlaceholderText("（还没选）点右侧「选择文件…」挑一个 .bin 镜像")
        _tooltip_follows_text(source_edit)
        source_button = self._button("选择文件…", None, "选择要入库的固件镜像（.bin）")
        source_row = QHBoxLayout()
        source_row.addWidget(source_edit, 1)
        source_row.addWidget(source_button)
        form.addRow("镜像文件*：", source_row)

        # 版本号**不预填**：它跟着被选中的文件名走（见 _pick_source），而不是跟着窗口开的时候。
        version_edit = QLineEdit("")
        version_edit.setPlaceholderText("如 2.10.0.6（必须能解析，否则入库会被拒绝）")
        version_edit.setMinimumWidth(300)
        _tooltip_follows_text(version_edit)
        form.addRow("固件版本*：", version_edit)
        # 行标签随后按组件改写（CPLD 包的版本号形如 V18，叫它"固件版本"会误导）。
        version_label = form.labelForField(version_edit)

        # 生效方式：**三选一 + 默认留空**（= 刷写完即生效，用户 2026-10-13 口径）。
        # 这里原来只有一个「刷写后需要重启才生效」勾选框 —— 它表达不了"必须断电冷启动"，
        # 那张卡只能靠人手改 manifest.yaml。
        from firmware_manager.core.activation import (
            UPLOAD_ACTIVATION_CHOICES,
            activation_declaration,
            choice_index,
            choice_label,
            declared_choice,
        )

        activation_combo = QComboBox()
        activation_combo.setMinimumWidth(320)
        for label, choice in UPLOAD_ACTIVATION_CHOICES:
            activation_combo.addItem(label, choice)
        activation_combo.setCurrentIndex(choice_index(None))
        activation_combo.setToolTip(
            "固件刷写完成后要做什么才会真正生效。\n"
            "留空 = 刷写完即生效（默认）。选错这一项，现场要到刷完版本没变才发现。\n"
            "⚠ 它只声明固件事实，**不决定执行期要不要重启** —— 那是第 2 步"
            "「机器是否重启」的选择。"
        )
        risk_combo = QComboBox()
        risk_combo.addItems(("low", "medium", "high"))
        risk_combo.setCurrentText("high")
        side = QHBoxLayout()
        side.addWidget(activation_combo)
        side.addSpacing(12)
        side.addWidget(QLabel("风险等级："))
        side.addWidget(risk_combo)
        side.addStretch(1)
        form.addRow("生效方式：", side)
        outer.addLayout(form)

        matched = QLabel("")
        set_role(matched, "hint")
        outer.addWidget(matched)

        preview = QLabel("")
        set_role(preview, "hint")
        outer.addWidget(preview)

        # 「自动匹配 / 将写入」这两行是**会变的**：选了文件就多出一整条路径，选了
        # 版本号又会变。让它们按可用宽度换行、并且**不参与**决定对话框宽度 ——
        # 否则"点下「选择文件…」的瞬间窗口横向跳一下"（2026-10-19 实测 958 → 1090：
        # 路径把 QLabel 的 sizeHint 撑大，而布局的最小宽度就取它）。
        # 旧版没这个问题只是因为它在对话框弹出来之前就把版本号预填好了 —— 一开
        # 始就是最宽的样子，跳变被藏在了"还没看见"的时候。
        for _summary in (matched, preview):
            _summary.setWordWrap(True)
            _summary.setSizePolicy(
                QSizePolicy.Policy.Ignored, _summary.sizePolicy().verticalPolicy()
            )

        # ---- 管理工具：上传一次并**关联到当前产品型号**（V1.6 新增）----
        # 为什么放在"导入固件"这一步里：现场上传固件时手上往往同时就有那张卡的
        # 厂商 CLI（storcli64 / ps3cli…）。此刻把工具一起传上来并写进
        # products.yaml 的 tool 字段，"这张卡用哪个 CLI"从此有唯一出处 ——
        # 传送按它取文件、升级按它写 manifest，不用再让人去别处填一遍。
        tool_box = QGroupBox("管理工具（厂商 CLI）")
        tool_layout = QVBoxLayout(tool_box)
        tool_row = QHBoxLayout()
        tool_label = QLabel("")
        set_role(tool_label, "hint")
        tool_label.setWordWrap(True)
        tool_row.addWidget(tool_label, 1)
        import_tool_button = self._button(
            "导入工具…",
            lambda: None,
            "从本地选一个厂商 CLI（如 storcli64）上传到主控工具库"
            "（<固件仓库>/tools/），并把当前产品型号的「管理工具」关联到它。\n"
            "传一次就够：型号以后再上传固件不必重传。\n"
            "生效前提要看清：工具只在**「固件及工具传送」那一步**（主线第 ③ 步）"
            "才会被送到目标机，光上传到主控这边不会改变目标机上跑的是哪一份；"
            "目标机已经有同名命令、也没走过传送步时，执行的仍是目标机自带的那一份。",
        )
        set_variant(import_tool_button, "primary")
        tool_row.addWidget(import_tool_button)
        tool_layout.addLayout(tool_row)
        outer.addWidget(tool_box)

        # 产品型号可能在导入过程中被改写（工具关联），用可替换的持有者而不是
        # 直接闭包捕获 —— 否则关联完界面还显示"未指定"，用户会以为没生效。
        state: dict[str, ProductCatalog] = {"catalog": catalog}
        #: 本次表单的生效方式 / 风险等级是从哪个已入库版本继承来的（换产品时重算）；
        #: 只影响摘要里那句来源说明，不参与任何判定。
        adopted: dict[str, str | None] = {"version": None}

        def _current_product():
            current = state["catalog"]
            return current.get(product_combo.currentData()) if current is not None else None

        def _current_component() -> Component:
            return Component(component_combo.currentData() or Component.FIRMWARE.value)

        def _component_supports_cpld(product) -> tuple[bool, str]:
            """该型号的 Adapter 有没有实现 CPLD 刷写（与计划期同一判据）。

            判据只有一处：Adapter 的 ``SUPPORTED_COMPONENTS``（见 planner
            ``_component_unsupported``）。上传侧提前问这一句，是为了不让现场
            白传一个"注定会被计划期阻断"的包。
            """
            name = str(getattr(product, "resolved_adapter", "") or "")
            if not name:
                return False, "按 tool + 设备类型解析不出 Adapter，写了也刷不了"
            try:
                from firmware_manager.adapters.registry import get_adapter

                adapter_cls = get_adapter(name)
            except Exception:
                return False, f"Adapter {name} 未注册"
            supported = getattr(adapter_cls, "SUPPORTED_COMPONENTS", (Component.FIRMWARE,))
            if Component.CPLD not in supported:
                return False, f"该型号的 Adapter（{name}）未实现 CPLD 刷写"
            return True, ""

        def _can_use_cpld() -> tuple[bool, str]:
            product = _current_product()
            if product is None:
                return True, ""
            return _component_supports_cpld(product)

        def _refresh_component_view() -> bool:
            """按当前产品刷新「升级组件」的可用性与措辞；返回是否**改成了别的组件**。

            不支持 CPLD 的型号把该选项置灰（而不是留着一个选了才报错的入口），
            并把原因交给摘要行显示。已经停在 CPLD 上的（换产品后才发现不支持）
            要自动退回固件 —— 否则用户看着"CPLD"却传出一份固件包。
            """
            component = _current_component()
            if version_label is not None:
                version_label.setText(
                    "CPLD 版本*：" if component is Component.CPLD else "固件版本*："
                )
            version_edit.setPlaceholderText(
                "如 V18（必须能解析，否则入库会被拒绝）"
                if component is Component.CPLD
                else "如 2.10.0.6（必须能解析，否则入库会被拒绝）"
            )
            enabled, _why = _can_use_cpld()
            index = component_combo.findData(Component.CPLD.value)
            try:
                item = component_combo.model().item(index) if index >= 0 else None
            except AttributeError:  # pragma: no cover - 换了非 QStandardItemModel 才可能
                item = None
            if item is not None:
                item.setEnabled(enabled)
            if enabled or component is not Component.CPLD:
                return False
            component_combo.blockSignals(True)
            component_combo.setCurrentIndex(component_combo.findData(Component.FIRMWARE.value))
            component_combo.blockSignals(False)
            return True

        def _refresh_tool_label() -> None:
            product = _current_product()
            if product is None:
                tool_label.setText("")
                return
            name = str(product.tool or "").strip()
            if not name:
                tool_label.setText(
                    "管理工具：未指定 —— 点右侧「导入工具…」上传厂商 CLI，"
                    "上传后会自动关联到本产品型号"
                )
                return
            entry = next((item for item in list_tools(root) if item.name == name), None)
            if entry is None:
                tool_label.setText(
                    f"管理工具：{name}（不在主控工具库里 —— 点右侧「导入工具…」上传它，"
                    "否则扫描时目标机找不到这个工具）"
                )
            else:
                tool_label.setText(
                    f"管理工具：{name}　{entry.size_mb}　（已在工具库 {tool_library_dir(root)}）"
                )

        def _import_tool() -> None:
            """上传厂商工具并把它写回当前产品型号的 ``tool`` 字段。"""
            from firmware_manager.catalog import load_catalog, save_catalog
            from firmware_manager.tool_library import import_tool

            product = _current_product()
            if product is None:
                self._warn("请先在「产品型号」下拉里选一个型号 —— 工具要关联到它")
                return
            picked, _filter = QFileDialog.getOpenFileName(
                dialog, "选择要上传的厂商工具（如 storcli64）", "", "所有文件 (*)"
            )
            if not picked:
                return
            try:
                stored = import_tool(root, Path(picked))
                # ``with_changes`` 会重跑整行校验（含"命令的可执行名与 tool 是不是
                # 同一个工具"），不放在 try 里就会以 traceback 的形式拍在控制台上，
                # 而工具已经落盘 —— 用户看不出到底成没成。
                updated = product.with_changes(tool=stored.name)
                save_catalog(self._catalog_path(), state["catalog"].with_product(updated))
            except Exception as exc:
                self._warn(
                    f"工具已上传到 {stored}，但没能关联到型号 {product.model}：{exc}\n"
                    "请到「查看产品型号与固件」里核对该型号的「管理工具」与"
                    "「刷写命令」是否同一个工具"
                )
                _refresh_tool_label()
                return
            state["catalog"] = load_catalog(self._catalog_path())
            self._catalog = state["catalog"]
            _refresh_tool_label()
            _sync()

        import_tool_button.clicked.connect(_import_tool)

        def _adopt_previous() -> None:
            """换产品型号时，从该目录**最新已入库版本**继承生效方式 / 风险等级。

            同一张卡换个版本号，这两项几乎不会变，让用户每次重填只会填错。
            预填要 reboot_required 与 activation **两项一起看** —— 库内既有包
            只写前者，而 power_cycle_required 的两项都是 True。

            **只有换产品才回填**：把它接到生效方式自己的变化信号上，用户刚选的
            「掉电冷启动」会被上一版的值立刻改回去（2026-10-14 现场：
            "选了但对话框没反应 / 生效方式还是不生效"）。
            """
            adopted["version"] = None
            component = _current_component()
            product = _current_product()
            if product is None:
                return
            # 目录名按小写比对、再按组件分桶（与上面 by_dir 的建键口径一致）。
            items = by_dir.get((product.firmware_dir.lower(), component.value), [])
            # 版本序只认 catalog.versions_of（§2.3 禁止字符串比较）；再在同组件的包里
            # 取最新那一版 —— 固件与 CPLD 同目录不同版本，混着继承就会张冠李戴。
            same = {item.target_version for item in items}
            versions = [name for name in versions_of(root, product) if name in same]
            if not versions:
                return
            newest = next((item for item in items if item.target_version == versions[0]), items[0])
            activation_combo.setCurrentIndex(
                choice_index(declared_choice(newest.reboot_required, newest.activation))
            )
            risk_combo.setCurrentText(newest.risk_level)
            adopted["version"] = newest.target_version

        def _sync() -> None:
            """刷新只读摘要（产品 / 版本 / 生效方式任一变化都走这里）。

            **刻意不改表单值** —— 继承只发生在换产品时，见 _adopt_previous：
            本函数挂在生效方式与风险等级自己的变化信号上，在这里回填会把用户
            刚改的选择立刻吃掉。
            """
            if _refresh_component_view():
                # 换产品后才发现不支持 CPLD：组件已退回固件，继承也要按新组件重算。
                _adopt_previous()
            product = _current_product()
            component = _current_component()
            if product is None:
                matched.setText("")
                preview.setText("")
                return
            inherited = adopted["version"]
            label = COMPONENT_LABELS.get(component, component.value)
            if inherited:
                source_note = f"（生效方式 / 风险等级继承自已入库的 {label} {inherited}）"
            else:
                source_note = f"（该目录还没有已入库的{label}包，用默认值）"
            supported, why = _can_use_cpld()
            cpld_note = "" if supported else f"\n　⚠ 不支持 CPLD：{why}（「升级组件」已置灰）"
            pci_note = "、".join(product.pci_ids) or "未登记（仅按型号匹配）"
            matched.setText(
                "自动匹配：\n"
                f"　厂商 = {product.vendor_display}　设备类型 = {_device_type_label(product.device_type)}\n"
                f"　PCI = {pci_note}\n"
                f"　Adapter = {product.resolved_adapter or '（按 tool + 设备类型解析不出实现，入库后无法刷写）'}\n"
                f"　升级组件 = {label}（manifest 写 component: {component.value}）\n"
                f"　固件声明的生效方式 = {choice_label(activation_combo.currentData())}"
                f"（只用于风险分级，**不决定执行期是否重启**）"
                f" / 风险 {risk_combo.currentText()}　{source_note}{cpld_note}"
            )
            version = version_edit.text().strip()
            target = root / product.firmware_dir / version if version else None
            source = picked["source"]
            if target is None:
                preview.setText("将写入：（请先填版本号）\n")
            elif source is None:
                preview.setText(f"将写入：{target}\n（还没选镜像：点上面的「选择文件…」）")
            else:
                exists = (target / source.name).is_file()
                preview.setText(
                    f"将写入：{target}\n"
                    + (
                        "⚠ 该版本目录里已有同名镜像，将被覆盖"
                        if exists
                        else "（该目录下暂无同名文件）"
                    )
                )
            _refresh_tool_label()

        product_combo.currentIndexChanged.connect(lambda _i: (_adopt_previous(), _sync()))
        # 换组件等同于换"继承来源"：重算生效方式 / 风险，再刷新摘要。
        component_combo.currentIndexChanged.connect(lambda _i: (_adopt_previous(), _sync()))
        version_edit.textChanged.connect(lambda _t: _sync())
        # 只有**用户输入**才置位：换文件带出来的版本号（setText）不该被当成"用户改过"。
        version_edit.textEdited.connect(lambda _t: version_typed.__setitem__("flag", True))
        activation_combo.currentIndexChanged.connect(lambda _i: _sync())
        risk_combo.currentTextChanged.connect(lambda _t: _sync())
        _adopt_previous()
        _sync()

        accept_button = self._button("开始入库", dialog.accept)

        def _refresh_accept() -> None:
            """没有镜像就没有可入库的东西：置灰，而不是"点了再报错"。

            空手点「开始入库」只能弹一句"请先选文件" —— 那是把按钮当校验器用。
            置灰的按钮**说不出自己为什么灰**，所以理由写在 tooltip 上。
            """
            ready = picked["source"] is not None
            accept_button.setEnabled(ready)
            if ready:
                accept_button.setToolTip("")
            else:
                accept_button.setToolTip("先点上面的「选择文件…」挑一份要入库的镜像")

        def _pick_source() -> None:
            """挑要入库的镜像；版本号按文件名带出来（用户亲手填过的不覆盖）。

            挂在「选择文件…」上（2026-10-19）。这一步以前是**进对话框之前**的拦路
            动作：顺序反了不说，还让"取消文件框 = 整件事作废"（用户得重新点一次
            「上传固件」）；现在取消只是这一行还是空的，前面选好的一个都不丢。
            """
            chosen_path, _filter = QFileDialog.getOpenFileName(
                dialog, "选择固件镜像", "", "固件镜像 (*.bin);;所有文件 (*)"
            )
            if not chosen_path:
                return
            picked["source"] = Path(chosen_path)
            source_edit.setText(str(picked["source"]))
            if not version_typed["flag"]:
                version_edit.setText(_guess_version(picked["source"].name))
            _refresh_accept()
            _sync()

        source_button.clicked.connect(_pick_source)
        _refresh_accept()

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(accept_button)
        set_variant(accept_button, "primary")
        buttons.addWidget(self._button("取消", dialog.reject))
        outer.addLayout(buttons)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        product = _current_product()
        if product is None:
            self._warn("产品型号无效：请重新选择")
            return
        # 镜像：按钮已按它置灰（见 _refresh_accept），这里再兜一道 —— 回车确认、
        # 程序化 accept 都会绕过"按钮是灰的"。
        source_path = picked["source"]
        if source_path is None:
            self._warn(
                "还没有选择要入库的镜像：请重新点「上传固件」，"
                "在对话框里先定「升级组件」，再点「选择文件…」"
            )
            return
        # 组件：**表单是权威**（显式给我们选的这一个），并在这里兜最后一道 ——
        # 置灰只是提示，绕过去（键盘 / 程序化改值 / 换产品竞态）也不能产出 CPLD 包。
        component = _current_component()
        supported, why = _can_use_cpld()
        if component is Component.CPLD and not supported:
            self._warn(f"该型号不支持 CPLD 刷写，不能入库成 CPLD 包：{why}")
            return
        component_label = COMPONENT_LABELS.get(component, component.value)
        version = version_edit.text().strip()
        if not version:
            self._warn(f"{component_label}版本不能为空")
            return

        # 选项 → Manifest 两个字段的映射收敛在 Core（界面不自己拼这两个值的组合）。
        reboot_required, activation = activation_declaration(activation_combo.currentData())
        draft = FirmwareDraft(
            vendor=product.vendor,
            device_type=product.device_type,
            model=product.model,
            version=version,
            bin_path=source_path,
            adapter=product.resolved_adapter,
            tool=product.tool,
            reboot_required=reboot_required,
            activation=activation,
            risk_level=risk_combo.currentText(),
            target_subdir=product.firmware_dir,
            # 产品型号配置表是 PCI 身份的单一权威：上传即写进 manifest.identity.pci，
            # 维护方不必逐个版本手改 YAML（否则同型号多版本只能按型号匹配，执行期
            # 全库比对必然多命中 → AMBIGUOUS_FIRMWARE_MATCH，2026-09-28 现场）。
            pci_ids=tuple(product.pci_ids),
            # 显式给组件：publish 据此写 manifest.component（CPLD 才落盘，见三态说明）。
            component=component,
        )
        try:
            # publish 要对**全仓镜像**做哈希体检（数百 MB 一份的仓库是秒级阻塞）：
            # 挪后台线程跑、主线程开排除用户输入的事件循环等 —— 调用点仍同步返回，
            # 异常路径与后续 UI 更新的先后关系一行不变（见 gui/ui_threads.py）。
            result = run_ui_background(self, lambda: publish(root, draft))
        except Exception as exc:
            self._wizard_log(
                f"✗ {component_label}入库失败：{exc}\n  仓库未被改动（校验在落盘前完成）"
            )
            self._warn(f"{component_label}入库失败：{exc}")
            return

        self._wizard_log(
            f"✓ {component_label}已入库：{product.label} → {version}\n"
            f"  镜像：{result.firmware_path}\n"
            f"  Manifest：{result.manifest_path}\n"
            f"  仓库索引：{result.index_path}（已自动刷新）\n"
            f"  完整性：{result.integrity_message}"
        )
        for warning in result.warnings:
            self._wizard_log(f"  ⚠ {warning}")
        if not result.integrity_ok:
            self._warn(f"入库后体检未通过：{result.integrity_message}")

        # 上传后立刻把新版本显示出来，并默认选中它（用户下一步就是刷这一版）。
        # **按组件存**：CPLD 要落进 CPLD 那一列，否则它会被当成固件版本选中。
        if component is Component.CPLD:
            self._selected_versions_cpld[product.key] = version
        else:
            self._selected_versions[product.key] = version
        # 产品可能原本没在第 2 步选中（导入不依赖前面的步骤）—— 自动勾上它，
        # 这样"导入 → 扫描 → 升级"是一条连续的路径，不用再回第 2 步点一次。
        if product.key not in self.products_combo.selected_keys():
            self.products_combo.set_selected([*self.products_combo.selected_keys(), product.key])
        self._refresh_firmware_table()
        # 列出**本组件**的已入库版本（另一组件的包列在这里只会让人以为传错了地方）。
        available = self._versions_for(product, component)
        if version in available:
            self._wizard_log(
                f"  可选{component_label}版本（{product.model}）：{'、'.join(available)}"
            )

    def _wizard_view_products(self) -> None:
        """**只读**查看：产品型号 → 固件目录 → 已入库版本（需求 3 / 5）。

        为什么把原来两个入口合并：对现场用户来说「管理产品型号」和「查看 / 修改已有固件」
        回答的是同一个问题 —— "我有哪些卡、每张卡在仓库里放了哪几版"。分成两个可编辑
        表格只会让人在两个地方各改一半。

        为什么主路径**只读**：这两个入口原本都能改仓库结构（搬目录、改 manifest、
        删包），而任何一步漏刷索引都会让**整仓固件被拒绝加载**（§10.2），症状要到
        刷写现场才出现。所以这里**只看不改**；改仓库结构 / 开发者工具的入口自 V1.5
        起不在界面上出现（需要的人走命令行 ``fwmanager``）。

        「检查固件仓库」（V1.8 起由「同步固件仓库」改来）对应需求 5 的**诊断**那一半：
        手工把 .bin + manifest 拷进 ``firmware/`` 之后，界面上应该能看到它 ——
        这里把仓库里已入库的 manifest 反推成产品行，**与配置表逐行对比**，
        列出"仓库里有、表里没有"的型号。

        ⚠️ 它**只报告、不写盘**（V1.8）：配置表是"支持哪些型号"的唯一权威，
        只由人工编辑 ``config/products.yaml`` 维护（见该文件开头的注释）。
        要加型号，就照报告里给出的 ``firmware_dir`` 手工补一行。
        """
        from PySide6.QtWidgets import QDialog

        from firmware_manager.catalog import (
            load_catalog,
            seed_from_repository,
            versions_of,
        )
        from firmware_manager.config_codec import is_sealed_layout
        from firmware_manager.firmware_repo import describe_packages
        from firmware_manager.product_scope import mask_vendor_path

        path = self._catalog_path()
        root = as_path(self.firmware_edit.text())

        # 客户封存布局 = 交付目录里没有明文配置表。与 :func:`load_catalog` 决定
        # "读明文还是读内置"用的是**同一条判据**（`config_codec.is_sealed_layout`），
        # 所以界面口径不会与数据来源判断漂开。
        sealed = is_sealed_layout(path)

        def _sealed_text(text: str) -> str:
            """客户封存布局下洗掉真实厂商名（开发 / 运维版原样返回）。

            这里正是 `config/vendor_mask.yaml` 点名"刻意保留真名"的三处之一
            （「检查固件仓库」里那行待补的 model / vendor / firmware_dir）：那一处刻意
            留真名是给自家人照抄进 products.yaml 用的，客户版没有这个角色 —— 留着就
            只剩"把脱敏白做"一个后果。型号名不洗：它本来就出现在产品下拉里。
            """
            return _mask_vendor_names(text, self._log_vendor_mask) if sealed else text

        def _sealed_dir(rel: str) -> str:
            """同 :func:`_sealed_text`，但按路径段洗（厂商留空时才不留 `ib//I400GS1` 空洞）。"""
            return mask_vendor_path(rel, self._log_vendor_mask) if sealed else rel

        headers = (
            "产品型号",
            "厂商",
            "类型",
            "固件目录（相对固件仓库根）",
            "已入库版本",
            # 回滚功能已停用：不再显示「回滚」列。
            # "回滚",
            "Adapter",
            "管理工具",
            "升级命令（执行期实际拼的这一条）",
        )
        dialog = QDialog(self)
        dialog.setWindowTitle(f"产品型号与固件（只读）— {path}")
        dialog.resize(1280, 640)
        layout = QVBoxLayout(dialog)
        hint_text = "这里只是「看」：产品型号、它们在固件仓库里的目录、以及该目录下已入库的版本。\n"
        if sealed:
            # 客户版：不许出现"去改 products.yaml"这类指引 —— 那份文件在客户机上是
            # 密文（`products.yaml.enc`）或根本不存在，照做只会白费功夫。
            hint_text += (
                "产品清单与厂商展示名由厂家在发布前定好，界面上刻意不提供编辑入口。\n"
                "手工往固件仓库里拷过固件、界面上却看不到？点「检查固件仓库」对比一下，"
                "它会列出「仓库里有、清单里没有」的目录。"
            )
        else:
            hint_text += (
                "配置表**只由人工编辑维护** —— 用文本编辑器改 config/products.yaml，"
                "界面上刻意不提供编辑入口（改错会让固件落到别的目录，而且不报错）。\n"
                "手工往固件仓库里拷过固件、界面上却看不到？点「检查固件仓库」对比一下，"
                "它会列出「仓库里有、表里没有」的型号，照着手工补一行即可。"
            )
        layout.addWidget(hint_label(hint_text))

        table = self._new_table(headers)
        header = table.horizontalHeader()
        header.setStretchLastSection(False)
        for column in range(len(headers)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
        for column, width in enumerate((200, 100, 56, 210, 210, 150, 130, 300)):
            table.setColumnWidth(column, width)
        # 让「固件目录」列吃掉多余宽度（它最长，且是最容易看错的一列）
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(table, 1)

        summary = QLabel("")
        set_role(summary, "caption")
        layout.addWidget(summary)

        state: dict[str, object] = {"packages": [], "catalog": None}

        def _reload() -> None:
            catalog = load_catalog(path)
            state["catalog"] = catalog
            try:
                packages = list(describe_packages(root)) if root is not None else []
            except Exception as exc:
                packages = []
                self._wizard_log(f"⚠ 固件仓库读取失败（{exc}）：本页只显示配置表内容")
            state["packages"] = packages

            # 按"仓库目录"把包归到产品上：目录比厂商/型号更可靠（型号可能带前后缀）。
            by_dir: dict[str, list] = {}
            for item in packages:
                if root is None:
                    continue
                try:
                    rel = item.package_dir.parent.relative_to(root).as_posix()
                except ValueError:
                    continue
                by_dir.setdefault(rel, []).append(item)

            rows: list[tuple[str, ...]] = []
            for product in catalog.enabled_products:
                versions = versions_of(root, product) if root is not None else ()
                items = by_dir.get(product.firmware_dir, [])
                # 回滚功能已停用：不再计算回滚能力。
                # rollback = "—"
                # if items:
                #     newest_version = versions[0] if versions else None
                #     newest = next(
                #         (pkg for pkg in items if pkg.target_version == newest_version), items[0]
                #     )
                #     rollback = (
                #         f"支持（{newest.rollback_version}）"
                #         if newest.rollback_supported
                #         else "不支持"
                #     )
                adapter = items[0].adapter if items else (product.resolved_adapter or "—")
                tool = items[0].tool if items else (product.tool or "—")
                rows.append(
                    (
                        # 只列**启用**的行（用户 2026-10-15 口径）：这张表里凡是产品型号
                        # 的列表，出口口径只有一个 —— 启用的才出现，停用的不靠
                        # "标上（已停用）"留着，否则界面会同时存在两种口径（下拉没有、
                        # 这里有），而它们其实是同一个问题。
                        product.label,
                        product.vendor_display,
                        _device_type_label(product.device_type),
                        product.firmware_dir_display,
                        "、".join(versions) if versions else "（该目录下还没有已入库固件）",
                        # 回滚功能已停用：不再显示回滚能力列。
                        # rollback,
                        adapter or "—",
                        tool or "—",
                        # 空 = "本型号按 Adapter 代码里的内置模板刷"（V1.9）：
                        # 这一列是"表里的命令到底生效了没"的当场核对入口。
                        product.upgrade_command or "（内置模板）",
                    )
                )
            self._fill_table(table, rows)

            # 漂移核对仍按**全表**取目录：停用的行只是"本轮不管这张卡"，它的固件目录
            # 依旧在册。只拿启用行做 known_dirs，那些型号的固件目录会被报成"不在配置表
            # 里"，诱导用户去补一条重复行。
            known_dirs = {product.firmware_dir for product in catalog}
            missing = sorted(dir_name for dir_name in by_dir if dir_name not in known_dirs)
            # 汇总行只报**本表列出的行数**（用户 2026-10-15 口径：停用的产品不得在任何
            # 地方出现，包括“另有 N 个已停用、请改回 true”这句解释）。以前这里要带上
            # 总行数与停用个数，是因为“配置表 37 行、这里只有 21 行”看着像读漏了；
            # 现在口径反过来：不列的就是不存在的，个数与表里一行对一行。
            # 包个数只算**启用行目录下**的那些（用户 2026-10-15：仓库里没删掉的停用
            # 型号固件也不该以个数形式出现在界面上）：这句话就贴在表格下方，写"共 14 个"
            # 而表里那 21 行只对应 10 个，等于又把人引回"少了 4 个去哪了"的老问题。
            enabled_dirs = {product.firmware_dir for product in catalog.enabled_products}
            listed_packages = sum(
                len(items) for dir_name, items in by_dir.items() if dir_name in enabled_dirs
            )
            scope_note = f"配置表 {len(catalog.enabled_products)} 个型号"
            if root is None or not root.is_dir():
                summary.setText(
                    f"{scope_note}；固件仓库目录不存在 —— "
                    "工具没找到 firmware/ 目录（含 MANIFESTS.sha256 的那个）"
                )
            elif missing:
                if sealed:
                    next_step = " —— 点「检查固件仓库」看详情；客户版不支持自行添加型号"
                else:
                    next_step = " —— 点「检查固件仓库」看详情，需要的话手工在 products.yaml 里补行"
                shown = "、".join(_sealed_dir(name) for name in missing[:3])
                summary.setText(
                    f"{scope_note}；仓库里另有 {len(missing)} 个目录不在配置表里"
                    f"（{shown}{'…' if len(missing) > 3 else ''}）{next_step}"
                )
            else:
                summary.setText(
                    f"{scope_note}，共 {listed_packages} 个已入库固件包；与固件仓库一致"
                )

        def _check_repo_drift() -> None:
            """**只报告、不写盘**：列出「仓库里有、配置表里没有」的型号（V1.8）。

            以前这里会直接把仓库内容并进 ``products.yaml``（调 ``save_catalog``）。
            V1.8 起配置表只由人工编辑 YAML 维护 —— 它是「支持哪些型号」的唯一权威，
            自动追加会让「支持列表」被仓库现状牵着走（往仓库里拷一个包，就等于
            悄悄扩大了支持范围）。所以改成只读对比：把该补的行**原样打出来**
            （连 ``firmware_dir`` 一起给），人照着手工加即可。
            """
            repo_root = self._require_firmware_dir()
            if repo_root is None:
                return
            try:
                seeded = seed_from_repository(repo_root)
            except Exception as exc:
                self._warn(f"读取固件仓库失败：{exc}")
                return
            if not seeded:
                self._warn(
                    "固件仓库里没有可识别的固件包。\n"
                    "（前提是仓库里已经有 manifest.yaml，且已登记进 MANIFESTS.sha256 —— "
                    "用「上传固件」入过一次库就会满足。）"
                )
                return
            current = load_catalog(path)
            missing = [item for item in seeded if current.get(item.key) is None]
            if not missing:
                # 分母用**启用行数**：上面那句"配置表 N 个"与「查看产品型号与固件」表格
                # 里那几行必须一个数，否则等于用个数暗示"表里还有别的行"。
                self._wizard_log(
                    f"【固件仓库检查】仓库里 {len(seeded)} 个型号、"
                    f"配置表 {len(current.enabled_products)} 个，没有遗漏。"
                )
                return
            lines = [
                _sealed_text(
                    f"  - model: {item.model}  vendor: {item.vendor}  "
                    f"device_type: {item.device_type}  "
                    f"firmware_dir: {_sealed_dir(item.firmware_dir)}"
                )
                for item in missing
            ]
            if sealed:
                tail = "（客户版不支持自行添加型号 —— 请联系厂家）："
            else:
                tail = "（工具不会自动加 —— 请手工编辑 config/products.yaml）："
            self._wizard_log(
                f"【固件仓库检查】仓库里有 {len(missing)} 个型号不在配置表里"
                + tail
                + "\n"
                + "\n".join(lines)
            )

        # 底部按钮先建好，再连同提示、空表一起随首帧画出来（见下方 _reveal_then_load）。
        bar = QHBoxLayout()
        bar.addWidget(
            self._button(
                "检查固件仓库",
                _check_repo_drift,
                "只读对比：列出固件仓库里有、但产品型号配置表里没有的型号，"
                "并把该补的 model / vendor / device_type / firmware_dir 打出来。\n"
                + (
                    "**不会**自动写入 —— 客户版的产品清单由厂家在发布前定好，不支持自行添加。"
                    if sealed
                    else "**不会**自动写入 —— 配置表只由人工编辑 "
                    "config/products.yaml 维护（V1.8）。"
                ),
            )
        )
        bar.addWidget(self._button("刷新", _reload, "重新读一遍配置表与固件仓库"))
        bar.addWidget(self._button("打开固件目录", self._open_firmware_dir))
        bar.addStretch(1)
        bar.addWidget(self._button("关闭", dialog.reject))
        layout.addLayout(bar)

        # 先把对话框画出来，再读盘填表 —— 消除"点了卡顿一下、窗口终于出现又白屏一闪"。
        # ``_reload()`` 里的 ``describe_packages`` 会遍历整个固件仓库、逐个读 manifest
        # 并算哈希（仓库大时要上百毫秒到一两秒）。旧写法是"读完才 exec()"：点下去先
        # 是一段没有任何反馈的卡顿，窗口终于出现时又赶上大表格首帧绘制，Windows 上就是
        # "先白屏一闪再出内容"。这里 show() + processEvents() 让深色窗口先完成首帧
        # （此刻表格还空着，但提示与底部按钮都在），再配等待光标读盘填表 —— 观感从
        # "卡 + 白屏"变成"已打开、正在加载"。
        self._reveal_dialog_first(dialog)
        QApplication.setOverrideCursor(Qt.CursorShape.WaitCursor)
        try:
            _reload()
        finally:
            QApplication.restoreOverrideCursor()

        dialog.exec()

    def _reveal_dialog_first(self, dialog) -> None:
        """在紧随其后的重活（读盘 / 填表）之前，让对话框先完成首帧绘制。

        专治"查看"类大表格对话框的"点开卡顿 + 白屏一闪"：``show()`` 只是把绘制事件
        排进队列，必须 ``processEvents()`` 推一把、再 ``repaint()`` **同步**刷一次，
        深色主题的首帧才会真正上屏（深色底本身还由 :func:`gui.theme.dark_palette` 在
        应用级兜住，见那里的说明）—— 之后再跑阻塞的读盘填表，用户看到的已经是
        "打开的窗口"而不是白屏。offscreen（无头冒烟）下 ``show()`` / ``processEvents()`` /
        ``repaint()`` 均为空操作，不影响行为验证。
        """
        dialog.show()
        QApplication.processEvents()
        dialog.repaint()

    def _wizard_manage_products(self) -> None:
        """管理产品型号：表格里增删改 + 从固件仓库一键导入。

        做成**可编辑表格**而不是"打开 YAML 自己改"：表里最容易写错的是
        ``firmware_dir``（多一层少一层都不会报错，只会让固件落到别处），
        而表格里能当场看到"当前目录下已入库几个版本"，写错立刻可见。
        """
        from PySide6.QtWidgets import QAbstractItemView, QDialog

        from firmware_manager.catalog import (
            ProductCatalog,
            ProductModel,
            load_catalog,
            save_catalog,
            seed_from_repository,
        )

        path = self._catalog_path()
        headers = (
            "产品型号",
            "厂商",
            "设备类型",
            "固件目录（相对固件仓库根）",
            "管理工具",
            "Adapter",
        )
        dialog = QDialog(self)
        dialog.setWindowTitle(f"产品型号配置表 — {path}")
        dialog.resize(1080, 560)
        layout = QVBoxLayout(dialog)
        layout.addWidget(
            hint_label(
                "这张表就是第 2 步「选择产品型号」下拉的来源。"
                "「固件目录」决定上传的固件落到哪里，必须是相对固件仓库根的路径。\n"
                "改完点「保存」写入 products.yaml（会自动备份上一版）。"
            )
        )

        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(list(headers))
        table.setEditTriggers(QAbstractItemView.EditTrigger.AllEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setAlternatingRowColors(True)
        table.horizontalHeader().setStretchLastSection(True)
        layout.addWidget(table, 1)

        state = {"rows": []}

        def _fill(products) -> None:
            state["rows"] = list(products)
            table.setRowCount(0)
            for product in state["rows"]:
                row = table.rowCount()
                table.insertRow(row)
                for column, value in enumerate(
                    (
                        product.model,
                        product.vendor,
                        product.device_type,
                        product.firmware_dir,
                        product.tool,
                        product.resolved_adapter,
                    )
                ):
                    table.setItem(row, column, QTableWidgetItem(value))

        def _add_blank() -> None:
            table.insertRow(table.rowCount())
            for column, value in enumerate(("", "", "raid", "", "", "")):
                table.setItem(table.rowCount() - 1, column, QTableWidgetItem(value))

        def _remove() -> None:
            row = table.currentRow()
            if row >= 0:
                table.removeRow(row)

        def _import_from_repo() -> None:
            root = self._require_firmware_dir()
            if root is None:
                return
            try:
                seeded = seed_from_repository(root)
            except Exception as exc:
                self._warn(f"从固件仓库导入失败：{exc}")
                return
            if not seeded:
                self._warn("固件仓库里没有可导入的固件包（先「上传固件」或检查仓库路径）")
                return
            current = _current_catalog()
            merged = current
            for product in seeded:
                merged = merged.with_product(product)
            _fill(merged.products)
            self._wizard_log(f"已从固件仓库导入 {len(seeded)} 个型号（点「保存」后生效）")

        def _current_catalog() -> ProductCatalog:
            """把表格里的内容读回成配置表（校验失败即报错，绝不静默丢弃）。"""
            # 这张编辑表里**没有**「启用 / 停用」这一列，所以 ``enabled`` 只能按型号键
            # 从原表带回来：不传等于每行都重建成缺省的 true，停用的行会在一次毫不相干
            # 的保存里被悄悄复活 —— 而防的正是这件事（字段存在的理由：重写不丢停用）。
            previous = {item.key: item.enabled for item in load_catalog(path).products}
            products: list[ProductModel] = []
            for row in range(table.rowCount()):

                def cell(column: int, row: int = row) -> str:
                    item = table.item(row, column)
                    return item.text().strip() if item else ""

                if not any(cell(c) for c in range(len(headers))):
                    continue
                draft = ProductModel(
                    model=cell(0),
                    vendor=cell(1),
                    device_type=cell(2) or "raid",
                    firmware_dir=cell(3),
                    tool=cell(4),
                    adapter=cell(5),
                )
                products.append(draft.with_changes(enabled=previous.get(draft.key, True)))
            return ProductCatalog(products=tuple(products), source=path)

        bar = QHBoxLayout()
        bar.addWidget(self._button("新增一行", _add_blank))
        bar.addWidget(self._button("删除选中行", _remove))
        bar.addWidget(
            self._button(
                "从固件仓库导入",
                _import_from_repo,
                "把仓库里已入库的型号并进这张表（同型号以仓库为准）",
            )
        )
        bar.addWidget(
            self._button(
                "检查目录",
                lambda: self._check_catalog_dirs(table),
                "逐行列出该目录下已入库的版本数，用来确认 firmware_dir 没写错",
            )
        )
        bar.addStretch(1)
        bar.addWidget(self._button("保存", dialog.accept))
        bar.addWidget(self._button("取消", dialog.reject))
        layout.addLayout(bar)

        _fill(load_catalog(path).products)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        try:
            catalog = _current_catalog()
        except Exception as exc:
            self._warn(f"配置表有问题，未保存：{exc}")
            return
        if not catalog:
            answer = QMessageBox.question(
                self,
                "保存空表？",
                "这张表一行都没有，保存后第 2 步将没有产品型号可选。确定保存？",
            )
            if answer != QMessageBox.StandardButton.Yes:
                return
        try:
            saved = save_catalog(path, catalog)
        except Exception as exc:
            self._warn(f"保存失败（配置表未被改动）：{exc}")
            return
        self._wizard_log(f"✓ 产品型号配置表已保存：{saved}（{len(catalog)} 个型号）")
        self._reload_catalog()

    def _wizard_capacity(self, *, silent: bool = False, parent=None) -> object:
        """批量能力预检：一次说清"这批机器能不能一次刷完"。

        ``silent=True``（升级前自动调用）时只写日志、不弹窗 —— 自动流程里再弹一个
        "请阅读报告"的对话框，用户会条件反射地点掉。

        ``parent`` 是弹窗的父窗口，缺省是主窗口。从「参数设置」对话框里点这个按钮时
        必须传那个对话框 —— 它是**应用级模态**的，挂在主窗口上的弹窗会被它挡在后面。

        弹窗分三层，是为了让"要不要看下去"由结论决定：

        * 首行 = 一句话结论（:attr:`CapacityReport.verdict`，含**单次并发不要超过几台**）；
        * 正文 = 并发上限 + 当前设置该不该改 + 规模 + **没通过的项**（用户最需要先看到的几条）；
        * 详情 = 完整报告（13 项逐条 + 口径）；
        * 「日志」页 = 同一份完整报告（关掉弹窗也留档，可筛选 / 导出 / 回看）。
        """
        from firmware_manager.capacity import preflight_capacity

        ctx = self._require_inventory()
        if ctx is None:
            return None
        root = as_path(self.firmware_edit.text())
        hosts, devices = self._scan_scope(ctx)

        counts: list[int] = []
        for host in hosts:
            counts.append(sum(1 for row in devices if row["host_id"] == host.id))

        workspace = ctx.layout.root
        hint = (
            "升级前自动预检：结论会记入「日志」页；真实执行前还有一次二次确认"
            if silent
            else "手动预检：只读体检，不连接目标机、不写任何东西"
        )
        report = preflight_capacity(
            host_count=len(hosts),
            per_host_device_counts=counts,
            settings=ctx.settings,
            workspace_root=workspace,
            firmware_bytes=self._firmware_bytes(ctx, root) if root is not None else 0,
            reboot_required=self._reboot_after_any(),
            device_count=len(devices),
        )
        self._capacity_report = report
        self._wizard_log(report.render(hint=hint))
        self._set_status(f"批量能力预检：{report.verdict}")

        if not silent:
            icon = QMessageBox.Icon.Warning if report.failures else QMessageBox.Icon.Information
            box = QMessageBox(parent if parent is not None else self)
            box.setIcon(icon)
            box.setWindowTitle("批量能力预检")
            box.setText(report.verdict)
            box.setInformativeText(self._capacity_dialog_summary(report))
            box.setDetailedText(report.render())
            box.exec()
        return report

    def _wizard_distribute(self, *, relay=None) -> bool:
        """「固件及工具传送」（主线第 ③ 步）——把**计划里那些目标版本**的

        固件镜像 + 对应厂商 CLI 送到目标机的默认目录。

        ``relay`` 是**这一次传送**结束后的接力回调（缺省时按
        ``_auto_flash_pending_distribute`` 自动挂 :meth:`_on_flash_distribute_done`）。
        一键升级有两处会传送，**去向不同**，所以必须能指定：

        * 计划之后的那次 → 传送成功接第 ④ 步执行；
        * 扫描之后、计划之前的**补铺工具**（见 :meth:`_tool_priming_needed`）→
          传送成功要**重扫**，而不是直接开刷（那时连计划都还没有）。

        返回值：``True`` = 已经起了传送 Worker；``False`` = **这一轮没送出去**（原因已逐条
        记进「日志」页）。**一键升级靠它决定第 ③ 步之后走不走得下去** ——
        ``False`` 一律停下，因为第 ④ 步执行依赖这一步铺过去的厂商 CLI
        （见 :meth:`_maybe_auto_distribute`）。

        **不弹窗**（V1.6 现场口径）：要传什么完全由"第 2 步选了哪些产品、各刷到哪一版"
        决定 —— 固件取自这些产品的目标版本，工具取自这些产品 ``tool`` 字段在
        **主控工具库**（``<固件仓库>/tools/``）里的同名文件。既然答案是确定的，
        再让人在一个对话框里勾一遍只是多一个出错的地方（也容易让人以为"不勾就不会传"）。

        **为什么它必须夹在计划与执行之间**（V1.7）：目标机默认没装厂商 CLI，
        不先送过去，执行期会逐台报 ``TOOL_MISSING``；而"送哪一版镜像"只有计划知道，
        所以它也不能排到计划之前。

        **按主机分范围**（V1.8）：只把固件送给"机上有这款卡"的主机。一个机柜里
        往往只有少数几台插着你选的那款卡，整批广播的代价是"选了 1 款型号却往 30 台
        机器上各推几百 MB"。工具跟着固件走 —— 没那款卡的主机连都不建。

        **本次扫描 SSH 不可达的主机连范围判定都不进**（V1.9）：库内那张"机上有这款卡"
        的账是**上次扫描的残留**（``upsert_devices`` 只增不删），连不上的机器既送不进去
        也刷不了；留着它只会让 ③ 以"未全部成功"收场，把整条一键升级拦停在一台本来就
        刷不了的机器上（见 :meth:`_unreachable_host_ids`，与 ② 同一口径）。
        """
        from firmware_manager.distribute import resolve_remote_dir

        ctx = self._require_inventory()
        if ctx is None:
            return False
        hosts = self._enabled_hosts(ctx)
        if not hosts:
            self._warn(
                "主机清单里没有任何**启用**的主机，没有可传送的目标。\n"
                "请到「主机」页确认清单（「纳管」列为「是」）后再试。"
            )
            return False
        # 本次扫描 SSH 不可达的主机**在范围判定之前就剔掉** —— 与 ② 生成计划同一口径
        # （:meth:`_unreachable_host_ids`），也同一理由：``upsert_devices`` 只增不删，
        # 主机连不上时库内留的是**上次扫描的残留设备**，它看上去"机上有这款卡"，
        # 于是 ③ 会派车去连一台连不上的机器：白等一次建连超时，再把"未全部成功"
        # 写进 ``failed_hosts``。而那台机器 ② 早已排除在计划外、④ 也刷不了它 ——
        # **结果是几台连不上的机器把整批卡在第 ③ 步**（2026-10-03 现场：srv-002 /
        # srv-003 不可达，③ 报失败并停下，而真正要刷的那几台本来毫无问题）。
        unreachable = self._unreachable_host_ids()
        unreachable_hosts = [host for host in hosts if host.id in unreachable]
        if unreachable_hosts:
            self._wizard_log(
                f"  ⓘ 已跳过 {len(unreachable_hosts)} 台本次扫描 SSH 不可达的主机"
                f"（{'、'.join(host.id for host in unreachable_hosts)}）："
                "库内设备为上次扫描残留，连不上无法刷写，不为它们做无谓的建连"
            )
            hosts = [host for host in hosts if host.id not in unreachable]
        if not hosts:
            self._warn(
                "启用的主机在本次扫描里**全部 SSH 不可达**，没有可传送的目标。\n"
                "· 它们库内的设备是上次扫描的残留，连不上就无法刷写；\n"
                "· 请按「主机」页的「SSH 状态」列修好地址 / 账号 / 网络（清单在"
                "「编辑主机清单」里改），修好后点「① 扫描设备」重扫。"
            )
            return False

        root = as_path(self.firmware_edit.text())
        if root is None:
            self._warn("请先指定固件仓库目录（含 MANIFESTS.sha256 的那个目录）")
            return False

        try:
            remote_dir = resolve_remote_dir(self._distribute_dir_default())
        except ValueError as exc:
            self._warn(f"分发目录不可用：{exc}\n请到「参数设置」里改 execution.distribute_dir")
            return False

        firmware_pairs, manifests, fw_problems = self._firmware_distribution_items(ctx, root)
        tool_items, tool_problems, tool_owners = self._product_tool_items(root, manifests)

        self._goto_tab(_TAB_WIZARD)
        for problem in (*fw_problems, *tool_problems):
            self._wizard_log(f"  ⚠ {problem}")
        if not firmware_pairs and not tool_items:
            # 具体原因必须进弹窗：只写向导日志的话，用户看到的就是"你没选产品"，
            # 而他明明选了（2026-10-12 现场：刚上传的 2.500.4.84 被读成"仓库里没有
            # manifest"，弹窗却让人回第 2 步重选，怎么重试都是同一句）。
            detail = (
                "".join(f"\n· {problem}" for problem in (*fw_problems, *tool_problems))
                or "\n· 第 2 步没有选中任何「产品 + 目标版本」，或选中的版本还没有上传固件。"
            )
            self._warn(
                "没有要传送的文件：\n"
                "· 固件来自「第 2 步」选中的产品 + 目标版本；\n"
                "· 工具来自这些固件 Manifest 的「管理工具」，且必须已经在主控工具库里"
                "（第 2 步「上传升级工具」上传，或在「导入固件镜像」里点「导入工具…」）。"
                f"\n\n本次取件结果：{detail}"
            )
            return False

        items, items_by_host, skipped = self._scoped_distribution(
            ctx, hosts, firmware_pairs, manifests, tool_items, tool_owners
        )
        # 范围决策要看得见：只报"3 台"，用户没法判断"该不该是 3 台"。
        # 分母是**实际要建连的主机数**，不是清单台数 —— 后者会把"省下来的机器"
        # 也算成失败，看起来像漏传。
        receivers = [host for host in hosts if items_by_host.get(host.id)]
        self._wizard_log(
            f"传送 {len(items)} 个文件（固件 {len(firmware_pairs)} / 工具 {len(tool_items)}）"
            f" → {remote_dir}（{len(receivers)}/{len(hosts)} 台主机："
            f"{'、'.join(host.display_name for host in receivers) or '无'}）"
        )
        for host in hosts:
            if host.id in skipped:
                self._wizard_log(f"  · {host.display_name}：机上没有本次选中的型号，跳过（不建连）")
        # 逐主机说清"这台上要铺哪些工具"：工具是跟着固件走的，用户需要能核对
        # "这台机器为什么没收到 storcli64"（答案是机上没那款卡），而不是以为漏传了。
        for host in receivers:
            names = sorted(
                str(item.local_path.name)
                for item in items_by_host.get(host.id, ())
                if item.kind == "tool"
            )
            self._wizard_log(f"  · {host.display_name}：工具 {'、'.join(names) or '（无需）'}")
        if not receivers:
            self._warn(
                "本次选中的型号在**任何**启用主机上都没有发现设备，因此没有任何文件可传。\n"
                "· 请先点「① 扫描设备」确认这些卡确实在目标机上"
                "（若整批都没扫到，多半是目标机还没有厂商 CLI，看扫描提示）；\n"
                "· 再核对「设备」页的「厂商型号」列：PCI ID 相同的不同型号"
                "（如 9560-8i / 9560-16i）只能按型号区分，选错了型号也会走到这句话。\n"
                "一键升级到此结束，不会进入执行。"
            )
            return False
        # 一键升级链路里跑时挂上接力回调：传送成功 → 继续第 ④ 步；失败 → 停下来。
        # ``relay`` 显式给出时以它为准（补铺工具那一次要接的是"重扫"，不是"开刷"）。
        on_done = relay
        if on_done is None and self._auto_flash_pending_distribute:
            on_done = self._on_flash_distribute_done
        self._start_distribute(
            hosts=hosts,
            items=items,
            remote_dir=remote_dir,
            on_done=on_done,
            items_by_host=items_by_host,
        )
        return True

    def _wizard_tool_library(self) -> None:
        """「上传升级工具」入口（第 2 步按钮 / Ctrl+U / 导入固件镜像对话框都能进）。

        V1.6 起"传送"不再弹对话框，工具库的管理入口就从那里挪到了主路径上 ——
        否则用户会发现"工具要上传"这件事在界面上没有任何落点。
        """
        root = self._require_firmware_dir(create=True)
        if root is None:
            return
        from firmware_manager.tool_library import tool_library_dir

        if self._manage_tool_library(root):
            self._wizard_log(f"主控工具库已更新：{tool_library_dir(root)}")

    def _wizard_log(self, text: str) -> None:
        """**结果类**输出的唯一出口：全部进「日志」页（向导页自 2026-10-26 起没有输出框）。

        **为什么撤掉那块面板**：同一份文本在两个面各写一遍，两面的过滤口径却不同
        （向导框不过滤，日志页按来源 / 主机 / 内容过滤），用户看到的"同一件事"
        迟早不一样；而它在长任务里还会把第 3 步的四步主线挤成两行。

        为了"点了按钮一定有反应"，这里补两件事：

        * 写之前先保证这段文本在**当前**日志视图里看得见（``_reveal_log_result``）：
          看的是历史 Job 就切回实时；主机 / 内容过滤器把整段都滤掉就复位成「全部」；
        * 把首行回执到状态栏（``_echo_result_status``）—— 人在向导页也看得到
          "发生了什么"，完整内容切到「日志」页（Ctrl+7）看。

        厂商名脱敏两个出口都要有：``_log`` 会统一洗，这里先洗一次是给**状态栏
        回执**用的（洗过的文本里真名已不在，``_log`` 再洗一次是幂等的）。
        """
        masked = _mask_vendor_names(str(text), self._log_vendor_mask)
        self._reveal_log_result(masked)
        self._log(masked)
        self._echo_result_status(masked)

    def _wizard_hosts(self) -> None:
        """第 1 步：主机清单表格化增删改，保存前校验并备份。

        **两处控件选择是刻意的**（需求 9）：

        * 「纳管」用**下拉**而不是让人手打"是/否"。手打的话 ``是`` / ``y`` / ``yes`` /
          ``启用`` 都进得来，而解析侧只认"否"以外的一切 —— 写错的人以为自己关掉了，
          机器却照样被刷。
        * 「密码」用**掩码输入框**（``EchoMode.Password``），明文不上屏。清单里本来
          也不回显密码（留空 = 不改），掩码只是保证新输入的那一次也不暴露在屏幕上
          —— 现场经常是投屏/共享桌面上操作。

        **BMC 三列**（2026-10-14）：地址 / 用户名 / 口令。「BMC密码」与 SSH 密码同
        语义：掩码输入、不回显、留空 = 保持原样；并存时 ``bmc_credentials_env``
        环境变量优先。**列号一律由 ``headers.index`` 查出** —— 硬编码列号在增列时
        会静默错位（把口令写进别的字段）。

        **first column 合并格**（2026-10-15 需求）：以前是「复选框一列 + 序号一列 +
        表格自带的行号」，表头下并排出现三个数字，纯冗余。现在**序号直接写在复选框
        的文字里**（`☑ 1`）—— 选择与序号合并到同一个单元格，独立的「序号」列与
        表格左侧行号列一并拿掉。删除/新增行后由 ``_update_seq`` 重写这段文字。

        **地址列 = OS地址/IP**（同日需求）：和 BMC带外区分开，且必须**给足宽度** ——
        旧版把「地址/IP」设成 Stretch，而其余列宽总和已超过视口，结果这一列被挤到
        31px，"172.17.229.55" 只剩一个点。现在主机ID / 密码 / 纳管 等列让出宽度，
        地址列不再被挤（列宽见 ``widths``）。
        """
        from PySide6.QtWidgets import QAbstractItemView, QDialog, QTableWidgetItem

        from firmware_manager.inventory import HostDraft, InventoryEditor

        path = as_path(self.inventory_edit.text())
        if path is None:
            self._warn("主机清单路径为空：工具没找到 inventory/hosts.yaml（整包拷走时别落下它）")
            return
        # 文件不存在也允许编辑：新装的工具本来就还没有清单，第一次就是要**建**它。
        # （父目录由 InventoryEditor.save() 自己 mkdir，不必在这里挡。）

        # ---- 列定义（顺序即 widths 顺序）：
        #      选择(含序号) | 主机ID | 显示名 | OS地址/IP | 用户名 | 端口 | 密码 |
        #      纳管 | BMC地址/IP | BMC用户名 | BMC密码
        headers = (
            "选择",
            "主机 ID",
            "显示名",
            "OS地址/IP",
            "用户名",
            "端口",
            "密码",
            "纳管",
            "BMC地址/IP",
            "BMC用户名",
            "BMC密码",
        )
        #: 逐列宽度。**总和必须明显小于表格视口**（对话框 1400px 时约 1340px）——
        #: 一旦超了，唯一被设成 Stretch 的地址列就会被反向挤没（旧版正是这样把
        #: IP 挤成了"1..."）。主机ID / 密码 / 纳管 按用户口径先行让出宽度。
        widths = (66, 120, 130, 200, 100, 64, 120, 78, 152, 100, 120)
        check_column = 0
        # 独立的「序号」列已删除（序号画在首列复选框上）；表格左侧行号列也一并隐藏
        # （在下面 ``table.verticalHeader().setVisible(False)``），序号只留一个来源。
        # 列号一律由表头查出（不硬编码）：增列时保存映射不会静默错位。
        id_column = headers.index("主机 ID")
        hostname_column = headers.index("显示名")
        address_column = headers.index("OS地址/IP")
        username_column = headers.index("用户名")
        port_column = headers.index("端口")
        password_column = headers.index("密码")
        enabled_column = headers.index("纳管")
        bmc_address_column = headers.index("BMC地址/IP")
        bmc_username_column = headers.index("BMC用户名")
        bmc_password_column = headers.index("BMC密码")
        dialog = QDialog(self)
        dialog.setWindowTitle(f"主机清单 — {path}")
        dialog.resize(1400, 540)
        layout = QVBoxLayout(dialog)
        layout.addWidget(
            hint_label(
                "「纳管」选“否”的机器不参与扫描与升级；「密码」留空表示保持原样"
                "（也可改用环境变量 FWMANAGER_<主机ID>_PASSWORD）。\n"
                "BMC 三列都可留空；只填「BMC地址/IP」也能做带外探活。"
                "「BMC密码」留空 = 保持原样（也可走清单里的 bmc_credentials_env 环境变量，二者并存时环境变量优先）。\n"
                "主机 ID 是数据库主键与 backup/logs 的目录键，不支持改名 —— 要改名请删掉这一行再新增。\n"
                "「OS地址/IP」是带内（操作系统）地址；带外地址填右边的 BMC 三列。\n"
                "首列勾选框旁的数字是本行序号：勾选复选框可**多选**，点「删除选中行」可一次删除所有勾选的行。"
            )
        )

        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(list(headers))
        table.setEditTriggers(QAbstractItemView.EditTrigger.AllEditTriggers)
        table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        table.setAlternatingRowColors(True)
        header = table.horizontalHeader()
        header.setStretchLastSection(False)
        # 序号只有一个来源（首列复选框上的数字），表格左侧行号列不再显示
        table.verticalHeader().setVisible(False)
        for column, width in enumerate(widths):
            table.setColumnWidth(column, width)
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
        # 地址列吃掉多余宽度（列号取自表头）
        header.setSectionResizeMode(address_column, QHeaderView.ResizeMode.Stretch)
        layout.addWidget(table, 1)

        try:
            editor = InventoryEditor(path)
            drafts = editor.drafts()
        except Exception as exc:
            self._warn(f"清单读取失败：{exc}")
            return
        self._wizard_log(f"已载入清单 {path}（{len(drafts)} 台）")

        def _cell_text(row: int, column: int) -> str:
            """读单元格：优先读**控件**（下拉 / 输入框），否则读 item。"""
            widget = table.cellWidget(row, column)
            if widget is not None:
                for name in ("currentText", "text"):
                    getter = getattr(widget, name, None)
                    if callable(getter):
                        return str(getter()).strip()
            item = table.item(row, column)
            return item.text().strip() if item else ""

        def _update_seq() -> None:
            """重排所有行的序号（删除/新增行后调用）。

            序号不在独立列里，而是**写在首列复选框的文字上**（2026-10-15 起）——
            直接改文字即可，不必再维护一列 items。
            """
            for r in range(table.rowCount()):
                box = table.cellWidget(r, check_column)
                if box is not None:
                    box.setText(str(r + 1))

        def _fill_row(row: int, draft: HostDraft | None) -> None:
            # 首列合并格：**选择 + 序号**。以前复选框一列、自动序号又一列，加上
            # 表格自带行号，表头下并排三个数字 —— 现在序号直接嵌进复选框文字。
            chk = QCheckBox(str(row + 1))
            chk.setToolTip("勾选后可批量删除；前面的数字是本行序号（自动编号）")
            table.setCellWidget(row, check_column, chk)

            # 可编辑文本列（列号全部来自表头，增删列不会错位）
            for column, value in (
                (id_column, draft.id if draft else ""),
                (hostname_column, (draft.hostname or "") if draft else ""),
                (address_column, draft.address if draft else ""),
                (username_column, draft.username if draft else "root"),
                (port_column, str(draft.port) if draft else "22"),
                (bmc_address_column, (draft.bmc_address or "") if draft else ""),
                (bmc_username_column, (draft.bmc_username or "") if draft else ""),
            ):
                item = QTableWidgetItem(value)
                item.setToolTip(value)
                if draft is not None and column == id_column:
                    # 主机 ID 是 DB 主键与 backup/logs 目录键（§7 R46），改名会让历史
                    # Job 与历史产物对不上 —— 所以要改名只能"删掉再新增"。
                    item.setFlags(item.flags() & ~Qt.ItemFlag.ItemIsEditable)
                    item.setToolTip("主机 ID 是目录键，不支持改名（请删除后新增）")
                table.setItem(row, column, item)

            # SSH 密码：掩码输入框，留空 = 不改
            secret = QLineEdit()
            secret.setEchoMode(QLineEdit.EchoMode.Password)
            secret.setPlaceholderText("留空 = 保持原样")
            secret.setToolTip(
                "留空 = 保持原样 / 改用环境变量 FWMANAGER_<主机ID>_PASSWORD\n"
                "输入的内容以掩码显示，不落明文到界面"
            )
            table.setCellWidget(row, password_column, secret)

            # BMC 密码：同样掩码、同样"留空 = 保持原样"（清单里的明文不回显到界面）
            bmc_secret = QLineEdit()
            bmc_secret.setEchoMode(QLineEdit.EchoMode.Password)
            bmc_secret.setPlaceholderText("留空 = 保持原样")
            bmc_secret.setToolTip(
                "BMC 登录口令：留空 = 保持原样；也可走清单里的 bmc_credentials_env 环境变量\n"
                "（二者并存时环境变量优先）。输入以掩码显示"
            )
            table.setCellWidget(row, bmc_password_column, bmc_secret)

            # 纳管：下拉，只有 是 / 否 两种取值
            enabled = QComboBox()
            enabled.addItems(("是", "否"))
            enabled.setCurrentText("是" if (draft.enabled if draft else True) else "否")
            enabled.setToolTip("选“否”= 这台机器不参与扫描与升级（清单里 enabled=false）")
            table.setCellWidget(row, enabled_column, enabled)

        def _add_row() -> None:
            table.insertRow(table.rowCount())
            _fill_row(table.rowCount() - 1, None)

        def _checked_rows() -> list[int]:
            """返回所有勾选了复选框的行号（从大到小，删除时不影响前面的索引）。"""
            result: list[int] = []
            for r in range(table.rowCount()):
                chk = table.cellWidget(r, check_column)
                if chk is not None and chk.isChecked():
                    result.append(r)
            return sorted(result, reverse=True)

        def _remove_checked() -> None:
            """批量删除勾选的行；若无勾选则删当前行（兼容单选操作习惯）。"""
            rows = _checked_rows()
            if not rows:
                cur = table.currentRow()
                if cur >= 0:
                    rows = [cur]
            for r in rows:
                table.removeRow(r)
            _update_seq()

        for index, draft in enumerate(drafts):
            table.insertRow(index)
            _fill_row(index, draft)

        bar = QHBoxLayout()
        add = self._button("新增一行", _add_row)
        remove = self._button(
            "删除选中行", _remove_checked, "勾选复选框可批量删除；未勾选时删当前行"
        )
        save = self._button("保存", dialog.accept)
        cancel = self._button("取消", dialog.reject)
        for widget in (add, remove):
            bar.addWidget(widget)
        bar.addStretch(1)
        bar.addWidget(save)
        bar.addWidget(cancel)
        layout.addLayout(bar)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        try:
            fresh = InventoryEditor(path)
            kept: set[str] = set()
            for row in range(table.rowCount()):
                host_id = _cell_text(row, id_column)
                if not host_id:
                    continue
                kept.add(host_id)
                port = _cell_text(row, port_column)
                draft = HostDraft(
                    id=host_id,
                    address=_cell_text(row, address_column),
                    username=_cell_text(row, username_column) or "root",
                    hostname=_cell_text(row, hostname_column) or None,
                    port=int(port) if port.isdigit() else 22,
                    password=_cell_text(row, password_column) or None,
                    enabled=_cell_text(row, enabled_column) != "否",
                    bmc_address=_cell_text(row, bmc_address_column) or None,
                    bmc_username=_cell_text(row, bmc_username_column) or None,
                    bmc_password=_cell_text(row, bmc_password_column) or None,
                )
                fresh.upsert(draft)
            for host_id in [draft.id for draft in fresh.drafts()]:
                if host_id not in kept:
                    fresh.remove(host_id)

            problems = fresh.validate()
            if problems:
                self._warn("清单有问题，未保存：\n" + "\n".join(problems))
                return
            backup = fresh.save()
            self._wizard_log(f"✓ 清单已保存：{path}（备份 {backup}）")
            self._refresh_ready_line()
        except Exception as exc:
            self._warn(f"保存失败（清单未被改动）：{exc}")

    def _wizard_firmware(self) -> None:
        """第 2 步：新固件入库 —— 拷镜像 + 写 manifest + 刷新索引 + 体检。"""
        root = self._require_firmware_dir(create=True)
        if root is None:
            return
        draft = self._firmware_form(root)
        if draft is not None:
            self._publish_draft(root, draft)

    def _wizard_manage(self) -> None:
        """第 2 步：查看 / 修改**已有**厂商与固件（小白改已入库内容的唯一入口）。

        不做成"打开文件夹自己改 YAML"是因为那三步里任何一步漏了都会让整仓
        拒绝加载（§10.2），而症状要到刷写现场才出现。这里每个动作都走
        :mod:`firmware_manager.firmware_repo` 的服务层，改完立刻刷新索引 + 体检。

        四个动作各自独立成方法（而不是塞在闭包里）：它们的输入输出都是
        "仓库路径 + 一个包/厂商"，独立之后才能被按钮级冒烟直接调用 ——
        "点了按钮没反应"和"点了报错"在闭包里是分不出来的。
        """
        from PySide6.QtWidgets import QDialog

        from firmware_manager.firmware_repo import describe_packages, list_vendors

        root = self._require_firmware_dir()
        if root is None:
            return

        try:
            packages = list(describe_packages(root))
            vendors = list(list_vendors(root))
        except Exception as exc:
            # 弹框提供「修复仓库索引」：修好了就重试一次，仍不行才放弃。
            if not self._repair_repo_index_dialog(root, exc):
                return
            try:
                packages = list(describe_packages(root))
                vendors = list(list_vendors(root))
            except Exception as exc2:
                self._warn(f"修复后仍无法读取固件仓库：{exc2}")
                return
        if not packages:
            self._warn("仓库里还没有任何已登记的固件包：先用「导入固件镜像」加一个")
            return

        dialog = QDialog(self)
        dialog.setWindowTitle(f"已有厂商与固件 — {root}")
        dialog.resize(1120, 640)
        layout = QVBoxLayout(dialog)
        tip = QLabel(
            "先选中一行再点按钮。每个动作都会自动刷新 MANIFESTS.sha256 并体检一次 ——\n"
            "手工改 YAML 最常漏的就是刷新索引，而漏了之后整仓固件都会被拒绝加载。"
        )
        tip.setStyleSheet("color: #666666;")
        layout.addWidget(tip)

        headers = (
            "厂商",
            "类型",
            "型号",
            "目标版本",
            "Adapter",
            "管理工具",
            "PCI ID",
            # 回滚功能已停用：不再显示「回滚」列。
            # "回滚",
            "镜像文件",
        )
        table = self._new_table(headers)
        layout.addWidget(table, 1)

        state = {"packages": packages, "vendors": vendors}

        def _reload() -> None:
            try:
                state["packages"] = list(describe_packages(root))
                state["vendors"] = list(list_vendors(root))
            except Exception as exc:
                self._warn(f"刷新失败：{exc}")
                return
            self._fill_table(table, _rows())
            vendor_combo.clear()
            vendor_combo.addItems([item.vendor for item in state["vendors"]])

        def _rows() -> list[tuple[str, ...]]:
            return [
                (
                    item.vendor,
                    item.device_type,
                    item.model,
                    item.target_version,
                    item.adapter,
                    item.tool,
                    f"{item.pci_vendor}:{item.pci_device}" if item.pci_vendor else "—",
                    # 回滚功能已停用：不再显示回滚能力。
                    item.firmware_file,
                )
                for item in state["packages"]
            ]

        def _selected():
            row = table.currentRow()
            items = state["packages"]
            return items[row] if 0 <= row < len(items) else None

        def _on_modify() -> None:
            package = _selected()
            if package is None:
                self._warn("请先选中一行")
                return
            if self._modify_package(root, package):
                _reload()

        def _on_delete() -> None:
            package = _selected()
            if package is None:
                self._warn("请先选中一行")
                return
            if self._delete_package(root, package):
                _reload()

        def _on_rename() -> None:
            if self._rename_vendor(root, vendor_combo.currentText()):
                _reload()

        def _on_defaults() -> None:
            name = vendor_combo.currentText()
            info = next((item for item in state["vendors"] if item.vendor == name), None)
            if self._edit_vendor_defaults(root, name, info):
                _reload()

        self._fill_table(table, _rows())

        bar = QHBoxLayout()
        bar.addWidget(
            self._button("修改选中固件…", _on_modify, "改型号/版本/PCI/Adapter，镜像可留空")
        )
        bar.addWidget(self._button("删除选中固件…", _on_delete, "删整个版本目录，并自动刷新索引"))
        bar.addStretch(1)
        bar.addWidget(QLabel("厂商："))
        vendor_combo = QComboBox()
        vendor_combo.addItems([item.vendor for item in state["vendors"]])
        bar.addWidget(vendor_combo)
        bar.addWidget(
            self._button(
                "改厂商名…", _on_rename, "搬目录 + 改 manifest 的 vendor/id（不动 adapter 类名）"
            )
        )
        bar.addWidget(
            self._button(
                "改默认工具 / Adapter…",
                _on_defaults,
                "批量改该厂商旗下所有固件的 upgrade.tool 与 adapter",
            )
        )
        bar.addStretch(1)
        bar.addWidget(self._button("关闭", dialog.reject))
        layout.addLayout(bar)

        dialog.exec()
        self._refresh_dashboard()

    def _wizard_settings(self) -> None:
        """第 1 步：参数设置 —— 点选式改 settings.yaml（只写勾中的项，注释一字不动）。

        **勾选框的语义 = "这一项是不是我显式改过"**（V1.3 收紧）：

        * 勾上 + 保存 → 把该项写进文件（生效）；
        * **取消勾选 + 保存 → 把该项从文件里去掉，恢复成代码默认值**。

        旧版取消勾选后文件里那行仍然生效 —— 界面显示"没改过"、行为却按改过的来，
        这是覆盖型配置最容易骗人的地方。现在两者一致，并额外提供
        「恢复默认配置」一键把**全部**已改项还原（需求 2）。
        """
        from PySide6.QtWidgets import QDialog, QDoubleSpinBox, QFormLayout

        from firmware_manager.settings_editor import iter_fields, load_effective, save_overrides

        path = as_path(self.settings_edit.text())
        if path is None or not path.is_file():
            self._warn("配置文件不存在：工具没找到 config/settings.yaml（整包拷走时别落下它）")
            return
        try:
            settings = load_effective(path)
            fields = iter_fields(settings)
        except Exception as exc:
            self._warn(f"配置读取失败：{exc}")
            return

        dialog = QDialog(self)
        dialog.setWindowTitle(f"参数设置 — {path.name}")
        dialog.resize(860, 700)
        root = QVBoxLayout(dialog)
        root.addWidget(
            QLabel(
                "只勾选你要改的项目。其余项继续用代码里的默认值（不会写进文件）——\n"
                "这样将来升级工具、默认值变了，你的配置也不会变成“静默的旧值”。\n"
                "取消勾选再保存 = 把这一项恢复成默认值（从文件里去掉）；"
                "要一次全部还原，点下面的「恢复默认配置」。"
            )
        )

        #: 2026-10-02：原先这里挂着「内网带宽」那一行的「测一下」按钮及其后台线程。
        # 该项已从表单移除（估算改用自动实测的真实吞吐，见 ``firmware_manager.bandwidth``），
        # 所以按钮、测速线程与 ``_stop_probe`` 一并删除。

        def _capacity_row() -> QHBoxLayout:
            """「同时刷几台机器」正下方的「批量能力预检」按钮（2026-10-10 挪到这里）。

            预检给出的结论里，第一条就是**这一格的取值上限**（``CapacityReport``
            的"单次并发不要超过几台"）。把它放在被它指导的那一格旁边，用户不必记
            "那个按钮在另一页的第 3 步"。

            ⚠️ 预检读的是**已经保存**的配置（``ctx.settings``），所以改完这一格要先
            「保存」再看 —— 这句必须写在按钮旁边，否则用户会以为预检没算他刚填的值。
            """
            line = QHBoxLayout()
            line.addWidget(
                self._button(
                    "批量能力预检",
                    lambda: self._wizard_capacity(parent=dialog),
                    "按**当前已保存的配置**体检：单次并发**最多**几台（上限）、主控内存 / "
                    "磁盘 / 文件句柄、SQLite 写并发、单台耗时估算与分批建议。\n"
                    "那个上限是主控的**承受极限**，不是「目标值」—— 并发不要超过它。\n"
                    "只读：不连接目标机、不写任何东西。\n"
                    "改完上面这一格请先点「保存」，预检才会按新值算。",
                    height=30,
                )
            )
            caption = QLabel("按已保存的配置算并发上限；改完上面这一格先「保存」再看")
            set_role(caption, "caption")
            line.addWidget(caption)
            line.addStretch(1)
            return line

        form = QFormLayout()
        controls: list[tuple[object, object, object]] = []  # (checkbox, widget, field)
        for field in fields:
            check = QCheckBox(field.label)
            check.setToolTip(field.hint or field.name)
            check.setChecked(field.is_overridden)
            if field.kind == "bool":
                widget = QComboBox()
                widget.addItems(("true", "false"))
                widget.setCurrentText("true" if field.current else "false")
            elif field.kind in {"int", "float"}:
                widget = QSpinBox() if field.kind == "int" else QDoubleSpinBox()
                widget.setRange(-1, 1_000_000)
                widget.setValue(int(field.current) if field.kind == "int" else float(field.current))
            else:
                widget = QLineEdit(str(field.current))
            widget.setMinimumWidth(220)
            widget.setEnabled(check.isChecked())
            check.stateChanged.connect(
                lambda _state, box=check, w=widget: w.setEnabled(box.isChecked())
            )
            row = QHBoxLayout()
            row.addWidget(check, 2)
            row.addWidget(widget, 2)
            default_label = QLabel(f"默认 {field.default}")
            set_role(default_label, "caption")
            row.addWidget(default_label, 1)
            form.addRow(row)
            controls.append((check, widget, field))
            # 「批量能力预检」紧跟「同时刷几台机器」（它给出的就是这一格该填多少）。
            if (field.section, field.name) == _CAPACITY_ANCHOR_FIELD:
                form.addRow(_capacity_row())
        root.addLayout(form, 1)

        def _set_widget_value(widget, field, value) -> None:
            if field.kind == "bool":
                widget.setCurrentText("true" if value else "false")
            elif field.kind in {"int", "float"}:
                widget.setValue(value)
            else:
                widget.setText(str(value))

        def _restore_all() -> None:
            """把表单整体还原成"全默认、全不勾"。

            只改**表单**；真正落盘发生在点「保存」时 —— 那样用户还能反悔。
            """
            for check, widget, field in controls:
                check.setChecked(False)
                _set_widget_value(widget, field, field.default)
            self._wizard_log(
                f"已在表单里恢复成全部默认值；点「保存」才会真正写回 {path.name}（会先自动备份）。"
            )

        buttons = QHBoxLayout()
        restore = self._button(
            "恢复默认配置",
            _restore_all,
            "把全部参数还原成代码里的默认值（取消所有勾选）。点「保存」后才写回文件，"
            "原文件会自动备份成 .bak",
        )
        buttons.addWidget(restore)
        buttons.addStretch(1)
        buttons.addWidget(self._button("保存", dialog.accept))
        buttons.addWidget(self._button("取消", dialog.reject))
        root.addLayout(buttons)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            return

        overrides: dict[str, dict[str, object]] = {}
        for check, widget, field in controls:
            if not check.isChecked():
                continue
            if field.kind == "bool":
                value: object = widget.currentText() == "true"
            elif field.kind == "int":
                value = int(widget.value())
            elif field.kind == "float":
                value = float(widget.value())
            else:
                value = widget.text().strip()
            overrides.setdefault(field.section, {})[field.name] = value

        # 取消勾选 = 恢复默认：把"打开时本来是覆盖状态、现在没被勾"的项从文件里去掉。
        restore_map: dict[str, dict[str, object]] = {}
        for _check, _widget, field in controls:
            if not field.is_overridden:
                continue
            if overrides.get(field.section, {}).get(field.name) is not None:
                continue
            restore_map.setdefault(field.section, {})[field.name] = field.default

        if not overrides and not restore_map:
            self._wizard_log("没有勾选任何项，settings.yaml 未改动。")
            return
        try:
            backup = save_overrides(path, overrides, restore=restore_map)
        except Exception as exc:
            self._warn(f"保存失败（settings.yaml 已还原）：{exc}")
            return
        parts: list[str] = []
        if overrides:
            parts.append(f"写入覆盖项 {overrides}")
        if restore_map:
            restored = [
                f"{section}.{name}" for section, items in restore_map.items() for name in items
            ]
            parts.append(f"恢复默认 {restored}")
        self._wizard_log(f"✓ 已保存 {path}（备份 {backup}）\n  " + "\n  ".join(parts))
        # 配置变了 → **必须**丢掉缓存的 AppContext，否则下一处 ctx.settings 还是旧值
        # （预检 / 并发 / 超时全读它）。旧 engine 由 _drop_ctx 负责 dispose。
        self._drop_ctx()
        # 分发目录可能刚被改过 —— 第 3 步那一行提示要跟着走。
        self._refresh_distribute_label()

    def _wizard_import_excel(self) -> None:
        """第 1 步：上传主机清单 —— Excel / CSV 批量导入。"""
        from firmware_manager.inventory import import_into

        inventory = as_path(self.inventory_edit.text())
        if inventory is None:
            self._warn("主机清单路径为空：工具没找到 inventory/hosts.yaml（整包拷走时别落下它）")
            return
        source, _ = QFileDialog.getOpenFileName(
            self, "选择主机清单表格", "", "表格 (*.xlsx *.xlsm *.csv);;所有文件 (*)"
        )
        if not source:
            return
        try:
            result = import_into(inventory, as_path(source))
        except Exception as exc:
            self._warn(f"导入失败：{exc}")
            return
        if not result.ok:
            self._wizard_log("✗ 导入失败，清单未被改动（整批校验，一行都不写）：")
            for problem in result.errors:
                self._wizard_log(f"    - {problem}")
            self._warn("导入失败，请按向导页里的行号修正后重试。")
            return
        self._wizard_log(
            f"✓ 导入完成：新增 {result.created} 台，更新 {result.updated} 台"
            f"（备份 {result.backup}）"
        )
        self._refresh_ready_line()

    def _wizard_export_template(self) -> None:
        """第 1 步：下载带说明的空白清单模板。"""
        from firmware_manager.inventory import export_template

        target, _ = QFileDialog.getSaveFileName(
            self, "保存模板", "主机清单模板.xlsx", "Excel (*.xlsx)"
        )
        if not target:
            return
        try:
            path = export_template(as_path(target))
        except Exception as exc:
            self._warn(f"导出失败：{exc}")
            return
        self._wizard_log(f"✓ 模板已生成：{path}\n  按“填写说明”页填好后，用【上传主机清单】导入。")

    def _wizard_export_hosts(self) -> None:
        """第 1 步：导出当前清单（密码列永远为空，明文不落产物，约束 12）。"""
        from firmware_manager.inventory import export_hosts

        inventory = as_path(self.inventory_edit.text())
        if inventory is None or not inventory.is_file():
            self._warn(
                "清单文件还不存在，没有可导出的内容（先用「编辑主机清单」或上传 Excel 建一份）"
            )
            return
        target, _ = QFileDialog.getSaveFileName(
            self, "导出清单", "主机清单.xlsx", "Excel (*.xlsx);;CSV (*.csv)"
        )
        if not target:
            return
        try:
            path = export_hosts(inventory, as_path(target))
        except Exception as exc:
            self._warn(f"导出失败：{exc}")
            return
        self._wizard_log(f"✓ 已导出：{path}（密码列留空，改完用【上传主机清单】导回）")

    def _wizard_flash(self) -> None:
        """一键升级：扫描 → 生成计划 → **固件及工具传送** → 能力预检 → 确认 → 执行。

        **为什么传送必须回到这条链里**（V1.7）：目标机默认没装厂商 CLI，
        "计划之后不铺料就直接执行"的最典型结果是整批 ``TOOL_MISSING``。
        传送放在**计划之后**是硬顺序：送哪些镜像由计划里的目标版本决定，
        计划没生成就没有可送的东西。

        **为什么不让它静默失败**（与 V1.6 的取舍不同，这里说清理由）：
        V1.6 曾以"传送失败会掐断升级"为由把它整个拿掉，但那条理由的前提是
        "正式升级会自己把镜像逐台上传" —— 那只对**镜像**成立，对**厂商 CLI 不成立**
        （CLI 不在固件仓库里，执行期只能读目标机上已有的那份）。所以传送失败时
        正确定位是"停下来 + 说清怎么修"，而不是"假装没这回事继续刷"。
        """
        if self._require_inventory() is None:
            return
        if self._require_products() is None:
            return
        if as_path(self.firmware_edit.text()) is None:
            self._warn("固件仓库路径为空：工具没找到 firmware/ 目录（整包拷走时别落下它）")
            return
        # 组件的版本**各自**检查（同升要两份包都传）：只查固件会让 CPLD 包漏传，
        # 而漏传的症状是"刷到一半说目标机上找不到镜像"。
        from firmware_manager.constants import (
            COMPONENT_LABELS,
            Component,
            components_of_selection,
        )

        missing = [
            f"{product.label} 的「{COMPONENT_LABELS[component]}」"
            for product in self._chosen_products()
            for component in components_of_selection(self._selected_component)
            if not (
                self._selected_versions_cpld
                if component is Component.CPLD
                else self._selected_versions
            ).get(product.key)
        ]
        if missing:
            self._warn(
                "以下产品型号还没有可用的固件版本（目录里没有该组件的已入库包）：\n"
                + "\n".join(f"  · {label}" for label in missing)
                + "\n\n请先用「上传固件」上传固件。"
            )
            return
        self._auto_flash = True
        # 每一次「一键升级」都重新给"补铺工具"一次机会：上一轮失败后用户可能刚把
        # 工具传进主控工具库 / 刚修好目标机的挂载选项，这一轮该重试。
        self._auto_flash_tool_primed = False
        # 第 ③ 步的接力开关：传送 Worker 结束时自动接第 ④ 步。
        # `_on_upgrade` 会把控制权交回事件循环（等用户点确认），传送是在那之后才起的 ——
        # 时序上不能靠局部变量传，只能靠这个跨步骤的标记。
        self._auto_flash_pending_distribute = True
        self._goto_tab(_TAB_WIZARD)
        self._wizard_log(
            "★ 一键升级：① 扫描 → ② 生成计划 → ③ 固件及工具传送 → ④ 执行"
            + "（只处理："
            + "、".join(p.label for p in self._chosen_products())
            + "）"
        )
        self._on_scan()

    def _wizard_auto_plan(self) -> None:
        """生成计划并自动落盘到 workspace（省掉"另存为"这一步）。

        **任何提前结束都要 `_end_oneclick()`**：这里是"一键升级"的第 ② 步，
        从这里退出的每一条路（前置条件不满足 / 计划生成失败 / 没有可刷写的设备）
        都不该把接力标记留给后续的手动操作。
        """
        ctx = self._require_inventory()
        if ctx is None:
            self._end_oneclick()
            return
        if self._require_products() is None:
            self._end_oneclick()
            return
        if not self._require_component_versions():
            self._end_oneclick()
            return
        reboot_by_product = self._require_reboot_choices()
        if reboot_by_product is None:
            self._end_oneclick()
            return
        firmware_root = as_path(self.firmware_edit.text())
        if firmware_root is None:
            self._warn("请选择固件仓库根目录")
            self._end_oneclick()
            return
        try:
            document = self._build_plan(ctx, firmware_root, reboot_by_product=reboot_by_product)
        except Exception as exc:
            self._wizard_log(f"✗ 生成计划失败：{exc}")
            self._warn(f"生成计划失败：{exc}")
            self._end_oneclick()
            return

        from firmware_manager.core.planner.document import dump_plan

        target = ctx.layout.root / "plan.yaml"
        self._plan_document = document
        self._plan_path = dump_plan(document, target)
        self._set_action_enabled("save_plan", True)
        self._set_action_enabled("upgrade", True)
        # 计划已落盘 → 刷新执行页底部「验证重启」，与手动生成计划路径一致。
        self._refresh_execution_settings_strip()

        summary = document.summary
        # 与手动生成计划、以及重画路径（:meth:`_refresh_device_table`）同一口径：
        # 未在册的行默认藏起来（见 :meth:`_hide_unregistered`）。
        self._fill_device_table(self._hide_unregistered(self._plan_rows()))
        self._wizard_log(
            f"✓ 计划已保存：{self._plan_path}\n"
            f"  选中产品={len(self._version_plan())} 个（{'、'.join(f'{p.model}@{v}' for p, v in self._version_plan())}）\n"
            f"  设备={summary.devices_total} 待刷写={summary.upgrade_planned}"
        )
        coverage_ok, ratio = self._coverage(ctx, document)
        self._wizard_log(
            f"  覆盖率={ratio:.2%}"
            f"{'' if coverage_ok else f'  ⚠ 低于阈值 {ctx.settings.plan.min_match_ratio:.0%}'}"
        )
        self._refresh_estimate_label(ctx)
        if summary.upgrade_planned == 0:
            self._wizard_log("  没有需要刷写的设备，流程结束（逐条原因见上）。")
            self._wizard_log("  " + self._empty_plan_hint(document))
            self._end_oneclick()
            return
        self._exec_set_step(2)  # ③ 制定计划（计划已落盘，才谈得上传送）
        # ③ 传送 → ④ 执行：传送是"计划之后、执行之前"的一步，送什么由计划决定。
        # 失败会停下来说明原因（见 `_maybe_auto_distribute` 与 `_on_distribute_done`）。
        self._wizard_log("③ 固件及工具传送（把镜像与厂商 CLI 铺到目标机）…")
        self._maybe_auto_distribute()

    def _db_verified_models(self) -> set[tuple[str, str, str]]:
        """读执行历史，派生「真机刷成功过」的 ``(device_type, vendor, model)`` 集合。

        只读取证，沿用 :meth:`_check_orphan_tasks` 的 ``build_context`` 模式；已有
        ``AppContext`` 就直接复用它的 repo，避免重复开引擎。读不到库（从没执行过 /
        配置缺失）时返回空集 —— 体检其余部分照常，只是没有型号能列为已实测。
        """
        if self._ctx is not None:
            try:
                return self._ctx.repo.verified_models()
            except Exception:
                return set()
        from firmware_manager.cli.context import build_context

        settings_path = as_path(self.settings_edit.text())
        if settings_path is None or not settings_path.is_file():
            return set()
        try:
            ctx = build_context(settings_path, workspace=self._workspace_root(settings_path))
        except Exception:
            return set()
        try:
            return ctx.repo.verified_models()
        except Exception:
            return set()
        finally:
            ctx.close()

    def _wizard_doctor(self) -> None:
        """体检：固件仓库索引 / 镜像哈希 / 主机清单，一次说清当前能不能刷。

        输出全部进「日志」页（2026-10-26 起向导页不再有输出框），所以跑完直接切
        到日志页 —— 体检是"点一下就想看结果"的动作，留用户在本页猜"结果去哪了"
        不合适（预检 / 传送 / 计划那几条不切：它们要么已有弹窗，要么在一键升级
        里连续跑，切页会把四步主线的按钮拽走）。
        """
        from firmware_manager.deps import environment_lines
        from firmware_manager.firmware_repo import repo_report
        from firmware_manager.inventory import InventoryEditor

        self._goto_tab(_TAB_LOG)

        import sys as _sys

        self._wizard_log(f"【当前 Python】{_sys.executable}")

        # 依赖先查：后面几项的检查都要用到这些库，
        # 缺了的话报出来的会是"仓库加载失败"这种误导性的话。
        # 文案与**启动自检**共用 environment_lines() —— 同一件事只说一份话。
        for line in environment_lines():
            self._wizard_log(line)

        root = as_path(self.firmware_edit.text())
        if root is None:
            root = as_path("firmware")
        if root is not None and root.is_dir():
            report = repo_report(root)
            self._wizard_log(f"【固件仓库】{report['root']}")
            self._wizard_log(
                f"  索引 MANIFESTS.sha256：{'存在' if report['index_exists'] else '缺失'}"
            )
            self._wizard_log(
                f"  完整性：{'通过' if report['integrity_ok'] else '失败'} —— {report['integrity_message']}"
            )
            # 这里**不再**逐条打印 ``report["packages"]``（仓库原始 manifest 清单）。
            # 理由有两条，第二条是硬的：
            # ① 它与下面的【产品型号配置表】段重复 —— 那段本来就按型号列出了
            #    「固件目录 + 该目录下已入库的版本」，还多给了目录名与"目录里没有固件"；
            # ② 它按**磁盘上有什么**列，而不是按**本轮能刷什么**列，于是固件仓库里没删
            #    干净的包会把表里停用的型号连版本号一起打出来（2026-10-15 用户口径：
            #    停用的产品在任何地方都不出现，包括体检）。要筛掉它就得连上面那句
            #    「仓库完整性校验通过（N 个 Manifest）」的个数一起改，而那个数说的是
            #    "盘上这些文件彼此一致"，跟本轮范围无关 —— 保留原样、砍掉清单。
            # 「仓库里有、配置表里没有」的包另有出口：「查看产品型号与固件」→
            # 「检查固件仓库」（只读对比，会照列未登记的目录，那才是需要人补行的信号）。
            for problem in report["problems"]:
                self._wizard_log(f"  ✗ {problem}")
        else:
            self._wizard_log("【固件仓库】未选择或目录不存在，跳过")

        # 产品型号配置表：它决定"能选哪些卡、固件放哪"，是第 2 步的前置条件。
        from firmware_manager.catalog import versions_of

        self._wizard_log(f"\n【产品型号配置表】{self._catalog_path()}")
        # 只报**可用**的行（用户 2026-10-15 口径：停用的产品不得在任何地方出现，
        # 连“另有 N 个已停用”这句解释也不打）：体检要说的是"本轮能刷哪些卡"，
        # 把不可用的照列进去会让人拿一份比实际范围大得多的名单去核对现场。
        catalog = self._catalog
        enabled = catalog.enabled_products if catalog is not None else ()
        if catalog is None or not enabled:
            # 空表与"表非空但全行不可用"同一句话：区别只在表里有没有那几行，
            # 而那是个不该出现在输出里的信息。
            self._wizard_log(
                "  ✗ 没有任何可选型号：请在 config/products.yaml 的 products: 下补产品行"
                "（model / vendor / device_type / firmware_dir 必填）"
            )
        else:
            for product in enabled:
                versions = versions_of(root, product) if root is not None else ()
                ammo = "、".join(versions) if versions else "✗ 目录里没有已入库固件"
                self._wizard_log(
                    f"    - {product.label}  [{product.firmware_dir_display}]  版本：{ammo}"
                )
                # 曾经这里会补一句「另有 N 个型号已停用（enabled: false），未列入上面」——
                # 按用户 2026-10-15 口径删掉：停用的产品在任何地方都不出现，包括这句
                # 个数与字段名。上面那份名单就是本轮的全部可刷型号。
            # 「这张表里有多少款是真的刷得动」必须一眼可见，而且**按具体型号区分
            # 已实测**：纸上写对了与现场刷通了，可信度完全不同，混在一起报等于替现场做
            # 背书。
            # 「已实测」**从执行历史按具体型号自动派生**（见 ``Repository.verified_models``）：
            # 某型号只要本机真机刷成功过一次就算已实测 —— 家族级判据会把「9500-8i 刷过」
            # 「传染」给从未动过的「9500-16i」，精确到型号就不会。
            # 「未验证」不再逐条打印（名单过长且噪音）：汇总里「可刷写 X 款 / 已实测 N 款」
            # 已隐含其余 X-N 款未验证，刷写前对照下面的已实测名单即可。
            from firmware_manager.adapters.registry import ADAPTER_REGISTRY, ensure_adapters_loaded

            ensure_adapters_loaded()
            # 「已在真机验证（按型号）」这段汇总与名单按用户要求不再打印。判定能力
            # （``Repository.verified_models`` / ``ProductModel.matches_model`` /
            # ``_db_verified_models``）全部保留，只是体检这里不再输出，需要时改回即可。
            missing: dict[str, list[str]] = {}
            for item in enabled:
                if item.resolved_adapter not in ADAPTER_REGISTRY:
                    name = str(
                        item.resolved_adapter or f"（tool={item.tool or '未填'} 无解析结果）"
                    )
                    missing.setdefault(name, []).append(item.label)
            if missing:
                self._wizard_log("  ✗ 无实现（这些卡刷不动）：")
                for name, labels in missing.items():
                    self._wizard_log(
                        f"      - {name} ← {'、'.join(labels)}"
                        "（新增厂商：python tools/new_vendor.py new-vendor --help）"
                    )
        chosen = self._chosen_products()
        self._wizard_log(
            f"  已选：{'、'.join(item.label for item in chosen) if chosen else '（尚未选择＝扫描全部设备类型）'}"
        )

        path = as_path(self.inventory_edit.text())
        if path is None:
            path = as_path("inventory/hosts.yaml")
        if path is not None and path.is_file():
            editor = InventoryEditor(path)
            problems = editor.validate()
            self._wizard_log(f"\n【主机清单】{path}")
            if problems:
                for problem in problems:
                    self._wizard_log(f"  ✗ {problem}")
            else:
                no_password = [draft.id for draft in editor.drafts() if not draft.password]
                self._wizard_log(f"  ✓ {len(editor.drafts())} 台主机，格式合法")
                if no_password:
                    self._wizard_log(
                        f"  ⚠ 清单里没写密码：{', '.join(no_password)}"
                        "（可用环境变量 FWMANAGER_<主机ID>_PASSWORD 提供）"
                    )
        else:
            self._wizard_log("\n【主机清单】未选择或文件不存在，跳过")
