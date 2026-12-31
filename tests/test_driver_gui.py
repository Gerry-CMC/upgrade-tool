"""GUI「驱动」页签 —— 页签存在、控件齐备、与 worker 契约对齐（T9）。

窗口断言跑在子进程里（同 ``tests/test_gui_layout.py`` 的理由：无头 Linux 上
``QFontDatabase`` 可能直接 abort 掉整个 pytest）。
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

pytest.importorskip("PySide6", reason="GUI 依赖未安装（Linux CLI 场景允许不装）")

if sys.platform == "linux" and not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")):
    os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

_ROOT = Path(__file__).resolve().parent.parent
_MARK = "<<<DRIVER_GUI>>>"

_QT_ABORT_HINTS = (
    "could not load the Qt platform plugin",
    "could not connect to display",
    "Aborted",
    "This application failed to start",
)


def _probe_window() -> dict:
    script = f"""
import json, os, sys
sys.path.insert(0, {str(_ROOT)!r})
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication
app = QApplication([])
from gui.main import MainWindow

w = MainWindow()
tabs = [w.tabs.tabText(i) for i in range(w.tabs.count())]
page = w.tabs.widget(tabs.index("驱动")) if "驱动" in tabs else None
buttons = []
headers = []
drivers_root = ""
vendor_editable = False
log_readonly = False
reboot_checkbox = {{"text": "", "checked": None}}
if page is not None:
    from PySide6.QtWidgets import QPushButton
    buttons = [b.text() for b in page.findChildren(QPushButton)]
    tbl = page.driver_table
    headers = [tbl.horizontalHeaderItem(c).text() for c in range(tbl.columnCount())]
    drivers_root = page.drivers_root_edit.text()
    vendor_editable = page.driver_vendor_combo.isEditable()
    log_readonly = page.driver_log.isReadOnly()
    box = getattr(page, "driver_reboot_checkbox", None)
    if box is not None:
        reboot_checkbox = {{"text": box.text(), "checked": box.isChecked()}}
progress = {{}}
if page is not None:
    ptbl = page.driver_progress_table
    pheaders = [ptbl.horizontalHeaderItem(c).text() for c in range(ptbl.columnCount())]
    board = page.board
    page._reset_progress_board("尚未执行")
    page._on_phase(0)
    page._on_roster([
        {{"host_id": "srv-001", "vendor": "linkdata", "module": "ps3stor",
          "installed_version": "", "target_version": "1.2.3"}},
        {{"host_id": "srv-001", "vendor": "broadcom", "module": "mpt3sas",
          "installed_version": "43.0", "target_version": "43.0"}},
        {{"host_id": "srv-002", "vendor": "linkdata", "module": "ps3stor",
          "installed_version": "1.2.3", "target_version": "1.2.3"}},
    ])
    roster_rows = [ptbl.item(0, c).text() for c in range(ptbl.columnCount())]
    roster_label = page.driver_progress_label.text()
    roster_chart = [board.chart._success, board.chart._skipped, board.chart._in_progress,
                    board.chart._failed]
    roster_stepper = list(board.stepper._states)
    page._on_phase(3)
    phase_mid = list(board.stepper._states)
    page._on_log({{"time": "10:00:01", "host_id": "srv-001", "stage": "安装（包管理器）",
                   "text": "rpm -Uvh ps3stor.rpm\\nInstalled: ps3stor-1.2.3"}})
    command_text = board.command_list.item(0).text()
    board.command_list.setCurrentRow(0)
    command_detail = board.command_detail.toPlainText()
    page._on_stage({{"host_id": "srv-001", "vendor": "linkdata", "module": "ps3stor",
                     "stage": "校验模块版本", "state": "RUNNING", "percent": 80, "message": ""}})
    mid_row = [ptbl.item(0, c).text() for c in range(ptbl.columnCount())]
    mid_label = page.driver_progress_label.text()
    page._on_stage({{"host_id": "srv-001", "vendor": "linkdata", "module": "ps3stor",
                     "stage": "完成", "state": "DONE", "percent": 100, "message": ""}})
    page._on_stage({{"host_id": "srv-001", "vendor": "broadcom", "module": "mpt3sas",
                     "stage": "失败", "state": "FAILED", "percent": 100, "message": "boom"}})
    page._on_stage({{"host_id": "srv-002", "vendor": "linkdata", "module": "ps3stor",
                     "stage": "跳过", "state": "SKIPPED", "percent": 100, "message": ""}})
    final_row0 = [ptbl.item(0, c).text() for c in range(ptbl.columnCount())]
    final_row1 = [ptbl.item(1, c).text() for c in range(ptbl.columnCount())]
    final_row2 = [ptbl.item(2, c).text() for c in range(ptbl.columnCount())]
    final_chart = [board.chart._success, board.chart._skipped, board.chart._in_progress,
                   board.chart._failed]
    final_total = board.chart._total_label
    events = [board.event_list.item(i).text() for i in range(board.event_list.count())]
    page._on_phase(4)
    board.finish()
    board.apply_results([
        ["srv-001", "linkdata", "ps3stor", "el9-x86_64", "1.2.3", "1.2.3", "INSTALL",
         "INSTALLED（已安装）", "ok"],
    ])
    progress = {{
        "headers": pheaders,
        "roster_rows": roster_rows,
        "roster_label": roster_label,
        "roster_chart": roster_chart,
        "roster_stepper": roster_stepper,
        "phase_mid": phase_mid,
        "final_stepper": list(board.stepper._states),
        "command_text": command_text,
        "command_detail": command_detail,
        "mid_row": mid_row,
        "mid_label": mid_label,
        "row0": final_row0,
        "row1": final_row1,
        "row2": final_row2,
        "row0_after": [ptbl.item(0, c).text() for c in range(ptbl.columnCount())],
        "chart": final_chart,
        "total_label": final_total,
        "events": events,
        "bar": page.driver_progress_bar.value(),
        "label": page.driver_progress_label.text(),
    }}
