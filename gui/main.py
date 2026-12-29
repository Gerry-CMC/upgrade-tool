# ruff: noqa
"""FirmwareManager 桌面 GUI 主窗口（PRD §22）—— **Windows 与 Linux 主控都支持**。

Linux 主控的两个前提（详见手册 §2.1 / §6.1）：

* 装好 Qt 运行库（``libxcb-cursor0`` / ``libgl1`` 等）与 CJK 字体；
* 有可用的显示环境（``DISPLAY`` 或 ``WAYLAND_DISPLAY``）。
  两者都没有时 Qt 会直接 abort 并打印一句毫无信息量的
  "could not connect to display"，故 :func:`_display_preflight` 提前拦下并给出
  可执行的处置办法；确需无头启动（自动化冒烟）时加 ``--offscreen``。

**版本定位**：V1.0 GUI 覆盖 §22 的五个页面（Dashboard / Host / Device /
Upgrade Job / Log）与 §11.3 要求的"Device 页动作列可下拉编辑 UPGRADE/SKIP"，
以及"计划文件为执行唯一依据"的落盘闭环。

**线程模型**（§22 硬约束）：所有 Core 调用（SSH / 升级 / 发现）都在
:mod:`gui.workers` 的 ``QThread`` 中执行，Signal 回主线程更新控件。
主线程只做三件事：收集参数、响应 Signal、读 ``progress.json``。

**为什么进度读文件而不是读库**（§23）：执行期 TaskRunner 高频写 SQLite，
GUI 再轮询读会让写事务争 WAL 锁。``progress.json`` 由 StateManager 原子写，
读侧零成本且永不见半截内容。

**边界**：GUI 不含任何业务判定 —— 该不该刷、怎么刷、失败怎么处置，
全部由 Core 决定。界面上的"动作"下拉只改**计划文件里的** ``action``，
改完仍要经 Core 的一致性校验（§11.3 可编辑边界），故不会绕过安全约束。
"""

from __future__ import annotations

import sys
import warnings
from collections import deque
from pathlib import Path
from typing import TYPE_CHECKING

from gui.wizard import WizardMixin
from gui.build import BuildMixin
from gui.render_policy import RenderPolicyMixin
from gui.refresh import (
    RefreshMixin,
    _close_quietly,
    _new_log_bucket,
    _record_exec_row,
    _reset_exec_rows,
    _table_item,
)
from gui.fonts import _MONOSPACE_CANDIDATES, _monospace_font, _pick_monospace_family
from gui.app_icon import install_app_icon, pin_taskbar_identity, report_problem

