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

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QDialog,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMessageBox,
    QPlainTextEdit,
    QSplitter,
    QVBoxLayout,
    QWidget,
)

from gui.driver_board import DriverBoard
from gui.presentation import _LOG_COMMAND_RULE, _remote_verdict

#: 驱动流水里**整条就是一条远端命令**的阶段 —— ``executor._install_host`` 只在安装段
#: 下发包管理器命令（``sudo -n rpm -Uvh …``）；其它阶段只是过程说明。
_COMMAND_STAGE: str = "安装"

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


def _driver_log_lines(host_token: str, address: str, stage: str, text: str) -> list[str]:
    """一条驱动流水 → 主「日志」页要打印的行（纯函数，不碰 Qt）。

    形态与固件命令**同一套**（``gui.main.MainWindow._on_live_event``）：

    * 每行都带 ``[主机]`` 前缀 —— 主窗口 ``_log`` 是**逐行**按主机标识分桶的；
      续行不带标识就全堆进 ``(全局)``，一台机器的流水会被拆散；
    * 续行前面两个空格 → 落进「只看命令与输出」的口径
      （``gui.main.MainWindow._is_command_log_line``）。
    """
    rows = str(text).splitlines() or [""]
    head = "　".join(part for part in (f"驱动·{stage}", address) if part)
    lines = [f"[{host_token}] {head}  {rows[0]}"]
    lines.extend(f"[{host_token}]   {row}" for row in rows[1:] if row.strip())
    return lines


def _driver_verdict(return_code: int | None, output: str) -> str:
    """驱动安装命令的结论词 —— 判据不另立一套，直接用日志页那份 ``_remote_verdict``。"""
    return _remote_verdict({"return_code": return_code, "output": output, "timed_out": False})


def _driver_command_block(
    host_token: str, address: str, command: str, *, verdict: str, output: str
) -> tuple[list[str], str]:
    """安装命令（+ 退出码/输出）→ 固件同形的命令块：分隔线 + ``· $ 命令`` + 缩进输出。

    返回 ``(要打印的行, 命令正文)``：正文（``驱动·安装　<地址>　成功 · $ sudo -n rpm …``）
    要**原样**登记进主窗口的 ``_log_command_lines`` —— 点日志页那一行时
    ``_log_body`` 剥掉时间戳与 ``[主机] `` 前缀后拿到的正是它，差一个字就对不上。
    """
    summary = "　".join(part for part in (f"驱动·{_COMMAND_STAGE}", address, verdict) if part)
    body = f"{summary} · $ {command}"
    lines = [f"[{host_token}] {_LOG_COMMAND_RULE}", f"[{host_token}] {body}"]
    lines.extend(f"[{host_token}]   {row}" for row in str(output).splitlines() if row.strip())
    return lines, body


def _driver_pending_lines(host_token: str, address: str, command: str) -> list[str]:
    """命令没等到 ``rc=`` 时的兜底形态：分隔线 + ``· $ 命令``，不打结论词（没有退出码）。"""
    return _driver_command_block(host_token, address, command, verdict="", output="")[0]


def _split_rc(text: str) -> tuple[int | None, str]:
    """``"rc=0\\n<输出>"`` → ``(退出码, 输出)``；读不到退出码给 ``None``。"""
    head, _sep, rest = str(text).partition("\n")
    raw = head.strip().removeprefix("rc=").strip()
    try:
        return int(raw), rest
    except ValueError:
        return None, rest