matrix_options = []
if page is not None:
    matrix_options = [
        page.driver_matrix_combo.itemText(i) for i in range(page.driver_matrix_combo.count())
    ]
upload = {{}}
if page is not None:
    from pathlib import Path
    from gui.driver_upload import DriverUploadDialog
    dlg = DriverUploadDialog(
        w,
        drivers_root="drivers",
        vendors=("linkdata",),
        cards_by_vendor={{"linkdata": (("PS3000", ("1ff2:30a2",)), ("PS5000", ("1ff2:30a3",)))}},
    )
    dlg._add_row(Path("ps3stor-1.2.3-1.el8.x86_64.rpm"))
    dlg._add_row(Path("ps3stor-1.2.3-1.el9.x86_64.rpm"))
    dlg.vendor_combo.setCurrentText("linkdata")
    dlg.module_combo.setCurrentText("ps3stor")
    dlg.pci_ids_edit.setText("1000:10e2")
    drafts = dlg.drafts()
    upload = {{
        "ok_enabled": dlg.ok_button.isEnabled(),
        "has_packages_table": dlg.packages_table is not None,
        "rows": dlg.packages_table.rowCount(),
        "os_keys": [d.os_key for d in drafts],
        "pci_ids": list(drafts[0].pci_ids),
        "preview": dlg.preview.text(),
        "cards": dlg._cards_container.count(),
    }}
scope = {{"default": "", "after_select": "", "after_clear": "", "label": "", "items": 0}}
if page is not None:
    scope_label = getattr(page, "driver_scope_label", None)
    scope["default"] = scope_label.text() if scope_label is not None else "<missing>"
    items = w.products_combo.items()
    scope["items"] = len(items)
    if items:
        page._product_scope()  # 切到本页签时就是这样与「升级配置」的型号下拉连上的
        w.products_combo.set_selected([items[0][0]])
        scope["after_select"] = scope_label.text()
        scope["label"] = items[0][1]
        w.products_combo.clear_selection()
        scope["after_clear"] = scope_label.text()
# 窗口必须能被左右拖窄：驱动页签曾把整窗最小宽度顶到 2100px（1920 屏都拖不动）。
window_min_width = w.minimumSizeHint().width()
vendor_probe = {{}}
if page is not None:
    page.driver_vendor_combo.setCurrentText("")
    page._on_done({{"ok": True, "rows": [], "vendors": ["linkdata", "stars"], "summary": "扫描完成"}})
    vendor_probe["after_scan_empty"] = page.driver_vendor_combo.currentText()
    vendor_probe["items"] = [
        page.driver_vendor_combo.itemText(i) for i in range(page.driver_vendor_combo.count())
    ]
    page.driver_vendor_combo.setCurrentText("stars")
    page._on_done({{"ok": True, "rows": [], "vendors": ["linkdata", "stars"], "summary": "扫描完成"}})
    vendor_probe["after_scan_typed"] = page.driver_vendor_combo.currentText()