if TYPE_CHECKING:  # 仅类型引用：真正的 import 放在用到它的函数里（对话框按需加载）
    from firmware_manager.cli.context import AppContext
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
    _BaseWorker,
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
from gui.presentation import (  # noqa: F401
    _ACTION_LABEL,
    _AC_BOOT_LABEL,
    _AC_BOOT_STATES,
    _AC_DOWN_STATES,
    _AC_STATE_LABELS,
    _AC_WAIT_LABEL,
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
    _load_history_events,
    _MANUAL_FINAL_LABELS,
    _MANUAL_FINAL_STATES,
    _NO_DEVICE_HINT,
    # 回滚功能已停用（2026-09-29）：_NO_ROLLBACK_LABEL 不再使用。
    # _NO_ROLLBACK_LABEL,
    _PENDING_PLAN,
    _POST_FLASH_STATES,
    _READONLY_ACTIONS,
    _REBOOT_ISSUED_STATES,
    _REBOOT_PHASE_RANK,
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
    _ac_power_off_budget_text,
    _ac_power_off_elapsed_text,
    _ac_power_off_wait_hint,
    _build_vendor_log_mask,
    _cell_or_dash,
    _device_row_matches,
    _device_type_label,
    _doc_candidates,
    _error_code_label,
    _estimate_text,
    _exec_state_label,
    _format_kinds,
    _guess_version,
    _history_line_stamp,
    _job_status_label,
    _job_status_tone,
    _mask_display_label,
    _mask_vendor_names,
    _project_roots,
    _remote_verdict,
    _risk_label,
    # _rollback_path_label,
    _scan_failure_tooltip,
    _scan_failure_verdict,
    _tail_lines,
    _tooltip_follows_text,
    VendorLogMask,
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


class MainWindow(RefreshMixin, RenderPolicyMixin, BuildMixin, WizardMixin, QMainWindow):
    """主窗口：六个页签 + 底部进度条 + 状态栏。

    **为什么没有顶部操作条**（V1.1 布局调整）：原先"配置 / 主机清单 / 固件仓库"
    三个路径框 + 一排动作按钮横在第一行，占了最显眼的位置，却是**一次性**信息
    （路径有默认值，选一次就不再动），把真正高频的"编辑清单 / 上传 Excel / 刷机"
    挤到了角落里。现在：

    * 三个路径（配置 / 主机清单 / 固件仓库）**全自动识别**，界面上不给改的入口，
      只在页首用一行只读文字说明"当前用的是哪套工作区"；
    * 动作按钮按"准备清单 → 准备固件 → 扫描刷写"三步分组，落在向导页里；
    * 每个页签自己的上下文动作（在"主机"页扫描、在"设备"页生成计划、
      在"升级 Job"页执行）就地再给一份入口，同名按钮由
      :meth:`_set_action_enabled` 统一启停，不会出现"这页能点那页灰着"。
    """

    def __init__(self, workspace: Path | None = None) -> None:
        super().__init__()
        self.setWindowTitle("FirmwareManager — 固件升级工具")
        self.resize(1480, 940)

        # ---- 会话状态（全部是"主线程独占"的可变状态，Worker 只读快照）----
        #: 注解不是装饰：不写注解时 mypy 把字段推成 None，于是每一处
        #: `if self._ctx is not None` 都判"不可达"，真正的类型错误被埋在噪声里
        #: （2026-10-12 实测：仅这一行就制造了 6 处 unreachable + 2 处 assignment）。
        self._ctx: AppContext | None = None
        #: _require_ctx 的缓存键 (settings 路径, workspace)：两者都没变就复用同一个
        #: AppContext，不再每次重建（P0-2：旧实现每次覆盖 self._ctx，旧 engine +
        #: 连接池 + SQLite 句柄从不释放）。
        self._ctx_key: tuple[str, str] | None = None
        #: @@--workspace@@ 指定的工作区根（交付目录里的启动器靠它把工作区钉在**顶层**）。
        #: @@None@@ = 走默认规则（与配置目录平级）—— 见 :meth:`_workspace_root`。
        self._workspace_arg: Path | None = workspace
        self._inventory_path: Path | None = None
        self._plan_document = None
        self._plan_path = None
        self._thread: QThread | None = None
        self._worker: _BaseWorker | None = None
        #: 是否已在**非阻塞**等待后台线程收尾（见 ``closeEvent``）：避免重复弹确认框。
        self._closing: bool = False
        #: 关窗轮询定时器（``closeEvent`` 里起，线程退出后自停）。
        self._close_poll_timer: QTimer | None = None

        self._snapshot_worker: JobSnapshotWorker | None = None
        self._current_job_id: str | None = None

        #: Dashboard 最近一次刷新拉到的 Job 列表缓存：「查看全部」对话框复用，
        #: 开对话框不再读库（"刷新统计"是唯一取数点，避免与执行器争 WAL 锁）。
        self._dashboard_jobs: list = []

        #: “一键升级”是否在等扫描结束（True → 扫描完成后自动接计划生成）。
        self._auto_flash = False
        #: “一键升级”是否正处在第 ③ 步（True → 传送 Worker 结束时自动接第 ④ 步）。
        #: 与 ``_worker_finished_callback`` 的分工：这个标记回答"**要不要**挂接力"
        #: （由"用户是从一键升级进来的"决定）；后者回答"**哪一个** Worker 该接力"
        #: （由"这次起的是传送 Worker"决定）。只有前者是不够的 —— 扫描线程退出时
        #: 也会去读 :attr:`_last_distribute`，那时它还是上一次（或空）的旧值。
        self._auto_flash_pending_distribute = False
        #: “一键升级”是否已经补做过一次「先铺厂商 CLI、再重扫」（见
        #: :meth:`_tool_priming_needed`）。**只做一次**：目标机缺工具时扫描只能
        #: 只读发现，计划必然 0 台可刷；把工具铺过去再重扫是本工具唯一能自解的路径，
        #: 但铺完仍认不出来（工具架构不对 / noexec 挂载）时必须停下，不能再循环。
        self._auto_flash_tool_primed = False
        #: 最近一次扫描的**原始行**（未按所选产品过滤）。产品选择变化时靠它重算
        #: 设备表 —— 只留过滤后的行会让"改选型号"永远看不到别的卡。
        self._last_scan_rows: list[dict] = []
        #: 上一次出设备表时**被默认藏起来**的未在册行（``products.yaml`` 里没有对应产品）。
        #: 只用来把"藏了多少"说清楚（空表提示与扫描完成日志），不参与任何判定。
        self._hidden_unregistered_rows: list[dict] = []
        #: 最近一次扫描里各主机的 **Adapter 级失败**（``ScanWorker`` 的 adapter_failures）。
        #: 判"目标机缺厂商 CLI"要看它的 ``adapter_error_codes``，而不是从消息里抠词。
        self._scan_adapter_failures: list[dict] = []
        #: 正在跑的 Worker 专属的接力回调，由 :meth:`_run_worker` 设置、
        #: :meth:`_on_thread_finished` 在线程退出后取走并调用（取走即清空）。
        #: **必须与 Worker 实例绑定**：一键升级每一步都换线程，一个全局标记
        #: 无法区分"哪个线程结束了"，扫描结束时就会误跑到传送的接力上。
        self._worker_finished_callback = None
        #: 最近一次 Worker 的 ``finished_ok`` 结果。接力回调在线程退出后被**无参**调用，
        #: 拿不到信号参数，所以结果必须在信号到达时就存下来（见 :meth:`_remember_worker_payload`）。
        self._last_worker_payload: dict | None = None
        #: 最近一次分发结果（一键升级链路里用来判断"能不能继续往下走"）。
        self._last_distribute: dict | None = None
        #: 最近一次扫描里"没认出设备"的主机明细（``ScanWorker`` 的 failures）。
        #: 设备页空表时靠它给出**可执行**的下一步（缺工具 / 连不上 / 型号不匹配），
        #: 而不是一句"没有设备"让人去猜。
        self._scan_failures: list[dict] = []

        #: 产品型号配置表（``config/products.yaml``）与当前选择集。
        #: 扫描 / 生成计划 / 执行**只处理选中的产品**，所以它是三条流程的共同输入。
        self._catalog = None
        #: 日志打印脱敏规则：由配置表的 ``display_vendor`` 编译（见 ``_build_vendor_log_mask``）。
        #: 日志里的 ``SugonIBAdapter: 厂商工具…不可用`` 这类行会带出真实厂商名，
        #: 客户界面必须在打印出口统一洗；``None`` = 没有厂商配了脱敏，原样透传。
        #: 每次 :meth:`_reload_catalog` 重建。
        self._log_vendor_mask: VendorLogMask = None
        self._selected_products: tuple[str, ...] = ()
        #: 本次要刷的**组件范围**（组件化升级，2026-10-15 / 同升 2026-10-16）。
        #: 值取 "firmware" / "cpld" / :data:`constants.PAIR_SELECTION`，由第 2 步的
        #: 「升级组件」下拉决定；缺省固件主体（既有行为）。要刷的**组件**由
        #: :func:`constants.components_of_selection` 展开 —— 顺序 CPLD → 固件。
        self._selected_component: str = "firmware"
        #: 产品键 → 选定的固件版本（第 2 步那张表里逐行选）。
        self._selected_versions: dict[str, str] = {}
        #: 产品键 → 选定的 **CPLD** 版本。只在组件含 CPLD 时被读写：同升要两个版本
        #: 并存，故不能与固件版本共用一份字典（共用会互相覆盖）。
        self._selected_versions_cpld: dict[str, str] = {}
        # 回滚功能已停用（2026-09-29）：不再有「回滚版本」选择。
        # #: 产品键 → 选定的**回滚**版本（可空）。空 = 按固件自带的回滚声明走。
        # self._selected_rollback: dict[str, str] = {}
        #: 产品键 → 「机器是否重启」选择（**逐产品**）。缺失 = 未选，生成计划时即报错。
        #: 重启与否本质由固件决定，故这是**表内每一行**的选择，不是全局开关。
        self._selected_reboot: dict[str, bool] = {}
        #: 产品键 → 第 2 步表格里的行号。改「目标版本」时要**只重画那一行的生效方式格**，
        #: 不能整表重建：``_on_version_picked`` 是版本下拉**自己的信号处理函数**，
        #: 在信号里 ``setRowCount(0)`` 会把正在发信号的控件删掉。
        self._firmware_row_of: dict[str, int] = {}
        #: **一次**表格刷新内的版本查询备忘（``(产品键, 组件) → 版本元组``）。
        #: 非 ``None`` 只在 :meth:`~gui.refresh._refresh_firmware_table` 执行期间成立，
        #: 平时为 ``None``（= 不缓存）。同一 (型号, 组件) 在一次刷新里会被问三遍
        #: （两列下拉 + 状态格），而每次都要列目录 + 解析 manifest 路径。
        self._versions_memo: dict[tuple[str, object], tuple[str, ...]] | None = None
        #: 第 2 步表格**当前长相**的指纹（产品序列 + 组件 + 仓库根 + 两组已选版本）。
        #: 勾选只增不减时据此走「只追加新行」的快路径，见
        #: :meth:`~gui.refresh._can_append_firmware_rows`。``None`` = 表格还没铺过。
        self._firmware_table_stamp: tuple | None = None
        #: 主机清单台数缓存 ``(路径, (mtime_ns, size), 台数)``，只喂摘要行显示。
        #: 见 :meth:`~gui.refresh._inventory_host_count`。
        self._inventory_count_cache: tuple[Path, tuple[int, int], int] | None = None
        #: 展示层自建的固件仓库（仅在 ``AppContext`` 还没建时用得上），按仓库根缓存。
        #: 值类型是 ``FirmwareRepository``，这里按 ``object`` 存 —— 不为一条只读
        #: 展示路径把重依赖提到顶层 import。
        self._display_firmware_repos: dict[Path, object] = {}
        #: 上次批量能力预检报告（升级前自动跑一次，失败项要挡一下）。
        self._capacity_report = None
        #: 本次执行的开始时刻（算"预计剩余"用）；None 表示没在跑。
        self._run_started_at: float | None = None
        #: 进度标签的最近一次口径（前缀 + 分子/分母 + 未刷写台数 + 待收口主机数）。
        #: 计时器每秒重画同一个标签，必须复用这份口径，否则"还剩多久"会被重算丢字段。
        self._progress_state: dict | None = None
        #: （已刷写台数, 设备总台数）—— "N/M 已刷写"文案的分子分母。
        #: 底部进度条**不再是台数口径**（改为逐设备汇总百分比，见
        #: :meth:`_refresh_execution_view_from_rows`），标签的兜底渲染不能再去读
        #: ``progress.value()/maximum()`` 当台数用，故单独记一份。
        self._progress_counts: tuple[int, int] = (0, 0)
        #: "预计剩余"倒计时的锚点：上一次状态推进时算出的原始 ETA（秒）与其时刻。
        #: ETA 本是设备状态的纯函数，两次状态变化之间数值不变 → 数字停着不动（现场反馈）。
        #: 记住锚点后，每次 tick 按墙钟从锚点往下减，就有倒计时效果；状态一变即重设锚点。
        self._eta_anchor_value: float | None = None
        self._eta_anchor_at: float | None = None
        #: 每台设备进入「当前状态」的墙钟时刻（``time.monotonic()`` 秒），键
        #: ``(host_id, device_id)``。ETA 用它把「当前阶段还剩多久」从**按状态拍脑袋的
        #: 半段**改成**按真实已耗时折算**：刷写这类长阶段里预计剩余会跟着墙钟往下走，
        #: 而不是停在锚点 10% 处一动不动（现场反馈「剩余 15 秒后就卡住」）。
        self._device_state_since: dict[tuple[str, str], float] = {}
        #: 单设备预估耗时（秒），键 ``(host_id, device_id)``。
        self._estimates: dict[tuple[str, str], int] = {}
        #: 日志按主机分桶：``host_id → [(时间戳, 行), …]``（"按 IP 归类显示"的数据面）。
        #: 有界分桶（``deque(maxlen=)``）：日志是长任务里最长的活数据，无界会吃光内存。
        self._log_buckets: dict[str, deque[tuple[str, str]]] = {}
        #: **实时**日志的权威存储：``_log`` 永远写它，与"当前视图在看什么"无关。
        #: 看历史 Job 时 ``_log_buckets`` 指向从磁盘读进内存的那份，本属性不受影响 ——
        #: 否则"切去看一眼历史"就会把本次运行的结果整份丢掉（旧实现正是这样：
        #: ``_load_history_job`` 直接覆盖 ``_log_buckets``，切回实时也拿不回来）。
        self._live_log_buckets: dict[str, deque[tuple[str, str]]] = self._log_buckets
        #: 当前**视图里**已经出现过分组标题的桶 —— 增量追加时判断"要不要补标题"。
        #: 不能用 ``_log_buckets`` 的键判断：搜索过滤会把整个桶筛掉，
        #: 那时桶已存在但视图里没有它，再补标题就会出现"有标题没内容"。
        self._log_view_buckets: set[str] = set()
        #: 日志页 / 命令列表的"待补渲染"标记由 :class:`~gui.render_policy.RenderPolicyMixin`
        #: 以类属性给出默认值（见该模块：为什么这两页不可见时不该渲染）。
        #: 主机 ID → 展示名（IP），日志分桶与过滤器都用它。
        self._host_labels: dict[str, str] = {}
        #: device_id → 「厂商 / 型号」展示名（升级 Job 页的设备列；查不到退回 device_id）。
        self._job_device_labels: dict[str, str] = {}
        #: 『任务执行』页的逐设备累加器：``(host_id, device_id) → 最新 Task 行``。
        #: 由 ``roster``（执行前初始点名）、``task_progress``（每一步推进）与
        #: ``task_done``（逐台完成）三路信号驱动，每次变化都据此重画页签与底部进度条
        #: （绕开从未接入写侧的 ``progress.json``）。
        self._exec_rows: dict[tuple[str, str], dict] = {}
        #: 事件流（右侧『升级编排』面板）：``(host_id, device_id) → [(时间, 文本), …]``。
        #: 存**全部**设备（不是最后 50 条）—— 右侧列表只显示最近若干条，但"某台卡在哪
        #: 一步"要靠这台设备自己的完整序列回答，被总量截断会漏掉最早的那几条。
        self._exec_events: dict[tuple[str, str], list[tuple[str, str]]] = {}
        #: 远端命令记录，按 ``task_id`` 归档：``task_id → [RemoteRecord, …]``。
        #: 日志页选中一行时靠它给出那条命令的完整回显（见 :meth:`_log_detail_text`）。
        self._exec_records: dict[str, list] = {}
        #: 日志页里出现过命令的行（``"$ 命令文本"``）。选中一行时靠它判断
        #: "这行是不是一次远端命令"，是的话才去 :attr:`_exec_records` 里找回显。
        self._log_command_lines: dict[str, str] = {}
        #: 日志搜索命中的视图块号（0 起）与当前所在的命中序号。
        #: 搜索语义是"**保留原文 + 跳转命中**"（现场反馈：只留命中行看不到
        #: 上下文）：不再滤行，只给命中行建索引供"上一处/下一处"跳转。
        self._log_hits: list[int] = []
        self._log_hit_index: int = -1
        #: 日志视图正在被**程序**改写（批量追加 / 全量重建）—— 此刻的光标变化
        #: 不是用户在选行，详情面板不该跟着重写。没有这个闸门时，``appendPlainText``
        #: 会把光标推到文末 → 触发 ``cursorPositionChanged`` → ``_on_log_line_selected``
        #: → ``log_detail.setPlainText(...)``，**每写一行日志就重写一次详情面板**；
        #: 一条 14000 行的远端输出（``lsblk`` 启动盘探测）因此要卡住主线程 8 秒。
        self._log_view_programmatic: bool = False
        #: 事件流是否已自动从"状态概览"切到"实时命令"（每台设备只切一次）。
        self._exec_events_autoswitched: bool = False
        #: 当前日志页在看哪个历史 Job（``None`` = 实时）。
        self._log_history_job: str | None = None
        #: 上次重建主机过滤器时的分组键（用于避免每行日志都刷一遍下拉）。
        self._log_filter_keys: tuple[str, ...] | None = None
        #: 上一次扫描各厂商工具的**原始输出**（排障用，见 :meth:`_on_export_raw`）。
        self._scan_raw_logs: list[dict[str, str]] = []
        #: 『任务执行』页右侧栏的"设定宽"（中间表永远取剩余）。它是**唯一权威**：
        #: ``setSizes`` 只在建界面时给一次，之后由 resize 与拖动共同维护 ——
        #: 少了它，窗口一缩放就会把用户拖好的栏宽打回默认。
        #: 左栏「测试主机」已移除（按集群/型号归类在机器少时几乎没用，却常占 220px），
        #: 执行页现为**两栏**：中间批量升级任务表 + 右侧升级编排。
        #: 右栏默认与中间「批量升级任务」按 :data:`_EXEC_RIGHT_PANE_DEFAULT_RATIO` 分（当前 55/45）；
        #: ``right`` 仅在用户手动拖动后才成为权威固定宽，未拖动时忽略。
        self._exec_pane_widths: dict[str, int] = {"right": 520}
        #: 用户是否已手动拖动过分隔条：False=按默认比例分，True=保住拖动的栏宽。
        self._exec_pane_manual: bool = False
        #: 动作键 → 该动作在**各个页签**里的按钮（同一动作多处入口，状态必须一致）。
        #: 必须在 ``_build_ui`` 之前建好：按钮是在构造界面时登记的。
        self._action_buttons: dict[str, list[QPushButton]] = {}

        # 统一主题：所有控件的外观都来自 gui/theme.py，页面里不再各写 setStyleSheet。
        apply_theme(self)

        self._build_ui()
        # 启动时就把"当前 Python 路径"打到日志第一行。
        # 这是判断"是不是用错 Python 启动 GUI"的最关键信息 —— 常见踩坑是 PATH 里
        # 第一个 python 与装包时的不是同一个，导致 GUI 启动后某些包找不到。
        import sys as _sys

        self._log(f"就绪。当前 Python：{_sys.executable}")
        # 原来那四行"欢迎语"写在向导输出框里（Bootstrap 时 setPlainText）；
        # 2026-10-26 起向导页不再有输出框，这段说明改走日志页 —— 内容不丢。
        self._log(
            "配置 / 主机清单 / 固件仓库都已自动填好，直接按向导页的三步走即可；"
            "三个路径按工具自己的位置自动识别，换一台机器也会自动对上，不用填。"
        )
        self._log("不知道 PCI ID 就在目标机上跑：lspci -nn | grep -i raid")
        self._log(
            f"工作区（自动识别）：配置={self.settings_edit.text()}　"
            f"主机清单={self.inventory_edit.text()}　固件仓库={self.firmware_edit.text()}"
        )
        self._require_firmware_dir(create=True, warn=False)  # 启动就建出 firmware/，首屏即 ✓
        self._reload_catalog(first_run=True)
        # 日志页的"查看"下拉：至少要有"（本次运行 · 实时）"这一项，
        # 否则用户看到的是空下拉，会以为日志功能坏了。
        self._refresh_log_jobs()
        # 启动即自检：环境不完整要在**第一眼**就报出来。等到用户点"下载清单模板"
        # 才弹窗，他已经在做别的事了，很难把"环境坏了"和"这个按钮"联系起来，
        # 只会以为工具是坏的（2026-09-20 现场就是这种）。
        self._check_environment()
        # 启动就扫一次未闭环 Task：库里一条三天前的残迹会把它那张卡的**每个** Job
        # 都硬阻断成 TASK_CONFLICT，而旧版本里没有任何解开它的入口（只能手改 SQL）。
        # 放在环境自检之后：环境坏了时配置可能根本读不到，那个场景交给下面的早退。
        self._check_orphan_tasks()
        # 启动即清空持久设备台账：设备状态以本轮重新扫描为准，不留上次会话的残留
        # （与「清空」按钮同一意图，见 :meth:`_on_clear_products_and_reset`）。
        self._clear_device_ledger_on_startup()

    def _check_orphan_tasks(self) -> None:
        """启动扫描未闭环 Task，并在第一屏给出闭环出口（§15.2）。

        刻意**不用** :meth:`_require_ctx`：那条路径在配置缺失时会弹警告框，
        而“启动就报错”会让人以为工具是坏的。这里只需只读扫库，拿不到配置就静默跳过 ——
        它是提醒不是门槛，扫不了不影响其他功能。
        """
        from firmware_manager.cli.context import build_context
        from firmware_manager.core.state.orphans import find_orphans

        settings_path = as_path(self.settings_edit.text())
        if settings_path is None or not settings_path.is_file():
            return
        ctx = None
        try:
            ctx = build_context(settings_path, workspace=self._workspace_root(settings_path))
            orphans = find_orphans(ctx.repo)
        except Exception as exc:  # noqa: BLE001 - 启动扫描失败不得拦住界面可用
            self._log(f"未闭环任务扫描未完成（不影响其他功能）：{exc}")
            return
        finally:
            # 只为**只读扫一次库**而临时建的 context：不关会漏 engine/连接池/SQLite 句柄。
            _close_quietly(ctx)
        if not orphans:
            return

        self._wizard_log("【未闭环任务】" + "\n".join(item.describe() for item in orphans))
        self._set_status(
            f"发现 {len(orphans)} 条未闭环任务 —— 它们会硬阻断同槽位上的升级（TASK_CONFLICT）"
        )
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("发现未闭环任务")
        box.setText(
            f"库里有 {len(orphans)} 条 Task 停在执行中状态未闭环"
            "（通常是主控进程中途退出或断电留下的）。"
        )
        box.setInformativeText(
            "不处理的话，这些设备所在的槽位会被 TASK_CONFLICT 硬阻断，且 --force 绕不过。\n\n"
            + "\n".join(item.describe() for item in orphans[:5])
            + ("\n…" if len(orphans) > 5 else "")
            + "\n\n是否现在闭环？闭环只写库、不连目标机、绝不重发刷写命令；"
            "完成后设备真实固件版本仍需现场核对。"
        )
        box.setStandardButtons(QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No)
        box.setDefaultButton(QMessageBox.StandardButton.No)
        if box.exec() == QMessageBox.StandardButton.Yes:
            self._close_orphan_tasks(orphans)

    def _close_orphan_tasks(self, orphans: list) -> None:
        """一键闭环：走 Core 的 orphans 出口（与 `fwmanager job orphans --apply` 同一函数）。"""
        from firmware_manager.core.state.orphans import close_orphans

        ctx = self._require_ctx()
        if ctx is None:
            return
        try:
            report = close_orphans(
                state=ctx.state(), repo=ctx.repo, settings=ctx.settings, orphans=orphans
            )
        except Exception as exc:  # noqa: BLE001 - 写库失败要把原因说清而不是静默
            self._warn(f"闭环未完成：{exc}")
            return
        self._wizard_log("【未闭环任务闭环结果】\n" + report.describe())
        if report.all_closed:
            self._set_status(
                f"已闭环 {report.closed} 条未闭环任务，同槽位的 TASK_CONFLICT 阻断已解除"
            )
        else:
            self._warn(
                f"已闭环 {report.closed} 条，仍有 {report.failed} 条未能闭环（它们会继续阻断，"
                "详情见升级配置页输出；不要手改 SQL）"
            )

    def _check_environment(self) -> None:
        """启动自检：缺依赖立刻在向导页与日志页给出可粘贴的修复命令。"""
        from firmware_manager.deps import ENV_BAD_PREFIX, environment_lines

        lines = environment_lines()
        for line in lines:
            self._wizard_log(line)
        if lines[0].startswith(ENV_BAD_PREFIX):
            self._set_status("运行环境不完整 —— 请看“升级配置”页的修复指引")
        self._refresh_ready_line()

    def _on_paths_edited(self) -> None:
        """三个路径框被改动：刷新就绪行，并重新载入产品型号配置表。

        配置表的位置是**由配置文件路径推出来的**（``<其父目录>/products.yaml``），
        所以换了 settings.yaml 就必须重新载入 —— 否则界面还在用旧目录的产品清单，
        上传固件会落到用户以为已经换掉的那个仓库里。
        """
        self._reload_catalog()
        self._refresh_ready_line()
        self._refresh_distribute_label()
        self._refresh_workspace_label()

    # ================================================================== #
    # 界面构造
    # ================================================================== #

    def _on_tab_changed(self, index: int) -> None:
        """切到「任务执行」页：等布局算完后重算一次分栏比例。

        只有这一页有 splitter 栏宽要维护；且必须**推迟**到事件循环下一轮 ——
        此刻 tab 刚切过来、宽度才真实，同轮里读 `splitter.width()` 仍是旧值。
        隐藏期间攒下的渲染也在这里补上（见 `RenderPolicyMixin._after_tab_shown`）。
        """
        if index < 0 or index >= self.tabs.count():
            return
        name = self.tabs.tabText(index)
        if name == _TAB_EXECUTION:
            QTimer.singleShot(0, self._rebalance_execution_splitter)
        self._after_tab_shown(name)

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt 命名约定
        """窗口尺寸变化时，把增量优先给『任务执行』页中间的服务器表。

        **为什么必须在 resize 时补一次**：建界面的那一刻所有页签都是隐藏的，
        ``QSplitter`` 拿不到真实宽度（实测只有 640px），于是 ``setSizes`` 里想要的
        "中间给 1000" 会被按比例压缩成三栏各 210。等窗口真正显示出来、
        用户切到这一页时，布局才第一次拿到准确尺寸，此时把两侧锁回设定值、
        剩余全部给中间，才会得到"左 220 / 中间吃满 / 右 420"。
        """
        super().resizeEvent(event)
        self._rebalance_execution_splitter()

    def _paint_execution_splitter_handles(self) -> None:
        """把『任务执行』页的分隔条画成可见的拖动条。

        Qt 的 ``QSplitterHandle`` 默认是背景色，加宽到 8px 也只是"多了一条缝"——
        用户看不出这里能拖（现场反馈：升级编排面板调不了宽）。给它一个浅底 +
        hover 高亮，并设 ``SplitHCursor``，让"可以拖"这件事自己说出来。
        """
        splitter = getattr(self, "execution_splitter", None)
        if splitter is None:
            return
        color = COLORS["border_strong"]
        accent = COLORS["primary"]
        for index in range(1, splitter.count()):
            handle = splitter.handle(index)
            if handle is None:
                continue
            handle.setCursor(Qt.CursorShape.SplitHCursor)
            handle.setToolTip("拖动可调整「升级编排」面板宽度")
            handle.setStyleSheet(
                f"QSplitterHandle {{ background: {color}; }}"
                f"QSplitterHandle:hover {{ background: {accent}; }}"
            )

    def _rebalance_execution_splitter(self) -> None:
        """两栏宽度：**默认按 :data:`_EXEC_RIGHT_PANE_DEFAULT_RATIO` 分，用户拖动后保住拖动的栏宽**。

        默认（未拖过）：中间「批量升级任务」与右侧「升级编排」按默认比例分
        （当前 55/45），窗口缩放时两栏按比例一起变。
        拖动后（:meth:`_on_execution_splitter_moved` 置上标志）：右栏改回
        以用户拖动的固定宽为权威 —— 否则窗口一缩放就又被打回默认比例，那是
        比“不能拖”更恼人的体验。

        右栏上限**随视口伸缩**（约 80%）：固定上限（原 760px）在大屏上把面板
        白白卡窄，小屏上又和中间表抢宽度。下限 300：两栏都保留可读宽度。
        """
        splitter = getattr(self, "execution_splitter", None)
        if splitter is None:
            return
        total = splitter.width()
        if total <= 0:
            return
        # 上限 = 80% 视口，且不小于右栏下限 300（极窄窗口时别自相矛盾）。
        panel = getattr(self, "execution_right_panel", None)
        if panel is not None:
            panel.setMaximumWidth(max(300, int(total * _EXEC_RIGHT_PANE_MAX_RATIO)))
        if self._exec_pane_manual:
            # 用户拖过：以拖动的固定宽为权威（夹在 [300, 80% 视口]）。
            right = max(300, min(self._exec_pane_widths["right"], int(total * 0.8)))
        else:
            # 默认：按 _EXEC_RIGHT_PANE_DEFAULT_RATIO 分（右栏不低于 300）。
            right = max(300, int(total * _EXEC_RIGHT_PANE_DEFAULT_RATIO))
        middle = max(total - right, 1)
        if splitter.sizes() == [middle, right]:
            return  # 已均衡：resize 期间反复 setSizes 会引起抖动
        splitter.setSizes([middle, right])

    def _on_execution_splitter_moved(self, _pos: int, index: int) -> None:
        """用户拖动：置“已手动”标志并记住右侧栏宽（中间永远取剩余）。

        标志一置上，:meth:`_rebalance_execution_splitter` 就不再强制按默认比例分，
        窗口缩放时也保住这个拖动的栏宽。
        """
        splitter = getattr(self, "execution_splitter", None)
        if splitter is None:
            return
        sizes = splitter.sizes()
        if len(sizes) != 2:
            return
        _middle, right = sizes
        if index == 0:
            self._exec_pane_manual = True
            self._exec_pane_widths["right"] = right

    def _exec_set_step(self, index: int) -> None:
        """把『任务执行』页步骤条推到第 ``index`` 步（0=扫描设备 … 4=生成报告）。

        **为什么要连"往回走"一起处理**：现场会重跑（重新扫描、重新生成计划）。
        只做单向推进的话，第二轮扫描时顶部还留着上一轮的 ③④ 勾，用户会以为
        传送和执行已经跑过了。``WorkflowStepper.set_current`` 会把 ``[0,index)``
        标 done、其余（含原本更远的）重置为 pending，语义正好。
        """
        stepper = getattr(self, "execution_stepper", None)
        if stepper is None:
            return
        total = len(getattr(stepper, "_steps", ()) or ())
        if total <= 0:
            return
        stepper.set_current(max(0, min(index, total - 1)))

    # ================================================================== #
    # 快捷键动作 / 状态栏（V1.5：无菜单栏；动作挂窗口，状态常驻可见）
    # ================================================================== #
    def _menu_action(self, text: str, slot, shortcut: str = "", tip: str = "") -> QAction:
        """建一个动作（带快捷键与提示）。``slot=None`` 时只建不连（占位）。"""
        action = QAction(text, self)
        if slot is not None:
            action.triggered.connect(slot)
        if shortcut:
            action.setShortcut(QKeySequence(shortcut))
            action.setShortcutContext(Qt.ShortcutContext.ApplicationShortcut)
        if tip:
            action.setToolTip(tip)
            action.setStatusTip(tip)
        return action

    def _open_workspace(self) -> None:
        if self._ctx is None:
            self._warn(
                "工作区尚未加载：配置 / 主机清单 / 固件仓库没有自动识别到（工具被拆开拷了？）"
            )
            return
        self._open_dir(self._ctx.layout.root)

    def _open_doc(self, relative: str) -> None:
        """打开随包分发的文档（按“程序真实位置”找，不依赖 ``__file__``）。

        **不能用 ``Path(__file__).resolve().parents[1] / relative``**：打包后主模块的
        ``__file__`` 是 exe 路径（Nuitka 独立产物），``parents[1]`` 会落到 ``_app``
        的上一级（交付目录顶层），而文档在 ``_app/`` 里 —— 现场症状就是
        “打包版点「快速上手」弹找不到文档，源码跑却正常”（2026-10-28）。
        具体的候选与顺序见 :func:`gui.presentation._doc_candidates`。

        找不到时把**找过的位置**一并写进提示：只报一个路径的话，排障的人分不清
        “文件真没打进去”还是“算错了目录”。
        """
        candidates = _doc_candidates(relative)
        for candidate in candidates:
            if candidate.exists():
                QDesktopServices.openUrl(QUrl.fromLocalFile(str(candidate)))
                return
        looked = "\n".join(f"  - {candidate}" for candidate in candidates)
        self._warn(f"找不到文档：{relative}\n已在这些位置找过：\n{looked}")

    def _show_about(self) -> None:
        import sys as _sys

        from firmware_manager import __version__ as version
        from firmware_manager.deps import environment_lines

        workspace = str(self._ctx.layout.root) if self._ctx is not None else "（尚未加载）"
        QMessageBox.about(
            self,
            "关于 FirmwareManager",
            f"<b>FirmwareManager {version}</b><br>"
            "固件升级工具（RAID / HBA 固件批量升级）<br><br>"
            f"工作区：{workspace}<br>"
            f"解释器：{_sys.executable}<br><br>" + "<br>".join(environment_lines()),
        )

    def _goto_tab(self, name: str) -> None:
        """按**名字**切页签（页签顺序调整过，写死索引会跳到隔壁去）。"""
        for index in range(self.tabs.count()):
            if self.tabs.tabText(index) == name:
                self.tabs.setCurrentIndex(index)
                return

    # ------------------------------------------------------------------ #
    # 动作按钮（同一动作可能出现在多个页签，状态必须一致）
    # ------------------------------------------------------------------ #
    def _button(self, text: str, slot, tip: str = "", *, height: int = 0) -> QPushButton:
        button = QPushButton(text)
        # slot 允许为空：有些按钮的信号是在**建好之后**才连的（要先拿到 button 句柄）。
        # PySide6 6.11 起 ``connect(None)`` 直接抛 TypeError —— 表现是"点这个按钮
        # 整个界面崩"，而不是"没反应"，必须在这里放行。
        if slot is not None:
            button.clicked.connect(slot)
        if tip:
            button.setToolTip(tip)
        if height:
            button.setMinimumHeight(height)
        return button

    def _action_button(
        self, key: str, text: str, slot, tip: str = "", *, height: int = 0
    ) -> QPushButton:
        """建一个动作按钮并登记到 ``key`` 组。

        同名动作在多个页签各放一份，是为了"人在哪一页就在哪一页能点"——
        在"设备"页看完计划却要切回向导才能执行，是最容易点错的地方。
        代价是**可用性必须同步**：所有同名按钮都登记到 :attr:`_action_buttons`，
        由 :meth:`_set_action_enabled` 统一启停。
        """
        button = self._button(text, slot, tip, height=height)
        self._action_buttons.setdefault(key, []).append(button)
        return button

    def _set_action_enabled(self, key: str, enabled: bool) -> None:
        for button in self._action_buttons.get(key, ()):
            button.setEnabled(enabled)

    # ================================================================== #
    # 升级配置页
    # ================================================================== #

    # ================================================================== #
    # 产品型号配置表（第 2 步的主线）
    # ================================================================== #
    def _catalog_path(self) -> Path:
        """配置表路径：跟着 ``settings.yaml`` 走（``<其父目录>/products.yaml``）。"""
        from firmware_manager.catalog import catalog_path_for

        return catalog_path_for(as_path(self.settings_edit.text()))

    def _vendor_mask_path(self) -> Path:
        """全局厂商脱敏表路径：与配置表同一套定位（``<settings 父目录>/vendor_mask.yaml``）。

        这张表把厂商脱敏从 products.yaml 的型号行**解耦**出来（见
        :mod:`firmware_manager.vendor_mask`）：型号被注释 / 删除时，硬件驱动的发现
        仍会回填真实厂商名，只有这张按厂商声明、独立存活的全局表能兜住。
        """
        from firmware_manager.vendor_mask import vendor_mask_path_for

        return vendor_mask_path_for(as_path(self.settings_edit.text()))

    def _reload_catalog(self, *, first_run: bool = False) -> None:
        """载入产品型号配置表，并（首次）从固件仓库播种一份。

        **首次播种**是刻意的：新装的工具里 ``config/products.yaml`` 并不存在，
        若就此给一张空表，用户第一步就卡在"下拉里没有我的卡"。而仓库里其实
        已经有 ``类型/厂商/型号`` 这三层信息，直接拿来用即可 —— 用户只需确认。

        **播种只在"表不存在 / 表为空"时发生一次**（``first_run``）；表一旦有内容，
        工具就不会再增删它的行（V1.8）—— 那张表是"支持哪些型号"的唯一权威，
        只由人工编辑 YAML 维护。
        """
        from firmware_manager.catalog import (
            load_catalog,
            save_catalog,
            seed_from_repository,
            sync_after_deletion,
        )

        path = self._catalog_path()
        # V1.5：**先把"固件被删"这件事同步掉**再读表。
        # 顺序不能反 —— 用户清掉一个旧版本目录后，MANIFESTS.sha256 里还留着那一行，
        # 仓库会整仓拒绝加载。
        # V1.8：这里**不再**顺手清 products.yaml 的"僵尸型号行"。那张表是"支持哪些
        # 型号"的唯一权威，只由人工编辑 YAML 维护（见 catalog.sync_after_deletion）——
        # 删掉某型号的最后一个固件版本，那一行仍然留着。
        root_for_sync = as_path(self.firmware_edit.text())
        if root_for_sync is not None:
            try:
                synced = sync_after_deletion(path, root_for_sync)
            except Exception as exc:  # noqa: BLE001 - 同步是家务，失败下次再来
                self._log(f"⚠ 仓库同步失败（不影响使用）：{exc}")
            else:
                if synced.pruned_manifests:
                    self._log(
                        f"已同步仓库清单：{len(synced.pruned_manifests)} 个固件已被删除，"
                        "对应登记已从 MANIFESTS.sha256 移除"
                    )
                if synced.pci_backfilled:
                    # manifest → 配置表的单向自动回填：lspci 只读发现能对应到产品型号，
                    # 全靠这里的 pci_ids（不用手维护）。
                    self._log(
                        "已自动同步 PCI ID：以下产品型号已从固件 manifest 回填 pci_ids —— "
                        + "、".join(synced.pci_backfilled)
                    )

        catalog = load_catalog(path)

        if not catalog and first_run:
            root = as_path(self.firmware_edit.text())
            seeded = seed_from_repository(root) if root is not None else None
            if seeded:
                try:
                    save_catalog(path, seeded)
                    catalog = seeded
                    self._log(f"已根据固件仓库生成产品型号配置表：{path}（{len(seeded)} 个型号）")
                except Exception as exc:  # noqa: BLE001 - 写不了就只用内存里的那份
                    self._log(f"⚠ 产品型号配置表保存失败（本次仅内存生效）：{exc}")
                    catalog = seeded

        self._catalog = catalog
        # 日志 / 展示脱敏规则跟着配置表重建：display_vendor 改了，下次打印就要按新口径洗厂商名。
        # 合并全局厂商脱敏表（config/vendor_mask.yaml）：即使型号行被注释 / 删除，
        # 那张按厂商声明、独立存活的表仍会把真名在所有客户可见出口洗掉（见 vendor_mask 模块）。
        self._log_vendor_mask = _build_vendor_log_mask(
            catalog.products, extra=self._load_global_vendor_map()
        )
        for problem in catalog.problems:
            self._log(f"⚠ 产品型号配置表：{problem}")

        self.products_combo.set_items(
            # **只给启用的行**：``enabled: false`` 的型号不参与本轮（下拉里没有它、
            # 扫到的卡也反查不到它，设备页则归入"未在册"藏起来）——
            # 口径只有一条：产品表里那一行到底启不启用。
            [(item.key, item.label) for item in catalog.enabled_products],
            keep_selection=True,
        )
        # 这里以前会主动打一句「N 个型号已停用：{名单}」，已按用户 2026-10-15 口径删掉：
        # 停用的产品在任何地方都不该再出现，包括这句把型号名单列进日志的解释。
        # 要查表里到底哪一行被停了，只能看 config/products.yaml（字段用法写在用户手册）。
        self._selected_products = self.products_combo.selected_keys()
        self._refresh_firmware_table()
        self._refresh_ready_line()

    def _load_global_vendor_map(self) -> dict[str, str]:
        """读全局厂商脱敏表为 ``{小写厂商名: 展示名}``；读不到 / 读坏返回空并记 problem。

        与配置表同一读取时机（每次 :meth:`_reload_catalog`）：单独失败不得拦住界面可用，
        最坏退化成"只按 products.yaml 的 display_vendor 洗"（引入本表之前的行为）。
        """
        from firmware_manager.vendor_mask import load_vendor_mask

        try:
            table = load_vendor_mask(self._vendor_mask_path())
        except Exception as exc:  # noqa: BLE001 - 脱敏表是增强，读不了不影响主流程
            self._log(f"⚠ 全局厂商脱敏表读取失败（本次仅按产品表洗）：{exc}")
            return {}
        for problem in table.problems:
            self._log(f"⚠ 全局厂商脱敏表：{problem}")
        return dict(table.vendors)

    def _chosen_products(self) -> tuple:
        """当前选中的产品（按配置表顺序，空选择时返回空元组）。"""
        if self._catalog is None:
            return ()
        return self._catalog.selected(self.products_combo.selected_keys())

    def _require_reboot_choices(self) -> dict[str, bool] | None:
        """校验**每个已选产品**都选了「机器是否重启」；缺一个就提示并返回 ``None``。

        它是表内每行一个的选择（重启与否由固件决定），故按产品逐个校验 ——
        页面上是"选完产品型号后，表格里每个产品都要选这一项"。
        返回 ``{产品键: 是否重启}`` 由调用方盖进计划条目。
        """
        products = self._chosen_products()
        missing = [p for p in products if p.key not in self._selected_reboot]
        if not missing:
            return {p.key: bool(self._selected_reboot[p.key]) for p in products}
        names = "、".join(p.label for p in missing)
        self._warn(
            "请先在「第 2 步 · 选择产品与固件」的表格里，为**每个已选产品**选择"
            "「机器是否重启」（必选项）。\n"
            f"还没选的：{names}\n"
            "选「是」：本机所有设备固件刷完后，最后统一重启一次以激活新固件；\n"
            "选「否」：全程不重启（固件刷完即生效、或不便停机的机器）。\n"
            "⚠ 一台机器上插了多个产品时，**只要有一个产品选了「否」，这台机器就整机不重启** —— "
            "重启是整机动作，不可能只为其中一张卡重启。"
        )
        return None

    def _invalidate_plan(self, reason: str) -> None:
        """把已生成的计划**作废**（组件一变就调，2026-10-16）。

        计划条目上盖着生成时的组件与版本；留着它，用户按下「执行升级」跑的是旧选择。
        宁可多按一次「生成计划」，也不能错刷 —— 故这里直接清掉并禁掉两个按钮，
        同时在日志里说明原因（静默禁用按钮等于让用户以为工具坏了）。
        """
        if self._plan_document is None and self._plan_path is None:
            return
        self._plan_document = None
        self._plan_path = None
        self._set_action_enabled("save_plan", False)
        self._set_action_enabled("upgrade", False)
        self._log(f"计划已作废（{reason}）：请重新点「生成计划」")

    def _require_component_versions(self) -> bool:
        """校验"当前组件下可编辑的版本列"都选好了；缺一个就提示并返回 ``False``。

        可编辑的列由组件决定（固件 / CPLD / 同升两列）。表格里列不可用时已经灰显并
        写了占位符，这里兜的是**该产品目录下根本没有这个组件的包**（下拉里只剩空
        占位）—— 不拦的话，生成计划会在很后面的地方报"找不到 manifest"，错误里
        甚至没有产品名与目录，用户只能猜。
        """
        from firmware_manager.constants import (
            COMPONENT_LABELS,
            Component,
            components_of_selection,
        )

        picked = components_of_selection(self._selected_component)
        missing: list[str] = []
        for product in self._chosen_products():
            for component in picked:
                store = (
                    self._selected_versions_cpld
                    if component is Component.CPLD
                    else self._selected_versions
                )
                if not store.get(product.key):
                    missing.append(f"{product.label} 的「{COMPONENT_LABELS[component]}」")
        if not missing:
            return True
        root = as_path(self.firmware_edit.text())
        base = root / "<设备类型>/<厂商>/<型号>/<版本>/" if root is not None else ""
        gap = "、".join(missing)
        self._warn(
            "请先在「第 2 步 · 选择产品与固件」的表格里，为**每个已选产品**选好目标版本。\n"
            f"还没有可选版本的：{gap}\n"
            "下一步：点第 2 步下面的「上传固件」，把对应组件的固件包上传到该产品的"
            "版本目录；或用「查看产品型号与固件」→「检查固件仓库」确认目录里的"
            "manifest.yaml 声明的组件与「升级组件」一致。\n"
            f"目录形如：{base}manifest.yaml\n"
            "（同升要求**两个组件**都各有包，上面列出的就是缺的那几个。）"
        )
        return False

    def _require_products(self) -> tuple | None:
        """取选中产品；一个都没选就提示并返回 ``None``。

        **只有生成计划 / 升级才会走到这里**（V1.5）：计划必须写明"刷成哪一版"，
        没有产品型号就没有目标版本，因此这一步必须点名。
        **扫描不受此限** —— 不指定型号就是全量搜索（见 :meth:`_on_scan`）。
        """
        products = self._chosen_products()
        if products:
            return products
        # 第 2 步常显（不再可折叠），所以不必也不该去"展开它" —— 只说清楚去哪儿选。
        self._warn(
            "请先在「第 2 步 · 选择产品与固件」里选产品型号（点开「产品型号」下拉逐项勾选；"
            "型号多在顶部搜索框输入关键字过滤）。\n"
            "扫描可以不选（不指定＝搜全部设备类型），但生成计划 / 执行升级必须点名型号 —— "
            "计划里要写明「刷成哪一版」。\n"
            "下拉里没有你的型号：这张表只由人工编辑维护 —— 打开 config/products.yaml "
            "在 products: 下加一行（model / vendor / device_type / firmware_dir 必填）。\n"
            "仓库里已经有它的固件？点第 2 步的「查看产品型号与固件」→「检查固件仓库」，"
            "它会把这行该填的内容原样打出来。"
        )
        return None

    def _on_products_changed(self, keys) -> None:
        """产品选择变化：补默认版本、刷新第 2 步的表格、就绪行与**设备表**。"""
        from firmware_manager.constants import Component, components_of_selection

        self._selected_products = tuple(keys)
        for product in self._chosen_products():
            # 每个**当前要刷的组件**各补一次默认版本：同升要两个版本并存。
            for component in components_of_selection(self._selected_component):
                store = (
                    self._selected_versions_cpld
                    if component is Component.CPLD
                    else self._selected_versions
                )
                if store.get(product.key):
                    continue
                versions = self._versions_for(product, component)
                if versions:
                    # 自动选中版本列表里的第一个（= 最新版，见 catalog.versions_of 的倒序）
                    store[product.key] = versions[0]
        self._refresh_firmware_table()
        self._refresh_ready_line()
        # 设备表也要跟着选择走（见方法说明）。
        self._refresh_device_table_for_selection()

    # ------------------------------------------------------------------ #
    # 设备台账清空（启动 + 「清空」按钮两个入口）
    # ------------------------------------------------------------------ #
    def _clear_device_ledger_on_startup(self) -> None:
        """GUI 启动即清空持久设备台账：本轮界面从"零设备"起步，必须重扫才有数据。

        与点「清空」按钮同一意图的两个入口（需求：每次重启也做清空）。台账只增
        不删（见 :meth:`Repository.upsert_devices`），旧扫描残留会被生成计划当作当前
        设备读出；启动清一次就能保证"界面看到的设备"永远来自本次会话的扫描。

        刻意**不用** :meth:`_require_ctx`：那条路径在配置缺失时会弹警告框，
        而"启动就报错"会让人以为工具坏了。这里改走与 :meth:`_check_orphan_tasks`
        相同的只读建库方式；拿不到配置就静默跳过。只删 ``devices`` 表，
        不动 Job / Plan / Task 历史与固件仓库。
        """
        from firmware_manager.cli.context import build_context

        settings_path = as_path(self.settings_edit.text())
        if settings_path is None or not settings_path.is_file():
            return
        ctx = None
        try:
            ctx = build_context(settings_path, workspace=self._workspace_root(settings_path))
            cleared = int(ctx.repo.clear_devices())
        except Exception as exc:  # noqa: BLE001 - 启动清空失败不得拦住界面可用
            self._log(f"启动清空设备台账未完成（不影响其他功能）：{exc}")
            return
        finally:
            # 同 :meth:`_check_orphan_tasks`：临时 context 用完即关，避免泄漏句柄。
            _close_quietly(ctx)
        if cleared:
            self._log(f"启动已清空持久设备台账（{cleared} 条）：设备状态以本次重新扫描为准。")

    def _clear_device_ledger(self) -> int:
        """删除持久设备台账的全部行，返回删除条数（无 ctx / 本就空时返回 0）。

        供「清空」按钮调用。这里用 :meth:`_require_ctx`（必要时建库）：用户是主动
        点「清空」，配置缺失时走它的告警路径是合适的（不像启动那样需要静默）。
        """
        ctx = self._ctx if self._ctx is not None else self._require_ctx()
        if ctx is None:
            return 0
        try:
            return int(ctx.repo.clear_devices())
        except Exception as exc:  # noqa: BLE001 - 清台账失败要说出来，不静默
            self._warn(f"清空设备台账失败：{exc}")
            return 0

    def _reset_session_state(self) -> None:
        """把"本轮扫描 / 计划"的会话状态清零（不碰 Job / Task 历史与固件仓库）。

        计划、扫描快照、失败明细、原始输出全部归零，并把依赖计划的按钮（保存
        计划 / 执行升级）灰掉 —— 没有计划就不该能刷。
        """
        self._plan_document = None
        self._plan_path = None
        self._last_scan_rows = []
        self._hidden_unregistered_rows = []
        self._scan_failures = []
        self._scan_adapter_failures = []
        self._scan_raw_logs = []
        self._estimates = {}
        self._set_action_enabled("save_plan", False)
        self._set_action_enabled("upgrade", False)
        export_button = getattr(self, "export_raw_button", None)
        if export_button is not None:
            export_button.setEnabled(False)
        # 计划已清空 → 执行页「验证重启」退回占位「—」（方法内含 ctx/label 存在性守卫）。
        self._refresh_execution_settings_strip()

    def _on_clear_products_and_reset(self) -> None:
        """「清空」产品型号：取消所有已选 + 重置本轮会话 + 删除持久设备台账。

        为什么把三件事绑在一起：设备台账只增不删，主机"上次可达、这次已拔卡或失联"
        时旧行会残留，并被生成计划当作当前设备读出 —— 界面上就是"设备页还有一张
        其实已不存在的卡"。点「清空」即回到干净起点：之后必须重新扫描才会再有设备数据。
        """
        # 先取消产品选择（会触发 _on_products_changed，但下面会把其效果覆盖掉）。
        self.products_combo.clear_selection()
        self._reset_session_state()
        self._fill_device_table([])
        self.hosts_table.setRowCount(0)
        hint = getattr(self, "devices_empty_hint", None)
        if hint is not None:
            hint.setText("已清空。点「① 扫描设备」重新采集当前真实的设备状态。")
            hint.setVisible(True)
        cleared = self._clear_device_ledger()
        self._log(
            f"已清空：取消产品选择、重置计划与设备表，并删除持久设备台账（{cleared} 条）。"
            "下次生成计划前必须重新扫描。"
        )

    def _on_version_picked(self, product_key: str, text: str, *, component=None) -> None:
        """记录某个产品在**某一组件列**选定的版本，并刷新该行的「生效方式」。

        生效方式随**版本**变：同一型号的两版固件可能一版刷完即生效、另一版要断电
        冷启动。所以这里必须重画那一格 —— 但**不能整表重建**（会删掉正在发信号的
        版本下拉本身），故只改该行那一列（见 ``_update_activation_cell``）。

        组件列各存一份（``_selected_versions`` / ``_selected_versions_cpld``）：同升要
        两个版本并存，共用一份字典会互相覆盖。占位项（以「（」开头）不入库 ——
        它表示"这一列这次不可选"，入店会被门禁当成已选。
        """
        from firmware_manager.constants import Component

        if not text or text.startswith("（"):
            return
        if (Component.FIRMWARE if component is None else component) is Component.CPLD:
            self._selected_versions_cpld[product_key] = text
        else:
            self._selected_versions[product_key] = text
        self._update_activation_cell(product_key)

    def _on_component_picked(self, _index: int = 0) -> None:
        """记录第 2 步选定的**升级组件范围**（组件化升级，2026-10-15 / 同升 2026-10-16）。

        组件变了，上一轮生成的计划就不再对应当前选择（条目上盖的是旧组件）。
        这里不自动重算计划，而是把已生成的计划**作废**并要求用户显式再点一次
        「生成计划」—— 否则会得到"看着是 CPLD、跑的是固件"的错位，这是本仓最
        不可接受的静默失败。表格同步重画：哪一列版本可选由组件决定。
        """
        value = "firmware"
        combo = getattr(self, "component_combo", None)
        if combo is not None:
            value = str(combo.currentData() or "firmware")
        try:
            from firmware_manager.constants import COMPONENT_LABELS, components_of_selection

            label = " + ".join(COMPONENT_LABELS[item] for item in components_of_selection(value))
            self._selected_component = value
            self._log(f"本次升级组件：{label}")
        except ValueError:  # pragma: no cover - 下拉项由代码提供，理论不可达
            self._selected_component = "firmware"
        self._invalidate_plan("升级组件已改变")
        self._refresh_firmware_table()
        self._refresh_ready_line()

    def _on_reboot_picked(self, product_key: str, data: object) -> None:
        """记录某个产品的「机器是否重启」；选回占位项即清空（回到未选）。"""
        if data is None:
            self._selected_reboot.pop(product_key, None)
        else:
            self._selected_reboot[product_key] = bool(data)
        self._refresh_ready_line()

    def _reboot_after_of(self, product_key: str) -> bool:
        """该产品是否要在升级后重启；未选按 ``False`` 计（缺选由 ``_require_reboot_choices`` 拦）。

        生成计划 / 执行时用这个值盖到该产品每台设备的计划条目上。
        """
        return bool(self._selected_reboot.get(product_key, False))

    def _version_plan(self) -> tuple[tuple, ...]:
        """``((产品, 版本), …)``：本次要刷的"产品 + 版本"组合（未选版本的不含在内）。

        **实现委托** :func:`firmware_manager.product_scope.version_plan_of`（CLI 同源）。
        同升时固件与 CPLD **各一行**：第 3 步传送的是**包**，少传一份要到刷写时才炸。
        """
        from firmware_manager.constants import Component, components_of_selection
        from firmware_manager.product_scope import version_plan_of

        products = self._chosen_products()
        plans: list[tuple] = []
        for component in components_of_selection(self._selected_component):
            store = (
                self._selected_versions_cpld
                if component is Component.CPLD
                else self._selected_versions
            )
            plans.extend(version_plan_of(products, store))
        return tuple(plans)

    def _open_firmware_dir(self) -> None:
        """打开选中产品的固件目录（找不到就退到仓库根）。"""
        root = as_path(self.firmware_edit.text())
        products = self._chosen_products()
        if root is None or not root.is_dir():
            self._warn("固件仓库目录不存在：工具没找到 firmware/ 目录（整包拷走时别落下它）")
            return
        target = root
        if products:
            candidate = root / products[0].firmware_dir
            target = candidate if candidate.is_dir() else root
        self._open_dir(target)

    def _check_catalog_dirs(self, table: QTableWidget) -> None:
        """逐行报告 ``firmware_dir`` 下的已入库版本数（写错目录当场可见）。"""
        from firmware_manager.catalog import ProductModel, versions_of

        root = as_path(self.firmware_edit.text())
        if root is None or not root.is_dir():
            self._warn("固件仓库目录不存在：工具没找到 firmware/ 目录")
            return
        lines: list[str] = []
        for row in range(table.rowCount()):

            def cell(column: int, row: int = row) -> str:
                item = table.item(row, column)
                return item.text().strip() if item else ""

            if not cell(3):
                continue
            try:
                probe = ProductModel(
                    model=cell(0) or "unknown",
                    vendor=cell(1) or "unknown",
                    device_type=cell(2) or "raid",
                    firmware_dir=cell(3),
                )
            except ValueError as exc:
                lines.append(f"✗ 第 {row + 1} 行：{exc}")
                continue
            versions = versions_of(root, probe)
            mark = "✓" if versions else "✗"
            lines.append(
                f"{mark} {cell(0)}：{cell(3)} → "
                + ("、".join(versions) if versions else "目录不存在或还没有已入库固件")
            )
        self._wizard_log("【产品型号目录检查】\n" + "\n".join(lines))

    # ================================================================== #
    # 批量能力预检 / 耗时估算
    # ================================================================== #
    def _scan_scope(self, ctx) -> tuple[list, list[dict]]:
        """当前范围（选中产品）内的主机与设备。

        范围 = **清单里启用的主机** × **库内属于选中产品的设备**。
        与 ``_build_plan`` 用同一份过滤逻辑（:meth:`_filter_devices`），
        否则预检算出来的台数会和实际要刷的台数不一致 —— 那种不一致比不预检更糟。
        """
        hosts = self._enabled_hosts(ctx, warn=False)
        host_ids = {host.id for host in hosts}
        # **一次查询 + 内存分组**：逐主机 `devices_of` 在几十台清单上是几十次往返，
        # 估算/计划/容量预检三条路径各跑一遍；同一张表一次取回按 host_id 分桶。
        # 取 `current_devices`（与 `devices_of` 同过滤口径）而不是 `all_devices`：
        # 台账残留行（无 BDF 旧行 / 换 BDF 后的旧 BDF 行）会被算进台数，预检与计划对不上。
        try:
            rows_by_host: dict[str, list[dict]] = {}
            for item in ctx.repo.current_devices():
                if item.host_id in host_ids:
                    rows_by_host.setdefault(item.host_id, []).append(_device_row(item))
        except Exception:  # noqa: BLE001 - 只读统计失败不该中断预检
            rows_by_host = {}
        devices: list[dict] = []
        for host_id in host_ids:
            devices.extend(self._filter_devices(rows_by_host.get(host_id, [])))
        kept = {row["host_id"] for row in devices}
        return [host for host in hosts if host.id in kept], devices

    def _firmware_bytes(self, ctx, root) -> int:
        """本次要刷的固件镜像大小（取最大的一份，用于估算上传与磁盘）。"""
        biggest = 0
        for product, version in self._version_plan():
            try:
                manifest = self._manifest_of(ctx, root, product, version)
                if manifest is None:
                    continue
                biggest = max(biggest, ctx.firmware_repo_at(root).locate(manifest).stat().st_size)
            except Exception:  # noqa: BLE001 - 读不到大小就按 0 估（上传按 30s 计）
                continue
        return biggest

    def _reboot_after_any(self) -> bool:
        """本次要刷的产品里是否有选了「升级后重启」的（决定要不要把重启回环算进耗时）。

        口径与执行期**同源**：只看操作员在第 2 步表格里的「机器是否重启」选择
        （``_reboot_after_of``）。**不读固件 Manifest 的同名字段** ——
        那会让耗时估算把一次根本不会发生的重启算进去，也正是"选了不重启却重启"
        那个 bug 的同一处口径。
        """
        return any(self._reboot_after_of(product.key) for product, _version in self._version_plan())

    @staticmethod
    def _capacity_dialog_summary(report) -> str:
        """弹窗正文：**能刷几台** + 规模 + **没通过的项**（完整报告在"详情"里）。

        首行必须是"单次并发不要超过几台、当前设置该不该改"这个结论 —— 它才是用户点这个按钮的目的。
        逐项体检（13 项）全堆在正文里，首屏就变成一堵墙，用户会直接点"确定"而不看，
        那正是预检最该避免的结果。
        """
        lines: list[str] = [report.batch_line]
        if report.estimate is not None:
            lines.append(report.estimate.summary)
        problems = (*report.failures, *report.warnings)
        if problems:
            lines.append("")
            lines.append("需要注意的项：")
            for item in problems:
                icon = "✗" if item.level == "fail" else "!"
                lines.append(f"  {icon} {item.name}：{item.message}")
                if item.advice:
                    lines.append(f"      → {item.advice}")
        return "\n".join(lines)

    def _distribute_dir_default(self) -> str:
        """分发目录的默认值：取配置里的 ``execution.distribute_dir``。

        **每次都现读配置文件**，不用缓存的 AppContext —— 用户刚在「参数设置」里
        改完这个值，界面上的提示就得立刻跟上；读一份小 YAML 的成本可以忽略。
        """
        from firmware_manager.config import load_settings
        from firmware_manager.constants import DEFAULT_DISTRIBUTE_DIR

        path = as_path(self.settings_edit.text())
        if path is None or not path.is_file():
            return DEFAULT_DISTRIBUTE_DIR
        try:
            return str(load_settings(path).execution.distribute_dir)
        except Exception:  # noqa: BLE001 - 配置坏了不挡界面，用默认值显示
            return DEFAULT_DISTRIBUTE_DIR

    def _firmware_distribution_items(self, ctx, root) -> tuple[tuple, tuple, tuple[str, ...]]:
        """按第 2 步选中的"产品 + 目标版本"取出待分发的固件项。

        返回 ``(pairs, manifests, problems)``，``pairs`` 是
        ``((manifest, item), ...)``。**资源项与 Manifest 必须成对交出去**：
        :func:`plan_host_scope` 靠 Manifest 逐主机判"这台机器上有没有该型号的设备"，
        而它要的匹配依据（设备类型 / PCI ID / 型号）只有 Manifest 里有；只有成对，
        缺件（item 被整对跳过）时才不会按位置错配到别的型号。

        ``manifests`` 是解析到的**全量**清单，供工具取件与归属判定使用。

        ``problems`` 逐条给出**取不到的原因**（而不是静默少传一个文件）——
        "传了 3 个"和"应该传 4 个"在界面上长得一样，事后才发现就晚了。

        **实现委托** :func:`firmware_manager.distribution_plan.firmware_distribution_items`
        （CLI 的 ``distribute`` 走同一份）；取 Manifest 的那一步仍是本类的
        :meth:`_manifest_of`（含索引修复弹框）。
        """
        from firmware_manager.distribution_plan import firmware_distribution_items

        return firmware_distribution_items(
            ctx.firmware_repo_at(root),
            self._version_plan(),
            lambda product, version: self._manifest_of(ctx, root, product, version),
        )

    def _product_tool_items(
        self, root, manifests
    ) -> tuple[tuple, tuple[str, ...], dict[str, tuple[str, ...]]]:
        """按**本次要刷的固件**取出它们各自的管理工具，从主控工具库里翻译成待传项。

        工具名取自 Manifest 的 ``upgrade.tool``（入库时由产品的 ``tool`` 字段写入，
        两者同一个名字），而不是再从 ``products.yaml`` 现读一遍 ——
        这样"送哪份固件"与"送哪个工具"用的是**同一份依据**，不会出现
        "固件是 A 型号的、工具却是 B 型号的"。

        返回 ``(items, problems, tool_owners)``。``tool_owners`` 是
        ``工具名 → 需要它的 firmware_id 元组``，交给 :meth:`_scoped_distribution`
        做逐主机过滤：一台只插了 Broadcom 卡的机器不该收到 ``ps3cli``
        （现场日志里正是"每台都收全部工具"）。

        取不到的**逐条报原因**：工具没上传时，"传了 3 个文件"和"应该传 4 个"
        在界面上长得一模一样，事后才发现就晚了。

        **实现委托** :func:`firmware_manager.distribution_plan.product_tool_items`
        （CLI 的 ``distribute`` 走同一份）。
        """
        from firmware_manager.distribution_plan import product_tool_items

        return product_tool_items(root, manifests)

    def _scoped_distribution(
        self, ctx, hosts, firmware_pairs, manifests, tool_items, tool_owners=None
    ):
        """把"待传固件/工具"按**机上有哪些型号**拆到各主机（省带宽的关键一步）。

        返回 ``(items, items_by_host, skipped_hosts)``：

        * ``items`` 全部待传项（只用于报告与总数统计）；
        * ``items_by_host`` ``host_id → 该主机自己那一份``，交给
          :class:`~firmware_manager.distribute.Distributor` 的 ``items_by_host``；
        * ``skipped_hosts`` 一台都不需要的主机（界面上要点名，否则用户会以为漏传了）。

        **范围判据取"这台机器现在有没有该型号的设备"**（:func:`plan_host_scope`），
        不是"计划里有没有这台主机" ——
        计划是上一次扫描的产物，现场插拔之后它就不准了，按计划取会**漏送**。

        **厂商 CLI 跟着它的卡走**：一款卡的主控工具（``storcli64`` 管 9500 族、
        ``ps3cli`` 管 Linkdata 族）对**没有那款卡**的主机没有任何用处 ——
        送过去只是白占磁盘，还会让日志里多出一堆"工具已铺好"的噪声。
        ``tool_owners``（``工具名 → 需要它的 firmware_id``）就是这条判据：
        某个工具只有在"它服务的固件在这台机器上有匹配设备"时才发给这台机器。
        执行期确需时 ``Adapter.upload`` 会为每台设备重新上传工具副本到任务目录，
        所以"这台机器上没铺工具"不会让刷写失败。

        **``tool_owners`` 缺省为空**时退回"有固件的机器都发全部工具"的旧口径
        （只为兼容直接调用本方法的旧路径；``_wizard_distribute`` 始终传入它）。

        **看不到设备数据时不判范围**：一台主机要是连设备快照都没有（没扫过、
        或扫描失败），退回"整批发给它"。这条兜底是刻意的 ——
        **判不出范围时"多送"只是白拷几百 MB，"漏送"会让执行期报"目标机上没有固件"，
        而那是要到刷写窗口才会暴露的失败。** 宁可多送，不可漏送（与 Matcher 同口径）。

        **实现委托** :func:`firmware_manager.distribution_plan.scoped_distribution`
        （CLI 的 ``distribute`` 走同一份）；设备台账仍由本方法从库里读
        （``ctx.repo.devices_of``），Core 只负责范围装配。
        """
        from firmware_manager.distribution_plan import scoped_distribution

        known_devices: dict[str, list] = {}
        for host in hosts:
            try:
                known_devices[host.id] = list(ctx.repo.devices_of(host.id))
            except Exception:  # noqa: BLE001 - 读不到就按"判不出"处理，见 docstring
                known_devices[host.id] = []
        return scoped_distribution(
            hosts=hosts,
            known_devices=known_devices,
            firmware_pairs=firmware_pairs,
            manifests=manifests,
            tool_items=tool_items,
            tool_owners=tool_owners,
        )

    def _manage_tool_library(self, repo_root) -> bool:
        """「管理主控工具…」——把本地厂商 CLI **上传到主控的工具库**。

        **为什么要有这个入口**：`storcli64` / `arcconf` / `ps3cli` 这些工具既不在
        固件仓库里，也不在目标机上。以前每次分发都要在文件对话框里现找一遍路径 ——
        换个人、换台机器就找不到同一版本。给它们一个固定的家（``<固件仓库>/tools/``），
        上传一次，之后每次传送都只是勾一下。

        返回 ``True`` = 库的内容变过（调用方需要重画列表）。
        """
        from PySide6.QtWidgets import QDialog, QListWidget

        from firmware_manager.tool_library import (
            delete_tool,
            import_tool,
            list_tools,
            tool_library_dir,
        )

        if repo_root is None:
            self._warn("固件仓库路径为空：工具库就放在仓库根下的 tools/，先确认仓库位置")
            return False

        dialog = QDialog(self)
        dialog.setWindowTitle("主控工具库（上传厂商 CLI）")
        dialog.resize(720, 520)
        layout = QVBoxLayout(dialog)
        layout.addWidget(
            hint_label(
                f"工具库目录：{tool_library_dir(repo_root)}\n"
                "把 storcli64 / arcconf / ps3cli 等**从这台电脑上传到主控**，"
                "之后每次「固件及工具传送」都能直接勾选，不用再找文件；\n"
                "正式升级时 adapter 也会自动从这里取工具带到目标机。\n"
                "上传后自动赋可执行权限（0755）。"
            )
        )

        tool_list = QListWidget()
        tool_list.setObjectName("tool_library_list")

        def _refresh() -> None:
            tool_list.clear()
            for entry in list_tools(repo_root):
                tool_list.addItem(f"{entry.name}　{entry.size_mb}")

        _refresh()

        row = QHBoxLayout()
        row.addWidget(tool_list, 1)
        buttons = QVBoxLayout()

        def _upload() -> None:
            paths, _ = QFileDialog.getOpenFileNames(
                dialog, "选择要上传到主控的厂商工具（可多选）", "", "所有文件 (*)"
            )
            if not paths:
                return
            done: list[str] = []
            for raw in paths:
                try:
                    target = import_tool(repo_root, raw)
                except (ValueError, OSError) as exc:
                    self._warn(f"上传失败：{exc}")
                    continue
                done.append(target.name)
            if done:
                _refresh()
                self._wizard_log(f"✓ 已上传到主控工具库：{'、'.join(done)}")

        def _delete() -> None:
            item = tool_list.currentItem()
            if item is None:
                self._warn("先在左边选中要删除的工具")
                return
            name = item.text().split("　")[0].strip()
            if not delete_tool(repo_root, name):
                self._warn(f"工具库里没有这个文件：{name}")
                return
            _refresh()
            self._wizard_log(f"已从主控工具库移除：{name}")

        buttons.addWidget(
            self._button("上传工具到主控…", _upload, "从这台电脑选文件，拷进主控工具库")
        )
        buttons.addWidget(
            self._button("删除选中", _delete, "只从工具库移除，不影响已传到目标机上的副本")
        )
        buttons.addStretch(1)
        buttons.addWidget(self._button("关闭", dialog.accept))
        row.addLayout(buttons)
        layout.addLayout(row)

        dialog.exec()
        return True

    def _start_distribute(
        self, *, hosts, items, remote_dir: str, on_done=None, items_by_host=None
    ) -> None:
        """起一个分发 Worker（``on_done`` 会在**线程真正退出后**被调用）。

        ``items_by_host`` 给出时，每台主机只收它自己那一份（见 :func:`plan_host_scope`）——
        机上有哪款卡就送哪款固件/工具，没那款卡的主机不建连（省带宽，见 §分发范围）。
        """
        from firmware_manager.bandwidth import recorder

        ctx = self._require_ctx()
        if ctx is None:
            return
        self._last_distribute = None
        worker = DistributeWorker(
            settings=ctx.settings,
            hosts=hosts,
            items=tuple(items),
            remote_dir=remote_dir,
            items_by_host=items_by_host,
            # 顺手留档真实吞吐：这批字节本来就要送过去，之后的"传输窗口"就不用猜了。
            sample_sink=recorder(ctx.layout.root),
        )
        worker.progress.connect(self._wizard_log)
        worker.failed.connect(self._on_failed)
        worker.finished_ok.connect(self._on_distribute_done)
        self._set_status("传送中")
        self._run_worker(worker, on_finished=on_done)

    def _on_distribute_done(self, payload: dict) -> None:
        """分发结束：写日志；失败时给出可执行的下一步（传送**不影响**升级的正确性）。"""
        self._last_distribute = payload
        if not payload.get("ok"):
            # _guard 已经发过 failed（含 traceback），状态栏此刻是“失败”。
            # 这里再说一句“传送完成”会把错误覆盖掉 —— 用户只记得最后看到的那行（P0-5）。
            return
        self._set_status(f"传送完成：{payload.get('verdict', '')}")
        if not payload.get("failed_hosts"):
            # ③ 传送收口 → 顶部步骤条推进到 ④（真正开始刷写由 ``_enter_flash_stage`` /
            # ``_on_upgrade`` 再确认一次，两边都设同一档，不冲突）。
            self._exec_set_step(3)
        failed = payload.get("failed_hosts") or []
        if failed:
            self._wizard_log(
                "⚠ 以下主机传送失败："
                + "、".join(str(item) for item in failed)
                + "\n  传送失败只影响「这台机器上有没有现成的固件/工具」；"
                "正式升级仍会逐台重新上传，所以修好后可以只重跑传送。"
            )
            return
        # 传送成功 = 目标机 <分发目录> 里已经有厂商 CLI；扫描/升级会自动优先用它
        # （adapter 探测到就把该目录加进 PATH），所以这里明确告诉用户"下一步做什么"。
        if payload.get("files"):
            self._wizard_log(
                f"  ✓ 目标机 {payload.get('remote_dir', '')} 已有本次工具与镜像；"
                "接着点「① 扫描设备」即可（Adapter 会自动优先用这里的工具）。"
            )

    def _device_estimate_seconds(self, ctx, root) -> int:
        """单台设备的预估耗时（秒）—— 设备表"预估耗时"列用它。"""
        from firmware_manager.estimates import estimate_device_seconds

        cached = self._estimates.get(("__single__", "__single__"))
        if cached is not None:
            return cached
        value = estimate_device_seconds(
            firmware_bytes=self._firmware_bytes(ctx, root) if root is not None else 0,
            reboot_required=self._reboot_after_any(),
            settings=ctx.settings,
        ).total
        self._estimates[("__single__", "__single__")] = value
        return value

    def _set_execution_column_widths(self) -> None:
        """给「批量升级任务」表定列宽：**产品型号吃满剩余**，状态 / 进度收窄。

        这一列原先叫「网卡型号」且只有 150px 量级，于是「Linkdata 3260-10i」这类
        真产品型号被省略号截掉 —— 而它恰是本表最需要一眼读全的信息。做法是把
        状态 / 进度这两个短词列压到固定窄宽，并让**产品型号列**拿走全部剩余宽度；
        状态列还保留原有的 ``ResizeToContents`` 语义（阻断 / 失败原因挂在 tooltip 上，
        单元格本身只放短状态词）。
        """
        from PySide6.QtWidgets import QHeaderView

        table = self.execution_server_table
        header = table.horizontalHeader()
        # 默认的"最后一列自动拉伸"会把宽度喂给「进度」——正是要收窄的那一列，先关掉。
        header.setStretchLastSection(False)
        # (列, 宽)：服务器 / 机器 IP / 产品型号 / 当前版本 / 目标版本 / 状态 / 进度
        # 当前版本 / 目标版本 / 状态适当调宽 —— 它们吃掉的固定宽度越多，
        # 下面被设为 Stretch 的产品型号列能占到的剩余宽度就越窄。
        for column, width in enumerate((150, 120, 240, 130, 130, 120, 70)):
            table.setColumnWidth(column, width)
        # 产品型号吃掉多余宽度（本表最长的信息列，保证完整可读）
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)
        # 表本身设最小宽：固定列共 150+120+130+130+120+70=720，再给 Stretch 的
        # 产品型号列留出 220 —— 否则窗口缩小时该列会被省略号截掉，而它恰恰是
        # 本设计要"一眼读全"的那一列。
        table.setMinimumWidth(150 + 120 + 220 + 130 + 130 + 120 + 70)

    def _on_log_line_selected(self) -> None:
        """日志页选中一行 → 详情面板显示该行原文与它对应的远端命令回显。

        匹配口径是 ``task_id``：日志行里出现的那个 task 才是这条命令的归属。
        找不到（配置类日志、启动日志）就只显示原文 —— **不猜**，猜错比空着更误导。

        **程序改写视图时的光标变化不算"选中"**：``appendPlainText`` / ``setPlainText``
        都会把光标挪到文末并发出 ``cursorPositionChanged``。不挡掉它，就等于"每写一行
        日志重写一次详情面板"（实测占日志写入总耗时的 60%）。用户真正点选 / 跳转命中
        走的是 ``setTextCursor``（那时闸门是开的），行为不受影响。
        """
        if getattr(self, "_log_view_programmatic", False):
            return
        if not hasattr(self, "log_detail"):
            return
        line = self.log_view.textCursor().selectedText() or ""
        cursor = self.log_view.textCursor()
        cursor.select(cursor.SelectionType.LineUnderCursor)
        line = cursor.selectedText()
        if not line.strip():
            return
        self.log_detail.setPlainText(self._log_detail_text(line))

    def _log_body(self, line: str) -> str:
        """日志视图里的一行 → **写日志时的原文**（剥掉时间戳与主机前缀）。

        视图里的行有**两层**前缀：:meth:`_log` 加的时间戳 ``[HH:MM:SS] ``，
        以及命令行/输出行自己带的 ``[主机] ``。比对 :attr:`_log_command_lines`
        的键时必须两层都剥掉 ——
        只剥一层会让"界面里点命令行翻不出回显"（键在写日志时是不带前缀的）。
        """
        body = _LOG_STAMP_RE.sub("", line, count=1)
        if body.startswith("[") and "] " in body:
            body = body.split("] ", 1)[1]
        return body

    def _log_detail_text(self, line: str) -> str:
        """一行日志 → 详情文本（含匹配到的远端命令记录）。

        记录要按**这一行自己的命令文本**反查，不能取 ``records[-1]``：一个 task
        有多条命令记录，取最后一条意味着点前面某条命令行时，详情面板显示的是
        **另一条命令**的阶段与输出 —— 现场反馈"步骤状态和下发的命令对应不上"
        在界面上的成因正是这里（日志行本身没错，是点开后配错了记录）。
        """
        body = self._log_body(line)
        task_id = getattr(self, "_log_command_lines", {}).get(body)
        if task_id:
            records = self._exec_records.get(task_id) or []
            if records:
                command = body.partition(" · $ ")[2]
                record = next(
                    (
                        item
                        for item in reversed(records)
                        if str(item.get("command") or "") == command
                    ),
                    records[-1],
                )
                return self._format_command_detail(record, header=line)
        return f"{line}\n\n（这一行不对应任何远端命令输出 —— 配置 / 汇总类日志）"

    def _format_command_detail(self, payload: dict, *, header: str = "") -> str:
        """一条远端命令记录 → 可整段复制的明细（现场取证要贴给厂商的就是这一段）。"""
        stage = str(payload.get("stage_label") or payload.get("stage") or "")
        address = self._host_address(str(payload.get("host_id") or ""))
        lines = [part for part in (header, "", "　".join(p for p in (stage, address) if p)) if part]
        lines.append(f"$ {payload.get('command') or ''}")
        # 结论词与日志页**同一处判据**（``_remote_verdict``）：明细面板是现场要整段
        # 复制给厂商的那一段，这里把"探测未命中"写成"退出码 0"同样会误导人。
        verdict = _remote_verdict(payload)
        if verdict == "已提交":
            verdict = "已提交（等待退出码）"
        elif verdict == "未安装":
            verdict = "未安装（探测未命中：目标机上没有这个工具）"
        lines.append(f"结论：{verdict}")
        output = payload.get("output")
        if isinstance(output, str) and output.strip():
            lines.append("输出：")
            lines.append(output)
        elif output == "":
            lines.append("输出：（空）")
        return "\n".join(lines)

    def _scroll_log_to_bottom(self) -> None:
        bar = self.log_view.verticalScrollBar()
        bar.setValue(bar.maximum())

    def _scroll_log_to_hit(self, block: int) -> None:
        """把视图光标定位到命中行并居中（详情面板随之联动）。

        用光标定位而不是直接算滚动条：``cursorPositionChanged`` 已接了详情面板 ——
        跳转即选中该行，下方顺带带出那条命令的回显，一次动作两个效果。
        """
        cursor = self.log_view.textCursor()
        cursor.movePosition(cursor.MoveOperation.Start)
        cursor.movePosition(cursor.MoveOperation.Down, cursor.MoveMode.MoveAnchor, int(block))
        cursor.select(cursor.SelectionType.LineUnderCursor)
        self.log_view.setTextCursor(cursor)
        self.log_view.centerCursor()

    def _log_hit_jump(self, step: int) -> None:
        """「上一处/下一处」：在当前搜索命中之间循环跳转，并更新计数。"""
        hits = getattr(self, "_log_hits", [])
        if not hits:
            self._set_status("没有搜到任何命中")
            return
        self._log_hit_index = (self._log_hit_index + step) % len(hits)
        self._scroll_log_to_hit(hits[self._log_hit_index])
        self._update_log_count()

    # ------------------------------------------------------------------ #
    # 日志：分桶 / 过滤 / 历史
    # ------------------------------------------------------------------ #
    def _host_tokens(self) -> list[tuple[str, str]]:
        """``[(标识串, host_id), …]``，长的排前面（避免 IP 前缀先命中短标识）。"""
        tokens: list[tuple[str, str]] = []
        for host_id, label in self._host_labels.items():
            for value in {host_id, label}:
                if value:
                    tokens.append((str(value), host_id))
        tokens.sort(key=lambda item: len(item[0]), reverse=True)
        return tokens

    def _bucket_of(self, line: str, tokens: list[tuple[str, str]] | None = None) -> str:
        """一行日志归到哪台主机（找不到就归「(全局)」）。

        ``tokens`` 允许调用方**预计算并复用** ``_host_tokens()``：``_log`` 一次要归
        几千行，逐行重建 + 排序那张对照表在 14000 行的输出上要花 175ms（实测），
        而它只取决于 ``_host_labels``，一次调用内不会变。

        批量路径带**二元字符对（bigram）预筛**：若 ``token`` 真在行里，它的前两个
        字符必然是行内一处相邻字符对 —— ``token[:2]`` 不在行内二元对集合里时
        ``token in line`` 必为假，可精确跳掉。100+ 主机 × 万行输出的归桶里，预筛
        通常省掉九成以上的整行扫描；命中判据本身（遍历顺序、长短优先）一字不改。
        """
        active = tokens if tokens is not None else self._host_tokens()
        if tokens is None or len(line) < 4:
            # 单行调用 / 超短行：建索引的开销回不了本，按原路逐个比。
            for token, host_id in active:
                if token in line:
                    return host_id
            return _LOG_GLOBAL
        bigrams = {line[i : i + 2] for i in range(len(line) - 1)}
        for token, host_id in active:
            if token[:2] not in bigrams:
                continue
            if token in line:
                return host_id
        return _LOG_GLOBAL

    def _log_filter_key(self) -> str:
        """当前主机过滤器选中的 host_id（空串 = 全部）。"""
        if not hasattr(self, "log_host_combo"):
            return ""
        data = self.log_host_combo.currentData()
        return str(data or "")

    def _focus_log_on_host(self, host_id: str) -> bool:
        """把日志页的主机过滤器切到 ``host_id``（找不到该桶时保持不动）。

        给『任务执行』页右侧事件流用：点一条命令就能看到"这台机器上前后还发生了什么"。
        主机此时还没出现在过滤器里时返回 ``False`` —— 不硬塞一个空选项，
        免得用户切过去看到的是"没有日志"。
        """
        combo = getattr(self, "log_host_combo", None)
        if combo is None or not host_id:
            return False
        index = combo.findData(host_id)
        if index < 0:
            return False
        if combo.currentIndex() == index:
            return True
        combo.setCurrentIndex(index)  # 已连 currentIndexChanged → _render_log_view
        return True

    def _update_log_count(self) -> None:
        if not hasattr(self, "log_count_label"):
            return
        key = self._log_filter_key()
        source = [(key, self._log_buckets.get(key, ()))] if key else list(self._log_buckets.items())
        total = sum(len(items) for _bucket, items in source)
        tokens = self._log_query_tokens()
        if tokens:
            hits = getattr(self, "_log_hits", [])
            cursor = getattr(self, "_log_hit_index", -1)
            position = (
                f"第 {cursor + 1}/{len(hits)} 处 · " if hits and 0 <= cursor < len(hits) else ""
            )
            self.log_count_label.setText(
                f"{position}命中 {len(hits)} 处 / 共 {total} 行 · "
                f"{len(self._log_buckets)} 个分组（原文全保留，用「上一处/下一处」跳转）"
            )
            return
        self.log_count_label.setText(f"共 {total} 行 · {len(self._log_buckets)} 个分组")

    def _log_kind(self) -> str:
        """「内容」过滤器当前值（``""`` = 全部，``"command"`` = 只看命令与输出）。"""
        combo = getattr(self, "log_kind_combo", None)
        return str(combo.currentData() or "") if combo is not None else ""

    def _log_query_tokens(self) -> list[str]:
        """日志搜索框里的关键字列表（空格分隔；空串 → 空列表 = 不过滤）。"""
        box = getattr(self, "log_search", None)
        return parse_search_tokens(box.text()) if box is not None else []

    def _on_log_search_changed(self, _text: str) -> None:
        """搜索框变化 → 重建视图（保留原文 + 重建命中索引 + 更新高亮）。

        整表重排是有意的：命中索引要对着**当前全部日志**建立，增量追加无法把
        **已经滚过去**的行补进索引。日志量在万行级时这一次重排仍是毫秒级。
        """
        self._render_log_view()

    def _render_log_view(self) -> None:
        """按当前过滤器（主机 / 内容 / **关键字**）重建日志视图。

        三层过滤的语义：

        * 主机 / IP：只看某台机器；
        * 内容：只看"命令与输出"；
        * 关键字：**不再滤行**（现场反馈：只剩命中行看不到上下文）—— 模糊匹配
          （字符按序出现即命中，多关键字取 AND）只用于**建命中索引**与高亮
          （:class:`~gui.widgets.LogHighlighter`），跳转靠「上一处/下一处」。
        """
        if not hasattr(self, "log_view"):
            return
        key = self._log_filter_key()
        only_commands = self._log_kind() == "command"
        tokens = self._log_query_tokens()
        lines: list[str] = []
        # 视图里的分组标题按"本次真正渲染出来的桶"记，不能沿用"历史上出现过"，
        # 否则「只看命令与输出」滤掉整桶内容时会出现"有标题没内容"的空分组。
        self._log_view_buckets = set()
        self._log_hits = []
        self._log_hit_index = -1
        source = [(key, self._log_buckets.get(key, ()))] if key else list(self._log_buckets.items())
        for bucket, items in source:
            if not items:
                continue
            body = [
                (stamp, line)
                for stamp, line in items
                if not only_commands or self._is_command_log_line(line)
            ]
            if not body:
                continue
            if not key:
                self._log_view_buckets.add(bucket)
                lines.append(f"──── {self._bucket_label(bucket)} ────")
            for stamp, line in body:
                if tokens and log_line_matches(line, tokens):
                    self._log_hits.append(len(lines))
                # 空时间戳**不加前缀**：历史 Job 里第一个事件头行之前的行无时间可
                # 继承（载入时的延续口径见 ``_load_history_job``），无条件拼
                # f"[{stamp}]" 会让这些行顶着一个空的 "[] "（导出口径同此）。
                lines.append(f"[{stamp}] {line}" if stamp else line)
        # 全量重建视图：``setPlainText`` 会把光标挪到文首并发 ``cursorPositionChanged``，
        # 那一下不是用户在选行 —— 挡掉详情面板的这次改写（它要么被下面
        # ``_scroll_log_to_hit`` 的结果覆盖，要么本来就是多余的）。
        self._log_view_programmatic = True
        try:
            self.log_view.setPlainText("\n".join(lines))
        finally:
            self._log_view_programmatic = False
        self._apply_log_highlight(tokens)
        if tokens and self._log_hits:
            # 有命中：跳到第一处（而不是滚到底）—— 用户搜完要看的是命中处，
            # 不是日志末尾。
            self._log_hit_index = 0
            self._scroll_log_to_hit(self._log_hits[0])
        elif lines:
            self.log_view.verticalScrollBar().setValue(self.log_view.verticalScrollBar().maximum())
        # 视图已与权威存储对齐：隐藏期间攒下的"待补渲染"到此结清。
        self._log_view_stale = False
        self._update_log_count()

    def _apply_log_highlight(self, tokens: list[str]) -> None:
        """把关键字交给高亮器（未建视图 / 未装高亮器时静默跳过）。"""
        highlighter = getattr(self, "_log_highlighter", None)
        if highlighter is not None:
            highlighter.set_tokens(tokens)

    def _is_command_log_line(self, line: str) -> bool:
        """这行是不是"某台机器上的命令或它的过程输出"。

        判据是**写日志时打的标记**（`` · $ 命令`` 与两格缩进的输出行），不是正则猜文本 ——
        猜会把恰好含 ``$`` 的普通日志也捞进来。
        """
        body = self._log_body(line)
        return " · $ " in body or body.startswith("  ") or body.startswith(_LOG_COMMAND_RULE)

    def _on_log_source_changed(self) -> None:
        job_id = str(self.log_source_combo.currentData() or "")
        if not job_id:
            # 切回「本次运行 · 实时」：把数据面接回实时存储。
            # 旧实现在这里什么都不做 —— 看完历史再切回来，屏幕上仍是历史内容
            # （实时那份已被 ``_load_history_job`` 整体覆盖，且再也不会回来）。
            self._log_history_job = None
            self._log_buckets = self._live_log_buckets
            self._log_filter_keys = None
            self._log_view_buckets.clear()
            self._refresh_log_host_filter()
            self._render_log_view()
            return
        self._log_history_job = job_id
        self._load_history_job(job_id)
        self._refresh_log_host_filter()
        self._render_log_view()

    def _load_history_job(self, job_id: str) -> None:
        """把一个历史 Job 的日志读进分桶（``job.log`` + 每台主机的 ``host.log``）。

        每个文件只读末 :data:`_LOG_TAIL_LINES` 行：现场日志动辄几十万行，
        整文件读进内存会让界面卡死 —— 而用户要看的几乎总是"最后发生了什么"。
        """
        if self._ctx is None:
            self._warn("尚未加载配置：无法读取历史 Job 日志")
            return
        from firmware_manager.paths import STAGE_LOG_NAMES

        layout = self._ctx.layout
        job_dir = layout.job_dir(job_id)
        if not job_dir.is_dir():
            self._warn(f"Job 日志目录不存在：{job_dir}")
            return

        buckets: dict[str, deque[tuple[str, str]]] = {}
        hosts: dict[str, str] = dict(self._host_labels)

        # 时间戳口径：文件里只有"事件头行"自带 ISO 时间戳，续行（命令输出）没有 ——
        # 逐文件把最近一个头行的时间**延续**给其后无戳行，让每一行都像实时视图
        # 那样带时间（换算与剥原戳见 :func:`_history_line_stamp`）。
        # 窗口内第一个头行之前的行无时间可继承，保持空前缀（渲染时不加 ``[]``）。
        job_log = layout.job_log(job_id)
        if job_log.is_file():
            last = ""
            for line in _tail_lines(job_log):
                stamp, body = _history_line_stamp(line)
                if stamp:
                    last = stamp
                # 历史日志从磁盘读入、不走 :meth:`_log`，脱敏必须在进桶入口补上同一口径。
                buckets.setdefault(_LOG_GLOBAL, _new_log_bucket()).append(
                    (last, _mask_vendor_names(body, self._log_vendor_mask))
                )

        for host_dir in sorted(item for item in job_dir.iterdir() if item.is_dir()):
            host_id = host_dir.name
            hosts.setdefault(host_id, host_id)
            for name in ("host.log", *STAGE_LOG_NAMES):
                candidates = (
                    [host_dir / name] if name == "host.log" else sorted(host_dir.rglob(name))
                )
                for path in candidates:
                    if not path.is_file():
                        continue
                    last = ""
                    for line in _tail_lines(path):
                        stamp, body = _history_line_stamp(line)
                        if stamp:
                            last = stamp
                        buckets.setdefault(host_id, _new_log_bucket()).append(
                            (
                                last,
                                _mask_vendor_names(f"[{path.name}] {body}", self._log_vendor_mask),
                            )
                        )

        self._log_buckets = buckets
        # 注意：**只换"当前视图的数据面"**，``_live_log_buckets`` 原封不动 ——
        # 本次运行的日志是独立一份，切回实时时接回来（见 ``_on_log_source_changed``）。
        self._log_view_buckets.clear()
        self._host_labels = hosts
        self._log_filter_keys = None  # 强制重建过滤器
        # 历史 Job 没有实时信号，但**库里有完整事件流**（含每个 Task 的命令与输出）。
        # 不读它，用户切到历史 Job 就只能看到"某台设备最终失败"这一行结论 ——
        # 而他要的恰恰是"当时那条命令回了什么"。库里读不到就保持实时事件流不变。
        self._load_history_events(job_id, hosts)
        self._log(f"已载入历史 Job 日志：{job_id}（{sum(len(v) for v in buckets.values())} 行）")
        # 这里**不能**走 ``_wizard_log``：那个出口的契约是"结果必可见"，会把刚切过去
        # 的历史视图又拽回实时（见 ``_reveal_log_result``）。切页成功的回执给状态栏。
        self._set_status(f"日志页已切到历史 Job {job_id}（目录：{job_dir}）")

    def _load_history_events(self, job_id: str, hosts: dict[str, str]) -> None:
        """历史 Job 的事件流读回内存 —— 实现见 :func:`gui.presentation._load_history_events`。"""
        _load_history_events(self, job_id, hosts)

    def _clear_log(self) -> None:
        self._live_log_buckets.clear()
        if self._log_buckets is not self._live_log_buckets:
            # 正在看历史 Job：清空的是"屏幕上这一份副本"，实时存储也已一并清。
            self._log_buckets.clear()
        self._log_view_buckets.clear()
        self._log_filter_keys = None
        self._log_hits = []
        self._log_hit_index = -1
        # 命令回显索引随日志存储走：不清会让映射里留着指向已清空记录的键，
        # 长会话多轮 Job 后是只增不减的 dict（键值本身小，但数量随命令数线性涨）。
        self._log_command_lines = {}
        if hasattr(self, "log_view"):
            self.log_view.clear()
        if hasattr(self, "log_host_combo"):
            self.log_host_combo.blockSignals(True)
            self.log_host_combo.clear()
            self.log_host_combo.addItem("全部主机 / 设备", "")
            self.log_host_combo.blockSignals(False)
        self._update_log_count()

    def _export_log_view(self) -> None:
        """把当前视图导出成文本（现场取证：把日志贴给厂商或存档）。"""
        target, _ = QFileDialog.getSaveFileName(
            self, "导出日志", "firmwaremanager-日志.txt", "文本 (*.txt);;日志 (*.log)"
        )
        if not target:
            return
        try:
            Path(target).write_text(self._build_log_export_text(), encoding="utf-8", newline="")
        except OSError as exc:
            self._warn(f"导出失败：{exc}")
            return
        self._set_status(f"日志已导出：{target}")

    def _on_export_raw(self) -> None:
        """把本次扫描各厂商工具的**原始输出**存成一个 txt。

        为什么要有这个按钮：设备表里每一列都是解析后的二手信息。出现"BDF 不对 /
        型号不对 / 当前版本不对"时，光看界面无法判断是厂商工具打的格式不一样，
        还是解析写错了 —— 而使用者（现场运维）不该被要求去目标机上敲 storcli。
        一键导出后把文件发给维护方即可定位。
        """
        if not self._scan_raw_logs:
            self._warn(
                "还没有可导出的原始输出：请先执行一次扫描，且目标机上至少有一个厂商工具成功返回。"
            )
            return
        from datetime import datetime

        stamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target, _ = QFileDialog.getSaveFileName(
            self, "导出扫描原始输出", f"扫描原始输出-{stamp}.txt", "文本 (*.txt)"
        )
        if not target:
            return
        chunks = [
            "# FirmwareManager —— 扫描原始输出（排障用）",
            f"# 导出时间：{datetime.now().isoformat(timespec='seconds')}",
            "# 下面是厂商工具（storcli64 / ps3cli…）在目标机上的原始打印。",
            "# 界面上某一列显示得不对时，把这个文件发给维护方即可定位。",
            "",
        ]
        for item in self._scan_raw_logs:
            chunks.append(f"===== 主机 {item.get('host_id', '')} · {item.get('adapter', '')} =====")
            chunks.append(str(item.get("text", "")).rstrip())
            chunks.append("")
        try:
            Path(target).write_text("\n".join(chunks), encoding="utf-8", newline="")
        except OSError as exc:
            self._warn(f"导出失败：{exc}")
            return
        self._log(f"已导出 {len(self._scan_raw_logs)} 段扫描原始输出：{target}")
        self._set_status(f"原始输出已导出：{target}")

    def _show_retention_info(self) -> None:
        """把"Job / 日志会不会留存、后期去哪看"一次说清。"""
        from firmware_manager.constants import DEFAULT_RETENTION_DAYS, DEFAULT_RETENTION_JOBS

        root = self._ctx.layout.root if self._ctx is not None else Path(".")
        keep_jobs = DEFAULT_RETENTION_JOBS
        keep_days = DEFAULT_RETENTION_DAYS
        if self._ctx is not None:
            keep_jobs = getattr(self._ctx.settings.retention, "keep_jobs", keep_jobs)
            keep_days = getattr(self._ctx.settings.retention, "keep_days", keep_days)

        QMessageBox.information(
            self,
            "Job 与日志的留存",
            "**都会留存**，落在这四个位置（工作区根 = 配置同级的 workspace）：\n\n"
            f"· logs/<JOB_ID>/job.log —— 本次执行的全程日志（含计划副本 plan.yaml）\n"
            f"· logs/<JOB_ID>/<主机ID>/host.log 与 <设备ID>/{'{'}discovery,preflight,backup,upload,pre_flash,upgrade,verify{'}'}.log\n"
            f"· reports/<JOB_ID>/ —— summary.json / summary.csv / summary.html\n"
            f"· backup/<JOB_ID>/ —— 升级前采集的固件转储与配置快照\n"
            f"· 结构化状态（每个 Task 的最终态、错误码）在 SQLite：firmware_manager.db\n\n"
            f"当前工作区：{root}\n"
            f"保留策略：最近 {keep_jobs} 个 Job 或 {keep_days} 天（settings.retention 可调）。\n"
            "**存在未闭环 Task 的 Job 一律豁免清理**（未闭环 Job 依赖它的产物）。\n"
            "清理命令：fwmanager cleanup --dry-run 先看将删哪些，再去掉 --dry-run 执行。\n\n"
            "回看方式：本页「查看」下拉选历史 Job；「打开 Job 目录」直接进文件管理器。",
        )

    def _new_table(self, headers: tuple[str, ...], *, sortable: bool = True) -> QTableWidget:
        """统一表格外观（样式来自全局主题，这里只定行为）。

        ``setWordWrap(False)`` + 固定行高：日志/路径列很长时自动换行会把行高撑成
        三行，一屏只能看五条记录 —— 内容看不全时用户应该拖列宽或看 tooltip，
        而不是让表格变成一段散文。

        ``sortable`` 默认开：点表头排序是表格的基本预期。但**带单元格控件的表**
        （设备页的动作下拉、第 2 步的版本下拉）必须关掉 —— Qt 排序时只搬 item、
        **不搬 ``setCellWidget`` 的控件**，排完序下拉框会留在原来的行号上，
        出现"这一行显示 broadcom、下拉却是别的卡的动作"这种静默错位。
        """
        table = QTableWidget(0, len(headers))
        table.setHorizontalHeaderLabels(list(headers))
        table.setEditTriggers(QTableWidget.EditTrigger.NoEditTriggers)
        table.setSelectionBehavior(QTableWidget.SelectionBehavior.SelectRows)
        table.setAlternatingRowColors(True)
        table.setWordWrap(False)
        table.verticalHeader().setDefaultSectionSize(26)
        table.verticalHeader().setVisible(False)
        table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Interactive)
        table.horizontalHeader().setStretchLastSection(True)
        table.horizontalHeader().setHighlightSections(False)
        table.horizontalHeader().setSortIndicatorShown(sortable)
        table.setSortingEnabled(sortable)
        self._install_table_menu(table)
        return table

    def _install_table_menu(self, table: QTableWidget) -> None:
        """右键菜单：复制单元格 / 整行 / 全部。

        "把这一行贴给厂商看"是现场最高频的诉求之一，而表格默认连复制都没有 ——
        用户只能手抄 BDF 和版本号，抄错一位就白折腾一轮。
        """
        table.setContextMenuPolicy(Qt.ContextMenuPolicy.CustomContextMenu)
        table.customContextMenuRequested.connect(lambda pos, t=table: self._show_table_menu(t, pos))

    def _show_table_menu(self, table: QTableWidget, pos) -> None:
        menu = QMenu(table)
        cell = table.itemAt(pos)
        row = table.rowAt(pos.y())
        if cell is not None:
            menu.addAction("复制单元格", lambda: self._copy_text(cell.text(), what="单元格"))
        if row >= 0:
            menu.addAction(
                "复制整行", lambda: self._copy_text(self._table_row_text(table, row), what="整行")
            )
        selected = table.selectionModel().selectedRows() if table.selectionModel() else []
        if selected:
            menu.addAction(
                "复制选中行",
                lambda: self._copy_text(self._table_rows_text(table, selected), what="选中行"),
            )
        menu.addSeparator()
        menu.addAction(
            "复制全部（含表头）",
            lambda: self._copy_text(self._table_all_text(table), what="整张表"),
        )
        menu.exec(table.viewport().mapToGlobal(pos))

    @staticmethod
    def _table_row_text(table: QTableWidget, row: int) -> str:
        parts: list[str] = []
        for column in range(table.columnCount()):
            widget = table.cellWidget(row, column)
            if widget is not None:
                getter = getattr(widget, "currentText", None) or getattr(widget, "text", None)
                if callable(getter):
                    parts.append(str(getter()))
                    continue
            item = table.item(row, column)
            parts.append(item.text() if item is not None else "")
        return "\t".join(parts)

    @classmethod
    def _table_rows_text(cls, table: QTableWidget, rows) -> str:
        return "\n".join(cls._table_row_text(table, index.row()) for index in rows)

    @classmethod
    def _table_all_text(cls, table: QTableWidget) -> str:
        header = "\t".join(
            table.horizontalHeaderItem(c).text() if table.horizontalHeaderItem(c) else ""
            for c in range(table.columnCount())
        )
        body = "\n".join(cls._table_row_text(table, row) for row in range(table.rowCount()))
        return f"{header}\n{body}" if body else header

    def _copy_text(self, text: str, *, what: str = "内容") -> None:
        """复制到剪贴板并在状态栏回执 —— 没回执的话用户会怀疑"到底复制上没有"。"""
        if not text:
            self._set_status(f"没有可复制的{what}")
            return
        QApplication.clipboard().setText(text)
        self._set_status(f"已复制{what}（{len(text)} 个字符）")

    # ================================================================== #
    # 文件选择
    # ================================================================== #
    def _pick_settings(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择 settings.yaml", "", "YAML (*.yaml *.yml)")
        if path:
            self.settings_edit.setText(path)
            self._on_paths_edited()
            self._log(f"配置文件已改为：{path}")

    def _pick_inventory(self) -> None:
        path, _ = QFileDialog.getOpenFileName(self, "选择主机清单", "", "YAML (*.yaml *.yml)")
        if path:
            self.inventory_edit.setText(path)
            self._on_paths_edited()
            self._log(f"主机清单已改为：{path}")

    def _pick_firmware(self) -> None:
        path = QFileDialog.getExistingDirectory(self, "选择固件仓库根目录（含 MANIFESTS.sha256）")
        if path:
            self.firmware_edit.setText(path)
            self._on_paths_edited()
            self._log(f"固件仓库已改为：{path}")

    # ================================================================== #
    # 上下文装配
    # ================================================================== #
    def _workspace_root(self, settings_path: Path) -> Path:
        """工作区根：``--workspace`` 优先，否则走单点默认规则（与配置目录平级）。

        ``config/`` 里只放随工具分发的配置模板，运行期数据一律不进它 —— 交付目录里
        ``config/`` 是整个 ``_app/`` 的一部分（隐藏），工作区放进去客户既看不到，
        整理"随包配置"时还会被连带删掉（回滚固件不可再生）。
        """
        if self._workspace_arg is not None:
            return self._workspace_arg
        from firmware_manager.paths import default_workspace_root

        return default_workspace_root(settings_path)

    def _require_ctx(self, *, quiet: bool = False):
        """构建（并**真正**缓存）AppContext —— 与 CLI 共用同一个装配入口（§6）。

        缓存键是 (settings 路径, workspace)：两者都没变就复用**同一个** AppContext。
        旧实现每次都 build_context 并覆盖 self._ctx，两个后果都真出过事：

        * 旧 AppContext 从不 dispose（它当时也没有 close）—— 每点一次相关操作就漏一个
          SQLAlchemy engine + 连接池 + SQLite 文件句柄；
        * _wizard_capacity 内部又调一次 → 局部 ctx 与 self._ctx 不是同一个 →
          _firmware_repo 挂到另一个对象 → 升级 Job 整表 NO_MATCH（见下面 _wizard_flash
          里那段“孤儿 ctx”事故注释）。

        改了 settings.yaml 的调用方（_wizard_settings）必须显式 _drop_ctx，
        否则缓存会一直喂旧配置给预检/并发/超时。

        ``quiet=True``：装配失败**不弹框**，只返回 ``None``。供启动期 Dashboard
        这类“读不到就显示空、不该拿配置问题拦住界面”的只读路径使用。
        """
        from firmware_manager.cli.context import build_context

        settings_path = as_path(self.settings_edit.text())
        if settings_path is None:
            if not quiet:
                self._warn("请先选择配置文件 settings.yaml")
            return None
        if not settings_path.is_file():
            if not quiet:
                self._warn(f"配置文件不存在：{settings_path}")
            return None
        workspace = self._workspace_root(settings_path)
        key = (str(settings_path), str(workspace))
        if self._ctx is not None and self._ctx_key == key:
            return self._ctx
        # 配置换了：先关掉旧上下文（幂等），不关就是漏句柄。
        self._drop_ctx()
        try:
            ctx = build_context(settings_path, workspace=workspace)
            ctx.layout.root.mkdir(parents=True, exist_ok=True)
        except Exception as exc:  # noqa: BLE001 - 配置错误要给出可读原因
            if not quiet:
                self._warn(f"配置加载失败：{exc}")
            return None
        self._ctx = ctx
        self._ctx_key = key
        # 拿到工作区就能列出历史 Job 了（日志页"查看"下拉）。
        self._refresh_log_jobs()
        # 配置里的「分发目录」要跟着显示到第 3 步（用户不该为了确认目录去翻 YAML）。
        self._refresh_distribute_label()
        # 『任务执行』页签底部状态行（并行度 / 验证重启）
        self._refresh_execution_settings_strip()
        return ctx

    def _drop_ctx(self) -> None:
        """关掉当前 AppContext 并清空引用（幂等）。

        ctx.close() 释放 engine + 连接池；失败只写日志 —— 关窗口时不该因为
        “关上下文出错”把用户挡在门外。
        """
        ctx, self._ctx, self._ctx_key = self._ctx, None, None
        if ctx is None:
            return
        try:
            ctx.close()
        except Exception as exc:  # noqa: BLE001 - 关上下文失败不得挡住关窗
            self._log(f"关闭配置上下文时出错（可忽略）：{exc}")

    def _require_inventory(self):
        ctx = self._require_ctx()
        if ctx is None:
            return None
        path = as_path(self.inventory_edit.text())
        if path is None:
            self._warn("请选择主机清单 inventory.yaml")
            return None
        if not path.is_file():
            self._warn(f"主机清单不存在：{path}")
            return None
        self._inventory_path = path
        return ctx

    def _enabled_hosts(self, ctx, *, warn: bool = True) -> list:
        """清单里启用的主机。

        ``warn=False`` 供预检这类"只是数一数"的调用方使用 —— 预检期间弹一个
        "清单内没有启用的主机"会打断用户正在看的报告。
        """
        document = ctx.inventory(self._inventory_path)
        hosts = [host for host in document.hosts if host.enabled]
        # 日志分桶需要"主机 ID → IP"的对照表：日志里出现的是哪个都能归到同一台。
        for host in document.hosts:
            self._host_labels[host.id] = host.address
        if not hosts and warn:
            self._warn("清单内没有启用的主机（检查 enabled 开关）")
        return hosts

    def _filter_devices(self, rows: list[dict]) -> list[dict]:
        """只保留属于**选中产品型号**的设备；**一个型号都没选 = 全部保留**。

        V1.5 的语义变化：以前空选择返回空表（等于"没选就不许扫"），现场却常有人
        只想先看看"这批机器上到底有哪些卡"。所以现在**不指定型号就是全量搜索** ——
        扫描照跑，表里照列，只是生成计划时仍然要点名产品（计划必须有目标版本）。

        扫描展示、生成计划、能力预检三处共用这一份过滤 —— 三处各写一份的话，
        "预检说 12 台、实际刷了 14 台"这种偏差迟早出现，而它比不预检更误导人。
        命中结果会带上 ``product_key`` / ``product_label``，供界面显示与分组。

        **实现委托** :func:`firmware_manager.product_scope.filter_rows_by_products`
        —— CLI 的 ``scan`` / ``plan`` / ``distribute`` 走同一份（CLI 与 GUI 对齐，
        见 ``product_scope`` 模块说明）。
        """
        from firmware_manager.product_scope import filter_rows_by_products

        return filter_rows_by_products(
            rows,
            self._catalog,
            only=tuple(self.products_combo.selected_keys()),
            vendor_mask=self._log_vendor_mask,
        )

    def _hide_unregistered(self, rows: list[dict]) -> list[dict]:
        """设备页专用：按「显示未登记设备」勾选把**未在册**的行先摘掉。

        **为什么需要它**：注释掉 ``products.yaml`` 里某型号，扫描结果里那张卡并不会消失
        —— 发现层看的是硬件（``ibstat`` / ``storcli64`` / ``lspci`` class），不读配置表。
        于是设备页长期留着几行"目标版本永远是 —"的条目，看着像待办却什么都做不了。
        默认把它们藏起来，界面上只剩"这张表管得着的卡"；要看就勾左上角那一下。

        **只作用于出表这一层**（安全边界）：生成计划、批量能力预检、补铺工具判定各自走
        :meth:`_filter_devices` / :attr:`_last_scan_rows`，**不看这个勾选** ——
        隐藏是显示偏好，不该改变"要不要刷它、要不要给它铺工具"的任何结论。
        「主机」页的「设备数 / 识别到的设备类型」同样按真实发现统计，也不受这里影响。

        被藏起来的行留在 :attr:`_hidden_unregistered_rows`，供空表提示与日志说清
        "不是没扫到，是被藏了"—— 静默少一批卡是本项目最忌讳的事。
        """
        box = getattr(self, "devices_show_unregistered", None)
        if box is not None and box.isChecked():
            self._hidden_unregistered_rows = []
            return list(rows)
        from firmware_manager.product_scope import split_unregistered_rows

        registered, unregistered = split_unregistered_rows(rows, self._catalog)
        self._hidden_unregistered_rows = unregistered
        return registered

    def _hidden_unregistered_note(self) -> str:
        """被默认隐藏时的那句补充（没藏东西就返回空串，不占界面）。

        只给一句「N 台未登记」，**不再拆成两种措辞**（用户 2026-10-15 口径：停用的
        产品不得在任何地方出现，包括这句解释）。原先拆两堆是为了"下一步动作不一样"
        （停用改字段、未登记补行），代价是界面上反复出现「已停用」—— 现在两者同后果
        同说法：扫得到、匹配不到固件，勾「显示未登记设备」就能看到。
        """
        count = len(self._hidden_unregistered_rows)
        if not count:
            return ""
        return (
            f"另有 {count} 台设备被默认隐藏 —— {count} 台未登记"
            "（不在本轮可升级的产品范围内）"
            " —— 勾选左上角「显示未登记设备」即可看到它们。"
        )

    def _manifest_of(self, ctx, root, product, version: str, *, component=None):
        """定位"某产品 + 某版本"的 Manifest（按 ``source_path`` 精确比对）。

        不用 Matcher 反查是刻意的：Matcher 是**按硬件身份**匹配的，而这里要的是
        "用户在界面上点名的那一版" —— 两者可能不是同一个（例如仓库里同型号有两版）。
        按路径精确取，才不会出现"界面上选 2.10.0.6、实际刷了另一个版本"。

        **实现委托** :func:`firmware_manager.product_scope.manifest_of_product`
        （CLI 同源）；"索引损坏 → 弹框修复 → 重试一次"那层交互留在本方法里
        （它是展示层职责）。
        """
        from firmware_manager.product_scope import manifest_of_product

        if root is None:
            return None
        repo = ctx.firmware_repo_at(root)
        try:
            manifests = repo.load_all()
        except Exception as exc:  # noqa: BLE001 - 仓库坏了要说清原因
            # 弹框提供「修复仓库索引」：修好了重试一次加载。
            if not self._repair_repo_index_dialog(root, exc):
                return None
            try:
                manifests = repo.load_all()
            except Exception as exc2:  # noqa: BLE001 - 修复后仍失败
                self._warn(f"固件仓库读取失败：{exc2}")
                return None
        return manifest_of_product(
            repo, root, product, version, manifests=manifests, component=component
        )

    # ================================================================== #
    # ① 扫描
    # ================================================================== #
    def _on_scan(self) -> None:
        """① 扫描：选了产品就**只发现这些产品所属的设备类型**，没选就**全类型搜索**。

        两处收窄缺一不可：发现层收窄省掉了无谓的厂商 CLI 调用（部分工具在无对应
        硬件时要等超时）；展示层收窄才让用户看到"我选的这张卡扫到了几台"。
        只做后者会出现"扫了一堆 NIC，界面却说没扫到"的困惑。

        **V1.5：不再强制先选产品**（需求：不选择产品型号时默认全部搜索）。
        以前空选择直接拦住扫描，可现场最常见的第一个动作恰恰是"先看看这批机器上
        有哪些卡"—— 先拦一道等于逼用户先去猜型号。现在不指定就是全量：
        ``device_types=None`` 让 ScanWorker 跑全部类型，展示层也全列
        （见 :meth:`_filter_devices`）。生成计划仍然要点名产品（计划必须有目标版本）。

        **两条早退都要 `_end_oneclick()`**：一键升级是在起扫描**之前**就把两个接力标记
        立起来的（见 :meth:`_wizard_flash`），扫描根本没跑起来时必须收回它们 ——
        否则下一次**手动**点的扫描会莫名其妙地自动接上计划、计划又接上传送。
        """
        ctx = self._require_inventory()
        if ctx is None:
            self._end_oneclick()
            return
        hosts = self._enabled_hosts(ctx)
        if not hosts:
            self._end_oneclick()
            return

        products = self._chosen_products()
        # 收窄参数（设备类型 + Adapter + 点名型号）由 Core 统一推出
        # （``firmware_manager.product_scope.scan_narrowing``）—— CLI 的 ``scan``
        # 走同一份，两边不会出现"界面只扫 RAID、命令行扫全部"这类口径漂移。
        # 没选型号 = 全量：ScanWorker 收到 None 就不做任何收窄。
        #
        # 再收窄到 Adapter 是必须的：**同一类型下有多个厂商实现**（HBA 既有 Broadcom 的
        # storcli64，也有 Linkdata 的 ps3cli）。只按类型收窄时，一台只插
        # Broadcom 卡的机器照样会被探一次 ps3cli —— 日志里那条"失败原因：退出码 1"
        # 就是这么来的，看着像故障，其实是"这台机器上没有别的厂商的工具"。
        from firmware_manager.product_scope import scan_narrowing

        narrowing = scan_narrowing(products)
        device_types = narrowing.device_types or None
        adapter_names = narrowing.adapter_names or None
        # 点名的型号要带进发现层：目标机上还没有厂商工具时，lspci 只能给出
        # ``vendor:device``（没装 pci.ids 的机器连子系统都没有），同一颗芯片的几个
        # 型号在证据上等价 —— 不让点名的那一个说话，就会由表里那条"兜底声明"认领
        # （现场：选 2230-18i，扫描结果写成 2230-16i）。
        preferred_models = narrowing.preferred_models
        if device_types:
            labels = "、".join(sorted({_device_type_label(item.value) for item in device_types}))
            tools = "、".join(sorted({p.tool for p in products if p.tool}))
            scope_text = f"只发现 {labels} 类设备" + (f"（只用 {tools}）" if tools else "")
        else:
            scope_text = "全部设备类型（第 2 步未指定产品型号）"
        # 产品或版本一变，之前的耗时估算就不再成立，必须重算。
        self._estimates.clear()
        # 新一轮扫描 = 新一轮执行的开始：先把『任务执行』页从上一次 Job 的残影里摘出来。
        # **只清页面是不够的** —— 上一轮 Job 的快照轮询还在跑，它每 2 秒就会把旧行灌回来
        # （见 :meth:`_reset_execution_view`）。
        self._reset_execution_view()
        self._log(f"开始扫描 {len(hosts)} 台主机（{scope_text}）…")
        self._set_status("扫描中")
        self._exec_set_step(0)  # 顶部步骤条：① 扫描设备
        worker = ScanWorker(
            ctx=ctx,
            hosts=hosts,
            device_types=device_types,
            adapter_names=adapter_names,
            preferred_models=preferred_models,
            # 把用户当前填的固件仓库带下去：设备的 PCI ID → 型号/类型 要靠它反查，
            # 用别的仓库会把型号显示成另一份固件库里的名字。
            firmware_root=as_path(self.firmware_edit.text()),
        )
        worker.host_progress.connect(self._on_scan_progress)
        worker.progress.connect(self._log)
        worker.failed.connect(self._on_failed)
        self._run_worker(worker, on_finished=self._on_scan_done)

    def _on_scan_progress(self, index: int, total: int, host_id: str) -> None:
        self.progress.setRange(0, total)
        self.progress.setValue(index - 1)
        self.progress_label.setText(f"发现中：{host_id}（{index}/{total}）")

    def _on_scan_done(self, payload: dict | None = None) -> None:
        # 本方法是**扫描线程专属的接力**，由 `_on_thread_finished` 无参调用 ——
        # 结果由 `_remember_worker_payload` 从 `finished_ok` 存下来（见 `_run_worker`）。
        if payload is None:
            payload = self._last_worker_payload or {}
        self.progress.setValue(self.progress.maximum())
        if not payload.get("ok"):
            self._set_status("扫描失败")
            return
        found = payload.get("device_rows", [])
        # 原始行留一份：产品选择一变就要**重算**设备表（见 `_on_products_changed`），
        # 只留过滤后的行会让"改选型号"永远看不到另一批卡 —— 那正是
        # "选了 2230-18i 却看不到它"这类困惑的来源之一。
        self._last_scan_rows = [dict(row) for row in found]
        self._scan_adapter_failures = [
            dict(item) for item in (payload.get("adapter_failures") or [])
        ]
        # 展示层收窄：只留属于所选产品的设备（发现层已按类型收窄过一轮）。
        devices = self._filter_devices(found)
        scoped = {**payload, "device_rows": devices}
        # 留一份原始输出：某一列显示得不对时，界面上的值是解析后的二手信息，
        # 只有它能说清厂商工具到底打了什么（导出后可直接发给厂商或维护方）。
        self._scan_raw_logs = list(payload.get("raw_logs", []))
        self.export_raw_button.setEnabled(bool(self._scan_raw_logs))
        failures = payload.get("failures", [])
        self._scan_failures = list(failures)
        self._fill_table(self.hosts_table, self._host_rows(scoped))
        self._annotate_hosts(failures)
        # 未在册（配置表里没这条产品）的行默认不进设备表 —— 只影响这一张表的显示，
        # 上面给「主机」页的 ``scoped`` 仍是全量，设备数按真实发现统计（见 :meth:`_hide_unregistered`）。
        self._fill_device_table(self._hide_unregistered(devices))
        self._log(
            f"扫描完成：主机 {payload.get('hosts', 0)} 台，"
            f"发现设备 {len(found)} 台（属于所选产品 {len(devices)} 台），"
            f"未认出设备的主机 {len(failures)} 台"
        )
        # 藏了东西必须在日志里留一句：否则"扫到了 8 台、表里只有 6 行"会被当成解析丢了。
        note = self._hidden_unregistered_note()
        if note:
            self._log(f"  ⓘ {note}")
        # 判"没认出"要连 Adapter 级失败一起算：一次发现里可能"认得一部分、另一部分
        # Adapter 全失败"（例如 Linkdata 报错但 Broadcom 成功），此时这台主机**不在**
        # failures 里，可它的一部分卡确实没被认出来。不报这一句，用户看到的就是
        # "扫过了、没变化"，而设备表里的旧条目会把真相盖住。
        for host_payload in payload.get("adapter_failures") or []:
            host_id = str(host_payload.get("host_id") or "")
            self._log(f"  ⚠ {host_id}：本次有 Adapter 未认出设备（设备表可能仍是上次的结果）")
            for detail in host_payload.get("adapter_errors") or []:
                self._log(f"      · {detail}")
        for item in failures:
            ssh_state, outcome = _scan_failure_verdict(item)
            self._log(f"  ⚠ {item['host_id']}：SSH {ssh_state}　{outcome}")
            self._log(f"      {item.get('message', '')}")
            for detail in item.get("adapter_errors", ()):
                self._log(f"      · {detail}")
        # 主机密钥首次记录之类的提醒：信任了一个新密钥必须让人看见
        # （静默 TOFU 与静默自动信任没有区别）。
        for note in payload.get("ssh_warnings", ()):
            self._log(f"  ⓘ {note}")
        if not devices:
            self._log(_NO_DEVICE_HINT)
            if self._chosen_products():
                self._log(
                    f"  另：本次只保留所选产品的设备（{'、'.join(p.label for p in self._chosen_products())}）；"
                    "若这些卡确实存在却显示 0 台，先检查「产品型号」的厂商/型号是否与目标机读到的一致"
                    "（可在「管理产品型号…」里加别名）。"
                )
        # lspci 只读兜底出来的设备：能显示卡名，但没有当前固件版本，不能直接进计划/刷写。
        pci_only_rows = [row for row in devices if row.get("pci_only")]
        if pci_only_rows:
            tools = "、".join(sorted({p.tool for p in self._chosen_products() if p.tool}))
            self._log(
                f"  ⓘ 其中 {len(pci_only_rows)} 台为只读 PCI 发现（lspci）：能显示设备名称，"
                "但读不到当前固件版本，不会被刷写。"
            )
            # 下一步指引**按真实错误码分流**（见 `_readonly_next_step`）：
            # "工具没铺"与"工具在、但认不出设备"的下一步动作完全相反。
            self._log(
                self._readonly_next_step(
                    [row.get("host_id", "") for row in pci_only_rows],
                    tools or "厂商工具",
                )
            )
            self._log("      （「★ 一键升级」会自动补这一步；手动扫描会问一次要不要现在补铺。）")
        self._set_status("扫描完成")
        self._refresh_dashboard()
        self._refresh_estimate_label()
        self._exec_set_step(1)  # ② 匹配版本（扫描完才知道手上有哪些卡）
        # 先记下"这一轮是不是一键升级"：`_maybe_auto_advance` 一进来就会清掉
        # `_auto_flash`，事后再问就分不出来了。
        auto_run = bool(getattr(self, "_auto_flash", False))
        self._maybe_auto_advance()
        if not auto_run:
            # 手动「① 扫描设备」也要有补铺机会 —— 一键升级由 ①′ 自动做（见上）。
            self._offer_tool_priming()

    def _annotate_hosts(self, failures: list[dict]) -> None:
        """把完整失败明细挂到「主机 / 发现结果」两列的 tooltip 上。

        单元格里只放一句话结论（列宽有限，长文本会把整张表挤变形）；
        "到底是哪个 Adapter、报了哪句原文"放到 tooltip 与日志里 ——
        排障要的是原文，看板要的是一眼能读的结论，两者不该共用一格。
        """
        if not failures or self._ctx is None or self._inventory_path is None:
            return
        try:
            hosts = self._ctx.inventory(self._inventory_path).hosts
        except Exception:  # noqa: BLE001 - 只读展示，读不到就别画 tooltip
            return
        by_id = {item["host_id"]: item for item in failures}
        # tooltip 同属客户界面：里面的 ``SugonIBAdapter: …`` 与日志走同一套脱敏口径。
        tips = {
            host.display_name: _mask_vendor_names(
                _scan_failure_tooltip(by_id[host.id]), self._log_vendor_mask
            )
            for host in hosts
            if host.id in by_id
        }
        last = self.hosts_table.columnCount() - 1
        for row in range(self.hosts_table.rowCount()):
            name_item = self.hosts_table.item(row, 0)
            if name_item is None:
                continue
            tip = tips.get(name_item.text())
            if not tip:
                continue
            name_item.setToolTip(tip)
            outcome_item = self.hosts_table.item(row, last)
            if outcome_item is not None:
                outcome_item.setToolTip(tip)

    def _host_rows(self, payload: dict) -> list[tuple[str, ...]]:
        """主机行：设备数与设备类型按本次发现聚合，最近扫描时间取当下。

        **为什么要单列"识别到的设备类型"**：`设备数=2` 只说明"扫到两张卡"，
        但用户真正想知道的是"这台机器上是 RAID 卡还是网卡"——
        V1.0 的 NIC / IB 没有 Adapter（附录 N1），扫到了也只能判 UNSUPPORTED。
        不写清类型，用户会以为是扫描没扫全。

        **为什么"SSH 状态"与"发现结果"要分两列**：见 :func:`_scan_failure_verdict`。
        长文本（"全部 Adapter 发现失败：…"）挂到单元格 tooltip 上，不撑爆列宽。
        """
        from datetime import datetime, timezone

        counts: dict[str, int] = {}
        kinds: dict[str, dict[str, int]] = {}
        for row in payload.get("device_rows", []):
            host_id = row["host_id"]
            counts[host_id] = counts.get(host_id, 0) + 1
            bucket = kinds.setdefault(host_id, {})
            label = _device_type_label(row.get("device_type") or "未知")
            bucket[label] = bucket.get(label, 0) + 1
        stamp = datetime.now(timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M:%S")
        failed = {item["host_id"]: item for item in payload.get("failures", [])}
        rows: list[tuple[str, ...]] = []
        if self._ctx is not None and self._inventory_path is not None:
            document = self._ctx.inventory(self._inventory_path)
            for host in document.hosts:
                item = failed.get(host.id)
                if item is None:
                    ssh_state, outcome = "正常", "正常"
                else:
                    ssh_state, outcome = _scan_failure_verdict(item)
                rows.append(
                    (
                        host.display_name,
                        host.address,
                        "是" if host.enabled else "否",
                        str(counts.get(host.id, 0)),
                        _format_kinds(kinds.get(host.id, {})),
                        stamp,
                        ssh_state,
                        outcome,
                    )
                )
        return rows

    # ================================================================== #
    # ② 生成计划
    # ================================================================== #
    def _on_plan(self) -> None:
        ctx = self._require_inventory()
        if ctx is None:
            return
        if self._require_products() is None:
            return
        if not self._require_component_versions():
            return
        reboot_by_product = self._require_reboot_choices()
        if reboot_by_product is None:
            return
        firmware_root = as_path(self.firmware_edit.text())
        if firmware_root is None:
            self._warn("请选择固件仓库根目录（含 MANIFESTS.sha256）")
            return

        # 生成即落盘到 workspace 默认路径（与「一键升级」一致），不再弹"另存为"
        # 打断流程；需要另存到他处时用旁边的「保存计划文件」。
        save_to = ctx.layout.root / "plan.yaml"
        save_to.parent.mkdir(parents=True, exist_ok=True)

        try:
            document = self._build_plan(ctx, firmware_root, reboot_by_product=reboot_by_product)
        except Exception as exc:  # noqa: BLE001 - 计划阶段任何异常都要可见
            self._warn(f"生成计划失败：{exc}")
            self._log(f"生成计划失败：{exc}")
            return

        from firmware_manager.core.planner.document import dump_plan

        target = dump_plan(document, save_to)
        self._plan_document = document
        self._plan_path = target
        self._set_action_enabled("save_plan", True)
        self._set_action_enabled("upgrade", True)

        summary = document.summary
        # 与重画路径（:meth:`_refresh_device_table`）**同一口径**：设备页只该有一条规则，
        # 不该"刚生成计划时全给看、随手点一下别处就藏起来"。
        self._fill_device_table(self._hide_unregistered(self._plan_rows()))
        self._log(
            f"计划已保存：{target}\n"
            f"  设备总数={summary.devices_total}  匹配={summary.matched}  "
            f"无匹配={summary.no_match}  不支持={summary.unsupported}  "
            f"待刷写={summary.upgrade_planned}"
        )
        note = self._hidden_unregistered_note()
        if note:
            self._log(f"  ⓘ {note}")

        coverage_ok, ratio = self._coverage(ctx, document)
        self._log(
            f"  覆盖率={ratio:.2%}（阈值 {ctx.settings.plan.min_match_ratio:.0%}）"
            f"{'' if coverage_ok else '  ⚠ 低于阈值：请检查仓库是否放错或身份字段缺失'}"
        )
        from firmware_manager.core.switch_guard import switch_warning_line

        if switch_note := switch_warning_line(document, self._manifests()):
            self._log(f"  {switch_note}")
        self._set_status("计划已生成")
        self._exec_set_step(2)  # ③ 制定计划（计划已落盘）
        self._refresh_dashboard()
        self._refresh_estimate_label(ctx)
        # 计划已更新到 _plan_document，刷新『任务执行』页底部「验证重启」（否则要等下次
        # _require_ctx 才跟上，刚生成完看执行页会停在上一轮的重启状态）。
        self._refresh_execution_settings_strip()

    def _adapter_failure_codes(self, host_id: str) -> set[str]:
        """这台主机**最近一次扫描**里 Adapter 层报出的错误码（可能为空集）。

        两份来源都要看：``_scan_adapter_failures``（这台机器认出了一部分设备、
        但还有 Adapter 报错）与 ``_scan_failures``（整台机器一个 Adapter 都没起来，
        只有它带主机级 ``error_code``）。

        **按主机取而不是全局取**：一个 Job 里往往混着"装了工具"与"没装工具"两类机器，
        全局并集会让两边的下一步指引互相污染。
        """
        target = str(host_id or "")
        if not target:
            return set()
        codes: set[str] = set()
        for item in (
            *(getattr(self, "_scan_adapter_failures", None) or ()),
            *(getattr(self, "_scan_failures", None) or ()),
        ):
            if str(item.get("host_id") or "") != target:
                continue
            codes.update(str(code) for code in (item.get("adapter_error_codes") or ()) if code)
            if item.get("error_code"):
                codes.add(str(item["error_code"]))
        return codes

    def _readonly_next_step(self, host_ids, tools: str) -> str:
        """「只有 lspci 只读发现」的下一步指引 —— **按真实错误码分流**（2026-10-11）。

        设备退回 lspci 只读有**两个成因**，下一步动作完全相反：

        * ``TOOL_MISSING`` —— 厂商工具根本不在目标机（不在 ``PATH``、也不在分发目录）
          → 铺工具可解；
        * ``DEVICE_NOT_FOUND`` —— 工具已经在目标机上，但列设备 / 解析失败
          → 铺工具**没用**，要对着原始输出改解析（未真机验证的 Adapter 尤其常见）。

        旧文案只有一句"最常见的原因是目标机上还没有 <工具>"，等于把两因问题写成单因；
        现场照着"去铺工具"做一遍白工之后，反而会以为工具没铺成功。
        """
        from firmware_manager.constants import ErrorCode

        codes: set[str] = set()
        for host_id in host_ids or ():
            codes |= self._adapter_failure_codes(host_id)
        if ErrorCode.TOOL_MISSING.value in codes:
            return (
                f"  原因：目标机上还没有 {tools}（或它不在 PATH、也不在分发目录里）。\n"
                f"  下一步：点「③ 固件及工具传送」把 {tools} 铺到目标机 → "
                "点「① 扫描设备」重扫 → 再重新生成计划。"
            )
        if ErrorCode.DEVICE_NOT_FOUND.value in codes:
            from firmware_manager.adapters.registry import suggested_discovery_command

            # 手跑一遍的命令必须取自 Adapter 的真实 ``cmd_list``，**不能自己拼** ——
            # sxecli/sxe2cli 的有效枚举是 ``show``，shcacli(IB) 无 BDF、枚举走 ``ibstat``；
            # 一律自拼 ``show all`` 会让运维跑一条不存在的命令（2026-10-12 现场）。
            preview = (
                "、".join(
                    f"`{suggested_discovery_command(token)}`"
                    for token in str(tools or "").split("、")
                    if token.strip()
                )
                or f"`{tools}`"
            )
            return (
                f"  原因：{tools} 已经在目标机上，但认不出这台设备（列设备或解析失败）"
                "—— 铺工具解决不了。\n"
                f"  下一步：先在目标机跑 {preview} 看原始输出，"
                "再对照「设备」页导出的「原始输出」；必要时反馈给维护方适配解析。"
            )
        return (
            f"  最常见的原因是目标机上还没有 {tools}：点「③ 固件及工具传送」把 {tools} 铺过去，"
            "再点「① 扫描设备」重扫，然后重新生成计划。"
        )

    def _unplanned_reason(self, action, product, device) -> str:
        """一条计划条目"为什么没排进刷写"的人话解释（只用于向导日志）。

        设备页的「原因」列写的是 §19.3 错误码（``NO_FIRMWARE_MATCH`` 这种），
        现场看不懂；这里补一句"下一步该做什么"。

        **必须查本次扫描的真实错误码**（见 :meth:`_readonly_next_step`）：
        "工具没铺"与"工具在、但认不出设备"的下一步动作完全相反，
        一律说"去铺工具"会让后者白跑一遍（2026-10-11 现场）。
        """
        from firmware_manager.constants import PlanAction

        actual = device.display_label()
        if action is PlanAction.NO_MATCH:
            return (
                f"设备实际是「{actual}」，与所选「{product.label}」的固件对不上。"
                "PCI ID 相同的不同型号（如 9560-8i / 9560-16i）必须按型号区分 —— "
                "请确认第 2 步选的型号就是机上那张卡（型号写法不同可在 products.yaml 里补别名）。"
            )
        if action is PlanAction.UNSUPPORTED:
            from firmware_manager.adapters.registry import PCI_FALLBACK_ADAPTER

            if str(getattr(device, "adapter", "") or "") == PCI_FALLBACK_ADAPTER:
                # 只读发现（lspci 兜底）**不是**"这张卡不支持刷写"，而是"厂商工具没认出它"
                # —— 两者的下一步动作完全相反（一个是换卡，一个是铺工具）。
                # 现场（2026-09-29）就是被旧文案带偏的：选 2230-18i 扫出 3 台
                # "没有可刷写的 Adapter"，看起来像卡不被支持。
                #
                # 2026-10-11 现场再次纠正措辞：用户看到 lspci 里有这张卡就会质疑
                # "物理上联明明没问题，为什么说不能刷"。所以先把物理层说清楚
                # （lspci 枚举到 = 卡在位、PCIe 上联正常），再讲工具侧，
                # 并且**按真实错误码**给出下一步（铺工具 vs 改解析）。
                tool = str(getattr(product, "tool", "") or "厂商工具")
                return (
                    f"设备「{actual}」已被 lspci 枚举到（卡在位、PCIe 上联正常），"
                    f"但 {tool} 没认出它 —— 本次发现因此没有可刷写的 Adapter，"
                    "也读不到当前固件版本。\n"
                    + self._readonly_next_step([getattr(device, "host_id", "")], tool)
                )
            return f"设备「{actual}」没有可刷写的 Adapter（只读发现，永不刷写）"
        if action is PlanAction.BLOCK:
            return f"设备「{actual}」命中的固件不唯一或存在歧义，禁止自动选取"
        return f"设备「{actual}」未排入刷写"

    def _coverage(self, ctx, document) -> tuple[bool, float]:
        from firmware_manager.core.planner.planner import UpgradePlanner

        planner = UpgradePlanner(
            settings=ctx.settings, firmware_repo_hash=document.firmware_repo_hash
        )
        return planner.coverage_ok(document)

    def _manifests(self) -> list:
        """读取固件仓库的全部 Manifest（失败返回空表并由调用方记日志）。

        空表只会让"型号/版本"这类展示信息缺失；**重启与否不依赖它** ——
        执行期的重启口径是操作员在第 2 步的选择（计划条目 ``reboot_after_upgrade``）。
        失败原因仍必须可见（由 :meth:`_manifests_or_warn` 记日志）。
        """
        return self._manifests_or_warn()

    def _manifests_or_warn(self) -> list:
        root = as_path(self.firmware_edit.text())
        if self._ctx is None or root is None:
            return []
        try:
            return list(self._ctx.firmware_repo_at(root).load_all())
        except Exception as exc:  # noqa: BLE001 - 降级必须留痕
            self._log(
                f"⚠ 固件仓库读取失败（{exc}）：本次执行将视为「无需重启」，"
                "需重启激活的设备可能不会被重启，建议先修复仓库路径"
            )
            return []

    # ================================================================== #
    # ④ 执行升级
    # ================================================================== #
    def _on_upgrade(self) -> None:
        if self._plan_document is None or self._plan_path is None:
            self._warn("请先生成计划（计划文件是执行的唯一依据，§11.3）")
            return
        ctx = self._require_inventory()
        if ctx is None:
            return

        # 能力预检放在二次确认**之前**：先让用户看到"并发上限几台、这批要不要分批"，
        # 再让他决定刷不刷。反过来（先问刷不刷、再报资源不够）会让人白点一次。
        report = self._wizard_capacity(silent=True)
        if report is not None and report.failures:
            detail = "\n".join(f"· {item.name}：{item.message}" for item in report.failures)
            answer = QMessageBox.warning(
                self,
                "批量能力预检未通过",
                "以下硬性问题会让执行中途失败（已刷过的设备无法自动回退）：\n\n"
                f"{detail}\n\n"
                "建议先处理这些问题。仍要继续执行吗？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                self._set_status("已按预检结论中止")
                return
        elif report is not None:
            # 预检通过也要把"一次能刷几台"写进日志 —— 它是操作员排变更窗口的依据。
            self._log(f"  预检建议：{report.batch_line}")

        # 【关键】`_wizard_capacity` 内部又调了一次 `_require_inventory()` → `_require_ctx()`，
        # 而 `_require_ctx` 每次 `build_context` 都**重建一个全新 AppContext** 并赋给 `self._ctx`。
        # 于是上面捕获的局部 `ctx` 沦为"孤儿对象"：下面 `_manifests_or_warn()` 把 firmware_repo
        # 惰性挂到的是 `self._ctx`（新对象），worker 却仍拿旧的 `ctx`（其 `_firmware_repo` 恒为
        # None）。JobOrchestrator._run_one 读 `self._ctx._firmware_repo` → TaskRunner 取到空
        # Manifest 列表 → 每台设备都判 NO_MATCH。这里把 `ctx` 同步回最新对象，令"挂仓库的
        # ctx"与"进 worker 的 ctx"是同一个。（详见 Bug：升级 Job 页整表 NO_MATCH。）
        ctx = self._ctx

        summary = self._plan_document.summary
        # 高风险统计并入这一次性确认：执行中不再逐台弹窗征询（§16.2/§17.3 已改为
        # "执行前一次放行整批"），这里不说清有多少台，用户就等于盲签。
        from firmware_manager.constants import PlanAction, RiskLevel

        high_risk = sum(
            1
            for entry in self._plan_document.plans
            if entry.action is PlanAction.UPGRADE and entry.risk_level is RiskLevel.HIGH
        )
        risk_note = (
            f"其中 {high_risk} 台为高风险设备（需重启 / 启动盘等），已在本次确认中一并放行。\n\n"
            if high_risk
            else ""
        )
        # 用户口径（2026-10-14）：**是 = 真实执行，否 = dry-run 演练**。
        # 默认按钮必须显式给「否（演练）」：QMessageBox 不指定 defaultButton 时会
        # 自己挑一个，语义翻转后一旦挑中「是」就是"回车即真实刷写"。
        choice = QMessageBox.question(
            self,
            "执行方式",
            f"计划内 {summary.upgrade_planned} 台设备将被刷写。\n\n"
            "选择「是」= 真实执行（会实际刷写设备）\n"
            "选择「否」= dry-run 演练（只读，不刷写）",
            QMessageBox.StandardButton.Yes
            | QMessageBox.StandardButton.No
            | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.No,
        )
        if choice == QMessageBox.StandardButton.Cancel:
            return
        is_dry = choice == QMessageBox.StandardButton.No

        if not is_dry:
            from gui.switch_confirm import confirm_real_flash

            manifests = self._manifests()
            if not confirm_real_flash(self, self._plan_document, summary, risk_note, manifests):
                return

        hosts = self._enabled_hosts(ctx)
        plan_host_ids = {entry.host_id for entry in self._plan_document.plans}
        hosts = [host for host in hosts if host.id in plan_host_ids]
        if not hosts:
            self._warn("计划内的主机均未启用或不存在（检查清单 enabled）")
            return

        devices = list(ctx.repo.all_devices())
        # 执行开始前重建「device_id → 厂商 型号」对照表：Job 页的设备列展示
        # 人看得懂的名字，而不是 bdf-… 长身份串（与设备页同一口径）。命中产品且该产品
        # 配了 display_vendor 时按产品口径洗厂商，避免客户界面从硬件自报厂商漏出真名。
        from firmware_manager.product_scope import product_aware_label

        job_products = self._execution_catalog_products()
        self._job_device_labels = {
            device.device_id: _mask_display_label(
                product_aware_label(
                    self._matched_product_for_device(device, job_products),
                    row_vendor=device.vendor,
                    row_model=device.model,
                ),
                self._log_vendor_mask,
            )
            for device in devices
            if getattr(device, "device_id", "") and (device.vendor or device.model)
        }

        # 计时与日志分桶都从这里开始：进度条要显示"已用 / 预计剩余"，
        # 日志页要能按主机看这次执行到底发生了什么事。
        import time as _time

        self._run_started_at = _time.monotonic()
        # 执行日志属于「本次运行」：先把日志页接回实时 —— 若用户正停在历史 Job 上，
        # 实时行只进实时存储、不会出现在眼前的视图里（看起来像"执行没有日志"）。
        if self._log_history_job is not None or self._log_buckets is not self._live_log_buckets:
            self._show_live_log()
        self._live_log_buckets.clear()
        self._log_view_buckets.clear()
        # 进度标签口径属于**本次执行**：不清掉的话，上一轮的"待收口主机数"
        # 会被计时器继续用来算剩余时间（起步就显示一个凭空的十几分钟）。
        # 倒计时锚点同一生命周期：不重置的话，上一轮末尾的"还剩 0 秒"会被
        # 新一轮第一次心跳拿去接着显示。
        self._progress_state = None
        self._progress_counts = (0, 0)
        self._eta_anchor_value = None
        self._eta_anchor_at = None
        # 三份可视化累加器（逐设备行 / 事件流 / 命令回显）同一生命周期，一起清；
        # 清完把右侧事件流切回「状态概览」——首批命令到达时会自动翻到「命令与输出」。
        # **必须先停掉遗留的快照轮询**：上一轮 Job 的 ``progress.json`` 还在磁盘上，
        # 定时器不停的话它每 ``refresh_interval`` 毫秒就会把『任务执行』页重新灌成
        # 上一次的列表（见 :meth:`_stop_snapshot_polling`）。
        self._stop_snapshot_polling()
        self._clear_exec_observability()
        self._show_execution_events()
        self.jobs_table.setRowCount(0)
        self._refresh_execution_view({})
        self._exec_set_step(3)  # ④ 执行升级（正在跑；后续由 Job 结束推进到⑤）
        self._log(f"开始{'演练' if is_dry else '执行'}升级，job 装配中 …")
        self._set_status("执行中")

        from firmware_manager.cli.builders import operator_name

        # 执行期的"是否重启"取**计划里已锁定的值**（生成计划时由第 2 步写入），
        # 保证"计划说什么就执行什么"。计划条目已由 ``_build_plan`` 逐条盖章，
        # 这里只是给 Job 记录留一个汇总值；无计划时回落到当前第 2 步的选择。
        # 是否重启**逐产品**决定（计划条目上已盖章，可能在同一个 Job 里混选），
        # 故这里不再从第 2 步现读一个全局值 —— 执行路径只看每条计划条目上的
        # ``reboot_after_upgrade``（见 ``build_tasks_from_plan``）。
        # **执行期不再从仓库的 Manifest 取 ``reboot_required``**：那条路会让
        # 「选不重启」在固件声明需重启时被静默推翻。

        worker = JobRunWorker(
            ctx=ctx,
            document=self._plan_document,
            hosts=hosts,
            devices=devices,
            operator=operator_name(),
            name=f"gui-upgrade-{as_path(self._plan_path).stem}",
            plan_file=str(self._plan_path),
            dry_run=is_dry,
            keep_going=ctx.settings.execution.keep_going,
            # 是否重启**逐产品**决定（可能在同一个 Job 里混选），Job 上这个布尔值只是
            # 审计汇总：任一条目要重启就算 True。真正驱动执行的是每条计划条目上的
            # ``reboot_after_upgrade``（见 ``build_tasks_from_plan``）。
            host_reboot_after=any(
                getattr(entry, "reboot_after_upgrade", False) for entry in self._plan_document.plans
            ),
        )
        worker.progress.connect(self._log)
        worker.failed.connect(self._on_failed)
        worker.roster.connect(self._on_exec_roster)
        worker.task_progress.connect(self._on_task_progress)
        worker.live_event.connect(self._on_live_event)
        worker.task_done.connect(self._on_task_done)
        worker.finished_ok.connect(self._on_upgrade_done)
        self._run_worker(worker)
        # 计时器随执行一起起来：`_run_started_at` 已有值，但没有任何东西**周期性**
        # 去刷新"已用 / 预计剩余" —— 只在状态变化时刷的话，一台设备刷写几分钟里
        # 秒数是不动的；而如果连一次状态变化都没赶上（卡在某个长步骤），
        # 进度文案会一直停在起点的 "0 秒"，看起来就像计时坏了。
        self._start_elapsed_timer()

    # ------------------------------------------------------------------ #
    # 实时计时 / 实时事件（执行期间的可视化两条链路）
    # ------------------------------------------------------------------ #
    def _start_elapsed_timer(self) -> None:
        from PySide6.QtCore import QTimer

        timer = getattr(self, "_elapsed_timer", None)
        if timer is None:
            timer = QTimer(self)
            timer.setInterval(1000)
            timer.timeout.connect(self._tick_elapsed)
            self._elapsed_timer = timer
        timer.start()

    def _stop_elapsed_timer(self) -> None:
        timer = getattr(self, "_elapsed_timer", None)
        if timer is not None:
            timer.stop()
        # 秒表停了，底部「AC掉电等待」也一起归零：它是**秒表**，停在最后一秒会让收口后的
        # 界面继续显示一个"正在等拔电"的等待（见 ``_refresh_ac_wait_strip(idle=True)``）。
        self._refresh_ac_wait_strip(idle=True)

    def _tick_elapsed(self) -> None:
        """每秒刷新一次"已用 / 预计剩余"（执行结束后自动停表）。

        **必须复用 ``_progress_state`` 里的口径**，不能只按 ``progress.value()`` 重算：
        ``progress.value()`` 是"已刷写台数"，重算时 ``tail_hosts`` 会丢 ——
        于是"3/3 已刷写"那一刻刚算出的"还剩 10 分钟"会被这一秒的 tick 覆盖回
        「预计剩余 0 秒」，现场看到的正是这个。
        """
        if self._run_started_at is None:
            self._stop_elapsed_timer()
            return
        self._render_progress_label()
        # 「AC掉电等待」也要每秒重画：它显示"已等待多久"，只在状态推进时刷就等于一块
        # 停住的表 —— 而现场正靠它判断"还在等"还是"已经卡死"。
        self._refresh_ac_wait_strip()

    def _set_progress_state(
        self,
        *,
        prefix: str,
        finished: int,
        total: int,
        unflashed: int,
        tail_hosts: int,
        devices: list | None = None,
    ) -> None:
        """记住"进度条此刻该显示什么"并立即刷新 —— 计时器每秒重画的是同一份口径。"""
        self._progress_state = {
            "prefix": prefix,
            "finished": finished,
            "total": total,
            "unflashed": unflashed,
            "tail_hosts": tail_hosts,
            "devices": devices or [],
        }
        self._render_progress_label()

    def _render_progress_label(self) -> None:
        """按最近一次记录的进度口径重画进度标签。

        还没有任何快照记录时（计时器先于第一份数据心跳）**退回进度条自身的数字**：
        空白会让用户以为进度条坏了，而"已用 N 分"本身在起步阶段就是有用的信息。
        这种兜底路径没有尾段口径（``tail_hosts=0``）—— 一旦有真数据，
        ``_set_progress_state`` 会立刻把口径换成完整的。
        """
        state = getattr(self, "_progress_state", None)
        if not state:
            # 兜底口径读 `_progress_counts`（已刷写台数/总台数），**不能**再读
            # progress.value()/maximum() —— 进度条现在是 0-100 的汇总百分比刻度，
            # 读回来会变成"进度：66/100 已刷写"这种莫名其妙的数字。
            value, total = getattr(self, "_progress_counts", (0, 0))
            state = {
                "prefix": f"进度：{value}/{total} 已刷写，{max(total - value, 0)} 进行中　",
                "finished": value,
                "total": total,
                "unflashed": max(total - value, 0),
                "tail_hosts": 0,
            }
        eta = self._eta_text(
            state["finished"],
            state["total"],
            started_states=state["unflashed"],
            tail_hosts=state["tail_hosts"],
            devices=state.get("devices") or None,
        )
        self.progress_label.setText(f"{state['prefix']}{eta}".rstrip())

    def _on_task_progress(self, row: dict) -> None:
        """**每一步**推进：更新『任务执行』页那一行 + 事件流写一条步骤事件。

        与 :meth:`_on_task_done`（每台只发一次）的分工：这里负责"过程中看得见"。
        没有这一路，界面要等某台设备**整个刷完**才动一次 —— 而一次真机刷写
        通常好几分钟，期间用户看到的是"进度一直 0、事件流不动"。

        **同一状态的重发要忽略**：Core 的观察点是每次 ``save_task`` 都会触发的，
        同一状态可能被写多次（重试、进度回写）。不去重的话事件流会刷满
        "刷写中 / 刷写中 / 刷写中"，把真正推进的那几条挤没了。
        """
        key = (str(row.get("host_id") or ""), str(row.get("device_id") or ""))
        if not key[0] and not key[1]:
            return
        previous = self._exec_rows.get(key) or {}
        _record_exec_row(self, key, row)
        state = str(row.get("final_state") or row.get("state") or "")
        if state and state != str(previous.get("final_state") or previous.get("state") or ""):
            # 进入新状态：记下墙钟时刻，ETA 据此把当前阶段按真实已耗时折算（见
            # ``_device_state_since``）。与事件流去重同一判据，两处口径不漂。
            import time as _time

            self._device_state_since[key] = _time.monotonic()
            self._append_exec_event(key, row)
        # ① 就地更新**这一台**设备所在的那一行：保留"信号一到表里就看得见"的既有契约，
        #    不再每步 setRowCount(0) 整表重建（一次刷写里一台设备要推进几十步）。
        self._refresh_execution_row(key)
        # ② 汇总类（进度条 / 环形图 / 事件流 / 待人工处置）走去抖：成串信号合并成一次刷新，
        #    避免每步都跑一遍全量构建 + hostname/device 两次查询。
        self._schedule_exec_view_refresh()

    def _on_live_event(self, payload: dict) -> None:
        """远端命令记录：整理成一行进事件流，同时按 IP 分桶写进日志页。

        这是"每台机器上的操作命令及过程输出"的实时来源；与状态事件共用
        :meth:`_log` 的分桶 —— 日志页与事件流看到的永远是同一份事实。
        """
        stage = str(payload.get("stage_label") or payload.get("stage") or "")
        host_id = str(payload.get("host_id") or "")
        device_id = str(payload.get("device_id") or "")
        task_id = str(payload.get("task_id") or "")
        command = str(payload.get("command") or "")
        output = payload.get("output")

        if task_id:
            self._exec_records.setdefault(task_id, []).append(payload)
            # 配额上限：现场一次执行可能上万条命令，全留会把内存吃光。
            # 只保最近 200 条 —— 排障要的是"卡在哪一步"，那一定在尾部。
            bucket = self._exec_records[task_id]
            if len(bucket) > 200:
                del bucket[:-200]

        address = self._host_address(host_id) if host_id else ""
        host_token = address or host_id
        kind = str(payload.get("kind") or "RUN")

        # 增量过程输出（长命令执行期间远端日志新出现的行）：它是上一条"已提交"
        # 命令的**续篇**，不另起分隔、不重打命令行，只把新行以「⋯」滚进当前这段。
        if kind == "TAIL":
            if isinstance(output, str) and output.strip():
                self._log("\n".join(f"[{host_token}]   ⋯ {line}" for line in output.splitlines()))
            return

        # 结论词走展示层纯函数：判据是"退出码 **+ 回执标记**"，只看退出码会把
        # 工具探测未命中（``|| echo fwmanager-tool-missing`` 使退出码恒为 0）
        # 渲染成「成功」—— 现场据此以为目标机上装了 sas4ircu（见 ``_remote_verdict``）。
        verdict = _remote_verdict(payload)

        # 设备标识进摘要：一台机器多张卡时，命令里只有 IP 分不出"这是哪张卡的
        # 操作"，事件流与日志的"步骤 ↔ 命令"就对不上号。查不到展示名（设备已移
        # 出库）时留空而不是回退长 device_id 串 —— 那串会把这一行挤得没法读。
        device_token = self._job_device_labels.get(device_id, "") if device_id else ""
        parts = [part for part in (stage, address, device_token, verdict) if part]
        summary = "　".join(parts)
        # 日志页按 IP 分桶：把 host_id / IP 写进文本，`_bucket_of` 才归得到那台机器
        # （归类口径是"文本里出现完整 host_id 或 IP"，见 `_bucket_of`）。
        # 每条命令前插一条分隔线：一屏流水里"这条命令从哪儿开始"一眼可辨。
        self._log(f"[{host_token}] {_LOG_COMMAND_RULE}")
        # 命令行单独记一份以便回查：键取**去掉 `[主机]` 前缀后的正文**，
        # 与 `_log_detail_text` 剥前缀后的比对口径一致 —— 两边都带前缀会永不相等。
        command_body = f"{summary} · $ {command}"
        self._log_command_lines[command_body] = task_id
        self._log(f"[{host_token}] {command_body}")
        # 过程输出按行进日志：这是"过程输出显示"的主体，不截断 —— 截断会让人以为
        # 工具没输出过。日志页本身有主机过滤与导出，长不是问题。
        #
        # **整段一次写**（不是逐行调 `_log`）：厂商 CLI 的输出动辄几千行
        # （`lsblk` 启动盘探测实测 13989 行、`ps3cli /call show all` 2150 行），
        # 逐行写等于让 Qt 文档做几千次"追加 + 光标移动 + 布局"，一条命令就能把
        # 主线程按住 8 秒 —— 那正是"点了开始升级后切页签没反应"的成因。
        if isinstance(output, str) and output.strip():
            self._log("\n".join(f"[{host_token}]   {line}" for line in output.splitlines()))
        # 失败命令的**具体原因**单独打几行：整段输出里"失败"与"成功但话多"长得一样，
        # 而传输层给出的 ``error``（非零退出码 / 超时的原因）此前**根本没进日志** ——
        # 现场只能靠人肉在几十行输出里找那一句。
        failure_lines = self._failure_reason_lines(payload)
        if failure_lines:
            self._log("\n".join(f"[{host_token}]   ⚠ {line}" for line in failure_lines))

        # 命令事件行按成败上色：**判据与上面那几行失败原因同一处**
        # （``_failure_reason_lines`` 非空即失败），不另立一套"成没成"的判断。
        self._append_command_event(
            (host_id, device_id),
            self._render_command_event(f"{summary} · {command}", command, output),
            failed=bool(failure_lines),
        )

    @staticmethod
    def _failure_reason_lines(payload: dict) -> list[str]:
        """一条失败的远端命令 → **具体原因**几行（给日志页；成功命令返回空表）。

        判据三条取并集：超时、非零退出码、传输层给了 ``error``。

        为什么值得单独打：厂商 CLI 的输出动辄几十行，"失败"与"成功但话多"在日志里
        长得一模一样；而 ``error``（``RemoteRecord`` 里那个"非零退出码或超时的原因"）
        此前**根本没进日志**，于是"为什么失败"只能靠人肉在输出里找那一句。
        这里把原因 + 输出末尾三行一起摆出来，正好是现场要复制给厂商的那一段。
        """
        timed_out = bool(payload.get("timed_out"))
        raw_code = payload.get("return_code")
        try:
            return_code = None if raw_code is None else int(raw_code)
        except (TypeError, ValueError):
            return_code = None
        error = str(payload.get("error") or "").strip()
        failed = timed_out or (return_code is not None and return_code != 0) or bool(error)
        if not failed:
            return []
        if error:
            lines = [f"失败原因：{error}"]
        elif timed_out:
            lines = ["失败原因：命令超时未返回（见「参数设置」里的命令超时）"]
        else:
            lines = [f"失败原因：命令以退出码 {return_code} 结束（工具未附带原因说明）"]
        output = payload.get("output")
        tail = [line.strip() for line in str(output or "").splitlines() if line.strip()][-3:]
        if tail:
            lines.append("输出末尾：" + " ｜ ".join(tail))
        return lines

    def _on_task_done(self, row: dict) -> None:
        self._append_row(self.jobs_table, self._job_row(row))
        # 同步喂给『任务执行』页：按 (host_id, device_id) 覆盖初始 roster 里的那一行，
        # 让逐台完成能实时反映到页签与进度条（而不是等 Job 结束后才一次性刷新）。
        key = (str(row.get("host_id") or ""), str(row.get("device_id") or ""))
        _record_exec_row(self, key, row)
        # 行级就地更新照旧（"信号一到表里就看得见"，已是 O(1)）；全量 summary
        # **不再绕过去抖**：批量收口期多台同秒闭环，逐台全量刷新是最大的主线程
        # 放大点之一 —— 与 task_progress 合并到同一条 200ms 管线。
        self._refresh_execution_row(key)
        self._schedule_exec_view_refresh()
        # 逐台把终态结论 + **阻断/失败的具体原因**写进日志页：以前只有汇总行，
        # 设备被 BLOCKED 时人在界面上看不到拦在哪一条预检上。
        state = str(row.get("final_state") or row.get("state") or "—")
        detail = " ".join(
            part
            for part in (
                str(row.get("error_code") or ""),
                str(row.get("error_message") or ""),
            )
            if part
        )
        self._log(
            f"任务闭环：{self._host_address(key[0])} · {self._device_label(key[1])}"
            f" → {_exec_state_label(state)}" + (f"　{detail}" if detail else "")
        )
        if self._is_terminal_failure(state):
            for line in self._task_failure_lines(row):
                self._log(f"  {line}")

    def _task_failure_lines(self, row: dict) -> list[str]:
        """一台失败设备 → **具体原因 + 怎么处置**几行（给日志页）。

        闭环那一行只给"最终态 + 错误码 + 原因"，对现场还不够：还要知道
        **该用哪份镜像、敲哪条命令**（§29 的"一跳信息"）。判据与报告、进度快照
        共用 :func:`~firmware_manager.core.state.progress.needs_manual_intervention`，
        不会出现"日志说要人工介入、Dashboard 却算 0"的分叉。
        """
        from firmware_manager.core.state.progress import (
            needs_manual_intervention,
            next_command_for,
        )

        code = str(row.get("error_code") or "").strip()
        reason = str(row.get("error_message") or "").strip()
        state = str(row.get("final_state") or row.get("state") or "")
        lines = [
            f"⚠ 失败原因：{_error_code_label(code) or code or '未登记错误码'}"
            + (f"｜{reason}" if reason else "｜（工具未附带原因说明，请查该设备目录下的阶段日志）")
        ]
        # 回滚功能已停用（2026-09-29）：不再输出「回滚处置」一行。
        if needs_manual_intervention(final_state=state, error_code=code):
            device_id = str(row.get("device_id") or "")
            job_id = str(row.get("job_id") or self._current_job_id or "<job_id>")
            lines.append(f"　 建议命令：{next_command_for(job_id, device_id, code)}")
        return lines

    def _job_row(self, row: dict) -> tuple[str, ...]:
        """Task 行 → 任务表 9 列；主机/设备列换成展示名（IP、厂商 / 型号）。"""
        return TaskOutcomeRelay.row_of(
            row,
            host_label_of=self._host_address,
            device_label_of=self._device_label,
        )

    def _device_label(self, device_id: str) -> str:
        """device_id → 「厂商 / 型号」展示名；查不到（设备已移出库）退回 device_id。"""
        return self._job_device_labels.get(device_id) or device_id

    @staticmethod
    def _product_label(vendor: str | None, model: str | None) -> str:
        """产品型号的**展示口径**：厂商 + 型号（``Linkdata 3260-10i``）。

        口径统一在这里一次：执行页的「产品型号」列、升级 Job 页的「设备」列、
        设备页的「厂商 / 型号」列都走它。以前执行页只给型号名（``3260-10i``），
        而现场是照着厂商给的清单念「Linkdata 2230-18i」来找的 —— 少个厂商就对不上。

        型号串里**已经带厂商前缀**时不重复（设备常上报 ``Broadcom MegaRAID 9440-8i``，
        直接拼会变成 ``Broadcom Broadcom MegaRAID …``）。

        **实现委托** :func:`firmware_manager.product_scope.display_label`（CLI 同源）。
        """
        from firmware_manager.product_scope import display_label

        return display_label(vendor, model)

    def _on_upgrade_done(self, payload: dict) -> None:
        self._set_action_enabled("upgrade", True)
        self._set_action_enabled("cancel", False)
        self._stop_elapsed_timer()
        if not payload.get("ok"):
            self._set_status("执行失败")
            self._run_started_at = None
            return

        job_id = payload.get("job_id")
        if job_id:
            self._current_job_id = job_id
            self.log_job_label.setText(job_id)
            self.manual_button.setEnabled(True)
            # 回滚功能已停用：不再启用「人工回滚」按钮。
            # self._set_action_enabled("rollback", True)
            self._start_snapshot_polling(job_id)

        rows = payload.get("tasks", [])
        if rows:
            self._fill_table(self.jobs_table, [self._job_row(row) for row in rows])
            # 以报告汇总的权威终态重喂『任务执行』累加器，确保即使个别 task_done 未达
            # （如提前失败/取消）最终页签仍与报告一致。
            self._on_exec_roster(rows)

        self.progress.setValue(self.progress.maximum())
        self._log(
            f"执行结束：job={job_id}  状态={payload.get('status')}  "
            f"守恒={payload.get('conservation_ok')}"
            f"（{payload.get('conservation_counted')}/{payload.get('conservation_total')}）"
        )
        self._log(f"  耗时：{self._elapsed_text()}")
        for path in payload.get("reports", []):
            self._log(f"  报告：{path}")
        for warning in payload.get("warnings", []):
            self._log(f"  警告：{warning}")

        # 产物留存位置一次说清：日志/报告/备份分别落在哪、怎么再打开。
        self._log(
            "  产物已留存：日志与计划副本在 logs/<JOB_ID>/，报告在 reports/<JOB_ID>/，"
            "备份在 backup/<JOB_ID>/（「日志」页可逐个 Job 回看，「升级 Job」页可一键打开目录）"
        )

        # 待人工处置：**按库口径重算一遍**并把"哪几台、为什么、敲什么命令"逐条打进日志。
        # 只写一句"存在需人工介入项"等于把"到底谁要人管"又推回给现场；
        # 而旧实现里 Dashboard 的数字取自界面那张清单表的行数，信号驱动链路从不填它
        # → 日志说"转人工介入"、Dashboard 却是 0（用户反馈）。
        manual_rows = self._manual_entries_for_job(self._current_job_id)
        if manual_rows:
            self._update_manual_table(manual_rows, announce=False)
            self._log(
                f"  ⚠ {len(manual_rows)} 台设备需人工介入"
                "（见「升级 Job」页的『待人工处置清单』；Dashboard「待人工处置」同源计数）"
            )
            for item in manual_rows:
                self._log(
                    "    · "
                    f"{self._host_address(str(item.get('host_id') or ''))} / "
                    f"{self._device_label(str(item.get('device_id') or ''))}"
                    f"　{item.get('final_state') or '-'}"
                    f"　{item.get('error_code') or '-'}"
                    + (f"　→ {item.get('next_command')}" if item.get("next_command") else "")
                )
            self._goto_tab(_TAB_JOBS)
        elif payload.get("needs_manual"):
            self._log(
                "  ⚠ 汇总提示存在需人工介入项，但库内未找到对应设备"
                "（请用「日志」页按主机回看，或点「生成报告」取报告明细）"
            )
            self._goto_tab(_TAB_JOBS)
        self._set_status("执行完成")
        # ③④ 都跑完了 → 顶部步骤条推进到 ④；**报告已随执行一并产出时直接推进到 ⑤**。
        #
        # 一键升级**自带出报告**：``finalize_job(render_reports=True)`` 已把
        # ``summary.csv/json/html`` 落到 ``reports/<JOB_ID>/``。旧实现这里恒只推 ③，
        # ⑤ 只在用户手动点「生成报告」时才点亮 —— 现场因此以为"一键升级不含报告"，
        # 界面"最后停在执行升级步骤"（2026-10-03 反馈）。
        # 演练（dry_run）不产出报告，``reports`` 为空 → 仍停在 ④，此时 ⑤ 确实未发生。
        self._exec_set_step(4 if payload.get("reports") else 3)
        self._run_started_at = None
        self._refresh_log_jobs()
        self._refresh_dashboard()

    def _elapsed_text(self) -> str:
        """本次执行的已用时长（未在执行时返回 ``—``）。"""
        import time as _time

        from firmware_manager.estimates import format_duration

        if self._run_started_at is None:
            return "—"
        return format_duration(_time.monotonic() - self._run_started_at)

    def _on_new_vendor(self) -> None:
        """打开新增厂商向导对话框。

        **入口已从界面隐藏**（V1.2 需求：第 2 步不再暴露「新增厂商 / 型号」）：
        它生成的是 Adapter **代码骨架**（命令模板 + 解析正则），面向的是"要支持一张
        新卡"的开发者，而不是现场刷机的人 —— 放在主路径上只会被误点。
        方法本身保留：``tools/new_vendor.py`` 是它的 CLI 形态，两者共用同一份生成器，
        将来要重新开放入口时不必重写。

        **打包产物里打不开**（2026-10-28 修）：生成器是源码工具（不随包），而且冻结后
        ``sys.executable`` 是 exe 自己、不是 Python 解释器 —— 脚本即使在场也起不来。
        所以先解析脚本位置，找不到就当场说清该怎么做，而不是等用户填完四个字段再弹
        "创建失败：系统找不到指定的文件"。
        """
        script = _new_vendor_script_path()
        if script is None:
            self._warn(
                "「新增厂商 Adapter」只在**源码环境**可用：它会生成 Adapter 源码骨架，"
                "打包产物里既不含 tools/new_vendor.py，冻结后的进程也不是 Python 解释器。\n"
                "请在源码目录改用命令行：\n"
                "  python tools/new_vendor.py new-vendor --help"
            )
            return

        from PySide6.QtWidgets import (
            QComboBox,
            QDialog,
            QFormLayout,
            QHBoxLayout,
            QLabel,
            QLineEdit,
            QPushButton,
            QTextEdit,
        )

        class NewVendorDialog(QDialog):
            def __init__(self, script_path: Path):
                QDialog.__init__(self)
                self.setWindowTitle("新增厂商 Adapter")
                self.resize(600, 500)
                #: 生成器脚本（打开对话框前已确认存在；冻结产物走不到这里）
                self._script = script_path

                layout = QFormLayout(self)

                layout.addRow(QLabel("填写以下信息以自动生成 Adapter 代码:"))

                self.vendor_edit = QLineEdit()
                self.vendor_edit.setPlaceholderText("例如：Linkdata")
                layout.addRow("厂商名称 (vendor):", self.vendor_edit)

                self.product_edit = QLineEdit()
                self.product_edit.setPlaceholderText("例如：3260-10i")
                layout.addRow("产品型号 (product):", self.product_edit)

                self.tool_edit = QLineEdit()
                self.tool_edit.setPlaceholderText("例如：ps3cli")
                layout.addRow("管理工具 (tool):", self.tool_edit)

                self.type_combo = QComboBox()
                self.type_combo.addItems(["raid", "hba", "nic", "ib"])
                layout.addRow("设备类型 (type):", self.type_combo)

                self.notes = QTextEdit()
                self.notes.setReadOnly(True)
                self.notes.setPlainText(
                    "生成后需要手动完善:\n"
                    "1. 确认命令语法与目标机输出匹配\n"
                    "2. 调整健康状态映射逻辑\n"
                    "3. 测试并调试解析正则表达式\n\n"
                    "详细文档：tools/README.md"
                )
                layout.addRow(self.notes)

                self.button_box = QPushButton("确定")
                self.button_box.clicked.connect(self._on_ok)
                cancel_button = QPushButton("取消")
                cancel_button.clicked.connect(self.reject)

                buttons_layout = QHBoxLayout()
                buttons_layout.addWidget(self.button_box)
                buttons_layout.addWidget(cancel_button)
                layout.addRow(buttons_layout)

            def _on_ok(self):
                vendor = self.vendor_edit.text().strip()
                product = self.product_edit.text().strip()
                tool = self.tool_edit.text().strip()
                device_type = self.type_combo.currentText()

                if not all([vendor, product, tool, device_type]):
                    QMessageBox.warning(self, "错误", "所有字段均为必填！")
                    return

                # 调用自动配置工具（脚本路径在打开对话框前已解析并确认存在 ——
                # 打包产物里根本没有 tools/，那种情况下压根走不到这里）
                import subprocess
                import sys

                cmd = [
                    sys.executable,
                    str(self._script),
                    "new-vendor",
                    "--vendor",
                    vendor,
                    "--product",
                    product,
                    "--tool",
                    tool,
                    "--type",
                    device_type,
                ]

                try:
                    result = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
                    if result.returncode == 0:
                        QMessageBox.information(
                            self, "成功", f"✅ Adapter 创建成功！\n\n{result.stdout}"
                        )
                        self.accept()
                    else:
                        QMessageBox.critical(self, "失败", f"❌ 创建失败:\n{result.stderr}")
                except Exception as exc:
                    QMessageBox.critical(self, "异常", f"❌ 执行时发生异常:\n{exc}")

        dialog = NewVendorDialog(script)
        dialog.exec()

    # ================================================================== #
    # 升级配置：三步里的日常动作（界面在 _build_step_* 里搭）
    # ================================================================== #

    def _require_firmware_dir(self, *, create: bool = False, warn: bool = True) -> Path | None:
        """固件仓库根（不在就提示并回 ``None``；写路径 ``create=True`` 先建出来）。"""
        from firmware_manager.paths import require_firmware_root as _root_of

        root, notice, error = _root_of(as_path(self.firmware_edit.text()), create=create)
        if notice:
            (self._warn if error and warn else self._log)(notice)
        return root

    def _firmware_form(
        self, root: Path, *, package: PackageInfo | None = None
    ) -> FirmwareDraft | None:
        """固件表单（新建与修改共用同一份；修改时用原值预填）。

        返回 ``FirmwareDraft`` 或 ``None``（取消）。修改场景会带
        ``overwrite_identity=True``：**只有**这时表单里填的 PCI / Adapter / 工具名
        才会覆盖 manifest 原有值；新建与"换镜像"保持"不洗掉人工校准字段"的默认。

        **回滚功能已停用**（2026-09-29）：表单不再收集回滚镜像 / 版本，
        入库的 Manifest 一律按 ``rollback.supported=false`` 落盘。
        """
        from PySide6.QtWidgets import QDialog, QFormLayout

        from firmware_manager.constants import COMPONENT_LABELS, Component
        from firmware_manager.firmware_repo import (
            DEVICE_TYPE_CHOICES,
            FirmwareDraft,
            known_adapters,
        )

        editing = package is not None
        dialog = QDialog(self)
        dialog.setWindowTitle(f"修改固件 — {package.label}" if editing else "导入 / 更新固件镜像")
        dialog.resize(680, 640)
        outer = QVBoxLayout(dialog)
        if editing:
            note = QLabel(
                "留空 = 保持原样。镜像不重选就沿用目录里已入库的那一个；\n"
                "改厂商 / 型号 / 版本等于搬到新目录，旧目录会留在仓库里（确认后可删）。"
            )
            note.setStyleSheet("color: #666666;")
            outer.addWidget(note)
        form = QFormLayout()
        outer.addLayout(form, 1)

        bin_label = QLabel(package.firmware_file if editing else "未选择")
        bin_button = self._button("选择固件镜像(.bin)…", None)
        chosen: dict[str, Path | None] = {"bin": None}

        def _pick_bin() -> None:
            path, _ = QFileDialog.getOpenFileName(
                dialog, "选择固件镜像", "", "固件镜像 (*.bin);;所有文件 (*)"
            )
            if path:
                chosen["bin"] = Path(path)
                bin_label.setText(path)

        bin_button.clicked.connect(_pick_bin)
        bin_row = QHBoxLayout()
        bin_row.addWidget(bin_label, 1)
        bin_row.addWidget(bin_button)
        form.addRow("固件镜像" + ("" if editing else "*") + "：", bin_row)

        vendor_edit = QLineEdit(package.vendor if editing else "")
        vendor_edit.setPlaceholderText("如 Linkdata / broadcom")
        model_edit = QLineEdit(package.model if editing else "")
        model_edit.setPlaceholderText("如 3260-10i")
        version_edit = QLineEdit(package.target_version if editing else "")
        version_edit.setPlaceholderText("如 2.10.0.6")
        type_combo = QComboBox()
        type_combo.addItems(list(DEVICE_TYPE_CHOICES))
        if editing:
            type_combo.setCurrentText(package.device_type)
        adapter_combo = QComboBox()
        adapter_combo.setEditable(True)
        adapter_combo.addItem("")
        adapter_combo.addItems(list(known_adapters()))
        adapter_combo.setCurrentText(package.adapter if editing else "")
        pci_edit = QLineEdit(
            f"{package.pci_vendor}:{package.pci_device}" if editing and package.pci_vendor else ""
        )
        pci_edit.setPlaceholderText("形如 1ff2:30a2（lspci -nn 可查；留空则只能按型号匹配）")
        tool_edit = QLineEdit(package.tool if editing else "")
        tool_edit.setPlaceholderText("如 ps3cli / storcli64")
        # 组件（2026-10-16）：这个包是固件主体还是 CPLD 逻辑。编辑时按逐包的
        # ``PackageInfo.component`` 预填 —— 改一个 CPLD 包的版本不该把它降级。
        component_combo = QComboBox()
        component_combo.addItem(COMPONENT_LABELS[Component.FIRMWARE], Component.FIRMWARE.value)
        component_combo.addItem(COMPONENT_LABELS[Component.CPLD], Component.CPLD.value)
        if editing:
            component_combo.setCurrentIndex(component_combo.findData(package.component.value))
        component_combo.setToolTip(
            "这份 manifest 声明的组件。改错会让它出现在错误的版本列里："
            "「CPLD 目标版本」列只认 component: cpld 的包。"
        )

        form.addRow("厂商*：", vendor_edit)
        form.addRow("产品型号*：", model_edit)
        form.addRow("目标版本*：", version_edit)
        form.addRow("升级组件*：", component_combo)
        form.addRow("设备类型：", type_combo)
        form.addRow("Adapter：", adapter_combo)
        form.addRow("PCI ID：", pci_edit)
        form.addRow("管理工具：", tool_edit)

        # 生效方式：**三选一 + 默认留空**（用户 2026-10-13 口径）。
        # 这里原来只有一个「刷写后需要重启才生效」勾选框 —— 它表达不了"必须断电冷启动"，
        # 于是那张卡只能靠人手改 manifest.yaml，入库界面里根本看不出差别。
        from firmware_manager.core.activation import (
            UPLOAD_ACTIVATION_CHOICES,
            activation_declaration,
            choice_index,
            declared_choice,
        )

        activation_combo = QComboBox()
        activation_combo.setMinimumWidth(320)
        for label, choice in UPLOAD_ACTIVATION_CHOICES:
            activation_combo.addItem(label, choice)
        # 编辑既有固件时按 manifest 的**两项**反推（库内既有包一个都没写 activation，
        # 只看 activation 会把"需重启"预填成"留空"，保存一次就静默改掉声明）。
        prefill = declared_choice(package.reboot_required, package.activation) if editing else None
        activation_combo.setCurrentIndex(choice_index(prefill))
        activation_combo.setToolTip(
            "固件刷写完成后要做什么才会真正生效。\n"
            "留空 = 刷写完即生效（默认）。\n"
            "· 需要重启：一次普通重启（shutdown -r）就够。\n"
            "· 需要掉电重启：普通重启**不生效**，必须断电冷启动（平台带外下发）。\n"
            "· 需要 AC 完全掉电：平台**不下发任何命令**，须现场拔掉全部 AC 电源。\n"
            "⚠ 它只声明固件事实，**不决定执行期要不要重启** —— 那是第 2 步"
            "「机器是否重启」的选择（选「是」才会重启）。"
        )
        risk_combo = QComboBox()
        risk_combo.addItems(("low", "medium", "high"))
        risk_combo.setCurrentText(package.risk_level if editing else "high")
        side = QHBoxLayout()
        side.addWidget(activation_combo)
        side.addSpacing(12)
        side.addWidget(QLabel("风险等级："))
        side.addWidget(risk_combo)
        side.addStretch(1)
        form.addRow("生效方式：", side)

        # 回滚功能已停用（2026-09-29）：表单不再提供「回滚固件」分组。

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        buttons.addWidget(self._button("开始入库" if not editing else "保存修改", dialog.accept))
        buttons.addWidget(self._button("取消", dialog.reject))
        outer.addLayout(buttons)

        if dialog.exec() != QDialog.DialogCode.Accepted:
            return None

        bin_path = chosen["bin"]
        missing = [
            name
            for name, value in (
                ("厂商", vendor_edit.text().strip()),
                ("产品型号", model_edit.text().strip()),
                ("目标版本", version_edit.text().strip()),
            )
            if not value
        ]
        if not editing and (bin_path is None or bin_label.text() == "未选择"):
            missing.append("固件镜像")
        if missing:
            self._warn("以下必填项为空：" + "、".join(missing))
            return None

        pci_vendor, pci_device = "", ""
        raw_pci = pci_edit.text().replace("：", ":").strip()
        if raw_pci:
            parts = raw_pci.split(":")
            if len(parts) == 2 and all(len(p.strip()) == 4 for p in parts):
                pci_vendor, pci_device = parts[0].strip(), parts[1].strip()
            else:
                self._warn(f"PCI ID 格式应为 4位:4位 十六进制（如 1ff2:30a2），当前为 {raw_pci!r}")
                return None

        # 回滚功能已停用：不再收集回滚镜像 / 版本。

        # 选项 → Manifest 两个字段的映射收敛在 Core（界面不自己拼这两个值的组合）。
        reboot_required, activation = activation_declaration(activation_combo.currentData())
        return FirmwareDraft(
            vendor=vendor_edit.text().strip(),
            device_type=type_combo.currentText(),
            model=model_edit.text().strip(),
            version=version_edit.text().strip(),
            bin_path=bin_path,
            adapter=adapter_combo.currentText().strip(),
            pci_vendor=pci_vendor,
            pci_device=pci_device,
            tool=tool_edit.text().strip(),
            reboot_required=reboot_required,
            activation=activation,
            risk_level=risk_combo.currentText(),
            overwrite_identity=editing,
            # 表单是组件权威：显式给值，publish 据此写 manifest.component
            # （固件是 Schema 缺省、不落盘；CPLD 才写，见 FirmwareDraft.component）。
            component=Component(component_combo.currentData() or Component.FIRMWARE.value),
            # 回滚功能已停用：不再登记回滚镜像 / 版本。
        )

    def _publish_draft(self, root: Path, draft, *, package: PackageInfo | None = None) -> None:
        """落盘（拷镜像 → 写 manifest → 刷新索引 → 体检）。"""
        from firmware_manager.firmware_repo import publish

        try:
            result = publish(root, draft)
        except Exception as exc:  # noqa: BLE001 - 根因必须原样给人看
            self._wizard_log(f"✗ 入库失败：{exc}\n  仓库未被改动（校验在落盘前完成）")
            self._warn(f"入库失败：{exc}")
            return

        from firmware_manager.constants import COMPONENT_LABELS

        label = COMPONENT_LABELS.get(draft.component, "固件")
        verb = "已修改" if package is not None else "已入库"
        self._wizard_log(
            f"✓ {label}{verb}：{result.manifest_id}\n"
            f"  Manifest：{result.manifest_path}\n"
            f"  镜像文件：{result.firmware_path}\n"
            f"  仓库索引：{result.index_path}（已自动刷新）\n"
            f"  完整性：{result.integrity_message}"
        )
        for warning in result.warnings:
            self._wizard_log(f"  ⚠ {warning}")
        if not result.integrity_ok:
            self._warn(f"入库后体检未通过：{result.integrity_message}")

    def _modify_package(self, root: Path, package) -> bool:
        """改一个已入库固件（返回是否真的改了）。"""
        draft = self._firmware_form(root, package=package)
        if draft is None:
            return False
        self._publish_draft(root, draft, package=package)
        return True

    def _delete_package(self, root: Path, package) -> bool:
        """删一个固件包（**整个版本目录**）。删之前必须二次确认。"""
        from firmware_manager.firmware_repo import delete_package

        answer = QMessageBox.question(
            self,
            "删除固件包",
            f"将删除整个版本目录（含镜像与 manifest）：\n{package.package_dir}\n\n"
            "已生成的计划文件会立即变成 STALE_PLAN，需要重新生成。确定删除？",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return False
        try:
            result = delete_package(root, package.manifest_path)
        except Exception as exc:  # noqa: BLE001 - 删除失败要说清原因
            self._warn(f"删除失败：{exc}")
            return False
        self._wizard_log(
            f"✓ 已删除固件包：{package.package_dir.name}（{package.label}）\n"
            f"  完整性：{result.integrity_message}"
        )
        for warning in result.warnings:
            self._wizard_log(f"  ⚠ {warning}")
        return True

    def _rename_vendor(self, root: Path, vendor: str) -> bool:
        """改厂商名（搬目录 + 改 vendor/id + 刷新索引）。"""
        from PySide6.QtWidgets import QInputDialog

        from firmware_manager.firmware_repo import rename_vendor

        if not vendor:
            self._warn("仓库里没有可改的厂商")
            return False
        new_name, ok = QInputDialog.getText(
            self,
            "改厂商名",
            "新的厂商名（用于仓库目录与 manifest 的 vendor 字段）：",
            text=vendor,
        )
        if not ok or not new_name.strip():
            return False
        try:
            result = rename_vendor(root, vendor, new_name.strip())
        except Exception as exc:  # noqa: BLE001 - 改名失败要说清原因
            self._warn(f"改厂商名失败：{exc}")
            return False
        self._wizard_log(
            f"✓ 厂商已改名：{vendor} → {new_name.strip()}"
            f"（改动 {len(result.changed)} 个 manifest）\n"
            f"  完整性：{result.integrity_message}"
        )
        for warning in result.warnings:
            self._wizard_log(f"  ⚠ {warning}")
        return True

    def _edit_vendor_defaults(self, root: Path, vendor: str, info) -> bool:
        """批量改某厂商旗下固件的管理工具 / Adapter（表单 + 落盘）。"""
        from PySide6.QtWidgets import QDialog, QFormLayout

        from firmware_manager.firmware_repo import apply_vendor_defaults, known_adapters

        if not vendor:
            self._warn("仓库里没有可改的厂商")
            return False

        dialog = QDialog(self)
        dialog.setWindowTitle(f"改厂商默认工具 / Adapter — {vendor}")
        form = QFormLayout(dialog)
        tool_edit = QLineEdit(info.tools[0] if info is not None and info.tools else "")
        tool_edit.setPlaceholderText("如 storcli64 / arcconf / ps3cli")
        adapter_combo = QComboBox()
        adapter_combo.setEditable(True)
        adapter_combo.addItem("")
        adapter_combo.addItems(list(known_adapters()))
        adapter_combo.setCurrentText(info.adapters[0] if info is not None and info.adapters else "")
        form.addRow("管理工具（upgrade.tool）：", tool_edit)
        form.addRow("Adapter 类名：", adapter_combo)
        row = QHBoxLayout()
        row.addStretch(1)
        row.addWidget(self._button("保存", dialog.accept))
        row.addWidget(self._button("取消", dialog.reject))
        form.addRow(row)
        if dialog.exec() != QDialog.DialogCode.Accepted:
            return False

        tool = tool_edit.text().strip() or None
        adapter = adapter_combo.currentText().strip() or None
        if tool is None and adapter is None:
            self._warn("两个都留空 = 什么都不改")
            return False
        try:
            result = apply_vendor_defaults(root, vendor, tool=tool, adapter=adapter)
        except Exception as exc:  # noqa: BLE001 - 批量改失败要说清原因
            self._warn(f"批量修改失败：{exc}")
            return False
        self._wizard_log(
            f"✓ 已更新厂商 {vendor}（改动 {len(result.changed)} 个 manifest）\n"
            f"  完整性：{result.integrity_message}"
        )
        for warning in result.warnings:
            self._wizard_log(f"  ⚠ {warning}")
        return True

    def _maybe_auto_advance(self) -> None:
        """扫描结束后若处在“一键升级”流程：需要时**先补铺厂商 CLI**，再自动接计划生成。

        **为什么补铺工具要排在计划之前**：目标机默认没装厂商 CLI（V1.7 的前提），
        而「① 扫描设备」恰恰是最需要它的那一步 —— 没有它就只剩 `lspci` 只读发现：
        设备名靠 PCI ID 猜、当前版本读不到，计划必然 0 台可刷，一键升级就断在 ②，
        而且给出的原因还是错的（"型号不一致"）。铺工具只依赖"第 2 步选了哪些产品"
        （见 :meth:`_wizard_distribute`），**不依赖计划**，所以这里可以也应当提前。

        只做一次（:attr:`_auto_flash_tool_primed`）：铺完仍认不出来时必须停下，
        不能形成"铺工具 → 重扫 → 铺工具"的循环。
        """
        if not getattr(self, "_auto_flash", False):
            return
        self._auto_flash = False
        if not self._auto_flash_tool_primed and self._tool_priming_needed():
            self._prime_tools_then_rescan()
            return
        self._wizard_log("② 生成计划 …")
        self._wizard_auto_plan()

    def _tool_priming_needed(self) -> bool:
        """本次扫描是否"因目标机缺厂商 CLI 而只能只读发现"，值得先铺一次工具再重扫。

        三条判据，缺一不可（宁可少做一次无用传送，也不要在每次扫描后都白铺一遍）：

        * 扫描结果里有**属于所选产品**的只读设备（``pci_only``）—— 这些设备
          ``adapter=PciFallback``，永远进不了刷写；
        * 所选产品里至少有一个**能解析出 Adapter 实现** —— 没有实现时（产品表里那些
          还没写解析器的 PCIe Switch）铺了工具也认不出来；
        * 本次扫描的 Adapter 失败里确实有 ``TOOL_MISSING`` —— 而不是"命令跑得起来、
          输出解析不了"这类铺工具解决不了的问题。

        **实现委托** :func:`firmware_manager.product_scope.tool_priming_needed`
        （CLI 的 ``scan`` 走同一份判据）。
        """
        from firmware_manager.product_scope import tool_priming_needed

        return tool_priming_needed(
            scan_rows=self._last_scan_rows,
            products=self._chosen_products(),
            catalog=self._catalog,
            only=tuple(self.products_combo.selected_keys()),
            adapter_failures=self._scan_adapter_failures,
        )

    def _prime_tools_then_rescan(self, *, resume_auto: bool = True) -> None:
        """「①′」：把厂商 CLI 铺到目标机，然后重扫一次。

        **两条路径共用**（2026-10-11）：**一键升级**在扫描后自动调它（①′）；
        **手动**「① 扫描设备」在用户确认后也调它（见 :meth:`_offer_tool_priming`）。
        在此之前只有一键升级会补铺，手动扫描永远停在"只有 lspci 只读发现"，
        而日志只会把人引去点「③ 固件及工具传送」—— 那条路本来就不是必需的。

        **现场依据（2026-09-29，选 2230-18i）**：srv-003 上没有 ``ps3cli`` →
        扫描只能 ``lspci`` 只读发现 → 3 台全是 ``PciFallback``、读不到当前版本 →
        计划 0 台可刷 → 一键升级停在 ②，且给出的原因是"型号不一致"（错的原因，
        用户照着改型号只会越改越远）。真正缺的是目标机上那个 CLI，
        而**铺工具的入口本来就在本流程的第 ③ 步** —— 只是它排在计划之后，
        计划为 0 时永远走不到。

        ``resume_auto`` 决定**重扫之后**的去向：``True``（一键升级）继续走 ② 生成计划；
        ``False``（手动扫描）重扫完就停下，把结果交回给用户。
        """
        self._auto_flash_tool_primed = True
        tools = "、".join(sorted({p.tool for p in self._chosen_products() if p.tool}))
        self._wizard_log(
            f"①′ 目标机上还没有厂商 CLI（{tools or '厂商工具'}）：本次只有 lspci 只读发现，"
            "读不到当前固件版本、也无法刷写。\n"
            "      先把工具铺过去，再自动重扫一次（本流程只补这一次）。"
        )
        # 重扫之后要不要接着走 ②：由 `_auto_flash` 决定 ——
        # 重扫结束仍会回到 `_on_scan_done` → `_maybe_auto_advance`（此时已标记补过）。
        self._auto_flash = resume_auto
        if self._wizard_distribute(relay=self._on_prime_distribute_done):
            return
        self._auto_flash = False
        self._wizard_log(
            "✗ 厂商 CLI 没能铺到目标机（原因见上），流程在此停下。\n"
            "  目标机没有厂商 CLI 时扫描只能只读发现、读不到当前固件版本，"
            "也就排不出升级计划。修好后可重新点「★ 一键升级」。"
        )
        self._set_status("工具未铺好，已停下")
        self._end_oneclick()

    def _offer_tool_priming(self) -> None:
        """手动「① 扫描设备」之后：问一次要不要现在补铺厂商 CLI。

        **为什么手动路径也要有这一步**（2026-10-11 现场）：目标机上的厂商 CLI
        未必在 ``execution.distribute_dir``、也未必在 ``PATH`` 里，而工具探测只认这两处
        —— 于是"机器上其实有工具"照样被判成 ``TOOL_MISSING``，设备退回 ``lspci`` 只读。
        一键升级会在扫描后自动补铺（①′），手动扫描以前什么都不做，只留一句
        "去点 ③ 固件及工具传送"，用户很容易就卡在这儿。

        **为什么是"问一次"而不是静默补铺**：「① 扫描设备」的契约是只读发现，
        而补铺会真的往目标机写文件（含固件镜像，可能几百 MB）。静默传送会让
        "我就想看看有哪些卡"变成一次意外的大流量 —— 所以给一次确认，而不是替用户决定。

        **只问一次**（:attr:`_auto_flash_tool_primed`）：补过之后不再问，
        避免"扫描 → 补铺 → 重扫 → 又补铺"的循环。
        """
        if getattr(self, "_auto_flash_tool_primed", False):
            return
        if not self._tool_priming_needed():
            return
        tools = "、".join(sorted({p.tool for p in self._chosen_products() if p.tool}))
        tool_text = tools or "厂商工具"
        if self._confirm_prime_tools(tool_text):
            self._prime_tools_then_rescan(resume_auto=False)
            return
        self._wizard_log(
            f"  ⓘ 已跳过补铺 {tool_text}：这些设备仍只有 lspci 只读发现，排不进刷写。\n"
            f"      想补的话再点一次「① 扫描设备」即可（前提：主控工具库里已有 {tool_text}）。"
        )

    def _confirm_prime_tools(self, tools: str) -> bool:
        """问用户要不要现在把厂商工具铺到目标机（手动扫描路径）。

        单独抽成一个方法是为了让测试能替换它 —— 真 ``QMessageBox`` 在无头环境
        会把子进程挂到超时（本项目已经栽过一次，见 ``test_gui_wizard_dialogs``）。
        """
        from PySide6.QtWidgets import QMessageBox

        answer = QMessageBox.question(
            self,
            "要不要现在补铺厂商工具？",
            f"本次扫描有设备只有 lspci 只读发现：目标机上没有被识别的 {tools}，"
            "读不到当前固件版本，这些设备排不进刷写。\n\n"
            f"现在把 {tools}（以及所选产品的固件镜像）传到目标机并重扫一次？\n"
            "选择「是」= 立即补铺并重扫；「否」= 保持现状，稍后自己点「③ 固件及工具传送」。",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
            QMessageBox.StandardButton.Yes,
        )
        return answer == QMessageBox.StandardButton.Yes

    def _on_prime_distribute_done(self) -> None:
        """「①′ 补铺工具」结束后的接力：铺成功就重扫，失败就停下说明原因。

        与 :meth:`_on_flash_distribute_done` 的分工：那一个接的是"计划之后"的传送，
        成功即进第 ④ 步执行；这一个接的是"计划之前"的补铺，成功只能**重扫** ——
        那时连计划都还没有，直接开刷会以"请先生成计划"被挡掉。
        """
        payload = self._last_distribute or {}
        if not payload.get("ok") or payload.get("failed_hosts"):
            failed = "、".join(str(item) for item in (payload.get("failed_hosts") or []))
            self._wizard_log(
                "✗ 补铺厂商 CLI 未全部成功"
                + (f"：{failed}" if failed else "")
                + "\n  流程在此停下 —— 目标机没有厂商 CLI 时扫描读不到当前固件版本，"
                "也就排不出升级计划。修好后可重新点「★ 一键升级」。"
            )
            self._set_status("工具未铺好，已停下")
            self._end_oneclick()
            return
        self._wizard_log("①′ 工具已铺好，重新扫描（这次应当能读到固件版本）…")
        self._on_scan()

    def _end_oneclick(self) -> None:
        """一键升级**提前结束**（没走到第 ④ 步）时的统一收尾：清掉两个接力标记。

        `_auto_flash` 决定"扫描完是否自动接计划"，`_auto_flash_pending_distribute`
        决定"传送完是否自动接执行"。留在身上的话，下一次**手动**点的
        「② 生成计划」/「③ 固件及工具传送」会莫名其妙地一路自动跑下去 ——
        残留的自动化最容易被现场当成故障（2026-09-28 现场反馈的"点了 OK 还往下走"
        正是同一类问题）。
        """
        self._auto_flash = False
        self._auto_flash_pending_distribute = False
        self._auto_flash_tool_primed = False

    def _empty_plan_hint(self, document) -> str:
        """计划 0 台可刷时，说清**真正**的原因与下一步（只用于「日志」页）。

        以前只有一句"型号不一致"。而现场最常见的其实是另一回事：目标机上还没有
        厂商 CLI，扫描只能 ``lspci`` 只读发现 —— 读不到当前版本、没有可刷写的
        Adapter（``UNSUPPORTED``）。照着"改型号"的提示去改只会越改越远，
        真正该做的是把工具铺过去再重扫。
        """
        from firmware_manager.constants import PlanAction

        actions = {entry.action for entry in document.plans}
        readonly = self._filter_devices(
            [row for row in (self._last_scan_rows or []) if row.get("pci_only")]
        )
        if readonly and PlanAction.UNSUPPORTED in actions:
            tools = "、".join(sorted({p.tool for p in self._chosen_products() if p.tool}))
            tools = tools or "厂商工具"
            return (
                f"本次命中的 {len(readonly)} 台设备已被 lspci 枚举到（卡在位、PCIe 上联正常），"
                f"但 {tools} 没认出它们 —— 本次发现因此没有可刷写的 Adapter，"
                "也读不到当前固件版本。\n"
                + self._readonly_next_step([row.get("host_id", "") for row in readonly], tools)
            )
        if actions and actions <= {PlanAction.NO_MATCH}:
            return (
                "库内没有一台设备属于所选型号 —— 请对照「设备」页的「厂商型号」列核对后重选型号。"
            )
        return (
            "最常见的原因是「第 2 步选的型号」与目标机上实际的卡不一致 —— "
            "PCI ID 相同的不同型号（如 9560-8i / 9560-16i）只能按型号区分，"
            "请对照「设备」页的「厂商型号」列核对后重选。"
        )

    def _maybe_auto_distribute(self) -> None:
        """一键升级的第 ③ 步：传送。**送不出去就停下**，不往下走第 ④ 步。

        第 ③ 步是第 ④ 步的**前置**：目标机默认没装厂商 CLI，没把工具铺过去就开刷，
        结果是整批 ``TOOL_MISSING``。所以"没送出去"（无论哪种原因：没选产品 /
        仓库里没镜像 / 目标机上没有该型号的设备 / 分发目录不可用）都必须停下来说明，
        而不是"记一笔继续走" —— 继续走只会让用户在执行阶段看到一片失败，
        还得回头猜是哪一步的问题。

        **现场反馈（2026-09-28）**：选了 9560-16i、机上实际是 9560-8i，第 ③ 步弹
        「本次选中的型号在任何启用主机上都没有发现设备」，点了 OK 之后却仍然弹出
        「执行方式」并进入刷写流程。V1.6 当年写的"没有可传的东西不该再拦一次"
        正是这条错误行为的依据 —— 已按上面的口径改掉。

        传**送成功**时不在这里往下走：接力交给传送 Worker 的完成回调
        （:meth:`_on_flash_distribute_done`），否则传送和刷写会叠在一起。
        """
        if self._wizard_distribute() is False:
            self._wizard_log(
                "✗ 第 ③ 步没有把固件/工具送出去（原因见上），一键升级在此停下。\n"
                "  第 ④ 步执行依赖这一步铺过去的厂商 CLI，所以不能继续。"
                "修好后可重新点「★ 一键升级」，或先单独点「③ 固件及工具传送」"
                "确认能跑通，再点「④ 执行升级」。"
            )
            self._set_status("传送未完成，已停下")
            # 接力开关与"一键升级"标记都要关掉：留着它们会让下一次**手动**点的
            # 「③ 固件及工具传送」跑完后又自动开刷（残留的自动化最容易被当成故障）。
            self._end_oneclick()
            return
        # 有东西可传：等传送 Worker 结束后的回调，不在这里往下走。

    def _enter_flash_stage(self) -> None:
        """一键升级的第 ④ 步入口：能力预检 + 二次确认 + 执行（人工确认在 ``_on_upgrade`` 内）。

        唯一来路是"传送跑完了"（:meth:`_on_flash_distribute_done`）——
        "没东西可传、直接往下走"那条来路已按 2026-09-28 的现场反馈删掉
        （见 :meth:`_maybe_auto_distribute`）。
        """
        # 走到这里第 ③ 步已经结束（传送成功），接力开关关掉：
        # 后面万一还有传送 Worker 退出，不该再自动开刷。
        self._auto_flash_pending_distribute = False
        self._exec_set_step(3)  # ④ 执行升级（传送跑完了）
        self._wizard_log("④ 能力预检 → 二次确认（选择演练或真实执行）")
        self._on_upgrade()

    def _on_flash_distribute_done(self) -> None:
        """一键升级里传送 Worker 结束后的接力：成功则继续执行，失败则停下。

        **不带 payload 参数是必须的**：``_worker_finished_callback`` 由
        :meth:`_on_thread_finished` **无参**调用（`callback()`）。之所以读得到结果，
        是因为它绑在**这一个传送 Worker** 上 —— 该 Worker 线程退出前，
        ``finished_ok → _on_distribute_done`` 已把结果写进 :attr:`_last_distribute`。
        """
        payload = self._last_distribute or {}
        if not payload.get("ok") or payload.get("failed_hosts"):
            failed = "、".join(str(item) for item in (payload.get("failed_hosts") or []))
            self._wizard_log(
                "✗ 第 ③ 步传送未全部成功"
                + (f"：{failed}" if failed else "")
                + "\n  一键升级在此停下 —— 目标机没有厂商 CLI 时，第 ④ 步会整批报"
                " TOOL_MISSING。修好后可以只重跑「③ 固件及工具传送」，再点「④ 执行升级」。"
            )
            self._set_status("传送未完成，已停下")
            return
        self._enter_flash_stage()

    # ================================================================== #
    # 快照轮询
    # ================================================================== #
    def _start_snapshot_polling(self, job_id: str) -> None:
        if self._ctx is None:
            return
        # 先彻底断开旧 Worker：只 stop() 不置空会让「重新勾选自动刷新」复用**上一轮
        # Job** 的 worker，把它轮询到的旧快照回灌到新一轮页面上（2026-10-05 现场）。
        self._detach_snapshot_worker()
        worker = JobSnapshotWorker(
            layout=self._ctx.layout,
            job_id=job_id,
            interval_ms=self.refresh_interval.value(),
        )
        # 执行期暂停：Job 级 progress.json 只在收口时才存在，执行中每 2 秒 stat 一个
        # 必不存在的文件（还在主线程）纯属浪费；判据惰性求值，收口自然恢复轮询。
        worker.pause_check = lambda: self._run_started_at is not None
        worker.snapshot.connect(self._on_snapshot)
        worker.failed.connect(lambda text: self._log(f"快照读取失败：{text}"))
        self._snapshot_worker = worker
        if self.auto_refresh.isChecked():
            worker.start()

    def _detach_snapshot_worker(self) -> None:
        """停止并**断开**当前快照 Worker（引用置空）。

        为什么不能只 ``stop()``：停止只停掉定时器，``self._snapshot_worker`` 仍挂着
        上一轮 Job 的 ``job_id``；用户重新勾选「自动刷新」时复用它，旧 Job 的
        ``progress.json`` 会被重新灌进页面（新 Job 的文件要等收口才产生）。
        """
        worker = self._snapshot_worker
        self._snapshot_worker = None
        if worker is None:
            return
        worker.stop()
        # 没有连接时 PySide6 **只打 RuntimeWarning 并不抛异常**，所以除了 try/except
        # 还要压掉这条告警（测试里会以 "Failed to disconnect (None)" 刷屏）。
        with warnings.catch_warnings():
            warnings.simplefilter("ignore", RuntimeWarning)
            for signal in (worker.snapshot, worker.failed):
                try:
                    signal.disconnect()
                except (RuntimeError, TypeError):  # 没有连接时 disconnect 会抛
                    pass

    def _toggle_auto_refresh(self) -> None:
        """勾选框开关。**重新开启时按当前 Job 新建 worker**，不复用旧实例。"""
        if self.auto_refresh.isChecked():
            if self._current_job_id:
                # 里面有先断开旧 worker 的动作；新建的 worker 带上当前 Job 标识。
                self._start_snapshot_polling(self._current_job_id)
            elif self._snapshot_worker is not None:
                self._snapshot_worker.start()
        else:
            self._detach_snapshot_worker()

    def _restart_snapshot_timer(self) -> None:
        """「间隔(ms)」改动即时生效：改正在跑的 QTimer，而不是只存属性。"""
        if self._snapshot_worker is not None:
            self._snapshot_worker.set_interval(self.refresh_interval.value())

    def _on_snapshot(self, payload: dict) -> None:
        if not payload:
            return
        # **执行进行中一律不采信快照**：此刻页面的权威数据源是事件信号
        # （``roster`` / ``task_progress`` / ``task_done``，见
        # ``_refresh_execution_view_from_rows``）；而轮询到的 ``progress.json``
        # 只可能属于**上一轮** Job（新一轮的要等 ``finalize_job`` 才产生）。
        # 采信它就会把上一次的列表盖在正在跑的这一次上 —— 现场症状是"执行新的一键
        # 升级时，任务执行界面还残留上一次执行的列表"。
        if self._run_started_at is not None:
            return
        total = int(payload.get("devices_total") or 0)
        finished = int(payload.get("finished") or 0)
        in_progress = int(payload.get("in_progress") or 0)
        devices = payload.get("devices") or []
        # 进度条用**逐设备汇总百分比**（与 :meth:`_refresh_execution_view_from_rows`
        # 同一刻度）；快照没带清单时退回"终态台数/总台数"的比例。
        self.progress.setRange(0, 100)
        if devices:
            self.progress.setValue(self._overall_progress_percent(devices))
        else:
            self.progress.setValue(round(finished * 100 / total) if total else 0)
        self._progress_counts = (finished, total)
        self._set_progress_state(
            prefix=f"进度：{finished}/{total} 完成，{in_progress} 进行中　",
            finished=finished,
            total=total,
            unflashed=max(total - finished, 0),
            tail_hosts=self._pending_tail_hosts(devices),
            devices=devices,
        )
        manual = payload.get("manual_actions") or []
        # 快照里没有清单时（信号驱动的新链路恒为空）退回**内存态**推导 ——
        # 不读 SQLite：执行期读库会与执行器争 WAL 锁（见 ``_refresh_execution_view``）。
        self._update_manual_table(manual or self._manual_entries_from_exec_rows())
        self._refresh_execution_view(payload)

    def _eta_text(
        self,
        finished: int,
        total: int,
        *,
        started_states: int | None = None,
        tail_hosts: int = 0,
        devices: list | None = None,
    ) -> str:
        """``已用 3 分 12 秒 · 预计剩余 41 分`` —— 用户真正想知道的是"还剩多久"。

        **旧公式的致命缺陷（已修）**：``eta = (elapsed / finished) * remaining``。当
        **最后一台设备在长刷写、``finished`` 卡住而墙钟 ``elapsed`` 一直涨**时，分子涨、
        分母不动，ETA 反而越算越大（倒着走）。现场反馈"预计剩余"会在刷写中途往上飙。

        **新口径：按每台设备当前状态折算「剩余阶段耗时」求和，再按并发折算墙钟。**
        设备越往后走，剩余越少，ETA **单调下降**，长刷写里也只会往下数。各阶段耗时
        直接取自 :func:`firmware_manager.estimates.estimate_device_seconds`（预检 / 备份 /
        上传 / 刷写 / 校验），与单台预估同源，反映真实时长而非拍脑袋。

        重启回环**不在这里计**（避免与进度分子口径打架）：尚未刷完的设备由
        :meth:`_reboot_eta_seconds` 按主机折算补上，已刷完但没收口的设备由
        :meth:`_tail_eta_seconds` 按主机补上（两边设备集合不重叠，不重复计）。

        ``devices`` 为空（快照还没带清单）时退回「单台预估 × 剩余台数 ÷ 并发」——
        这条旧兜底路径本身就是单调的，只是少了逐设备相位精度。

        ``started_states``：还剩多少台设备**还没越过 flash**。缺省用 ``total - finished``。
        ``tail_hosts``：**已越过 flash、但还没收口**的设备分布在几台主机上（见
        :meth:`_pending_tail_hosts`）。这一笔必须单独加，否则「3/3 已刷写」那一刻
        ``total - finished`` 已经是 0，界面会显示「预计剩余 0 秒」——而机器还要重启、
        OS 起来后还要重连、重发现、校验版本，实际要再等好几分钟（现场反馈）。
        """
        import time as _time

        from firmware_manager.estimates import format_duration

        if self._run_started_at is None:
            return ""
        elapsed = _time.monotonic() - self._run_started_at
        remaining = max(total - finished, 0) if started_states is None else max(started_states, 0)
        ctx = self._ctx
        concurrency = max(int(getattr(ctx.settings.execution, "max_hosts", 10) if ctx else 10), 1)

        if devices:
            # 逐设备相位求和 → 总剩余设备·秒 → 除以并发得墙钟秒（单调）。
            remaining_seconds = self._remaining_device_seconds(devices, ctx)
        else:
            # 没有逐设备清单时的单调兜底（旧 fallback，本就不膨胀）。
            # 历史 Job 回看等场景下 ctx 可能为 None —— 与旧逻辑一致，直接按 0 估。
            if ctx is None or remaining <= 0:
                remaining_seconds = 0.0
            else:
                single = self._device_estimate_seconds(ctx, as_path(self.firmware_edit.text()))
                remaining_seconds = single * remaining / concurrency

        eta = remaining_seconds
        eta += self._reboot_eta_seconds(remaining, concurrency=concurrency)
        eta += self._tail_eta_seconds(tail_hosts, concurrency=concurrency)
        eta = self._countdown_eta(eta)
        return f"已用 {format_duration(elapsed)} · 预计剩余 {format_duration(eta)}"

    def _countdown_eta(self, raw_eta: float) -> float:
        """把"预计剩余"从**冻结值**变成**倒计时**：两次状态变化之间按墙钟往下减。

        ``raw_eta`` 是设备状态的纯函数 —— 状态不动，每次 tick 重算出的都是同一个数，
        于是界面数字停着不动（现场反馈）。这里记住上一次状态推进时的锚点
        （``_eta_anchor_value`` / ``_eta_anchor_at``）：

        * 状态一推进（``raw_eta`` 与锚点差 > 1 秒）→ 重设锚点，显示新估算；
        * 两次推进之间（``raw_eta`` 不变）→ 从锚点值按已过的墙钟递减，形成倒计时。

        **不降到 0 以下、也不贴着 0 不放**：倒计时最多减到锚点值的 10% 就停住 ——
        单段长刷写（如 flash 比"半段估算"更久）时不至于提前显示"0 秒"，
        把"还剩很久"错报成"马上就好"（这正是尾段时间修复要防的那类问题）。
        全部收口后 ``raw_eta`` 归 0，这里也就归 0（"结束后归零"符合预期）。
        """
        import time as _time

        now = _time.monotonic()
        anchor_value = self._eta_anchor_value
        anchor_at = self._eta_anchor_at
        if anchor_value is None or anchor_at is None or abs(raw_eta - anchor_value) > 1.0:
            # 状态推进（或首次拿到估算）：重设锚点，本轮就从新估算开始倒计时。
            self._eta_anchor_value = raw_eta
            self._eta_anchor_at = now
            return raw_eta
        # 状态没变的间隙：从锚点值减去已流逝的墙钟，给"倒计时"的动感。
        floor = anchor_value * 0.1
        return max(floor, anchor_value - (now - anchor_at))

    def _remaining_device_seconds(self, devices, ctx) -> float:
        """逐设备按当前状态折算「还剩多少秒」并求和（ETA 主计算量）。

        只累加**尚未刷写完成**的设备；已越过 flash（``REBOOT_PENDING`` 起）的设备
        由 :meth:`_tail_eta_seconds` 按主机补回环 + 校验，这里不再重复计。
        """
        if not devices:
            return 0.0
        from firmware_manager.estimates import estimate_device_seconds

        root_text = self.firmware_edit.text()
        root = as_path(root_text) if root_text else None
        # ctx 可能为 None（历史 Job 回看）：与 _eta_text 的兜底口径一致，按默认估。
        fw = self._firmware_bytes(ctx, root) if ctx is not None else 0
        est = estimate_device_seconds(
            firmware_bytes=fw,
            reboot_required=False,  # 重启在 _reboot_eta_seconds 单独计
            settings=ctx.settings if ctx is not None else None,
        )
        total = 0.0
        import time as _time

        now = _time.monotonic()
        for device in devices:
            state = str((device or {}).get("state") or "")
            if self._is_terminal_success(state) or self._is_terminal_failure(state):
                continue
            key = (
                str((device or {}).get("host_id") or ""),
                str((device or {}).get("device_id") or ""),
            )
            since = self._device_state_since.get(key)
            # 已在此阶段耗费的墙钟秒：旧快照缺记录时按 0 算（退回“整段未走”的保守估计）。
            elapsed = max(now - since, 0.0) if since is not None else 0.0
            total += self._device_remaining_seconds(state, est, elapsed)
        return total

    @staticmethod
    def _device_remaining_seconds(state: str, est, elapsed_in_phase: float = 0.0) -> float:
        """单台设备当前状态 → 剩余阶段耗时（秒，不含重启）。

        按 :data:`_FORWARD_CHAIN` 的阶段顺序把各阶段时长相加；**当前所处阶段按真实
        已耗时折算**（``阶段估算 - 已耗秒数``，下限取该阶段的 15%），未来阶段按整段估。
        于是刷写/上传这类长阶段里，这个数字会随墙钟平滑下降，而不是停在旧的
        “半段”假设上、再被倒计时削到 10% 后卡住（现场“剩余 15 秒不动”）。已越过
        flash（``REBOOT_PENDING`` 起）返回 0 —— 那段交给尾段口径接管。

        ``elapsed_in_phase``：设备进入**当前状态**已经耗费的秒数（由
        :attr:`_device_state_since` 推算）；0 表示无记录，按“刚进入本阶段”算。
        """
        upper = str(state or "").upper()
        if MainWindow._is_terminal_success(upper) or MainWindow._is_terminal_failure(upper):
            return 0.0
        p, b, u, f, v = est.preflight, est.backup, est.upload, est.flash, est.verify
        e = max(float(elapsed_in_phase or 0.0), 0.0)

        def _phase_left(estimate: float) -> float:
            # 当前阶段：预估减去已耗时，下限为预估的 15%（阶段比预估更久也不归 0）。
            return max(estimate - e, estimate * 0.15)

        chain = _FORWARD_CHAIN
        if upper not in chain:
            # 非主干中间态：保守按"已过 flash"给校验量级；
            # 完全未知的预 flash 态按整台计。
            return v if upper in _POST_FLASH_STATES else (p + b + u + f + v)
        idx = chain.index(upper)
        if idx <= chain.index("PLAN_GUARD"):
            return p + b + u + f + v
        if idx <= chain.index("DEVICE_LOCK_ACQUIRE"):
            # 预检/锁这类短阶段：保持旧口径（已过半），不按已耗时扰动。
            return 0.5 * p + b + u + f + v
        if idx <= chain.index("BACKUP"):
            return _phase_left(b) + u + f + v
        if idx <= chain.index("UPLOAD_VERIFY"):
            return _phase_left(u) + f + v
        if idx <= chain.index("FLASH_BOUNDARY"):
            return f + v
        if idx <= chain.index("UPGRADING"):
            return _phase_left(f) + v
        # REBOOT_PENDING / REBOOT_DECISION / DEVICE_PRESENCE_PROBE / VERIFYING：
        # 已越过 flash，交给尾段口径（_tail_eta_seconds）按主机计回环 + 校验。
        return 0.0

    def _pending_tail_hosts(self, devices) -> int:
        """「已刷写但尚未收口」的设备分布在几台主机上 —— ETA 尾段的计算单位。

        判据与进度分子**同源**（``_exec_percent >= _FLASH_DONE_PERCENT``）：这些设备
        镜像已经写进卡里，剩下的活儿是**机器级**的（等重启 → 重连 → 重发现 → 校验
        版本），按**主机**计一次，而不是按设备重复计。
        """
        hosts: set[str] = set()
        for device in devices or []:
            state = str((device or {}).get("state") or "")
            if self._is_terminal_success(state) or self._is_terminal_failure(state):
                continue
            if self._exec_percent(state) >= _FLASH_DONE_PERCENT:
                hosts.add(str((device or {}).get("host_id") or ""))
        return len(hosts)

    def _tail_eta_seconds(self, hosts: int, *, concurrency: int) -> float:
        """尾段：``hosts`` 台主机的「等重启 + 重启后版本确认」预计还要多久。

        与 :meth:`_reboot_eta_seconds` 的分工：那边算的是**还没刷完**的设备（其主机
        迟早也要重启一次），这边算的是**已经刷完、正卡在重启/校验**的设备所在主机 ——
        两边的设备集合不重叠（一个 percent < 80，一个 percent >= 80），不会重复计。
        """
        if hosts <= 0:
            return 0.0
        per_host = 0.0
        if self._reboot_eta_enabled():
            # 走 estimates 的公开口径，不在这里硬编码超时与 0.6 —— 见 reboot_wait_seconds
            from firmware_manager.estimates import reboot_wait_seconds

            ctx = self._ctx
            per_host += reboot_wait_seconds(ctx.settings if ctx is not None else None)
        per_host += self._verify_eta_seconds()  # 重连 + 重发现设备 + 校验版本
        return per_host * max(hosts / concurrency, 1.0)

    def _verify_eta_seconds(self) -> float:
        """重启后「重连 + 重发现设备 + 校验版本」的预估秒数（与单台估算**同源**）。

        数值来自 :func:`firmware_manager.estimates.estimate_device_seconds` 的 ``verify``
        阶段，不在这里另写一个常数 —— 那边调了估算，这里必须跟着动。
        """
        from firmware_manager.estimates import estimate_device_seconds

        ctx = self._ctx
        return float(
            estimate_device_seconds(settings=ctx.settings if ctx is not None else None).verify
        )

    def _reboot_eta_seconds(self, remaining_devices: int, *, concurrency: int) -> float:
        """还没刷完的设备里，预计要额外花在**等机器重启回环**上的墙钟秒数。

        只有本批次选了「机器重启」才有这笔开销；没选就是 0（而且真的不会下发 reboot，
        见 ``TaskRunner._reboot_decision``）。按主机折算：``remaining / concurrency``
        台主机各等一次回环。
        """
        if remaining_devices <= 0:
            return 0.0
        if not self._reboot_eta_enabled():
            return 0.0
        from firmware_manager.estimates import reboot_wait_seconds

        ctx = self._ctx
        # 与 ``estimate_device_seconds`` 同一口径（重启通常不会真的耗满超时）。
        per_host = reboot_wait_seconds(ctx.settings if ctx is not None else None)
        hosts_left = max(remaining_devices / concurrency, 1.0)
        return per_host * hosts_left

    def _reboot_eta_enabled(self) -> bool:
        """本次执行是否会在刷写后重启主机（决定 ETA 里要不要算回环时间）。

        看**计划条目**上的盖章（操作员在第 2 步的必选），而不是 Manifest ——
        执行期真正驱动重启的就是它（见 ``TaskRunner._reboot_decision``）。
        """
        document = self._plan_document
        if document is None:
            return False
        return any(getattr(entry, "reboot_after_upgrade", False) for entry in document.plans)

    def _update_manual_table(self, items: list[dict], *, announce: bool = True) -> None:
        rows = [
            (
                str(self._host_address(str(item.get("host_id") or "")) or "-"),
                str(self._device_label(str(item.get("device_id") or "")) or "-"),
                str(item.get("pci_address") or "-"),
                str(item.get("final_state") or "-"),
                str(item.get("error_code") or "-"),
                str(item.get("next_command") or ""),
            )
            for item in items
        ]
        self._fill_table(self.manual_table, rows)
        if items and announce:
            self._set_status(f"⚠ {len(items)} 台设备待人工处置")

    # ================================================================== #
    # 『任务执行』页签（参照 PRD §22 示意图的可视化执行面板）
    # ================================================================== #
    def _on_exec_roster(self, rows: list) -> None:
        """执行前的**初始点名**：先把全部 Task 按初始态铺进『任务执行』页。

        没有这一步，页签要等到第一台设备刷完（``task_done``）才第一次有数据，
        而真实升级里"开始的一分钟内界面空白"会让人以为卡住了。
        """
        _reset_exec_rows(self)
        import time as _time

        now = _time.monotonic()
        self._device_state_since = {}
        for row in rows or []:
            key = (str(row.get("host_id") or ""), str(row.get("device_id") or ""))
            self._exec_rows[key] = dict(row)
            # 初始点名：每台从此刻起算它当前状态（多为 PENDING）的已耗时，
            # 后续 ``_on_task_progress`` 每跨一个状态重新打表。
            self._device_state_since[key] = now
        self._refresh_execution_view_from_rows()

    def _clear_exec_observability(self) -> None:
        """清空本次执行的可视化累加器（开始新一轮执行前调用）。

        三份数据是**同一个生命周期**的：逐设备行、事件流、命令回显。
        只清其中一部分会串台（最典型的是上一次的设备行还在、事件流却空了）。
        """
        _reset_exec_rows(self)
        self._exec_events = {}
        self._exec_records = {}
        self._device_state_since = {}
        self._exec_events_autoswitched = False
        self._refresh_ac_wait_strip()
        if hasattr(self, "execution_command_list"):
            self.execution_command_list.clear()
        if hasattr(self, "log_detail"):
            self.log_detail.clear()

    def _reset_execution_view(self) -> None:
        """开始新一轮执行前：停掉遗留的快照轮询 + 清空『任务执行』页。

        **为什么单靠"清空"不够**（2026-10-05 现场反馈："执行新的一键升级时，任务执行
        界面还残留上一次执行的列表，而不显示当前执行的任务列表"）：

        ``JobSnapshotWorker`` 是在**上一轮 Job 收口时**启动的（见
        :meth:`_start_snapshot_polling`），而它轮询的
        ``<工作区>/logs/<JOB>/progress.json`` 一旦写下就**一直躺在磁盘上**。
        定时器不停的话，它每 ``refresh_interval``（默认 2 秒）就把**上一轮 Job** 的
        设备行重新灌进页面；而新一轮的 Job 级 ``progress.json`` 要等
        ``finalize_job`` 收口才产生 —— 于是整个执行期间（一台设备刷写几分钟、期间
        几乎没有状态推进）页面上看到的**一直是上一次的列表**。

        只清页面的第二个漏洞在 :meth:`_on_snapshot` 里：它无条件把快照写进页面，
        不区分这份快照属于哪一轮。两处一起改才闭环。
        """
        self._stop_snapshot_polling()
        # 逐设备行 / 事件流 / 命令回显是**同一个生命周期**的（见
        # ``_clear_exec_observability``），一起清；``_exec_records`` 不清 ——
        # 它按 task_id 归档、供日志页回显历史命令，日志页的清理归 ``_on_upgrade``。
        _reset_exec_rows(self)
        self._exec_events = {}
        self._exec_events_autoswitched = False
        self._device_state_since = {}
        if hasattr(self, "execution_command_list"):
            self.execution_command_list.clear()
        self._show_execution_events()
        self._refresh_execution_view({})
        self._refresh_ac_wait_strip()

    def _stop_snapshot_polling(self) -> None:
        """停掉并断开快照轮询（新一轮开始前必调；``auto_refresh`` 勾选框状态不变）。

        旧实现刻意不置 ``self._snapshot_worker = None``，于是停止后重新勾选
        「自动刷新」会复用仍持有上一轮 ``job_id`` 的旧 worker，把旧快照回灌进页面。
        现在停止即断开（见 :meth:`_detach_snapshot_worker`），重新开启由
        :meth:`_toggle_auto_refresh` 按当前 Job 新建。
        """
        self._detach_snapshot_worker()

    @staticmethod
    def _exec_device_row(row: dict) -> dict:
        """``_task_row`` 行 → 『任务执行』页可用的设备快照 dict。

        展示态优先取 ``final_state``（业务终态，如 SUCCESS / NO_MATCH），未完成时
        （final_state 为空）退回进行中的 FSM ``state``；补齐 ``_refresh_execution_view``
        会读、而 ``_task_row`` 没有的 ``stage_started_at`` / ``attempt`` 键。
        """
        device = dict(row)
        final_state = str(row.get("final_state") or "")
        state = str(row.get("state") or "")
        device["state"] = final_state or state or "PENDING"
        device.setdefault("stage_started_at", "")
        device.setdefault("attempt", int(row.get("attempt") or 0))
        return device

    # ------------------------------------------------------------------ #
    # 事件流（右栏）：状态概览 + 命令与输出
    # ------------------------------------------------------------------ #
    @staticmethod
    def _render_command_event(summary: str, command: str, output: object) -> str:
        """命令事件 → 明细文本（列表只显示 ``summary``，明细面板看全文）。"""
        text = f"{summary}\n$ {command}"
        if isinstance(output, str) and output.strip():
            text += "\n" + output
        return text

    def _append_exec_event(self, key: tuple[str, str], row: dict) -> None:
        """状态推进一步 → 事件流加一条（"刷写固件 / 校验版本"这类步骤名）。

        **按设备存全量**（列表只显示最近若干条）：某台卡在哪一步要靠它自己的
        完整序列回答；被全局条数截断时，最早的几步会先被挤掉，而那往往正是问题所在。
        """
        state = str(row.get("final_state") or row.get("state") or "")
        text = _exec_state_label(state) if state else "状态更新"
        self._exec_events.setdefault(key, []).append((self._now_text(), text))

    def _append_command_event(
        self, key: tuple[str, str], detail: str, *, failed: bool = False
    ) -> None:
        """一条命令 → 事件流加一条（**列表行用命令色，失败命令标红**）。

        为什么要在列表行上色：右栏是"点完开始升级后一直盯着"的那块屏，一屏几十条里
        只靠文字分辨"刚刚下发了什么、这条成没成"太慢。命令行用 :data:`gui.theme.COLORS`
        里的命令色（琥珀金）+ 加粗，失败的命令行改用失败红 —— 与日志页的着色同一套语义，
        两处看到的是同一个判断。
        """
        summary = detail.splitlines()[0] if detail else "命令"
        self._exec_events.setdefault(key, []).append((self._now_text(), summary))
        item = QListWidgetItem(f"{self._now_text()}　{summary}")
        item.setData(_ROLE_COMMAND_DETAIL, detail)
        item.setData(_ROLE_HOST_ID, key[0])  # 选中时用来自动翻到该主机的日志
        item.setData(_ROLE_DEVICE_ID, key[1])
        item.setForeground(QColor(COLORS["danger"] if failed else COLORS["command"]))
        font = item.font()
        font.setBold(True)
        item.setFont(font)
        self.execution_command_list.addItem(item)
        while self.execution_command_list.count() > 200:
            self.execution_command_list.takeItem(0)
        self._schedule_command_scroll()
        self._autoswitch_to_commands()

    def _show_execution_events(self) -> None:
        """右侧事件流切回「状态概览」。"""
        if hasattr(self, "execution_event_tabs"):
            self.execution_event_tabs.setCurrentIndex(0)

    def _autoswitch_to_commands(self) -> None:
        """第一条命令到达时自动切到「命令与输出」（每台设备只自动切一次）。

        为什么要自动切：用户点完"开始升级"就盯着这个面板等动静，而"状态概览"在
        第一次状态变化前只有一排"等待中"。让首批命令自己把面板翻过去，
        比让他先怀疑工具坏了、再去点第二个页签要好。
        """
        if self._exec_events_autoswitched:
            return
        self._exec_events_autoswitched = True
        if hasattr(self, "execution_event_tabs"):
            self.execution_event_tabs.setCurrentIndex(1)

    def _on_exec_command_selected(self, current, _previous=None) -> None:
        """选中一条命令 → 在详情面板显示完整命令与输出，并把日志页切到那台主机。

        **为什么要连日志页一起联动**：光看一条命令看不出上下文 —— 用户真正的
        下一句永远是"这台机器上前后还发生了什么"。命令项上带着 ``host_id``，
        选中即把日志过滤器切到该主机（日志页此时还没加载 Job 的话只是设了过滤器，
        切过去照样生效）。
        """
        if current is None or not hasattr(self, "log_detail"):
            return
        host_id = str(current.data(_ROLE_HOST_ID) or "")
        # **先切主机、后写详情**：切主机会触发 `_render_log_view` → `setPlainText`，
        # 光标一动就经 `cursorPositionChanged` → `_on_log_line_selected` 把详情面板
        # 改写成"日志页当前那一行"。顺序反了的话，用户点一条命令，看到的却是日志页
        # 随便哪一行（甚至分桶标题）—— 点击的意图必须**最后**落笔。
        if host_id:
            self._focus_log_on_host(host_id)
        # 回显取 **CommandDetail** 这个 role（不能用 UserRole —— 那是 host_id，
        # 见 :data:`_ROLE_COMMAND_DETAIL` 的注释）；缺数据时退回列表行文本。
        detail = current.data(_ROLE_COMMAND_DETAIL) or current.text()
        self.log_detail.setPlainText(str(detail))

    @staticmethod
    def _now_text() -> str:
        from datetime import datetime

        return datetime.now().strftime("%H:%M:%S")

    @classmethod
    def _exec_percent(cls, state: str) -> int:
        """设备状态 → 进度百分比（『任务执行』页的「进度」列）。

        口径：**终态**一律 100%；其余按 :data:`_FORWARD_CHAIN` 里的下标线性推进，
        但**封顶 99%** —— 没到终态就不算"完成"，否则「验证中」会显示成 100%，
        与"重启完还要验证固件是否刷写成功才算成功"冲突（用户口径）。
        那张链与 §14 主干同序（``PENDING → … → VERIFYING``），所以"越往后越接近
        完成"这个直觉与真实流程一致 —— 不需要另维护一份阶段权重表。

        进度只增不减：一旦越过 flash，即使状态回退也不把百分比降回去，
        否则会让人误以为"这台还没开始"。

        重启期间（``REBOOT_PENDING`` / ``REBOOTING``）明确停在 80%：状态显示
        「等待重启 / 重启中」而不是"主机不可达"，进度也不满 —— 等重启完并验证通过
        才跳到 100%。
        """
        upper = str(state or "").upper()
        if cls._is_terminal_success(upper) or cls._is_terminal_failure(upper):
            return 100
        if upper in _FORWARD_CHAIN:
            total = len(_FORWARD_CHAIN) - 1
            return min(round(100 * _FORWARD_CHAIN.index(upper) / total), 99)
        # 不在主干上的中间态：按"已越过 flash"给一个高位值。
        return 80 if upper in _POST_FLASH_STATES else 0

    @classmethod
    def _overall_progress_percent(cls, devices) -> int:
        """逐设备 :meth:`_exec_percent` 汇总成整体百分比（0-100，底部进度条用）。

        取平均值用地板除：宁慢半拍不回退，单台设备也能在预检/传送/刷写各阶段
        看到条在动，而不是旧台数口径那样在 flash 返回前一直停在 0%。
        """
        percents = [cls._exec_percent(str(row.get("state") or "")) for row in devices or []]
        if not percents:
            return 0
        return sum(percents) // len(percents)

    @classmethod
    def _reboot_state_overrides(cls, devices) -> dict[str, str]:
        """同机重启一致性：``{device_id: <本机当前重启段>}`` 的**展示态覆盖表**。

        只覆盖一种行：**本机重启已经下发，而它还显示「等待重启」**的那些设备。
        它们真实的处境是"本机统一重启已发生，本设备排在兄弟卡后面收口"，
        显示成「等待重启」会让现场以为机器还没重启（用户口径：这时候应该都是「重启中」）。

        判据（两条同时成立）：

        * 该设备状态是 ``REBOOT_PENDING``（"等本机其他设备一起重启"的挂起点）；
        * 同一主机上**存在**一条"重启已下发"的证据（:data:`_REBOOT_ISSUED_STATES`
          里的状态，或已升级成功）。

        覆盖成**哪一段**由 :data:`_REBOOT_PHASE_RANK` 取本机最靠后的那个重启状态：
        AC 路径下 ``REBOOTING`` 是"等现场拔电"、``WAIT_REBOOT`` 是"已确认断电"，
        硬编成前者会让兄弟卡在主机已断电后仍一直喊「等待AC掉电」（2026-10-24 现场
        JOB-20261024T010313）。同机一条重启状态都没有时（例如兄弟卡已成功）退回
        ``"REBOOTING"``，与旧口径逐字一致。

        反例（**不**覆盖，避免把对的显示改错）：

        * 本机全部设备都还在 ``REBOOT_PENDING`` → 重启尚未下发，"等待重启"是对的；
        * 本机有失败设备（Core 会跳过重启）→ 兄弟设备不该被显示成"重启中"；
        * 已在 ``VERIFYING`` 的设备 → 它早就过了重启那一步，不该被拉回"重启中"。
        """
        issued_hosts: set[str] = set()
        phase_by_host: dict[str, str] = {}
        for device in devices or []:
            row = device or {}
            state = str(row.get("state") or "").upper()
            host_id = str(row.get("host_id") or "")
            if state in _REBOOT_ISSUED_STATES or cls._is_terminal_success(state):
                issued_hosts.add(host_id)
            # 记下"本机重启走到哪一段"：兄弟卡要跟上**这一段**，而不是硬编重启第一段。
            rank = _REBOOT_PHASE_RANK.get(state)
            if rank is not None:
                current = phase_by_host.get(host_id)
                if current is None or rank > _REBOOT_PHASE_RANK[current]:
                    phase_by_host[host_id] = state
        if not issued_hosts:
            return {}
        overrides: dict[str, str] = {}
        for device in devices or []:
            row = device or {}
            if str(row.get("state") or "").upper() != "REBOOT_PENDING":
                continue
            host_id = str(row.get("host_id") or "")
            if host_id not in issued_hosts:
                continue
            device_id = str(row.get("device_id") or "")
            if device_id:
                overrides[device_id] = phase_by_host.get(host_id, "REBOOTING")
        return overrides

    def _execution_lookup_hostnames(self, host_ids: set) -> dict[str, tuple[str, str]]:
        """``host_id`` → (展示名, 机器 IP)（来自 :class:`HostRow`），缺失时退回原 id。

        查询键是 ``HostRow.host_id``：曾经写成 ``HostRow.id`` —— ORM 上没有这个属性，
        每次都抛 AttributeError 被静默落到回退分支，界面上「服务器」列永远
        显示 srv-002 这类内部主键，「机器 IP」更是无从谈起。
        """
        wanted = {str(h) for h in host_ids if h}
        if self._ctx is None or not wanted:
            return {str(h): (str(h), "—") for h in host_ids if h}
        try:
            from firmware_manager.database.orm import HostRow

            with self._ctx.db.session() as session:
                rows = session.query(HostRow).filter(HostRow.host_id.in_(wanted)).all()
                return {
                    row.host_id: (row.hostname or row.host_id, row.address or "—") for row in rows
                }
        except Exception:  # noqa: BLE001 - DB 暂时不可达不应让 UI 崩
            return {h: (h, "—") for h in wanted}

    def _execution_lookup_device_labels(self, device_ids: set[str]) -> dict[str, str]:
        """``device_id`` → **产品型号**（『任务执行』页「产品型号」列的数据源）。

        优先查产品型号配置表（``config/products.yaml``）：按设备的 ``vendor:device``
        PCI ID 命中 ``ProductModel.pci_ids``（硬件直接上报，最可靠），退而按厂商 /
        型号名归一匹配；命中即取表里的型号名（如 ``3260-10i``），再过
        :meth:`_product_label` 拼成「厂商 型号」（``Linkdata 3260-10i``）——
        现场就是照厂商清单这么念的，只给型号名对不上。

        表里查不到（型号未登记）才退回设备行自己的 ``厂商 / 型号``：宁可显示得粗一点，
        也不要让单元格空着 —— 那会让人误以为这台卡没被发现。

        不能复用 host 粒度的归并（``host_id → 该主机第一台设备的型号``）：一台主机多卡时
        会把"该主机第一台设备的型号"套到所有行上，型号张冠李戴。
        """
        wanted = {d for d in device_ids if d}
        if self._ctx is None or not wanted:
            return {}
        try:
            from firmware_manager.database.orm import DeviceRow
            from firmware_manager.product_scope import product_aware_label

            with self._ctx.db.session() as session:
                rows = session.query(DeviceRow).filter(DeviceRow.device_id.in_(wanted)).all()
                products = self._execution_catalog_products()
                labels: dict[str, str] = {}
                for row in rows:
                    # 命中产品且配了 display_vendor 时按产品口径洗厂商（否则硬件自报会漏
                    # 真名）；没命中时退回设备自报的厂商 / 型号 —— 与设备页 matched_label 同一口径。
                    product = self._matched_product_for_device(row, products)
                    label = product_aware_label(product, row_vendor=row.vendor, row_model=row.model)
                    if label:
                        labels[row.device_id] = label
                return labels
        except Exception:  # noqa: BLE001
            return {}

    def _execution_catalog_products(self) -> tuple:
        """已加载且**启用**的产品型号（``ProductModel`` 元组）；读不到返回空元组。

        **读盘而非读界面控件**：执行页可能在配置表尚未载入时被刷新（历史 Job 回看），
        此时按控件取值会拿到半截数据。读盘最坏是这一次退回到"厂商 / 型号"显示。

        **排除 ``enabled: false`` 的行**：本方法的输出交给
        :meth:`_matched_product_for_device` 做设备 → 产品命中，而那是
        :meth:`~firmware_manager.catalog.ProductCatalog.find_device_product` 的一份**平行实现**
        （为了在上百次刷新里避免重建 ``ProductCatalog`` 而手写循环）。两边必须同口径：
        留着停用行，执行页会把一张已停用的卡**命名成那个型号**（还拿它的
        ``display_vendor`` 洗厂商名），而计划页、扫描页都说"它不在范围里"——
        两个页面各说一套，正是本项目最难查的那类错。

        **按 ``(路径, mtime_ns, 大小)`` 缓存**：本方法在『任务执行』页**每次刷新**时
        都被调用，而一次刷写会产生上百次刷新；实测 ``load_catalog()`` 单次 25ms
        （工作区落在同步盘 / 杀软监控目录时更慢，本机工作区正是同步目录），累积起来
        就是"升级期间界面发涩"。缓存键带上 mtime 与大小，用户改完配置表**下一次
        立刻生效** —— 缓存不会让改动"看不见"。
        """
        try:
            from firmware_manager.catalog import load_catalog

            path = self._catalog_path()
            try:
                stat = path.stat()
                key = (str(path), stat.st_mtime_ns, stat.st_size)
            except OSError:
                # 文件暂时读不到（被同步客户端短暂锁住）：不做缓存，每次重试。
                return tuple(load_catalog(path).enabled_products)
            cache = getattr(self, "_catalog_cache", None)
            if cache is not None and cache[0] == key:
                return cache[1]
            products = tuple(load_catalog(path).enabled_products)
            self._catalog_cache = (key, products)
            return products
        except Exception:  # noqa: BLE001 - 表坏了不该让执行页刷新失败
            return ()

    @staticmethod
    def _matched_product_for_device(row, products: tuple):
        """设备行 → **命中的产品对象**（未命中返回 ``None``）。

        PCI 分支取**精度最高**的一条：子系统对上的（4 分）盖过只对 ``vendor:device``
        的（2 分），子系统冲突的行直接出局。判据必须与
        :meth:`~firmware_manager.catalog.ProductCatalog.find_device_product` 一致，
        否则"设备页显示 8i、计划页显示 16i"这种自相矛盾迟早出现。

        返回**对象**而非型号名，是为了让调用方拿到产品的 ``display_vendor`` 口径
        （客户界面洗厂商名要用它）；只要型号名走 :meth:`_product_name_for_device`。
        """
        if not products:
            return None
        pci_vendor = getattr(row, "pci_vendor_id", None)
        pci_device = getattr(row, "pci_device_id", None)
        if pci_vendor and pci_device:
            best = None
            best_level = 0
            for product in products:
                level = product.pci_match_level(
                    pci_vendor_id=pci_vendor,
                    pci_device_id=pci_device,
                    subsystem_vendor_id=getattr(row, "subsystem_vendor_id", None),
                    subsystem_device_id=getattr(row, "subsystem_device_id", None),
                )
                if level > best_level:
                    best, best_level = product, level
            if best is not None:
                return best
        vendor = (getattr(row, "vendor", "") or "").strip().lower()
        model = (getattr(row, "model", "") or "").strip().lower()
        if model:
            for product in products:
                if product.model.strip().lower() == model and (
                    not vendor or product.vendor.strip().lower() == vendor
                ):
                    return product
        return None

    @staticmethod
    def _product_name_for_device(row, products: tuple) -> str:
        """设备行 → 产品型号名（命中产品表则用表里的名字，否则空串）。

        判据见 :meth:`_matched_product_for_device`（同一份实现，只是取型号名）。
        """
        product = MainWindow._matched_product_for_device(row, products)
        return product.model if product is not None else ""

    @staticmethod
    def _is_terminal_success(state: str) -> bool:
        """终态是否算『成功』。

        同时认理想名 ``DONE`` 与 Core 真实名 ``SUCCESS``：旧快照词表用前者，
        而现在由 ``task_done`` 喂进来的是 :class:`TaskFsmState` / :class:`FinalState` 的
        真实取值（成功是 ``SUCCESS``）。
        """
        return state.upper() in {"DONE", "SUCCESS"}

    @staticmethod
    def _is_terminal_failure(state: str) -> bool:
        """终态是否算『失败』（未能完成刷写的各类出口）。

        覆盖 Core 的真实终态：除原有的 FAILED / ABORTED / BLOCKED / ``*_FAILED`` 外，
        还包括 ``NO_MATCH`` / ``UNSUPPORTED`` / ``STALE_PLAN`` / ``DEVICE_LOST`` /
        ``HOST_UNREACHABLE``。
        """
        upper = state.upper()
        if upper in {
            "FAILED",
            "ABORTED",
            "BLOCKED",
            "NO_MATCH",
            "UNSUPPORTED",
            "STALE_PLAN",
            "DEVICE_LOST",
            "HOST_UNREACHABLE",
        }:
            return True
        return upper.endswith("_FAILED")

    # ================================================================== #
    # 报告 / Dashboard
    # ================================================================== #
    def _hostnames(self) -> dict[str, str]:
        """``host_id`` → 展示用主机名（报告样例展示人类可读名，§20）。

        只作展示：库内无主机记录时回退空表，Reporter 会退回显示 ``host_id`` ——
        缺一个展示名不该让报告生不出来。
        """
        from sqlalchemy.exc import SQLAlchemyError

        from firmware_manager.database.orm import HostRow

        if self._ctx is None:
            return {}
        try:
            with self._ctx.db.session() as session:
                return {
                    row.host_id: row.hostname
                    for row in session.query(HostRow).all()
                    if row.hostname
                }
        except SQLAlchemyError:
            # 只吞数据库自身的错误。HostRow 上并没有 id 属性；取错属性抛的
            # AttributeError **必须穿透** —— 2026-10 P0-1 正是被这里的宽捕获降级成
            # “合法的空表”，于是 3300+ 条用例没有一条发现报告里的主机名全丢。
            return {}

    def _on_report(self) -> None:
        if self._ctx is None or not self._current_job_id:
            self._warn("还没有可出报告的 Job")
            return
        from firmware_manager.core.report.conservation import check_conservation
        from firmware_manager.core.report.reporter import Reporter

        tasks = self._ctx.repo.tasks_of_job(self._current_job_id)
        if not tasks:
            self._warn("该 Job 没有 Task，拒绝凭空生成报告")
            return
        # 独立分母：与 tasks 不同来源的已落库 Task 数（去重 device_id 投影，Task 主键
        # 即 (job_id, device_id)）。用 len(tasks) 当分母是恒真式（修复前的缺陷）。
        expected_total = len(self._ctx.repo.device_ids_in_job(self._current_job_id))
        conservation = check_conservation(
            tasks, expected_total=expected_total, denominator="repository.device_ids_in_job"
        )
        if not conservation.ok:
            self._warn(
                f"计数不守恒（{conservation.counted}/{conservation.total}），"
                "拒绝生成看起来完整的报告（约束 11）"
            )
            return
        job = self._ctx.repo.get_job(self._current_job_id)
        if job is None:
            self._warn("库内找不到该 Job")
            return
        hostnames = self._hostnames()
        try:
            produced = Reporter(
                layout=self._ctx.layout, settings=self._ctx.settings, hostnames=hostnames
            ).render(job=job, tasks=tasks, conservation=conservation)
        except Exception as exc:  # noqa: BLE001 - 报告失败要可见
            self._warn(f"报告生成失败：{exc}")
            return
        for path in produced:
            self._log(f"报告：{path}")
        self._set_status("报告已生成")
        self._exec_set_step(4)  # ⑤ 生成报告

    def _manual_scope_job(self, jobs: list) -> str | None:
        """「待人工处置」统计哪个 Job：优先**当前 Job**（操作员正在看的那次），否则最新一个。

        "待人工处置"没有"已处置"标记，所以口径必须是**一个 Job 的范围内**才有意义 ——
        把历史上所有 Job 的高危设备累加，数字只会越滚越大且无法消账。
        """
        if self._current_job_id and any(job.job_id == self._current_job_id for job in jobs):
            return self._current_job_id
        return jobs[0].job_id if jobs else None

    def _manual_entries_for_job(self, job_id: str | None) -> list[dict]:
        """某 Job 的「待人工处置」清单（**库口径**，与报告 / 进度快照同源）。

        **为什么要读库，而不是数界面上那张 ``manual_table`` 的行数**：那张表只在
        "轮询 ``progress.json``"的旧链路上被填过，而执行期的界面走的是**信号驱动**的
        新链路（``_refresh_execution_view_from_rows`` 显式传 ``manual_actions: []``）——
        于是日志里明明打了"转人工介入"，Dashboard 的「待人工处置」却永远是 0。

        库里的 ``final_state`` / ``error_code`` 才是权威，而且执行结束、窗口重开之后
        依然查得到（进度文件可能已被清理）。判定委托
        :func:`~firmware_manager.core.state.progress.manual_items_of_tasks` ——
        与报告、进度快照**同一个函数**，三处口径不会漂。
        """
        if self._ctx is None or not job_id:
            return []
        from firmware_manager.core.state.progress import manual_items_of_tasks

        try:
            tasks = self._ctx.repo.tasks_of_job(job_id)
        except Exception:  # noqa: BLE001 - 统计失败不该崩界面
            return []
        return [item.to_payload() for item in manual_items_of_tasks(job_id, tasks)]

    def _manual_entries_from_exec_rows(self) -> list[dict]:
        """执行期（**内存态**）的待人工处置清单 —— 不读库，避免与执行器争 WAL 锁。

        与 :meth:`_manual_entries_for_job`（库口径）共用同一个判定函数
        :func:`~firmware_manager.core.state.progress.needs_manual_intervention`，
        所以"执行中"与"执行完"看到的清单口径一致，只是数据源不同。
        """
        from firmware_manager.core.state.progress import (
            needs_manual_intervention,
            next_command_for,
        )

        items: list[dict] = []
        for row in (self._exec_rows or {}).values():
            state = str(row.get("final_state") or row.get("state") or "")
            code = str(row.get("error_code") or "")
            if not needs_manual_intervention(final_state=state, error_code=code):
                continue
            device_id = str(row.get("device_id") or "")
            # Job 标识优先取**本行携带**的（``_task_row`` 已带入），否则执行期
            # （全部跑完前 ``_current_job_id`` 还是上一轮/空）会拼出指向错 Job 的命令。
            job_id = str(row.get("job_id") or self._current_job_id or "<job_id>")
            items.append(
                {
                    "host_id": str(row.get("host_id") or ""),
                    "device_id": device_id,
                    "pci_address": str(row.get("pci_address") or ""),
                    "final_state": state,
                    "error_code": code,
                    "next_command": next_command_for(job_id, device_id, code),
                }
            )
        return items

    def _set_stats(self, values: dict[str, str]) -> None:
        """刷新 Dashboard 四张卡片（键缺失时显示 ``—``，而不是留着上一轮的旧数字）。"""
        states = {
            "hosts": "info",
            "devices": "info",
            "jobs": "info",
            # 待人工处置 > 0 要显眼：这类设备等的是"人去看一眼"，不是自动重试。
            "manual": "bad" if values.get("manual") not in (None, "", "0", "—") else "ok",
        }
        for key, label in self.stat_labels.items():
            label.setText(values.get(key, "—"))
            card = getattr(self, "stat_cards", {}).get(key)
            if card is not None:
                card.set_value(values.get(key, "—"), state=states.get(key, "info"))

    # ================================================================== #
    # 计划文件保存
    # ================================================================== #
    def _on_save_plan(self) -> None:
        """把 Device 页的动作编辑落盘为同一份计划文件（§11.3 单一真相源）。

        **只允许改 ``action``（UPGRADE ↔ SKIP）**：改 ``target_version`` /
        ``firmware_id`` / ``pci_address`` 属无效编辑，Core 会在执行期判 ``STALE_PLAN``。
        与其让用户改完被拒，不如在界面上就不给入口 —— 错误的目标版本正确修法是
        改仓库后重新生成计划。
        """
        if self._plan_document is None or self._plan_path is None:
            self._warn("还没有可保存的计划")
            return
        from firmware_manager.core.planner.document import dump_plan

        actions = self._collect_table_actions()
        if actions is None:
            return

        entries = []
        for entry in self._plan_document.plans:
            new_action = actions.get((entry.host_id, entry.device_id))
            if new_action is None or new_action == entry.action.value:
                entries.append(entry)
                continue
            from firmware_manager.constants import PlanAction

            entries.append(entry.model_copy(update={"action": PlanAction(new_action)}))

        document = self._plan_document.model_copy(update={"plans": entries})
        # 摘要必须随动作变化重算：``upgrade_planned`` 是确认对话框的依据，
        # 沿用旧值会提示"99 台将被刷写"而实际只刷 3 台。
        from firmware_manager.core.planner.planner import UpgradePlanner

        summary = UpgradePlanner._summarize(entries)  # noqa: SLF001 - 同一事实的唯一来源
        document = document.model_copy(update={"summary": summary})

        target = dump_plan(document, self._plan_path)
        self._plan_document = document
        self._log(
            f"计划已更新：{target}（待刷写 {summary.upgrade_planned} 台，"
            f"跳过 {summary.devices_total - summary.upgrade_planned} 台）"
        )
        self._set_status("计划已更新")

    def _collect_table_actions(self) -> dict[tuple[str, str], str] | None:
        """读取 Device 页动作列的选择（改回原值即视为无改动）。

        ``device_id`` 已经不占列了（那一列改显示机器 IP），身份从单元格的数据位
        里取 —— 拿 IP 当 device_id 会把整份计划改成空。
        """
        table = self.devices_table
        result: dict[tuple[str, str], str] = {}
        for row in range(table.rowCount()):
            host_item = table.item(row, _DEVICE_HOST_COLUMN)
            ip_item = table.item(row, _DEVICE_IP_COLUMN)
            combo = table.cellWidget(row, _DEVICE_ACTION_COLUMN)
            if host_item is None or ip_item is None:
                continue
            host_id = str(host_item.data(_ROLE_HOST_ID) or host_item.text())
            device_id = str(ip_item.data(_ROLE_DEVICE_ID) or "")
            if not device_id or not isinstance(combo, QComboBox):
                continue
            # 取 ``itemData``（英文原值）而不是 ``currentText()``（中文）：计划文件里
            # 的动作必须是 ``PlanAction`` 的取值，写中文进去执行期会判计划无效。
            value = combo.currentData()
            if value is None:
                value = combo.currentText()
            result[(host_id, device_id)] = str(value)
        return result

    # ================================================================== #
    # 表格工具
    # ================================================================== #
    def _fill_table(self, table: QTableWidget, rows: list[tuple[str, ...]]) -> None:
        """整表替换。

        **填表期间必须关掉排序**：``setSortingEnabled(True)`` 时每插一行都会立刻
        重排，行号与内容会在填充过程中错位（填完看着对、中途抓到的却是错的行）。
        """
        sorting = table.isSortingEnabled()
        if sorting:
            table.setSortingEnabled(False)
        table.setRowCount(0)
        for row in rows:
            self._append_row(table, row, scroll=False)
        if sorting:
            table.setSortingEnabled(True)
        # 整表填充只滚**一次**：``scrollToBottom`` 每次要逼 ``QTableView`` 重算布局
        # （实测 3.0–4.2 ms/次），逐行滚是纯浪费；填完滚一次与旧行为最终可视状态一致。
        table.scrollToBottom()

    def _append_row(
        self, table: QTableWidget, row: tuple[str, ...], *, scroll: bool = True
    ) -> None:
        index = table.rowCount()
        table.insertRow(index)
        for column, value in enumerate(row):
            # 单元格构造统一走 ``_table_item``：整表填充与『任务执行』页的
            # 就地增量更新必须给出逐字一致的单元格（见 gui/refresh.py）。
            table.setItem(index, column, _table_item(str(value)))
        if scroll:
            table.scrollToBottom()

    def _attach_estimates(self, rows: list[dict]) -> list[dict]:
        """给设备行补上 ``estimate_seconds``（单台预估耗时）。

        按**产品**缓存：一次升级里同一型号的卡耗时基本相同，逐行重算等于把
        同一份 manifest 读 N 遍（1000 台就是 1000 次文件读 + 哈希）。
        """
        cache: dict[str, int] = {}
        keys = self.products_combo.selected_keys()
        for row in rows:
            key = str(row.get("product_key") or "")
            if not key and self._catalog is not None:
                product = self._catalog.find_device_product(
                    vendor=row.get("vendor"),
                    model=row.get("model"),
                    only=keys,
                    pci_vendor_id=row.get("pci_vendor_id"),
                    pci_device_id=row.get("pci_device_id"),
                    subsystem_vendor_id=row.get("subsystem_vendor_id"),
                    subsystem_device_id=row.get("subsystem_device_id"),
                )
                key = product.key if product is not None else ""
            if key not in cache:
                cache[key] = self._estimate_for_product(key)
            row["estimate_seconds"] = cache[key]
        return rows

    def _estimate_for_product(self, key: str) -> int:
        """某产品当前选定版本的预估单台耗时（秒）。"""
        from firmware_manager.estimates import estimate_device_seconds

        ctx = self._ctx
        root = as_path(self.firmware_edit.text())
        product = self._catalog.get(key) if self._catalog is not None and key else None
        version = self._selected_versions.get(key) if key else None

        size = 0
        # 重启回环按**操作员在这一行的选择**计（与执行期同源），不读 Manifest ——
        # 否则"选了不重启"的机器仍会被算上 6 分钟的重启等待。
        reboot = self._reboot_after_of(key) if key else False
        if ctx is not None and root is not None and product is not None and version:
            manifest = self._manifest_of(ctx, root, product, version)
            if manifest is not None:
                try:
                    size = ctx.firmware_repo_at(root).locate(manifest).stat().st_size
                except Exception:  # noqa: BLE001 - 取不到大小就按 0 估
                    size = 0
        return estimate_device_seconds(
            firmware_bytes=size,
            reboot_required=reboot,
            settings=ctx.settings if ctx is not None else None,
        ).total

    def _host_address(self, host_id: str) -> str:
        """主机 ID → 清单里的地址（IP 或主机名）。

        界面只认 IP：内部主键（``srv-002``）对人没有意义，现场报障时说的都是
        "172.17.236.107 那台"。读不到清单就退回主机 ID —— 留空会让人以为地址没配。
        """
        if not host_id:
            return ""
        if host_id not in self._host_labels:
            self._refresh_host_labels()
        return self._host_labels.get(host_id) or host_id

    def _fill_device_table(self, rows: list[dict]) -> None:
        """设备表：扫描行与计划行**同一张表**，靠 ``planned`` 区分能给多少列。

        扫描行只有硬件现场（类型 / 厂商 / 型号 / 当前版本）：目标版本与动作要等
        匹配完固件仓库才有，硬填空格会让人以为取值失败，所以写「待生成计划」。

        **整表重建包在 ``setUpdatesEnabled(False)`` 里**：否则每次 ``insertRow`` /
        ``setItem`` / ``setCellWidget`` 都可能触发布局与重绘。128 台设备实测约 66 ms
        （2026-10-29），而勾选产品型号会走到这里，所以这条直接影响手感。
        用 try/finally 而不是"末尾恢复"：中途抛异常时表格必须回到可更新状态，
        否则整张设备页从此不再刷新 —— 那比慢严重得多。
        """
        table = self.devices_table
        was_updating = table.updatesEnabled()
        table.setUpdatesEnabled(False)
        try:
            table.setRowCount(0)
            rows = self._attach_estimates([dict(row) for row in rows])
            for data in rows:
                planned = bool(data.get("planned"))
                index = table.rowCount()
                table.insertRow(index)
                # 「厂商 / 型号」列：命中所选产品（按 PCI ID）时用**产品表口径**的名字，
                # 否则用设备自报的厂商 / 型号 —— 两者不一致时把设备自报值挂进 tooltip，
                # 免得"表格写着 2230-18i、厂商工具其实报的是别的"这种对不上无处可查。
                reported = self._product_label(data.get("vendor"), data.get("model"))
                # 没命中活型号时（如产品被注释）的兜底：按全局脱敏表洗掉自报厂商真名，
                # 免得设备表正文与 tooltip 漏回客户（matched_label 已在过滤阶段洗时这里幂等）。
                reported = _mask_display_label(reported, self._log_vendor_mask)
                maker = str(data.get("matched_label") or reported)
                maker_tip = ""
                if maker != reported:
                    maker_tip = (
                        f"已按所选产品显示为「{maker}」；设备自报：{reported or '（读不到）'}"
                    )
                action = str(data.get("action") or "")
                host_id = str(data.get("host_id") or "")
                values = (
                    host_id,
                    self._host_address(host_id),
                    data.get("pci_address", ""),
                    _device_type_label(data.get("device_type")),
                    maker,
                    data.get("firmware_version") or data.get("current_version") or "",
                    data.get("target_version", ""),
                    _estimate_text(data.get("estimate_seconds"), planned=planned),
                    _action_label(action),
                    _risk_label(data.get("risk_level")),
                    data.get("reason", ""),
                )
                for column, value in enumerate(values):
                    # 动作列下面一定会被 setCellWidget 盖住（下拉或"待生成计划"标签），
                    # 而 QLabel 背景透明、盖不住 item 文本 —— 若这里再写 _cell_or_dash 的
                    # "—"，破折号会从"待生成计划"背后透出来造成重叠。动作列留空即可。
                    text = "" if column == _DEVICE_ACTION_COLUMN else _cell_or_dash(value)
                    table.setItem(index, column, QTableWidgetItem(text))
                if maker_tip:
                    maker_item = table.item(index, _DEVICE_HEADERS.index("厂商 / 型号"))
                    if maker_item is not None:
                        maker_item.setToolTip(maker_tip)
                # device_id 与 host_id 挂进单元格数据位：表里看不到，但「保存计划」
                # 必须按 (host_id, device_id) 回写条目（§11.3）。
                host_item = table.item(index, _DEVICE_HOST_COLUMN)
                if host_item is not None:
                    host_item.setData(_ROLE_HOST_ID, host_id)
                ip_item = table.item(index, _DEVICE_IP_COLUMN)
                if ip_item is not None:
                    ip_item.setData(_ROLE_DEVICE_ID, str(data.get("device_id") or ""))
                    ip_item.setToolTip(
                        f"{ip_item.text()}（清单里的地址，仅用于连接与展示；"
                        "设备身份仍以 BDF/序列号为准）"
                    )
                if planned:
                    table.setCellWidget(index, _DEVICE_ACTION_COLUMN, self._action_combo(action))
                else:
                    table.setCellWidget(index, _DEVICE_ACTION_COLUMN, self._pending_action_label())
                self._annotate_device_row(index, data, planned=planned)
        finally:
            table.setUpdatesEnabled(was_updating)

    def _pending_action_label(self) -> QWidget:
        label = QLabel(_PENDING_PLAN)
        label.setToolTip("执行「② 生成计划」后，这里会出现 UPGRADE / SKIP 下拉")
        return label

    def _annotate_device_row(self, index: int, data: dict, *, planned: bool) -> None:
        """给"取不到值"的单元格写清**为什么**，而不是留一个空格让人猜。"""
        table = self.devices_table
        target_column = _DEVICE_HEADERS.index("目标版本")
        hints = {
            _DEVICE_HEADERS.index("BDF"): (
                "BDF 由目标机 lspci / 厂商工具读出；为空说明本次未扫到该设备"
                "（见主机页 SSH 状态与日志里的 adapter 报错）"
            ),
            _DEVICE_HEADERS.index("当前版本"): (
                "当前版本由厂商工具（storcli/arcconf/ps3cli…）读出；"
                "为空通常是目标机缺该工具，或该工具的字段正则对不上"
            ),
            target_column: "目标版本来自固件仓库匹配；为空说明仓库里没有匹配的包（看计划日志）",
        }
        for column, tip in hints.items():
            item = table.item(index, column)
            if item is None:
                continue
            if item.text() == "—" or (column == target_column and not planned):
                item.setToolTip(tip)
        estimate = table.item(index, _DEVICE_HEADERS.index("预估耗时"))
        if estimate is not None:
            seconds = data.get("estimate_seconds")
            if seconds:
                from firmware_manager.estimates import estimate_device_seconds

                detail = estimate_device_seconds(
                    firmware_bytes=int(data.get("firmware_bytes") or 0),
                    reboot_required=bool(data.get("reboot_required")),
                    settings=self._ctx.settings if self._ctx is not None else None,
                )
                estimate.setToolTip(
                    f"单台口径：{detail.render()}\n"
                    "估算只用于排队与分批；实际耗时受目标机负载与网络影响。"
                )
            else:
                estimate.setToolTip("先选好产品型号与固件版本，这里会给出单台预估耗时")

    def _action_combo(self, action: str) -> QWidget:
        """动作下拉：仅 UPGRADE / SKIP 可编辑（§11.3 可编辑边界）。

        非 UPGRADE/SKIP 的动作（BLOCK / NO_MATCH / UNSUPPORTED）由 Core 判定，
        不提供下拉 —— 把它们放进选项会让用户以为"可以把不支持的卡改成要刷"。

        下拉项**显示中文、携带英文**（``itemData``）：现场看到的是「升级 / 跳过」，
        而 :meth:`_collect_table_actions` 回写计划文件时取的是 ``currentData()`` 的
        英文原值 —— Core 只认 ``PlanAction.UPGRADE``，中文进了计划文件执行期会判
        计划无效。两值分离（显示 / 数据）而不是靠一张字典反查，避免哪天加了别名
        之后中文猜不回英文。
        """
        if action in _READONLY_ACTIONS:
            label = QLabel(_action_label(action))
            label.setToolTip(f"该动作由 Core 判定（匹配结果 / 版本比较），不可编辑：{action}")
            return label
        combo = QComboBox()
        for value in _EDITABLE_ACTIONS:
            combo.addItem(_action_label(value), value)
        index = combo.findData(action)
        combo.setCurrentIndex(index if index >= 0 else 0)  # 未知动作退到首项（升级）
        return combo

    def _device_empty_hint(self, query: str) -> str:
        """空表时告诉用户"为什么空、下一步点哪儿"。

        **按本次扫描的真实失败原因给指引**：扫描过一轮却一台没认出来时，
        "没有设备数据"和"目标机缺厂商工具"在界面上长得一模一样 ——
        而后者只要点一下「固件及工具传送」就能解决。有结论就直接说出来，
        别让用户自己去翻日志。
        """
        if query:
            return (
                f"没有匹配「{query}」的设备。过滤是子串匹配（BDF / 型号 / 主机 / IP / 版本 / 动作），"
                "清空过滤框即可看全部。"
            )
        if self._hidden_unregistered_rows:
            # 表里空、可扫描**确实扫到了卡** —— 这句必须排在失败归因前面：
            # 否则会拿上一次的失败明细去解释一个"被自己藏起来"的空表。
            return (
                self._hidden_unregistered_note()
                + "\n这类卡扫描能扫到（发现看硬件，不看配置表），但永远匹配不到固件；"
                "要纳入升级范围，请在 config/products.yaml 里为它补上对应的产品行"
                "（model / vendor / device_type / firmware_dir 必填），改完保存、重新载入配置表即生效。"
            )
        if self._scan_failures:
            verdicts = [_scan_failure_verdict(item) for item in self._scan_failures]
            if any(reason == _FAIL_REASON_TYPE_MISMATCH for _ssh, reason in verdicts):
                hosts = "、".join(
                    str(item["host_id"])
                    for item in self._scan_failures
                    if _scan_failure_verdict(item)[1] == _FAIL_REASON_TYPE_MISMATCH
                )
                return (
                    f"SSH 登录 {hosts} 正常，机器上**确实有卡**，只是不属于本次所选的产品类型"
                    "（第 2 步选了别的型号 / 只扫了某一类）。\n"
                    "这种情况**不是没有设备** —— 到「主机」页看「发现结果」列（鼠标停上去会写明"
                    "机器上实际探到的类型），回到第 2 步改选对应型号或直接清空（＝搜全部类型）后重扫。"
                )
            if any(reason == _FAIL_REASON_NO_HARDWARE for _ssh, reason in verdicts):
                hosts = "、".join(
                    str(item["host_id"])
                    for item in self._scan_failures
                    if _scan_failure_verdict(item)[1] == _FAIL_REASON_NO_HARDWARE
                )
                return (
                    f"SSH 登录 {hosts} 是正常的，但这台机器上没有任何受支持的设备"
                    "（RAID/HBA/NIC/IB 等；常见于虚拟机，或物理机确实没插卡）。\n"
                    "这种情况**不需要传送厂商工具** —— 没有卡就没有可升级的设备。\n"
                    "如果这台机器上应该有卡，请到「主机」页看「发现结果」列（鼠标停上去有完整报错）。"
                )
            if any(reason == _FAIL_REASON_TOOL_MISSING for _ssh, reason in verdicts):
                hosts = "、".join(str(item["host_id"]) for item in self._scan_failures)
                return (
                    f"本次扫描在 {hosts} 上没找到厂商工具（storcli64 / ps3cli…），"
                    "所以一台设备都没认出来。\n"
                    "下一步：点「固件及工具传送」把工具送到目标机 → 再点「① 扫描设备」。"
                    "传送不需要目标机预先安装任何东西，也不需要你手工登录目标机。"
                )
            if all(ssh == "不可达" for ssh, _reason in verdicts):
                return (
                    "本次扫描一台主机都没连上（见「主机」页的「SSH 状态」）。\n"
                    "下一步：检查清单里的地址 / 账号 / 密码与网络可达性，改完在「编辑主机清单」里更新后重扫。"
                )
            return (
                "本次扫描连上了主机，但没有认出任何设备。\n"
                "下一步：到「主机」页看「发现结果」那一列（鼠标停上去有完整报错），"
                "或点「导出原始输出…」把厂商工具的原始输出发给维护方。"
            )
        if self._plan_document is None:
            return (
                "还没有设备数据。点「① 扫描设备」即可（不勾选产品型号＝搜全部设备类型，"
                "想只看某几款卡就先在第 2 步点名）。扫描结果会显示在这里。"
            )
        if self.devices_only_planned.isChecked():
            return (
                "当前计划里没有待刷写的设备（可能全是 SKIP）。"
                "取消勾选左上角「仅显示计划内设备」可以看到全部条目。"
            )
        return "计划里没有条目。检查「第 2 步」选的产品与设备是否对得上（型号不一致可在产品型号配置表里加别名）。"

    def _plan_rows(self) -> list[dict]:
        """计划行（补上厂商 / 型号 / 类型的扫描快照，并按产品表口径洗厂商名）。

        **必须在此补 ``matched_label``**：计划页不走 :meth:`_filter_devices`，而设备表
        「厂商 / 型号」列取的是 ``matched_label or 设备自报``。被引擎
        ``_enrich_pci_identity`` 回填的真实厂商名（如 IB 的 Sugon）若不在这里按
        ``display_vendor`` 洗掉，就会从计划页漏给客户 —— 与扫描页同一口径（见
        :func:`product_scope.product_label_of_row`）。
        """
        if self._plan_document is None:
            return []
        from firmware_manager.product_scope import product_label_of_row

        snapshot = self._device_snapshot()
        rows: list[dict] = []
        for entry in self._plan_document.plans:
            row = plan_row_of(entry, snapshot.get((entry.host_id, entry.device_id)))
            row["matched_label"] = product_label_of_row(
                row, self._catalog, vendor_mask=self._log_vendor_mask
            )
            rows.append(row)
        return rows

    def _device_snapshot(self) -> dict[tuple[str, str], dict]:
        """最近一次扫描快照（``{(host_id, device_id): 行}``）。

        计划条目只记"刷不刷、刷到哪"，厂商与型号得回查发现结果 ——
        否则"生成计划"之后界面反而比扫描完更空，用户会以为信息丢了。
        只读失败就退化成不显示厂商，不阻断出表。
        """
        index: dict[tuple[str, str], dict] = {}
        if self._ctx is None or self._plan_document is None:
            return index
        for host_id in {entry.host_id for entry in self._plan_document.plans}:
            try:
                devices = self._ctx.repo.devices_of(host_id)
            except Exception:  # noqa: BLE001 - 只读展示：读不到不该拖垮界面
                continue
            for device in devices:
                index[(host_id, device.device_id)] = _device_row(device)
        return index

    # ================================================================== #
    # 日志 / 状态
    # ================================================================== #
    def _log(self, text: str) -> None:
        """写一行日志：**同时进"按主机分桶"与"当前视图"**。

        分桶是"按 IP 归类显示"的数据面；视图按当前过滤器增量追加（只在切过滤器时
        才全量重排），这样万行级别的执行日志也不会让界面卡顿。

        **一次 ``appendPlainText`` 写完这一批**（而不是每行一次）：``text`` 常常是
        一条远端命令的整段输出（``ps3cli /call show all`` 两千行、``lsblk`` 启动盘
        探测上万行），逐行追加会让每次 Qt 文档写入都附带一次"光标移动 + 布局 + 重绘"。
        实测 5000 行：逐行 0.667s vs 一次 0.010s（66 倍）。写视图期间置
        ``_log_view_programmatic``，把随之而来的 ``cursorPositionChanged`` 挡在
        详情面板之外（那不是用户在选行）。

        **写入目标永远是实时存储**（``_live_log_buckets``）：正在看历史 Job 时，
        这一行也要留在本次运行的账上（否则"看一眼历史"就把本次结果弄丢了，
        切回实时也找不回来）；而历史分桶是磁盘读进来的副本，不该被实时行污染。
        """
        from datetime import datetime

        # 厂商名脱敏（客户界面隔离）：在日志出口统一洗 —— 真实厂商名会经 Adapter 类名
        # （``SugonIBAdapter: 厂商工具…不可用``）、固件路径与工具原始输出混进来，
        # 逐个打印点去洗必漏（历史 Job 载入不走本方法，另在分桶入口处洗）。
        # 没配脱敏时 ``_mask_vendor_names`` 立即原样返回，不增加热路径开销。
        text = _mask_vendor_names(str(text), self._log_vendor_mask)

        stamp = datetime.now().strftime("%H:%M:%S")
        live = self._log_history_job is None
        unfiltered = not self._log_filter_key()
        tokens = self._log_query_tokens()
        # 关掉「自动滚动」时记住当前位置，追加完再放回去 —— 否则用户正往上翻
        # 历史，新来一行就把他拽回底部（长任务执行期间几乎没法回看）。
        # 搜索定位生效时同样如此：用户正在命中处附近看上下文，不该被新行抢走视野。
        bar = self.log_view.verticalScrollBar()
        autoscroll = getattr(self, "log_autoscroll", None)
        autoscroll_on = autoscroll is not None and autoscroll.isChecked()
        keep = None if (autoscroll_on and not tokens) else bar.value()
        # 这一批由 :meth:`RenderPolicyMixin._apply_log_batch` 落地：日志页没人看时它只置脏
        # 标记、不碰视图（理由与实测见 gui/render_policy.py）。
        shown_buckets = getattr(self, "_log_view_buckets", None)
        if shown_buckets is None:
            shown_buckets = self._log_view_buckets = set()
        batch: list[str] = []
        hit_offsets: list[int] = []
        # 主机对照表在**这一次调用内**不会变，算一次给下面几千行复用
        # （见 ``_bucket_of`` 的说明）。
        host_tokens = self._host_tokens()
        #: 权威存储：正在看历史 Job 时它仍是"本次运行"那份，历史副本不受污染。
        store = self._live_log_buckets
        viewing_history = self._log_buckets is not store
        for line in str(text).splitlines() or [""]:
            bucket = self._bucket_of(line, host_tokens)
            store.setdefault(bucket, _new_log_bucket()).append((stamp, line))
            if viewing_history or not live or not self._log_filter_accepts(bucket):
                continue
            if unfiltered and bucket not in shown_buckets:
                shown_buckets.add(bucket)
                batch.append(f"──── {self._bucket_label(bucket)} ────")
            batch.append(f"[{stamp}] {line}")
            # 搜索生效期间新来的行：原文照样进视图（保留上下文），匹配的行
            # **补进命中索引末尾**（列表升序 = 视图行号序，「下一处」遍历顺序仍成立）。
            if tokens and log_line_matches(line, tokens):
                hit_offsets.append(len(batch) - 1)
        self._apply_log_batch(batch, hit_offsets, keep)
        self._refresh_log_host_filter()
        self._update_log_count()

    def _echo_result_status(self, text: str) -> None:
        """把**结果类**输出的首行回执到状态栏（向导页自 2026-10-26 起没有输出框）。

        完整内容在「日志」页；但"点了按钮到底有没有反应"必须在**当前页**就能
        看到 —— 否则人在向导页点一下，界面毫无变化，很容易再点第二次。
        只取首行（通常是结论句）+ 一句指向，状态栏不会被一段报告撑爆。
        """
        first = next((line.strip() for line in str(text).splitlines() if line.strip()), "")
        if not first:
            return
        if len(first) > 120:
            first = first[:117] + "…"
        self._set_status(f"{first}　（详情见「日志」页 Ctrl+7）")

    def _reveal_log_result(self, text: str) -> None:
        """写结果类日志前，保证它在**当前**日志视图里看得见。

        日志页有三层过滤（来源 / 主机 / 内容），任一层都可能把刚产生的结论藏掉：

        * 来源停在历史 Job → 先把数据面接回本次运行（``_show_live_log``）；
        * 「按主机 / IP」筛到了别处，或「只看命令与输出」→ 若这段文本
          **每一行都会被滤掉**，就复位到「全部」。

        只在"整段都看不见"时复位：只看得见一部分说明用户的筛选还有意义，
        不该断。搜索关键字不参与复位 —— 它本就不滤行，只建命中索引。
        """
        if self._log_history_job is not None or self._log_buckets is not self._live_log_buckets:
            self._show_live_log()
        key = self._log_filter_key()
        only_commands = self._log_kind() == "command"
        if not key and not only_commands:
            return
        host_tokens = self._host_tokens()
        for line in str(text).splitlines() or [""]:
            if key and self._bucket_of(line, host_tokens) != key:
                continue
            if only_commands and not self._is_command_log_line(line):
                continue
            return
        self._reset_log_filters()

    def _reset_log_filters(self) -> None:
        """把「按主机 / IP」与「内容」两个过滤器复位到「全部」（不动搜索框）。"""
        changed = False
        host = getattr(self, "log_host_combo", None)
        if host is not None and host.currentIndex() != 0:
            host.blockSignals(True)
            host.setCurrentIndex(0)
            host.blockSignals(False)
            changed = True
        kind = getattr(self, "log_kind_combo", None)
        if kind is not None and kind.currentIndex() != 0:
            kind.blockSignals(True)
            kind.setCurrentIndex(0)
            kind.blockSignals(False)
            changed = True
        if changed:
            self._render_log_view()

    def _show_live_log(self) -> None:
        """把日志页接回「本次运行 · 实时」（历史副本不动，随时可切回去看）。"""
        if self._log_buckets is self._live_log_buckets and self._log_history_job is None:
            return
        combo = getattr(self, "log_source_combo", None)
        if combo is not None:
            combo.blockSignals(True)
            combo.setCurrentIndex(0)  # 第一项永远是「（本次运行 · 实时）」，见 _refresh_log_jobs
            combo.blockSignals(False)
        self._log_history_job = None
        self._log_buckets = self._live_log_buckets
        self._log_filter_keys = None
        self._log_view_buckets.clear()
        self._refresh_log_host_filter()
        self._render_log_view()

    def _bucket_label(self, bucket: str) -> str:
        """分组的展示名（``host_id`` → ``IP``；全局桶给一句解释）。"""
        if bucket == _LOG_GLOBAL:
            return "全局（配置 / 仓库 / 汇总）"
        return self._host_labels.get(bucket) or bucket

    def _log_filter_accepts(self, bucket: str) -> bool:
        """当前主机过滤器是否接受这一桶（空过滤器 = 全接受）。"""
        key = self._log_filter_key()
        return not key or key == bucket

    def _set_status(self, text: str) -> None:
        self.statusBar().showMessage(text)

    def _warn(self, text: str) -> None:
        # 弹窗也是**客户可见出口**：它不走 :meth:`_log`，真实厂商名（Adapter 类名、
        # 固件路径、工具回显）会原样出现在 QMessageBox 上。先按 ``display_vendor``
        # 洗一遍再弹；下面的 ``_log`` 再洗一次是幂等的。
        masked = _mask_vendor_names(str(text), self._log_vendor_mask)
        QMessageBox.warning(self, "FirmwareManager", masked)
        self._log(f"⚠ {masked}")

    def _repair_repo_index_dialog(self, root, exc, *, context: str = "固件仓库读取失败") -> bool:
        """仓库加载失败的统一处置：弹框说明原因，并提供「修复仓库索引」。

        症状几乎总是"磁盘内容与 ``MANIFESTS.sha256`` 对不上"：手工增删固件目录、
        或直接改过 ``manifest.yaml``。纯删除本会在加载时被自动同步，可一旦掺进
        "哈希不符"，:meth:`FirmwareRepository.heal_index` 会 fail-closed 放弃自愈，
        于是整仓固件被拒绝加载。

        点「修复仓库索引」= 按磁盘实际内容重建清单（:func:`refresh_index`，
        **不改动任何固件文件**），再做一次完整性体检。

        返回 ``True`` 表示已修复且体检通过，调用方可据此重试自己的加载；
        用户选「关闭」、或修复/体检未通过时返回 ``False``。
        """
        self._log(f"⚠ {context}：{exc}")
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Warning)
        box.setWindowTitle("FirmwareManager")
        box.setText(f"{context}：{exc}")
        box.setInformativeText(
            "通常是固件目录被手工增删、或 manifest.yaml 被直接改过，导致它与 "
            "MANIFESTS.sha256 索引对不上。\n"
            "「修复仓库索引」会按磁盘上的实际固件重建索引（不改动任何固件内容），"
            "随后自动重新加载。"
        )
        repair = box.addButton("修复仓库索引", QMessageBox.ButtonRole.AcceptRole)
        box.addButton("关闭", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(repair)
        box.exec()
        if box.clickedButton() is not repair:
            return False

        ok, message = self._rebuild_index_and_check(root)
        if not ok:
            self._warn(f"{message}\n若镜像文件本身被替换过，请用「导入固件镜像」重新入库对应版本。")
            return False
        self._log(f"✓ 已修复仓库索引：{message}")
        return True

    def _rebuild_index_and_check(self, root) -> tuple[bool, str]:
        """按磁盘实际内容重建 ``MANIFESTS.sha256`` 并做一次完整性体检。

        与弹窗解耦，供「修复仓库索引」与测试直接调用。**不改动任何固件文件**，
        只重写索引。返回 ``(是否通过, 给人看的结论)``。
        """
        from firmware_manager.config import Settings
        from firmware_manager.firmware_repo import FirmwareRepository, refresh_index

        settings = self._ctx.settings if self._ctx is not None else Settings()
        try:
            refresh_index(root)
            checked = FirmwareRepository(root, settings=settings).integrity_check()
        except Exception as exc:  # noqa: BLE001 - 修复失败要把原因带回去
            return False, f"修复仓库索引失败：{exc}"
        return checked.is_success, checked.message

    def _on_failed(self, text: str) -> None:
        self._log(text)
        self._set_status("失败")
        # 失败也要停表：Worker 在异常路径上只发 ``failed``，不停表的话那个 1 秒的
        # 定时器会一直空转，把"已用时间"越算越长，看起来像任务还在跑。
        self._run_started_at = None
        self._stop_elapsed_timer()
        self._set_action_enabled("cancel", False)
        self._set_action_enabled("upgrade", self._plan_document is not None)

    def _open_job_dir(self) -> None:
        """打开当前 Job 的产物目录；**还没有 Job 时打开工作区根**。

        “没有 Job”不该是按钮失效的理由（2026-10-26 现场反馈：只是想先看看
        logs / reports / backup 落在哪，点开却只得到一句“还没有 Job”）。没有具体
        Job 时退到工作区根 —— 三个产物目录与数据库都在它下面，比弹一句话有用。
        """
        ctx = self._ctx if self._ctx is not None else self._require_ctx()
        if ctx is None:
            return
        if not self._current_job_id:
            self._open_dir(ctx.layout.root)
            return
        self._open_dir(ctx.layout.job_dir(self._current_job_id))

    def _open_report_dir(self) -> None:
        """打开当前 Job 的报告目录；还没有 Job 时打开 ``reports/``（全部历史报告）。"""
        ctx = self._ctx if self._ctx is not None else self._require_ctx()
        if ctx is None:
            return
        if self._current_job_id:
            self._open_dir(ctx.layout.reports_dir(self._current_job_id))
            return
        self._open_collection_dir(ctx, "reports")

    def _open_log_dir(self) -> None:
        """打开 ``logs/<JOB_ID>/`` —— 执行期自动收集的日志（按目标机归类）就在这里。

        与「打开报告目录」并列：报告是**结论**，日志是**过程**；现场复盘时几乎
        总要从报告点进日志（"这行为什么是 FAILED"），两个入口摆在一起才不用回头找。
        还没有 Job 时退到 ``logs/``，先看到全部历史 Job 的目录。
        """
        ctx = self._ctx if self._ctx is not None else self._require_ctx()
        if ctx is None:
            return
        if self._current_job_id:
            self._open_dir(ctx.layout.job_dir(self._current_job_id))
            return
        self._open_collection_dir(ctx, "logs")

    def _open_collection_dir(self, ctx, name: str) -> None:
        """打开工作区下的产物集合目录（logs / reports），不存在就先建出来再打开。

        直接打开一个不存在的路径会让文件管理器落空，用户以为按钮没反应 ——
        建一个空目录只是提前做执行期本来就会做的事。
        """
        target = ctx.layout.root / name
        try:
            target.mkdir(parents=True, exist_ok=True)
        except OSError as exc:
            self._warn(f"无法创建目录 {target}：{exc}")
            return
        self._open_dir(target)

    def _open_dir(self, path) -> None:
        if path is None:
            return
        from PySide6.QtCore import QUrl
        from PySide6.QtGui import QDesktopServices

        target = path if path.exists() else path.parent
        if not target.exists():
            self._warn(f"目录不存在：{path}")
            return
        QDesktopServices.openUrl(QUrl.fromLocalFile(str(target)))

    # ================================================================== #
    # Worker 生命周期
    # ================================================================== #
    def _preload_worker_imports(self) -> None:
        """在**主线程**里先把 Worker 会用到的模块导入一遍。

        **为什么必须有这一步**：扫描 Worker 是"每台主机一个池线程"，而
        ``transport.sftp`` 是**在被调用的那一刻**才 import 的（``adapters/base.py``、
        ``discovery/engine.py`` 里都是函数内 import）。三个线程同时首次导入同一模块时，
        CPython 的 per-module 导入锁会把它们串起来，慢一点的线程拿不到锁就抛
        ``deadlock detected by _ModuleLock('firmware_manager.transport.sftp')`` ——
        于是那台主机的发现整条失败，只留下上一次的 PCI 只读条目（``PciFallback``），
        界面上看起来像"扫过了，但没变化"，实际是这台机器一台设备都没认出来。

        主线程先导一遍，Worker 里就只是查 ``sys.modules``，不再有并发首次导入。
        """
        from firmware_manager.adapters.base import DeviceAdapter  # noqa: F401
        from firmware_manager.adapters.registry import ensure_adapters_loaded
        from firmware_manager.core.discovery.engine import DiscoveryEngine  # noqa: F401
        from firmware_manager.core.executor.runner import TaskRunner  # noqa: F401
        from firmware_manager.core.orchestrator import JobOrchestrator  # noqa: F401
        from firmware_manager.distribute import Distributor  # noqa: F401
        from firmware_manager.transport.executor import RemoteExecutor  # noqa: F401
        from firmware_manager.transport.sftp import SFTPManager  # noqa: F401
        from firmware_manager.transport.ssh import SSHManager  # noqa: F401

        # **厂商 Adapter 的注册也要在这里做掉**：`load_builtin_adapters()` 是懒加载，
        # 而发现引擎是在**池线程**里才第一次调它的。多个线程同时触发注册时同样会卡在
        # 导入锁上，`_usable_adapters` 于是返回空 —— 引擎不报任何 Adapter 错误，
        # 直接落到 lspci 只读兜底：设备表里出现的是 ``PciFallback`` 条目、
        # 读不到固件版本，界面上却像"扫描正常完成"。
        ensure_adapters_loaded()

    def _run_worker(self, worker, *, on_finished=None) -> None:
        """起一个 Worker 线程。

        ``on_finished`` 是**这一个 Worker 专属**的接力回调，在线程真正退出后由
        :meth:`_on_thread_finished` 调用。刻意做成"随 Worker 走"的实例属性而不是
        另一个全局标记：一键升级里"扫描 → 计划 → 传送 → 执行"每一步都会起新线程，
        全局标记无法区分"谁结束了" —— 扫描线程退出时就会误取上一次（或空）的传送结果。
        """
        if self._thread is not None and self._thread.isRunning():
            self._warn("已有后台任务在执行，请等待其结束或先取消")
            return
        # 先在主线程把模块导完，再起线程（见方法说明：并发首次导入会触发导入死锁）。
        self._preload_worker_imports()
        thread = QThread(self)
        worker.moveToThread(thread)
        # 顶层兜底（见 ``_BaseWorker.run_guarded``）：构造 ``JobOrchestrator`` / ``_task_row``
        # 这类**未被 `_guard` 包住**的语句抛异常时，也必须发失败信号并让线程收尾，否则
        # ``self._thread`` 永远 ``isRunning``，之后所有后台任务被守卫挡掉（P1）。
        thread.started.connect(getattr(worker, "run_guarded", worker.run))
        worker.finished_ok.connect(self._remember_worker_payload)
        worker.finished_ok.connect(lambda _payload: thread.quit())
        worker.failed.connect(lambda _text: thread.quit())
        thread.finished.connect(self._on_thread_finished)
        self._thread = thread
        self._worker = worker
        # 与 ``_thread`` 同一生命周期：线程一退出就清空（见 ``_on_thread_finished``），
        # 这个 Worker 的接力不会留给下一个 Worker。
        self._worker_finished_callback = on_finished
        # 跑起来就把"再点一次"的入口全关掉：包括「一条龙刷写」——
        # 它内部会调 _on_scan，虽然最终会被挡住，但先弹一次"已有任务在执行"很费解。
        self._set_action_enabled("cancel", True)
        self._set_action_enabled("scan", False)
        self._set_action_enabled("flash", False)
        self._set_action_enabled("distribute", False)
        self._set_action_enabled("upgrade", False)
        thread.start()

    def _remember_worker_payload(self, payload: dict) -> None:
        """存下 Worker 的 ``finished_ok`` 结果，供**无参**的接力回调读取。

        为什么要多这一跳：接力必须等线程真正退出才能起下一个 Worker（否则
        ``_run_worker`` 会以"已有后台任务在执行"挡掉自己），而线程退出时回调是
        无参调用的 —— 信号参数在那时已经没了。所有 Worker 都连到这里，
        所以**接力回调读结果一律走这个字段，而不是通过信号参数转发**。
        """
        self._last_worker_payload = payload

    def _on_thread_finished(self) -> None:
        self._set_action_enabled("cancel", False)
        self._set_action_enabled("scan", True)
        self._set_action_enabled("flash", True)
        self._set_action_enabled("distribute", True)
        self._set_action_enabled("upgrade", self._plan_document is not None)
        # 线程对象以 MainWindow 为父对象：只丢 Python 引用**不会**销毁它，
        # 每跑完一个 Worker 就在窗口底下留一个 QThread（长会话持续累积，P0-3）。
        # 用 deleteLater 而不是当场销毁 —— 此刻仍在 finished 槽里，直接释放会在
        # Qt 内部留下对已销毁对象的回调。
        thread, self._thread = self._thread, None
        if thread is not None:
            thread.deleteLater()
        # Worker 同样必须复位：_on_cancel 靠 if self._worker is None 判断“有没有活儿”，
        # 不复位则首个 Worker 之后这个守卫永远为假，取消会打到一个早已结束的 Worker 上。
        self._worker = None
        # 接力必须**在线程真正退出之后**才起下一个 Worker：`_run_worker` 见到
        # 还在跑的线程会直接拒绝（"已有后台任务在执行"），一键升级的
        # "传送 → 扫描"就会卡死在第一步。
        callback, self._worker_finished_callback = self._worker_finished_callback, None
        if callback is not None:
            callback()

    def _on_cancel(self) -> None:
        if self._worker is None:
            return
        self._worker.request_cancel()
        self._log("已请求取消：将在当前设备完成后生效（进行中的刷写不可中断，§13.1）")
        self._set_status("取消中")

    #: 关窗轮询后台线程是否退出的间隔（毫秒）：主线程不再 ``thread.wait`` 冻结。
    _CLOSE_POLL_MS = 100
    #: 关窗等待后台线程收尾的上限（毫秒）。超时**不强关** —— 仍在运行的 QThread
    #: 随窗口销毁会被 Qt 判 Destroyed while thread is still running 并 abort。
    _CLOSE_WAIT_MS = 5000

    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 命名约定
        """关窗前确认 —— 执行中的 Job 被强关会留下“状态不明”的设备。

        单窗口 GUI 里“关窗 = 进程退出”，而线程是窗口的**子对象**：窗口一销毁，
        Qt 会对着仍在运行的 QThread 打 Destroyed while thread is still running
        并 abort。所以这里不能问一句就 accept()，而要：请求取消 → **线程真退出了**
        才放行。

        **收尾非阻塞**：旧实现在主线程里 ``thread.wait(5000)``，这 5 秒窗口完全冻结
        （连“取消中”都画不出来）。现在只请求取消 + 起一个轮询定时器，主线程全程可响应；
        线程退出后再 ``self.close()`` 走一次 accept。超时把窗口留下并提示，不强关。
        """
        thread = self._thread
        if thread is not None and thread.isRunning():
            if self._closing:
                # 已在等收尾：不必每次点 X 都重复弹确认框。
                event.ignore()
                return
            answer = QMessageBox.question(
                self,
                "仍有任务在执行",
                "后台仍有任务在执行。\n\n"
                "刷写本身不可中断：越过刷写边界后的固件写入必须跑完（§13.1）。\n"
                "取消只会在当前设备完成后生效。\n\n"
                "现在请求取消并等待收尾？",
                QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No,
                QMessageBox.StandardButton.No,
            )
            if answer != QMessageBox.StandardButton.Yes:
                event.ignore()
                return
            if self._worker is not None:
                self._worker.request_cancel()
            self._set_status("取消中：等待当前设备完成…")
            thread.quit()
            self._closing = True
            self._poll_close_until_finished(thread)
            event.ignore()
            return
        self._closing = False
        self._stop_close_poll()
        self._detach_snapshot_worker()
        # 关窗即进程退出：把缓存的 AppContext 关掉（engine / 连接池 / SQLite 句柄）。
        self._drop_ctx()
        event.accept()

    def _poll_close_until_finished(self, thread) -> None:
        """非阻塞轮询 ``thread`` 是否退出；退出后重新 ``close()`` 走 accept。

        超时（``_CLOSE_WAIT_MS``）只停轮询并提示，**不 accept** —— 让一个仍在运行的
        QThread 随窗口一起销毁，Qt 会直接 abort 进程（这正是旧实现不敢强关的原因）。
        """
        import time as _time

        self._stop_close_poll()
        started = _time.monotonic()
        timer = QTimer(self)
        timer.setInterval(self._CLOSE_POLL_MS)

        def _check() -> None:
            if thread.isRunning() and _time.monotonic() - started < self._CLOSE_WAIT_MS / 1000:
                return
            self._stop_close_poll()
            self._closing = False
            if thread.isRunning():
                self._warn(
                    "后台任务仍在执行（刷写不可中断），窗口保持打开。\n"
                    "请在任务结束或取消生效后再关闭。"
                )
                return
            self.close()

        timer.timeout.connect(_check)
        self._close_poll_timer = timer
        timer.start()

    def _stop_close_poll(self) -> None:
        timer = self._close_poll_timer
        self._close_poll_timer = None
        if timer is not None:
            timer.stop()
            timer.deleteLater()


#: 等宽字体候选（按平台常见度排序）；一个都不命中时退回通用 ``monospace``。


#: Linux 无显示环境时的处置指引（Windows / macOS 不需要这段）。
_LINUX_NO_DISPLAY_HINT = """\
无法启动图形界面：当前是 Linux 主控，但环境变量里既没有 DISPLAY 也没有 WAYLAND_DISPLAY
（常见于 SSH 登录、纯字符终端、systemd 服务里启动）。

可选处置（任选其一）：
  1) 有图形会话：在本机桌面终端里直接运行 fwmanager-gui
  2) 远程带图形：ssh -X user@host 后运行（服务端需 X11Forwarding yes）
  3) 只用命令行：改用 fwmanager <子命令>（CLI 与 GUI 共用同一套内核，功能不缺失）
  4) 无头冒烟/自动化：fwmanager-gui --offscreen（强制 QT_QPA_PLATFORM=offscreen）

若 Qt 运行库缺失（典型报错：could not load the Qt platform plugin "xcb"），先装：
  Debian/Ubuntu : sudo apt install -y libxcb-cursor0 libxkbcommon-x11-0 libgl1 libegl1
  RHEL/CentOS   : sudo dnf install -y libxcb libXcursor libxkbcommon mesa-libGL
"""


def _display_preflight(platform: str | None = None) -> str | None:
    """启动前的显示环境检查；返回 ``None`` 表示可以启动，否则返回给操作者的指引。

    只拦 Linux：Windows / macOS 自带窗口系统，不存在这一类 abort。
    已显式设置 ``QT_QPA_PLATFORM``（含 ``--offscreen`` / Wayland 强制）
    时尊重用户选择，不再干预。
    """
    import os

    platform = platform or sys.platform
    if platform.startswith("win") or platform == "darwin":
        return None
    if os.environ.get("QT_QPA_PLATFORM"):
        return None
    if os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"):
        return None
    return _LINUX_NO_DISPLAY_HINT


def _new_vendor_script_path() -> Path | None:
    """``tools/new_vendor.py``（**源码工具**，不随包）的真实路径；找不到返回 ``None``。

    它与"新增厂商 Adapter"对话框共用同一份生成器。打包产物里必然找不到：
    ``tools/`` 从不随包，且冻结后源码根就是 ``_app/``（``sys.executable`` 是 exe 自己，
    不是 Python 解释器 —— 就算脚本在场也起不来）。调用方据此给出说明，而不是让
    ``subprocess`` 抛一句"系统找不到指定的文件"。
    """
    for root in _project_roots():
        candidate = root / "tools" / "new_vendor.py"
        if candidate.is_file():
            return candidate
    return None


def _pop_path_option(args: list[str], name: str) -> Path | None:
    """从 argv 里取出并移除 ``<name> <目录>`` / ``<name>=<目录>``，返回值。

    Qt **不认识**本工具的选项，而且对未知选项不是忽略 —— ``QApplication`` 会直接退出。
    所以自定义选项必须在构造 ``QApplication`` **之前**摘掉（``--offscreen`` 同理）。
    """
    for index, item in enumerate(list(args)):
        if item == name:
            if index + 1 < len(args):
                value = args[index + 1]
                del args[index : index + 2]
            else:
                value = ""
                del args[index]
            return Path(value) if value else None
        if item.startswith(f"{name}="):
            value = item.split("=", 1)[1]
            del args[index]
            return Path(value) if value else None
    return None


def launch(argv: list[str] | None = None) -> int:
    """GUI 入口（``fwmanager-gui`` / ``python -m gui.main``）。

    支持 ``--offscreen``：强制离屏平台插件，供无头环境与自动化冒烟使用。
    * ``--workspace <目录>``：工作区根（与 CLI 同名同义）。交付目录里的启动器就是靠它
      把工作区钉在交付目录下的 ``workspace/`` —— Nuitka 分层后程序在 ``_app/`` 里，
      默认规则会算出 ``_app/workspace``，那又藏回内部了。
    """
    import os

    args = list(sys.argv if argv is None else argv)
    workspace = _pop_path_option(args, "--workspace")
    offscreen = "--offscreen" in args
    if offscreen:
        args.remove("--offscreen")
        os.environ["QT_QPA_PLATFORM"] = "offscreen"

    hint = _display_preflight()
    if hint and not offscreen:
        sys.stderr.write(hint)
        return 2

    app = QApplication(args)
    app.setApplicationName("FirmwareManager")
    # 任务栏身份必须在建窗**之前**钉住：不设时按钮身份由“拉起它的那个进程”
    # 推导，而交付形态是薄启动器拉起 _app/ 里的真 exe、启动器随即退出 ——
    # 症状就是窗口图标明明是对的、任务栏却显示默认方块（见 gui/app_icon.py）。
    pin_taskbar_identity()
    # 应用级图标：设一次，主窗口与所有子对话框（含任务栏）都继承它，
    # 不再显示 Qt 那个彩色方块占位图（见 :func:`gui.app_icon.install_app_icon`）。
    install_app_icon(app)
    # 主题在**应用级**设一次：控件级 ``setStyleSheet`` 会整体替换父级规则，
    # 散在各页面写样式必然出现"改一处、弄丑一片"。
    apply_theme(app)
    window = MainWindow(workspace=workspace)
    window.show()
    report_problem(window)  # 图标用不了时把原因说出来（交付形态没有 stderr）
    # 延迟到事件循环启动后刷新，避免构造期就去连库。Dashboard 在**没有上下文**时
    # 会静默装配一个（``quiet=True``）把库里的历史 Job 列出来 —— 打开软件即可看到；
    # 配置不可用时只显示空表，不弹框拦住界面。
    QTimer.singleShot(0, window._refresh_dashboard)  # noqa: SLF001 - 启动钩子
    QTimer.singleShot(0, window._refresh_log_jobs)  # noqa: SLF001 - 启动钩子
    return app.exec()


if __name__ == "__main__":  # pragma: no cover - 手动启动路径
    raise SystemExit(launch())