class DriverTab(QWidget):
    """「驱动」页签。``window`` 只用于取配置上下文 / 清单 / 起 Worker 的既有入口。"""

    def __init__(self, window) -> None:
        super().__init__()
        self._window = window
        #: 已下发、还没等到 ``rc=`` 那一行的安装命令（按 host_id）：两行合起来才打
        #: 固件那样的命令块 —— 结论词要退出码。
        self._pending_command: dict[str, str] = {}
        self._build()

    # ------------------------------------------------------------------ #
    # 建界面
    # ------------------------------------------------------------------ #
    def _build(self) -> None:
        window = self._window
        layout = QVBoxLayout(self)

        bar = QHBoxLayout()
        hint = QLabel("主机级驱动安装/升级（rpm/deb）；卡下系统直接阻断；默认不重启")
        hint.setToolTip(
            "驱动是「每主机每厂商一份」的内核模块包（如 ps3stor）。\n"
            "先点「① 扫描驱动状态」看结论，确认后再点「② 安装/升级驱动」。\n"
            "操作系统所在盘挂在受管卡下（卡下系统）时会被直接阻断。\n"
            "勾选「安装后重启主机」：装成后重启一次，回环后复验运行版本（运行版本=目标版本才算生效）。"
        )
        bar.addWidget(hint)
        bar.addStretch(1)

        self.driver_scope_label = QLabel("")
        self.driver_scope_label.setToolTip(
            "跟随「升级配置」里选的产品型号：选了型号 → 只处理这些型号所属厂商的驱动，\n"
            "且只保留真有选中型号卡的主机（按 PCI 身份比，没有该型号卡的主机不列出）；\n"
            "没选型号 = 不按型号过滤（同旧行为）。"
        )
        bar.addWidget(self.driver_scope_label)
        self._refresh_scope_label()
        layout.addLayout(bar)

        # 控件单独一行：全塞第一行会把窗口最小宽度顶到 2100px（窗口拖不窄）。
        controls = QHBoxLayout()

        controls.addWidget(QLabel("驱动仓库"))
        self.drivers_root_edit = QLineEdit("drivers")
        self.drivers_root_edit.setToolTip(
            "驱动包仓库根目录（含 DRIVERS.sha256）：<仓库根>/<厂商>/<模块>/<os_key>/<版本>/"
        )
        self.drivers_root_edit.setMinimumWidth(180)
        controls.addWidget(self.drivers_root_edit)

        self.driver_open_dir_button = window._button(
            "打开驱动目录",
            self._open_drivers_root,
            "在文件管理器里打开「驱动仓库」目录（当前所在的所有驱动：<厂商>/<模块>/<os_key>/<版本>/）",
        )
        controls.addWidget(self.driver_open_dir_button)

        controls.addWidget(QLabel("厂商"))
        self.driver_vendor_combo = QComboBox()
        self.driver_vendor_combo.setEditable(True)
        self.driver_vendor_combo.setMinimumWidth(120)
        self.driver_vendor_combo.setToolTip(
            "厂商键（小写，如 linkdata / broadcom）；留空 = 全部厂商，填了就只看这个厂商。\n"
            "扫描完会把扫到的厂商补进下拉选项（只补选项，不改你填的值）。"
        )
        controls.addWidget(self.driver_vendor_combo)

        controls.addWidget(QLabel("目标矩阵"))
        self.driver_matrix_combo = QComboBox()
        self.driver_matrix_combo.setMinimumWidth(150)
        self.driver_matrix_combo.setToolTip(
            "config/driver_targets/<名>.yaml：声明每个驱动在各 OS 键上装哪个版本；"
            "首项=仓库里全部驱动都装该 OS 的最高版本"
        )
        controls.addWidget(self.driver_matrix_combo)
        self._reload_matrices()

        self.driver_reboot_checkbox = QCheckBox("安装后重启主机")
        self.driver_reboot_checkbox.setChecked(False)
        self.driver_reboot_checkbox.setToolTip(
            "勾选：安装成功后重启主机一次，等回环后复验运行版本（运行版本必须等于目标版本）。\n"
            "不勾（默认）：只安装、不重启 —— 内核里跑的还是旧模块，再扫描仍显示旧版本。"
        )
        controls.addWidget(self.driver_reboot_checkbox)

        self.driver_upload_button = window._button(
            "上传驱动…",
            self._on_upload,
            "把本地 rpm/deb 驱动包入库：自动建目录、写 driver.yaml、重建 DRIVERS.sha256",
        )
        controls.addWidget(self.driver_upload_button)

        self.driver_scan_button = window._button(
            "① 扫描驱动状态", self._on_scan, "只读探测：不装、不传、不写硬件"
        )
        controls.addWidget(self.driver_scan_button)
        self.driver_install_button = window._button(
            "② 安装/升级驱动", self._on_install, "上传包 → 包管理器安装 → 模块版本校验"
        )
        controls.addWidget(self.driver_install_button)
        controls.addStretch(1)
        layout.addLayout(controls)

        # 上：主表（扫描/计划/结果）；下：任务执行看板（仿固件『任务执行』页：
        # 步骤条 + 任务表 + 底部指标 + 环形图 + 事件流/命令与输出）。
        self._vertical_splitter = QSplitter(Qt.Orientation.Vertical)
        self.driver_table = window._new_table(_DRIVER_COLUMNS)
        self._vertical_splitter.addWidget(self.driver_table)
        self.board = DriverBoard(window._new_table)
        self._vertical_splitter.addWidget(self.board)
        self._vertical_splitter.setStretchFactor(0, 1)
        self._vertical_splitter.setStretchFactor(1, 1)
        self._vertical_splitter.setChildrenCollapsible(False)
        self._vertical_splitter.setHandleWidth(8)
        # 主表 4~6 行足够（下面还有看板），把高度让给任务执行看板：
        # 右栏「事件流」只有 188px 时命令列表仅 2 行，吃不下整条 journal 流水。
        self._vertical_splitter.setSizes([240, 520])
        layout.addWidget(self._vertical_splitter, 1)

        # 兼容别名：既有调用点/测试按旧名访问看板控件（表 / 进度条 / 计数标签）。
        self.driver_progress_table = self.board.table
        self.driver_progress_bar = self.board.progress_bar
        self.driver_progress_label = self.board.summary_label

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

    def _common(self) -> tuple[Any, list, str, str, str, Any] | None:
        """取 ctx / 启用主机 / 驱动仓库 / 厂商过滤 / 目标矩阵 / 选中产品型号范围 —— 缺一就提示并返回 None。

        末位 ``product_scope`` 来自「升级配置」的「产品型号」下拉（没选 = 空范围 = 不过滤），
        与固件侧同一口径：选了型号，驱动也只针对选中的型号处理。
        """
        window = self._window
        ctx = window._require_inventory()
        if ctx is None:
            return None
        self._ctx = ctx
        hosts = window._enabled_hosts(ctx)
        if not hosts:
            return None
        self._reload_matrices()
        drivers_root = (self.drivers_root_edit.text() or "").strip() or "drivers"
        vendor = (self.driver_vendor_combo.currentText() or "").strip().lower()
        matrix_ref = str(self.driver_matrix_combo.currentData() or "")
        scope = self._product_scope()
        return ctx, hosts, drivers_root, vendor, matrix_ref, scope

    def _product_scope(self):
        """「升级配置」里选中的产品型号 → ``ProductScope``（没选 = 空范围 = 不过滤）。"""
        from firmware_manager.drivers.products import ProductScope

        self._bind_product_scope()
        combo = getattr(self._window, "products_combo", None)
        catalog = getattr(self._window, "_catalog", None)
        keys = tuple(combo.selected_keys()) if combo is not None and catalog is not None else ()
        if not keys:
            return ProductScope()
        return ProductScope.from_products(catalog.selected(keys))

    def _bind_product_scope(self) -> None:
        """把「升级配置」的型号选择连到本页签的范围提示（只连一次）。"""
        if getattr(self, "_scope_bound", False):
            return
        combo = getattr(self._window, "products_combo", None)
        signal = getattr(combo, "selection_changed", None)
        if signal is None:
            return
        signal.connect(self._on_products_changed)
        self._scope_bound = True

    def _on_products_changed(self, *_keys: Any) -> None:
        """型号选择变了 → 刷新范围提示（「升级配置」区在产品型号下拉建好后才连得上）。"""
        self._refresh_scope_label()

    def _refresh_scope_label(self) -> None:
        label = getattr(self, "driver_scope_label", None)
        if label is not None:
            label.setText(self._product_scope().describe())

    def _drivers_root_path(self):
        """「驱动仓库」输入框 → 绝对路径（相对路径按当前工作目录解析，与扫描同一口径）。"""
        raw = (self.drivers_root_edit.text() or "").strip() or "drivers"
        target = Path(raw).expanduser()
        if not target.is_absolute():
            target = Path.cwd() / target
        return target

    def _open_drivers_root(self) -> None:
        """在文件管理器里打开当前驱动仓库目录（看当前所在的所有驱动）。

        与「① 扫描驱动状态」读的是同一个目录（同一次解析），所以点开看到的就是
        即将被扫描/安装的驱动；目录不存在时只提示，不偷偷建一个空目录 —— 那会让人
        以为驱动都在，实际一个都没有（仓库根不存在等于「① 扫描」会报仓库不可用）。
        """
        target = self._drivers_root_path()
        if not target.is_dir():
            self._window._warn(f"驱动仓库目录不存在：{target}")
            return
        self._window._open_dir(target)

    def showEvent(self, event: Any) -> None:  # pragma: no cover - Qt 事件
        """页签被切到时刷新范围提示（型号可能在别处被改过）。"""
        super().showEvent(event)
        self._refresh_scope_label()

    def _start(self, worker) -> None:
        """先在本线程把驱动模块导完（并发首次导入会触发导入锁死锁），再交给主窗口起线程。"""
        from firmware_manager.drivers import (  # noqa: F401
            executor,
            planner,
            probe,
            products,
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
        phase = getattr(worker, "driver_phase", None)
        if phase is not None:
            phase.connect(self._on_phase)
        log = getattr(worker, "driver_log", None)
        if log is not None:
            log.connect(self._on_log)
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
        ctx, hosts, drivers_root, vendor, matrix_ref, scope = common
        self._reset_progress_board("扫描为只读操作，不产生安装进度")
        self.board.set_metrics(parallel=self._parallel(), reboot="—")
        self._start(
            DriverWorker(
                ctx=ctx,
                hosts=hosts,
                drivers_root=drivers_root,
                vendor=vendor or None,
                mode="scan",
                matrix_ref=matrix_ref,
                product_scope=scope,
            )
        )

    def _on_install(self) -> None:
        from gui.driver_worker import DriverWorker

        common = self._common()
        if common is None:
            return
        ctx, hosts, drivers_root, vendor, matrix_ref, scope = common
        reboot = bool(self.driver_reboot_checkbox.isChecked())
        reboot_note = (
            "已勾选「安装后重启主机」：有驱动装成的主机会重启一次（约 1~5 分钟），\n"
            "回环后复验运行版本（运行版本 = 目标版本才算生效）。\n"
            if reboot
            else "安装后需要重启主机才能加载新模块（当前未勾选「安装后重启主机」，本工具不会重启）。\n"
        )
        scope_note = f"，{scope.describe()}" if scope.active else ""
        answer = QMessageBox.question(
            self,
            "安装/升级驱动",
            f"将对 {len(hosts)} 台已启用主机执行安装/升级"
            f"（范围：{matrix_ref or '仓库全量 latest'}{'，厂商 ' + vendor if vendor else ''}"
            f"{scope_note}）。\n"
            f"{reboot_note}\n继续？",
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._reset_progress_board("已提交，等待点名…")
        self.board.set_metrics(parallel=self._parallel(), reboot="是" if reboot else "否")
        self._start(
            DriverWorker(
                ctx=ctx,
                hosts=hosts,
                drivers_root=drivers_root,
                vendor=vendor or None,
                mode="install",
                matrix_ref=matrix_ref,
                reboot=reboot,
                product_scope=scope,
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
    # 任务执行看板（真身是 gui.driver_board.DriverBoard，这里只做转发）
    # ------------------------------------------------------------------ #
    def _parallel(self) -> str:
        """底部「并行度」= settings 的 ``execution.max_hosts``（与安装池同一个数）。"""
        ctx = getattr(self, "_ctx", None)
        settings = getattr(ctx, "settings", None)
        execution = getattr(settings, "execution", None)
        value = getattr(execution, "max_hosts", None)
        return str(value) if value else "—"

    def _reset_progress_board(self, note: str = "尚未执行") -> None:
        """清空看板（新一次安装/扫描开始前调用）。"""
        self._flush_pending_commands()
        self.board.reset(note)

    def _on_roster(self, rows: list) -> None:
        """安装点名：把每个 (主机, 厂商, 模块) 铺成「等待中 / 0%」一行。"""
        self.board.set_roster(rows)

    def _on_stage(self, payload: dict) -> None:
        """阶段推进：刷新对应行的 阶段 / 状态 / 进度，并同步环形图与事件流。"""
        self.board.apply_stage(payload)

    def _on_phase(self, index: int) -> None:
        """步骤条推进（0=读取仓库 … 4=生成报告）。"""
        self.board.set_phase(index)

    def _on_log(self, payload: dict) -> None:
        """命令流水 → 看板「命令与输出」+ **主窗口「日志」页**（实时详细打印）。

        ``executor._Journal.line`` 每写一行就回调一次，payload =
        ``{time, host_id, stage, text}``（``text`` 可能多行）。看板那份进事件流，
        主日志这份是**现场排障要的那份**：连接 / 上传 / 安装命令与输出 / 校验 /
        重启逐行进「日志」页，按主机分桶。
        """
        self.board.add_log(payload)
        self._print_detail(payload)

    def _host_address(self, host_id: str) -> str:
        """主机 ID → 清单里的地址（同主窗口口径；取不到退回主机 ID）。"""
        resolve = getattr(self._window, "_host_address", None)
        address = str(resolve(host_id) or "") if callable(resolve) else ""
        return address or host_id

    def _print_detail(self, payload: dict) -> None:
        """一条驱动流水 → 主「日志」页的行（带 ``[主机]`` 前缀，逐行可归桶）。

        安装命令分两行来（先是命令本身，随后是 ``rc=N\\n<输出>``）：命令先存进
        :attr:`_pending_command`，等 ``rc=`` 到了再合成固件那样的命令块。
        """
        log = getattr(self._window, "_log", None)
        if not callable(log):
            return
        host_id = str(payload.get("host_id") or "")
        stage = str(payload.get("stage") or "")
        text = str(payload.get("text") or "")
        address = self._host_address(host_id)
        token = address or host_id
        pending = self._pending_command.pop(host_id, None)
        if stage == _COMMAND_STAGE and not text.startswith("rc="):
            if pending:  # 同一台机器连下两条命令（不该发生）→ 先把上一条打出来，不丢行
                log("\n".join(_driver_pending_lines(token, address, pending)))
            self._pending_command[host_id] = text
            return
        if stage == _COMMAND_STAGE:
            if not pending:  # 没抓到命令行（看板中途接管日志）→ 原样打
                log("\n".join(_driver_log_lines(token, address, stage, text)))
                return
            return_code, output = _split_rc(text)
            lines, body = _driver_command_block(
                token, address, pending, verdict=_driver_verdict(return_code, output), output=output
            )
            self._register_command_record(body, host_id, pending, return_code, output)
            log("\n".join(lines))
            return
        if pending:  # 命令没等到 rc 就换了阶段（安装抛异常等）→ 先把命令本身打出来
            log("\n".join(_driver_pending_lines(token, address, pending)))
        log("\n".join(_driver_log_lines(token, address, stage, text)))

    def _register_command_record(
        self, body: str, host_id: str, command: str, return_code: int | None, output: str
    ) -> None:
        """登记命令回显：日志页点中这条命令时详情面板给出整段明细。

        与固件共用同两份表（``_exec_records`` / ``_log_command_lines``）—— 它们只被
        ``_log_detail_text`` 读取，不掺进任务执行看板的事件流；``task_id`` 用 ``DRV:``
        前缀与固件按 task_id 归组的记录互不相干。
        """
        records = getattr(self._window, "_exec_records", None)
        index = getattr(self._window, "_log_command_lines", None)
        if not isinstance(records, dict) or not isinstance(index, dict):
            return
        task_id = f"DRV:{host_id}"
        rows = records.setdefault(task_id, [])
        rows.append(
            {
                "stage": _COMMAND_STAGE,
                "stage_label": f"驱动·{_COMMAND_STAGE}",
                "host_id": host_id,
                "command": command,
                "return_code": return_code,
                "timed_out": False,
                "output": output,
            }
        )
        if len(rows) > 200:  # 与固件同一配额：只保尾部（排障要的是「卡在哪一步」）
            del rows[:-200]
        index[body] = task_id

    def _flush_pending_commands(self) -> None:
        """把还没等到 ``rc=`` 的命令行补打进主日志（任务提前结束/换轮次时的兜底）。"""
        items = list(self._pending_command.items())
        self._pending_command.clear()
        log = getattr(self._window, "_log", None)
        if not callable(log) or not items:
            return
        for host_id, command in items:
            address = self._host_address(host_id)
            log("\n".join(_driver_pending_lines(address or host_id, address, command)))

    def _refresh_progress_summary(self) -> None:
        """兼容旧入口：按看板当前各行重算进度条与计数标签。"""
        self.board.refresh_summary()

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
        self._flush_pending_commands()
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
            previous = self.driver_vendor_combo.currentText()
            existing = {
                self.driver_vendor_combo.itemText(i)
                for i in range(self.driver_vendor_combo.count())
            }
            for name in vendors:
                if name and name not in existing:
                    self.driver_vendor_combo.addItem(name)
            # 只把扫到的厂商补进下拉**选项**，绝不替用户改「厂商」输入框 ——
            # 空的可编辑 QComboBox 一旦 addItem 会被 Qt 自动选中第 0 项，
            # 界面就会显示成一个**本次扫描并没有用过**的厂商筛选（表里还有另一个厂商的行，对不上账）。
            if self.driver_vendor_combo.currentText() != previous:
                self.driver_vendor_combo.setCurrentText(previous)
        self._broadcast(str(payload.get("summary") or "完成"))
        job_id = str(payload.get("job_id") or "")
        if job_id:
            self.board.apply_results(rows)
            self.board.finish()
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