# 「打开驱动目录」按钮：点开的就是「驱动仓库」输入框当前解析出的那个目录；
# 目录不存在只提示，不偷偷建空目录。
open_dir_probe = {{"opened": [], "warned": [], "missing_wopened": []}}
if page is not None:
    import tempfile
    from pathlib import Path
    opened = []
    warned = []
    page._window._open_dir = lambda p: opened.append(str(p))
    page._window._warn = lambda t: warned.append(str(t))
    real_dir = tempfile.mkdtemp(prefix="drv-open-")
    page.drivers_root_edit.setText(real_dir)
    page._open_drivers_root()
    open_dir_probe["opened"] = list(opened)
    open_dir_probe["real_dir"] = str(Path(real_dir).resolve())
    missing_dir = str(Path(real_dir) / "nope-not-there")
    page.drivers_root_edit.setText(missing_dir)
    page._open_drivers_root()
    open_dir_probe["missing_opened"] = list(opened)
    open_dir_probe["warned"] = list(warned)
    open_dir_probe["missing_dir"] = missing_dir
print({_MARK!r} + json.dumps({{
    "tabs": tabs,
    "scope": scope,
    "vendor_probe": vendor_probe,
    "open_dir": open_dir_probe,
    "window_min_width": window_min_width,
    "has_page": page is not None,
    "buttons": buttons,
    "headers": headers,
    "drivers_root": drivers_root,
    "vendor_editable": vendor_editable,
    "log_readonly": log_readonly,
    "matrix_options": matrix_options,
    "upload": upload,
    "reboot_checkbox": reboot_checkbox,
    "progress": progress,
}}, ensure_ascii=False))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(_ROOT),
    )
    for line in proc.stdout.splitlines():
        if line.startswith(_MARK):
            return json.loads(line[len(_MARK) :])
    stderr = proc.stderr or ""
    if any(hint in stderr for hint in _QT_ABORT_HINTS):
        pytest.skip("Qt 无法在当前环境启动：" + stderr.strip()[-200:])
    raise AssertionError(f"子进程未打印结果（rc={proc.returncode}）：{stderr[-800:]}")


@pytest.fixture(scope="module")
def driver_ui() -> dict:
    return _probe_window()


def test_driver_tab_sits_before_log_tab(driver_ui: dict) -> None:
    tabs = driver_ui["tabs"]
    assert "驱动" in tabs
    assert tabs.index("驱动") == tabs.index("日志") - 1


def test_driver_tab_has_both_action_buttons(driver_ui: dict) -> None:
    joined = " | ".join(driver_ui["buttons"])
    assert "① 扫描驱动状态" in joined
    assert "② 安装/升级驱动" in joined


def test_driver_table_has_expected_headers(driver_ui: dict) -> None:
    assert driver_ui["headers"] == [
        "主机",
        "厂商",
        "模块",
        "OS 键",
        "已装版本",
        "目标版本",
        "动作",
        "结果",
        "说明",
    ]


def test_driver_inputs_default_to_drivers_repo_and_editable_vendor(driver_ui: dict) -> None:
    assert driver_ui["drivers_root"] == "drivers"
    assert driver_ui["vendor_editable"] is True
    assert driver_ui["log_readonly"] is True


def test_driver_tab_has_reboot_checkbox_default_off(driver_ui: dict) -> None:
    """「安装后重启主机」勾选框必须在，且**默认不勾**（D9：默认不自动重启）。"""
    box = driver_ui["reboot_checkbox"]
    assert box["text"] == "安装后重启主机"
    assert box["checked"] is False


def test_driver_worker_accepts_reboot_flag() -> None:
    """Worker 把 ``reboot`` 透传进 ``run_driver_job`` —— 默认 False，勾选后 True。"""
    import inspect

    from gui.driver_worker import DriverWorker

    params = inspect.signature(DriverWorker.__init__).parameters
    assert "reboot" in params
    assert params["reboot"].default is False


def test_driver_tab_scope_label_follows_product_selection(driver_ui: dict) -> None:
    """范围提示行跟随「升级配置」的产品型号下拉：没选 = 不过滤，选了就点出选中的型号。"""
    scope = driver_ui["scope"]
    assert scope["default"] == "未选产品型号（处理全部型号）"
    assert scope["items"] > 0
    assert scope["after_select"].startswith("已选产品型号：")
    assert scope["label"] in scope["after_select"]
    assert scope["after_clear"] == "未选产品型号（处理全部型号）"


def test_window_can_be_narrowed_horizontally(driver_ui: dict) -> None:
    """整窗最小宽度不能被某个页签顶死（驱动页签曾把 minimumSize 撑到 2100px，窗口拖不窄）。"""
    assert driver_ui["window_min_width"] <= 1500


def test_scan_does_not_autofill_the_vendor_input(driver_ui: dict) -> None:
    """扫描完只把厂商补进下拉**选项**，不许替用户改「厂商」输入框。

    旧实现给空的可编辑 QComboBox 加 item 后会被 Qt 自动选中第 0 项（或直接 setCurrentIndex(0)），
    界面就显示成一个**本次扫描根本没生效**的厂商筛选 —— 表里却还有另一厂商的行，对不上账。
    """
    probe = driver_ui["vendor_probe"]
    assert probe["after_scan_empty"] == ""
    assert {"linkdata", "stars"} <= set(probe["items"])
    assert probe["after_scan_typed"] == "stars"


def test_open_drivers_dir_button_opens_the_configured_repo(driver_ui: dict) -> None:
    """「打开驱动目录」打开的正是「驱动仓库」输入框当前解析出的目录；不存在只提示、不偷偷建空目录。"""
    joined = " | ".join(driver_ui["buttons"])
    assert "打开驱动目录" in joined
    probe = driver_ui["open_dir"]
    assert probe["opened"] == [probe["real_dir"]]
    # 目录不存在时不能再调 _open_dir（否则打开的是父目录/无反应），只给一句明确提示
    assert probe["missing_opened"] == [probe["real_dir"]]
    assert len(probe["warned"]) == 1
    assert "驱动仓库目录不存在" in probe["warned"][0]
    assert probe["missing_dir"] in probe["warned"][0]


def test_driver_worker_is_exported() -> None:
    from gui import driver_worker

    assert "DriverWorker" in driver_worker.__all__
    assert hasattr(driver_worker, "DriverWorker")


def test_driver_repo_problem_rows_keep_host_side_facts() -> None:
    """驱动仓库不可用：界面行仍给出主机侧 OS 键（不让用户只看到一段 traceback）。"""
    from types import SimpleNamespace

    from gui.driver_worker import _driver_repo_problem_rows

    hosts = [SimpleNamespace(id="srv-a"), SimpleNamespace(id="srv-b")]
    probes = {"srv-a": SimpleNamespace(os_key="el8-x86_64"), "srv-b": None}
    rows = _driver_repo_problem_rows(hosts, probes, "缺少索引文件 DRIVERS.sha256")
    assert len(rows) == 2
    assert all(len(row) == 9 for row in rows)
    assert rows[0][0] == "srv-a" and rows[0][3] == "el8-x86_64"
    assert "驱动仓库不可用" in rows[0][8]
    assert rows[1][3] == "-"


def test_driver_worker_scan_row_columns_match_table() -> None:
    """``_driver_plan_row`` 产出的列数与界面表头一致（9 列）——防列序漂移。"""
    from types import SimpleNamespace

    from gui.driver_worker import _driver_plan_row

    entry = SimpleNamespace(
        host_id="srv-a",
        vendor="linkdata",
        module="ps3stor",
        os_key="rocky8",
        installed_version=None,
        target_version="1.2.3",
        action="install",
        code=None,
        reason="未安装 → 安装",
    )
    row = _driver_plan_row(entry)
    assert len(row) == 9
    assert row[0] == "srv-a"
    assert row[1] == "linkdata"
    assert row[2] == "ps3stor"
    assert row[5] == "1.2.3"


def test_driver_tab_has_upload_button(driver_ui: dict) -> None:
    joined = " | ".join(driver_ui["buttons"])
    assert "上传驱动…" in joined


def test_driver_tab_can_open_upload_dialog(driver_ui: dict) -> None:
    assert driver_ui["upload"]["has_packages_table"] is True
    assert driver_ui["upload"]["rows"] == 2
    assert driver_ui["upload"]["os_keys"] == ["el8-x86_64", "el9-x86_64"]
    assert driver_ui["upload"]["pci_ids"] == ["1000:10e2"]
    assert driver_ui["upload"]["cards"] == 2
    assert driver_ui["upload"]["ok_enabled"] is True
    assert "DRIVERS.sha256" in driver_ui["upload"]["preview"]


def test_driver_upload_dialog_starts_with_ok_disabled_and_shows_target() -> None:
    script = f"""
import json, os, sys
sys.path.insert(0, {str(_ROOT)!r})
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication
app = QApplication([])
from gui.main import MainWindow
from gui.driver_upload import DriverUploadDialog

w = MainWindow()
dlg = DriverUploadDialog(w, drivers_root="drivers", vendors=("linkdata",))
print({_MARK!r} + json.dumps({{
    "ok_enabled": dlg.ok_button.isEnabled(),
    "preview": dlg.preview.text(),
    "headers": [
        dlg.packages_table.horizontalHeaderItem(c).text()
        for c in range(dlg.packages_table.columnCount())
    ],
    "vendors": [dlg.vendor_combo.itemText(i) for i in range(dlg.vendor_combo.count())],
}}, ensure_ascii=False))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(_ROOT),
    )
    line = next((x for x in proc.stdout.splitlines() if x.startswith(_MARK)), "")
    assert line, proc.stderr[-800:]
    payload = json.loads(line[len(_MARK) :])
    assert payload["ok_enabled"] is False
    assert "DRIVERS.sha256" in payload["preview"]
    assert payload["headers"] == ["文件", "模块*", "OS 键*", "版本*", "架构", "包名"]
    assert "linkdata" in payload["vendors"]


def test_driver_tab_has_matrix_selector(driver_ui: dict) -> None:
    options = driver_ui["matrix_options"]
    assert options[0] == "（仓库全量 latest）"


def test_driver_upload_dialog_loads_vendor_folder() -> None:
    """「选择文件夹…」把两棵厂商发布树（PS3 rpms/ 与天鹰 X86_64/Linux/）一次读进表格。"""
    script = f"""
import json, os, sys, tempfile
from pathlib import Path
sys.path.insert(0, {str(_ROOT)!r})
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QPushButton
app = QApplication([])
from gui.main import MainWindow
from gui.driver_upload import DriverUploadDialog

root = Path(tempfile.mkdtemp(prefix="drv_imp_"))
(root / "Euler" / "rpms").mkdir(parents=True)
(root / "Euler" / "rpms" / "ps3stor-2.10.3.1_oe2203sp3-1.x86_64.rpm").write_bytes(b"x")
(root / "Euler" / "rpms" / "ps3stor-2.10.3.1_oe2203sp3-1.loongarch64.rpm").write_bytes(b"x")
(root / "X86_64" / "Linux" / "Kylin").mkdir(parents=True)
(root / "X86_64" / "Linux" / "Kylin" / "sxe2-1.1.3.0_Kylin_v10_sp3_2403-x86_64.rpm").write_bytes(b"x")
(root / "X86_64" / "Linux" / "Kylin" / "sxe2rdma-1.1.3.0_Kylin_v10_sp3_2403-x86_64.rpm").write_bytes(b"x")
(root / "X86_64" / "Linux" / "Kylin" / "sxe2.exe").write_bytes(b"x")

w = MainWindow()
dlg = DriverUploadDialog(w, drivers_root="drivers", vendors=("linkdata",))
buttons = [b.text() for b in dlg.findChildren(QPushButton)]
dlg.load_folder(root)
rows = [
    [dlg._cell(r, c) for c in range(dlg.packages_table.columnCount())]
    for r in range(dlg.packages_table.rowCount())
]
print({_MARK!r} + json.dumps({{
    "buttons": buttons,
    "rows": rows,
    "ok_enabled": dlg.ok_button.isEnabled(),
    "preview": dlg.preview.text(),
}}, ensure_ascii=False))
"""
    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=180,
        cwd=str(_ROOT),
    )
    line = next((x for x in proc.stdout.splitlines() if x.startswith(_MARK)), "")
    assert line, proc.stderr[-800:]
    payload = json.loads(line[len(_MARK) :])
    assert any("选择文件夹" in text for text in payload["buttons"])
    rows = payload["rows"]
    assert len(rows) == 3
    modules = sorted(row[1] for row in rows)
    assert modules == ["ps3stor", "sxe2", "sxe2rdma"]
    kylin = [row for row in rows if row[1] == "sxe2"][0]
    assert kylin[2] == "kylinv10-x86_64"
    assert payload["ok_enabled"] is True
    assert "已跳过 1 个包" in payload["preview"]


def test_driver_progress_board_exists_with_expected_headers(driver_ui: dict) -> None:
    """任务执行看板（仿固件「任务执行」页）：8 列 —— 主机/厂商/模块/当前/目标/阶段/状态/进度。"""
    assert driver_ui["progress"]["headers"] == [
        "主机",
        "厂商",
        "模块",
        "当前版本",
        "目标版本",
        "阶段",
        "状态",
        "进度",
    ]


def test_driver_progress_board_roster_lays_out_waiting_rows(driver_ui: dict) -> None:
    prog = driver_ui["progress"]
    assert prog["roster_rows"] == [
        "srv-001",
        "linkdata",
        "ps3stor",
        "-",
        "1.2.3",
        "等待中",
        "等待",
        "0%",
    ]
    assert prog["roster_label"] == "排队中：共 3 条任务"
    # 等待件都算「进行中」（环总数 = 全部条目）；还没开始 → 成功/跳过/失败都是 0。
    assert prog["roster_chart"] == [0, 0, 3, 0]


def test_driver_progress_board_updates_stage_then_summarises(driver_ui: dict) -> None:
    prog = driver_ui["progress"]
    assert prog["mid_row"] == [
        "srv-001",
        "linkdata",
        "ps3stor",
        "-",
        "1.2.3",
        "校验模块版本",
        "进行中",
        "80%",
    ]
    assert prog["mid_label"] == "完成 0 · 失败 0 · 跳过 0 · 进行中 1 · 等待 2（共 3）"
    assert prog["row0"][5:] == ["完成", "完成", "100%"]
    assert prog["row1"][5:] == ["失败", "失败", "100%"]
    assert prog["row2"][5:] == ["跳过", "跳过", "100%"]
    assert prog["bar"] == 100
    assert prog["label"] == "完成 1 · 失败 1 · 跳过 1 · 进行中 0 · 等待 0（共 3）"


def test_driver_progress_board_chart_has_skip_segment(driver_ui: dict) -> None:
    """环形图四段：成功 / 跳过 / 进行中 / 失败 —— 跳过不被算进成功或进行中。"""
    prog = driver_ui["progress"]
    assert prog["chart"] == [1, 1, 0, 1]
    assert prog["total_label"] == "3"


def test_driver_progress_board_stepper_follows_phases(driver_ui: dict) -> None:
    """步骤条：读取仓库 → 扫描主机 → 制定计划 → 安装驱动 → 生成报告。"""
    prog = driver_ui["progress"]
    assert prog["roster_stepper"] == ["current", "pending", "pending", "pending", "pending"]
    assert prog["phase_mid"] == ["done", "done", "done", "current", "pending"]
    assert prog["final_stepper"] == ["done", "done", "done", "done", "done"]


def test_driver_progress_board_event_and_command_feeds(driver_ui: dict) -> None:
    """事件流：状态概览（按最近推进倒序）+ 命令与输出（选中项看完整输出）。"""
    prog = driver_ui["progress"]
    assert prog["events"][0] == "srv-002  linkdata/ps3stor  跳过 · 跳过 100%"
    assert prog["events"][1] == "srv-001  broadcom/mpt3sas  失败 · 失败 100%"
    assert prog["events"][2] == "srv-001  linkdata/ps3stor  完成 · 完成 100%"
    assert prog["command_text"] == "10:00:01  srv-001  安装（包管理器）  rpm -Uvh ps3stor.rpm"
    assert "Installed: ps3stor-1.2.3" in prog["command_detail"]


def test_driver_progress_board_apply_results_backfills_versions(driver_ui: dict) -> None:
    """安装结果回填：当前版本 / 目标版本 由结果行补上（不再是 roster 时的短横线）。"""
    row = driver_ui["progress"]["row0_after"]
    assert row[3] == "1.2.3"
    assert row[4] == "1.2.3"
    assert row[5:7] == ["完成", "完成"]


def test_driver_worker_exposes_progress_signals() -> None:
    """看板信号：driver_roster（点名）+ driver_stage（逐段回调）+ driver_phase + driver_log。"""
    from gui.driver_worker import DriverWorker

    assert hasattr(DriverWorker, "driver_roster")
    assert hasattr(DriverWorker, "driver_stage")
    assert hasattr(DriverWorker, "driver_phase")
    assert hasattr(DriverWorker, "driver_log")
